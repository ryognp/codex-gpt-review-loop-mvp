"""Shell-free local command execution with bounded, redacted evidence."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import time
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple, Union

from review_loop.project_config import build_clean_environment
from review_loop.run_store import redact_command, redact_text


@dataclass(frozen=True)
class CommandResult:
    command: Sequence[str]
    cwd: str
    exit_code: int
    timed_out: bool
    duration: float
    stdout_path: str
    stderr_path: str
    stdout_tail: str = ""
    stderr_tail: str = ""
    raw_stdout: bytes = b""
    raw_stderr: bytes = b""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "command": list(self.command),
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration": self.duration,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
        }


class CommandRunner:
    """Execute argv directly; never invokes a shell or leaves the project root."""

    def __init__(
        self,
        project_root: Union[str, Path],
        run_root: Optional[Union[str, Path]] = None,
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=True)
        if not self.project_root.is_dir():
            raise ValueError("project_root must be a directory")
        roots = [self.project_root]
        if run_root is not None:
            roots.append(Path(run_root).resolve())
        self.output_roots: Tuple[Path, ...] = tuple(roots)

    def run(
        self,
        command: Sequence[str],
        cwd: Union[str, Path],
        output_dir: Union[str, Path],
        timeout: Optional[float] = None,
        secret_values: Iterable[str] = (),
        environment_allowlist: Sequence[str] = (),
        stdout_filename: str = "stdout.log",
        stderr_filename: str = "stderr.log",
        append_logs: bool = False,
        log_label: Optional[str] = None,
    ) -> CommandResult:
        if isinstance(command, (str, bytes)) or not command:
            raise ValueError("command must not be empty")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")
        for name, label in (
            (stdout_filename, "stdout filename"),
            (stderr_filename, "stderr filename"),
        ):
            if not name or Path(name).name != name or ".." in Path(name).parts:
                raise ValueError("{0} must be one plain filename".format(label))

        resolved_cwd = Path(cwd).resolve(strict=True)
        resolved_output = Path(output_dir).resolve()
        self._require_within_root(resolved_cwd)
        self._require_within_output_roots(resolved_output)
        if not resolved_cwd.is_dir():
            raise ValueError("cwd must be a directory")
        resolved_output.mkdir(parents=True, exist_ok=True)

        stdout_path = resolved_output / stdout_filename
        stderr_path = resolved_output / stderr_filename
        self._require_within_output_roots(stdout_path.resolve())
        self._require_within_output_roots(stderr_path.resolve())
        started = time.monotonic()
        timed_out = False
        stdout = b""
        stderr = b""

        try:
            process = subprocess.Popen(
                [str(item) for item in command],
                cwd=str(resolved_cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=build_clean_environment(environment_allowlist),
                shell=False,
            )
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                stdout, stderr = process.communicate()
            exit_code = int(process.returncode)
        except OSError as error:
            exit_code = 127
            stderr = str(error).encode("utf-8", errors="replace")

        duration = time.monotonic() - started
        stdout_text = redact_text(
            stdout.decode("utf-8", errors="replace"), secret_values
        )
        stderr_text = redact_text(
            stderr.decode("utf-8", errors="replace"), secret_values
        )
        self._write_log(
            stdout_path,
            stdout_text,
            append=append_logs,
            label=log_label,
        )
        self._write_log(
            stderr_path,
            stderr_text,
            append=append_logs,
            label=log_label,
        )

        return CommandResult(
            command=tuple(redact_command(command, secret_values)),
            cwd=str(resolved_cwd),
            exit_code=exit_code,
            timed_out=timed_out,
            duration=duration,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
            stdout_tail=stdout_text[-2048:],
            stderr_tail=stderr_text[-2048:],
            raw_stdout=stdout,
            raw_stderr=stderr,
        )

    def _require_within_root(self, path: Path) -> None:
        try:
            path.relative_to(self.project_root)
        except ValueError as error:
            raise ValueError("path is outside the configured project root") from error

    def _require_within_output_roots(self, path: Path) -> None:
        for root in self.output_roots:
            try:
                path.relative_to(root)
                return
            except ValueError:
                continue
        raise ValueError("output path is outside the project and run roots")

    @staticmethod
    def _write_log(
        path: Path, text: str, *, append: bool, label: Optional[str]
    ) -> None:
        mode = "a" if append else "w"
        prefix = ""
        if append and label:
            prefix = "\n=== {0} ===\n".format(redact_text(label))
        with path.open(mode, encoding="utf-8") as stream:
            stream.write(prefix)
            stream.write(text)
