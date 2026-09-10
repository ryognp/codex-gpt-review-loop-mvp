"""Shell-free local command adapter and strict child response contracts."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath
import string
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from review_loop.adapters.base import (
    Finding,
    ImplementationResult,
    ImplementerAdapter,
    RecommendedProfile,
    ReviewResult,
    ReviewerAdapter,
)
from review_loop.command_runner import CommandResult, CommandRunner
from review_loop.project_config import (
    ALLOWED_PLACEHOLDERS,
    AdapterConfig,
    contains_secret_material,
    strict_json_loads,
)
from review_loop.run_store import RunStore, redact_text
from review_loop.state_machine import ReviewVerdict


MAX_RESPONSE_BYTES = 1024 * 1024
_IMPLEMENTATION_FIELDS = frozenset({"summary", "changed_files"})
_REVIEW_FIELDS = frozenset(
    {"verdict", "summary", "findings", "recommended_profile"}
)
_FINDING_FIELDS = frozenset(
    {"id", "severity", "path", "line", "title", "evidence", "required_fix"}
)
_PROFILE_FIELDS = frozenset({"model", "reasoning", "reason"})
_SEVERITIES = frozenset({"BLOCKER", "HIGH", "MEDIUM", "LOW"})


class AdapterError(RuntimeError):
    """Raised when a child process or its response fails closed."""


class HandoffRequired(RuntimeError):
    """Signal that M2 must export this request instead of running a child."""

    def __init__(
        self, role: str, request: Mapping[str, Any], reason: str
    ) -> None:
        super().__init__(reason)
        self.role = role
        self.request = dict(request)
        self.reason = reason


def _require_exact_fields(
    data: Mapping[str, Any], expected: Sequence[str], label: str
) -> None:
    actual = set(data)
    wanted = set(expected)
    missing = sorted(wanted - actual)
    unknown = sorted(actual - wanted)
    if missing:
        raise AdapterError(
            "{0} is missing field(s): {1}".format(label, ", ".join(missing))
        )
    if unknown:
        raise AdapterError(
            "{0} has unknown field(s): {1}".format(label, ", ".join(unknown))
        )


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise AdapterError("{0} must be a JSON object".format(label))
    return value


def _require_string(value: Any, label: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str):
        raise AdapterError("{0} must be a string".format(label))
    if "\x00" in value:
        raise AdapterError("{0} must not contain NUL".format(label))
    if nonempty and not value:
        raise AdapterError("{0} must not be empty".format(label))
    return value


def _validate_relative_project_path(raw: Any, project_root: Path) -> str:
    value = _require_string(raw, "changed_files item", nonempty=True)
    normalized_parts = value.replace("\\", "/").split("/")
    path = Path(value)
    if (
        path.is_absolute()
        or PureWindowsPath(value).is_absolute()
        or ".." in normalized_parts
        or value in (".", "")
    ):
        raise AdapterError("changed_files paths must be project-relative")
    try:
        (project_root / path).resolve().relative_to(project_root)
    except ValueError as error:
        raise AdapterError("changed_files path escapes project_root") from error
    return value


def parse_implementation_response(
    value: Any, project_root: Union[str, Path]
) -> ImplementationResult:
    data = _require_mapping(value, "implementer response")
    _require_exact_fields(data, _IMPLEMENTATION_FIELDS, "implementer response")
    summary = _require_string(data["summary"], "implementer response summary")
    raw_files = data["changed_files"]
    if not isinstance(raw_files, list):
        raise AdapterError("implementer changed_files must be a JSON array")
    root = Path(project_root).resolve(strict=True)
    changed_files = tuple(
        _validate_relative_project_path(item, root) for item in raw_files
    )
    if len(changed_files) != len(set(changed_files)):
        raise AdapterError("implementer changed_files must not contain duplicates")
    return ImplementationResult(summary=summary, changed_files=changed_files)


def parse_review_response(value: Any) -> ReviewResult:
    data = _require_mapping(value, "reviewer response")
    _require_exact_fields(data, _REVIEW_FIELDS, "reviewer response")
    try:
        verdict = ReviewVerdict(data["verdict"])
    except (TypeError, ValueError) as error:
        raise AdapterError("reviewer verdict is invalid") from error
    summary = _require_string(data["summary"], "reviewer response summary")
    raw_findings = data["findings"]
    if not isinstance(raw_findings, list):
        raise AdapterError("reviewer findings must be a JSON array")
    findings = []
    finding_ids = set()
    for index, raw_finding in enumerate(raw_findings):
        label = "reviewer findings[{0}]".format(index)
        finding = _require_mapping(raw_finding, label)
        _require_exact_fields(finding, _FINDING_FIELDS, label)
        finding_id = _require_string(finding["id"], label + ".id", nonempty=True)
        if finding_id in finding_ids:
            raise AdapterError("reviewer finding IDs must be unique")
        finding_ids.add(finding_id)
        severity = _require_string(finding["severity"], label + ".severity")
        if severity not in _SEVERITIES:
            raise AdapterError("reviewer finding severity is invalid")
        line = finding["line"]
        if isinstance(line, bool) or not isinstance(line, int) or line < 0:
            raise AdapterError("reviewer finding line must be a non-negative integer")
        findings.append(
            Finding(
                finding_id=finding_id,
                severity=severity,
                path=_require_string(finding["path"], label + ".path"),
                line=line,
                title=_require_string(finding["title"], label + ".title"),
                evidence=_require_string(finding["evidence"], label + ".evidence"),
                required_fix=_require_string(
                    finding["required_fix"], label + ".required_fix"
                ),
            )
        )
    raw_profile = _require_mapping(
        data["recommended_profile"], "reviewer recommended_profile"
    )
    _require_exact_fields(
        raw_profile, _PROFILE_FIELDS, "reviewer recommended_profile"
    )
    profile = RecommendedProfile(
        model=_require_string(raw_profile["model"], "recommended_profile.model"),
        reasoning=_require_string(
            raw_profile["reasoning"], "recommended_profile.reasoning"
        ),
        reason=_require_string(
            raw_profile["reason"], "recommended_profile.reason"
        ),
    )
    return ReviewResult(
        verdict=verdict,
        summary=summary,
        findings=tuple(findings),
        recommended_profile=profile,
    )


class LocalCommandAdapter(ImplementerAdapter, ReviewerAdapter):
    """One role-specific local adapter with an exact argv/JSON boundary."""

    def __init__(
        self,
        config: AdapterConfig,
        project_root: Union[str, Path],
        store: RunStore,
    ) -> None:
        self.config = config
        self.project_root = Path(project_root).resolve(strict=True)
        self.store = store
        self.runner = CommandRunner(self.project_root, run_root=store.run_dir)
        self.execution_count = 0
        self.last_execution: Optional[CommandResult] = None

    @property
    def role(self) -> str:
        return self.config.role

    def capability_summary(self) -> Dict[str, Any]:
        return self.config.capability_summary()

    def execution_evidence(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "adapter_id": self.config.adapter_id,
            "role": self.config.role,
            "capabilities": list(self.config.capabilities),
            "requires_human_approval": self.config.requires_human_approval,
            "execution_count": self.execution_count,
        }
        if self.last_execution is not None:
            result["command"] = self.last_execution.to_dict()
        return result

    def implement(
        self,
        task: str,
        iteration: int,
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ImplementationResult:
        if self.role != "implementer":
            raise AdapterError("reviewer adapter cannot implement")
        request = self._base_request(iteration)
        request.update(
            {
                "task": str(task),
                "unresolved_findings": [dict(item) for item in unresolved_findings],
            }
        )
        response = self._invoke_or_handoff(request, iteration)
        return parse_implementation_response(response, self.project_root)

    def review_bundle(self, context_bundle: Mapping[str, Any]) -> ReviewResult:
        if self.role != "reviewer":
            raise AdapterError("implementer adapter cannot review")
        run_state = _require_mapping(
            context_bundle.get("run_state_summary", {}), "run_state_summary"
        )
        iteration = run_state.get("iteration", 0)
        if isinstance(iteration, bool) or not isinstance(iteration, int):
            raise AdapterError("review iteration is invalid")
        request = self._base_request(iteration)
        request["context_bundle"] = dict(context_bundle)
        response = self._invoke_or_handoff(request, iteration)
        return parse_review_response(response)

    def review(
        self,
        task: str,
        iteration: int,
        change_summary: Mapping[str, Any],
        checks: Mapping[str, Any],
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ReviewResult:
        context = {
            "original_task": str(task),
            "current_change_summary": dict(change_summary),
            "current_checks_summary": dict(checks),
            "unresolved_blocking_findings": [
                dict(item) for item in unresolved_findings
            ],
            "run_state_summary": {"iteration": iteration},
        }
        return self.review_bundle(context)

    def _base_request(self, iteration: int) -> Dict[str, Any]:
        if not isinstance(iteration, int) or isinstance(iteration, bool):
            raise AdapterError("iteration must be an integer")
        return {
            "schema_version": 1,
            "run_id": self.store.run_id,
            "role": self.role,
            "iteration": iteration,
            "project_root": str(self.project_root),
            "run_dir": str(self.store.run_dir.resolve()),
            "adapter": self.capability_summary(),
        }

    def _invoke_or_handoff(
        self, request: Mapping[str, Any], iteration: int
    ) -> Mapping[str, Any]:
        if self.config.must_wait_for_human:
            if self.config.adapter == "manual":
                reason = "manual adapter requires an operator response"
            else:
                reason = (
                    "adapter capability is not approved for execution in M2: {0}"
                ).format(", ".join(self.config.capabilities))
            raise HandoffRequired(self.role, request, reason)
        if self.config.adapter != "command":
            raise AdapterError("unsupported local adapter type")

        iteration_dir = self.store.run_dir / "iteration-{0:03d}".format(iteration)
        request_relative = Path("iteration-{0:03d}".format(iteration)) / (
            "{0}-request.json".format(self.role)
        )
        request_path = self.store.write_json(request_relative, request).resolve()
        response_path = self._response_path(iteration, request_path)
        if response_path == request_path:
            raise AdapterError("request_path and response_path must be different")
        if response_path.exists():
            try:
                response_path.relative_to(self.store.run_dir.resolve())
            except ValueError as error:
                raise AdapterError(
                    "configured project response path already exists"
                ) from error
            response_path.unlink()
        if self._is_within(response_path, self.store.run_dir.resolve()):
            response_path.parent.mkdir(parents=True, exist_ok=True)
        elif not response_path.parent.is_dir():
            raise AdapterError("project response parent directory does not exist")

        values = {
            "request_path": str(request_path),
            "response_path": str(response_path),
            "project_root": str(self.project_root),
            "run_dir": str(self.store.run_dir.resolve()),
            "iteration": str(iteration),
        }
        argv = tuple(self._expand_argument(item, values) for item in self.config.argv)
        self.execution_count += 1
        result = self.runner.run(
            argv,
            cwd=self.project_root,
            output_dir=iteration_dir,
            timeout=self.config.timeout_seconds,
            environment_allowlist=self.config.environment_allowlist,
            append_logs=True,
            log_label="adapter:{0}:iteration-{1}".format(self.role, iteration),
        )
        self.last_execution = result
        if result.timed_out:
            self._scrub_failed_response(response_path)
            raise AdapterError("{0} adapter timed out".format(self.role))
        if result.exit_code != 0:
            self._scrub_failed_response(response_path)
            raise AdapterError(
                "{0} adapter exited with code {1}".format(
                    self.role, result.exit_code
                )
            )
        if not response_path.is_file():
            raise AdapterError("{0} adapter response file is missing".format(self.role))
        if response_path.is_symlink():
            raise AdapterError("adapter response file must not be a symlink")
        try:
            resolved_response = response_path.resolve(strict=True)
        except OSError as error:
            raise AdapterError("adapter response path is not accessible") from error
        if not (
            self._is_within(resolved_response, self.project_root)
            or self._is_within(resolved_response, self.store.run_dir.resolve())
        ):
            raise AdapterError("adapter response resolved outside allowed roots")
        try:
            raw = resolved_response.read_bytes()
        except OSError as error:
            raise AdapterError("adapter response is unreadable") from error
        if len(raw) > MAX_RESPONSE_BYTES:
            resolved_response.write_text("[REDACTED]\n", encoding="utf-8")
            raise AdapterError("adapter response exceeds the size limit")
        try:
            response_text = raw.decode("utf-8")
        except UnicodeError as error:
            resolved_response.write_text("[REDACTED]\n", encoding="utf-8")
            raise AdapterError("adapter response must be UTF-8 JSON") from error
        try:
            response = strict_json_loads(response_text)
        except ValueError as error:
            resolved_response.write_text("[REDACTED]\n", encoding="utf-8")
            raise AdapterError("adapter response is malformed JSON: {0}".format(error)) from error
        if contains_secret_material(response):
            response_path.write_text(
                "[REDACTED]\n", encoding="utf-8"
            )
            raise AdapterError("adapter response contains secret-like material")
        return _require_mapping(response, "adapter response")

    @staticmethod
    def _scrub_failed_response(response_path: Path) -> None:
        if not response_path.is_file() or response_path.is_symlink():
            return
        try:
            raw = response_path.read_bytes()
        except OSError:
            return
        if len(raw) > MAX_RESPONSE_BYTES:
            response_path.write_text("[REDACTED]\n", encoding="utf-8")
            return
        text = raw.decode("utf-8", errors="replace")
        unsafe = redact_text(text) != text
        try:
            parsed = strict_json_loads(text)
        except ValueError:
            parsed = None
        if unsafe or (parsed is not None and contains_secret_material(parsed)):
            response_path.write_text("[REDACTED]\n", encoding="utf-8")

    def _response_path(self, iteration: int, request_path: Path) -> Path:
        if self.config.response_path is None:
            candidate = (
                self.store.run_dir
                / "iteration-{0:03d}".format(iteration)
                / "{0}-response.json".format(self.role)
            )
        else:
            if "{response_path}" in self.config.response_path:
                raise AdapterError("response_path template cannot reference itself")
            values = {
                "request_path": str(request_path),
                "response_path": "",
                "project_root": str(self.project_root),
                "run_dir": str(self.store.run_dir.resolve()),
                "iteration": str(iteration),
            }
            rendered = self._expand_argument(self.config.response_path, values)
            candidate = Path(rendered)
            if not candidate.is_absolute():
                candidate = self.store.run_dir / candidate
        resolved = candidate.resolve()
        if resolved.suffix.lower() != ".json":
            raise AdapterError("response_path must name a JSON file")
        if not (
            self._is_within(resolved, self.project_root)
            or self._is_within(resolved, self.store.run_dir.resolve())
        ):
            raise AdapterError("response_path escapes project_root and run_dir")
        if resolved in (self.project_root, self.store.run_dir.resolve()):
            raise AdapterError("response_path must name a file below an allowed root")
        return resolved

    @staticmethod
    def _expand_argument(argument: str, values: Mapping[str, str]) -> str:
        try:
            parts = tuple(string.Formatter().parse(argument))
        except ValueError as error:
            raise AdapterError("invalid command placeholder syntax") from error
        for _literal, field_name, format_spec, conversion in parts:
            if field_name is None:
                continue
            if field_name not in ALLOWED_PLACEHOLDERS:
                raise AdapterError("unknown command placeholder: {0}".format(field_name))
            if format_spec or conversion:
                raise AdapterError("command placeholders must be plain")
        try:
            return argument.format_map(dict(values))
        except (KeyError, ValueError) as error:
            raise AdapterError("command placeholder expansion failed") from error

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
        except ValueError:
            return False
        return True
