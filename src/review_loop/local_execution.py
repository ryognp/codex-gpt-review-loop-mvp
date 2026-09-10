"""Ordered local checks and bounded, shell-free change capture."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence, Union

from review_loop.command_runner import CommandResult, CommandRunner
from review_loop.project_config import ChangeCaptureConfig, CheckConfig
from review_loop.run_store import redact_text


TAIL_LIMIT = 1024


def _command_record(result: CommandResult) -> Dict[str, Any]:
    return result.to_dict()


def _tail(value: str) -> str:
    return redact_text(value)[-TAIL_LIMIT:]


class LocalCheckRunner:
    """Run configured checks in declaration order with bounded context output."""

    def __init__(
        self,
        project_root: Union[str, Path],
        run_dir: Union[str, Path],
        checks: Sequence[CheckConfig],
        policy: Mapping[str, Any],
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=True)
        self.run_dir = Path(run_dir).resolve()
        self.checks = tuple(checks)
        self.optional_failure_policy = str(
            policy.get("optional_check_failure", "continue")
        )
        self.runner = CommandRunner(self.project_root, run_root=self.run_dir)
        self.execution_count = 0

    def run(self, iteration: int) -> Dict[str, Any]:
        iteration_dir = self.run_dir / "iteration-{0:03d}".format(iteration)
        records = []
        stopped_by = None
        for check in self.checks:
            self.execution_count += 1
            result = self.runner.run(
                check.argv,
                cwd=check.cwd,
                output_dir=iteration_dir,
                timeout=check.timeout_seconds,
                environment_allowlist=check.environment_allowlist,
                append_logs=True,
                log_label="check:{0}:iteration-{1}".format(
                    check.check_id, iteration
                ),
            )
            passed = result.exit_code == 0 and not result.timed_out
            record = {
                "check_id": check.check_id,
                "required": check.required,
                "passed": passed,
                "command": _command_record(result),
                "stdout_tail": _tail(result.stdout_tail),
                "stderr_tail": _tail(result.stderr_tail),
            }
            records.append(record)
            if not passed and (
                check.required or self.optional_failure_policy == "fail"
            ):
                stopped_by = check.check_id
                break

        passed = stopped_by is None
        if not records:
            summary = "no local checks configured"
        elif passed:
            failed_optional = [
                item["check_id"]
                for item in records
                if not item["passed"] and not item["required"]
            ]
            if failed_optional:
                summary = "optional checks failed but policy continued: {0}".format(
                    ", ".join(failed_optional)
                )
            else:
                summary = "all {0} executed local check(s) passed".format(
                    len(records)
                )
        else:
            summary = "local checks stopped after failure: {0}".format(stopped_by)

        context_checks = []
        for item in records:
            command = item["command"]
            context_item = {
                "check_id": item["check_id"],
                "required": item["required"],
                "passed": item["passed"],
                "exit_code": command["exit_code"],
                "timed_out": command["timed_out"],
                "duration": command["duration"],
            }
            if item["stdout_tail"]:
                context_item["stdout_tail"] = item["stdout_tail"]
            if item["stderr_tail"]:
                context_item["stderr_tail"] = item["stderr_tail"]
            context_checks.append(context_item)

        return {
            "passed": passed,
            "summary": summary,
            "checks": records,
            "context_summary": {
                "passed": passed,
                "summary": summary,
                "checks": context_checks,
            },
        }


class ChangeCaptureRunner:
    """Capture one bounded local diff without assuming Git or a shell."""

    def __init__(
        self,
        project_root: Union[str, Path],
        run_dir: Union[str, Path],
        config: ChangeCaptureConfig,
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=True)
        self.run_dir = Path(run_dir).resolve()
        self.config = config
        self.runner = CommandRunner(self.project_root, run_root=self.run_dir)
        self.execution_count = 0

    def run(self, iteration: int) -> Dict[str, Any]:
        iteration_dir = self.run_dir / "iteration-{0:03d}".format(iteration)
        diff_path = iteration_dir / "diff.patch"
        if diff_path.exists():
            diff_path.unlink()
        self.execution_count += 1
        result = self.runner.run(
            self.config.argv,
            cwd=self.project_root,
            output_dir=iteration_dir,
            timeout=self.config.timeout_seconds,
            environment_allowlist=self.config.environment_allowlist,
            stdout_filename="diff.patch",
            stderr_filename="stderr.log",
            append_logs=True,
        )
        relative_path = "iteration-{0:03d}/diff.patch".format(iteration)
        raw = result.raw_stdout
        byte_count = len(raw)
        digest = hashlib.sha256(raw).hexdigest()
        try:
            raw.decode("utf-8")
            binary = b"\x00" in raw
        except UnicodeError:
            binary = True
        persisted = diff_path.read_bytes()
        truncated = len(persisted) > self.config.max_diff_bytes

        if binary:
            safe_summary = (
                "Binary change output omitted; sha256={0}; bytes={1}\n".format(
                    digest, byte_count
                ).encode("utf-8")
            )
            diff_path.write_bytes(safe_summary[: self.config.max_diff_bytes])
        elif truncated:
            retained = persisted[: self.config.max_diff_bytes]
            safe_text = retained.decode("utf-8", errors="ignore").encode("utf-8")
            diff_path.write_bytes(safe_text[: self.config.max_diff_bytes])

        if result.timed_out or result.exit_code != 0:
            if result.timed_out:
                summary = "change capture timed out"
            else:
                summary = "change capture exited with code {0}".format(
                    result.exit_code
                )
            return {
                "passed": False,
                "summary": summary,
                "path": relative_path,
                "bytes": byte_count,
                "sha256": digest,
                "binary": binary,
                "truncated": truncated,
                "command": _command_record(result),
                "context_summary": {
                    "summary": summary,
                    "path": relative_path,
                    "bytes": byte_count,
                    "sha256": digest,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                },
            }

        summary = "captured change output ({0} bytes)".format(byte_count)
        if binary:
            summary = "captured binary change summary ({0} bytes)".format(byte_count)
        elif truncated:
            summary = "captured oversized change summary ({0} bytes)".format(
                byte_count
            )
        context: Dict[str, Any] = {
            "summary": summary,
            "path": relative_path,
            "bytes": byte_count,
            "sha256": digest,
            "binary": binary,
            "truncated": truncated,
        }
        if not binary and not truncated:
            context["diff"] = persisted[: self.config.context_bytes].decode(
                "utf-8", errors="replace"
            )

        return {
            "passed": True,
            "summary": summary,
            "path": relative_path,
            "bytes": byte_count,
            "sha256": digest,
            "binary": binary,
            "truncated": truncated,
            "command": _command_record(result),
            "context_summary": context,
        }
