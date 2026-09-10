"""Strict, dependency-free configuration for one local review-loop project."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import string
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union


SCHEMA_VERSION = 1
ADAPTER_TYPES = frozenset({"command", "manual"})
ADAPTER_ROLES = frozenset({"implementer", "reviewer"})
RECOGNIZED_CAPABILITIES = frozenset(
    {
        "local_process",
        "project_write",
        "external_model",
        "network",
        "credential_access",
    }
)
SENSITIVE_CAPABILITIES = frozenset(
    {"external_model", "network", "credential_access"}
)
ALLOWED_PLACEHOLDERS = frozenset(
    {
        "request_path",
        "response_path",
        "project_root",
        "run_dir",
        "iteration",
    }
)
SAFE_ENVIRONMENT_NAMES = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
    }
)

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SECRET_KEY = re.compile(
    r"(?i)(?:secret|password|passwd|token|api[_-]?key|apikey|credential|"
    r"authorization|private[_-]?key|access[_-]?key)"
)
_SECRET_VALUE = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/=-]+|\bsk-[A-Za-z0-9_-]{8,}|"
    r"\bghp_[A-Za-z0-9]{8,}|\bgithub_pat_[A-Za-z0-9_]{8,}|"
    r"\bxox[baprs]-[A-Za-z0-9-]{8,}|\bAKIA[A-Z0-9]{12,}|"
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|"
    r"secret|credential|authorization)\b\s*[:=]\s*[^\s,;]+)"
)
_ENVIRONMENT_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


class ConfigError(ValueError):
    """Raised when a project config violates the M2 safety contract."""


def _reject_constant(value: str) -> None:
    raise ConfigError("non-finite JSON number is not allowed: {0}".format(value))


def _unique_object(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("duplicate JSON field: {0}".format(key))
        result[key] = value
    return result


def strict_json_loads(text: str) -> Any:
    """Parse JSON while rejecting duplicate keys and non-standard numbers."""

    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except ConfigError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise ConfigError("malformed JSON: {0}".format(error)) from error


def _require_object(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError("{0} must be a JSON object".format(label))
    if not all(isinstance(key, str) for key in value):
        raise ConfigError("{0} keys must be strings".format(label))
    return value


def _check_keys(
    value: Mapping[str, Any],
    *,
    label: str,
    required: Sequence[str],
    optional: Sequence[str] = (),
) -> None:
    required_set = set(required)
    allowed = required_set | set(optional)
    missing = sorted(required_set - set(value))
    unknown = sorted(set(value) - allowed)
    if missing:
        raise ConfigError(
            "{0} is missing required field(s): {1}".format(
                label, ", ".join(missing)
            )
        )
    if unknown:
        raise ConfigError(
            "{0} has unknown field(s): {1}".format(
                label, ", ".join(unknown)
            )
        )


def _require_string(value: Any, label: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        raise ConfigError("{0} must be a string".format(label))
    if "\x00" in value:
        raise ConfigError("{0} must not contain NUL".format(label))
    if nonempty and not value:
        raise ConfigError("{0} must not be empty".format(label))
    return value


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError("{0} must be boolean".format(label))
    return value


def _require_positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("{0} must be a positive number".format(label))
    result = float(value)
    if result <= 0 or not math.isfinite(result):
        raise ConfigError("{0} must be greater than zero".format(label))
    return result


def _contains_parent_reference(value: str) -> bool:
    return ".." in value.replace("\\", "/").split("/")


def _validate_identifier(value: Any, label: str) -> str:
    result = _require_string(value, label)
    if not _SAFE_ID.fullmatch(result):
        raise ConfigError("{0} must be a safe identifier".format(label))
    return result


def _validate_absolute_directory(
    value: Any, label: str, *, must_exist: bool
) -> Path:
    raw = _require_string(value, label)
    if _contains_parent_reference(raw):
        raise ConfigError("{0} must not contain '..'".format(label))
    path = Path(raw)
    if not path.is_absolute():
        raise ConfigError("{0} must be absolute".format(label))
    if path.is_symlink():
        raise ConfigError("{0} must not be a symlink".format(label))
    try:
        resolved = path.resolve(strict=must_exist)
    except OSError as error:
        raise ConfigError("{0} is not accessible: {1}".format(label, error)) from error
    if must_exist and not resolved.is_dir():
        raise ConfigError("{0} must be an existing directory".format(label))
    if not must_exist and resolved.exists() and not resolved.is_dir():
        raise ConfigError("{0} must be a directory path".format(label))
    return resolved


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _validate_disjoint_roots(project_root: Path, runs_dir: Path) -> None:
    if _is_within(runs_dir, project_root) or _is_within(project_root, runs_dir):
        raise ConfigError("runs_dir and project_root must be disjoint")


def _validate_template(value: str, label: str) -> None:
    if _contains_parent_reference(value):
        raise ConfigError("{0} must not contain '..'".format(label))
    try:
        parsed = tuple(string.Formatter().parse(value))
    except ValueError as error:
        raise ConfigError("{0} has invalid placeholder syntax".format(label)) from error
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if field_name not in ALLOWED_PLACEHOLDERS:
            raise ConfigError(
                "{0} uses unknown placeholder: {1}".format(label, field_name)
            )
        if format_spec or conversion:
            raise ConfigError(
                "{0} placeholders must not use conversions or format specs".format(
                    label
                )
            )


def _looks_like_secret_key(value: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return bool(_SECRET_KEY.search(normalized))


def _scan_secret_material(value: Any, path: Tuple[str, ...] = ()) -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            if _looks_like_secret_key(key):
                safe_policy_control = (
                    path == ("policy",)
                    and key == "credential_access"
                    and item in ("deny", "human_approval")
                )
                if not safe_policy_control:
                    raise ConfigError(
                        "secret-bearing configuration field is not allowed: {0}".format(
                            ".".join(path + (key,))
                        )
                    )
            _scan_secret_material(item, path + (key,))
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_secret_material(item, path + (str(index),))
        return
    if isinstance(value, str) and _SECRET_VALUE.search(value):
        raise ConfigError(
            "secret-like value is not allowed in project configuration"
        )


def contains_secret_material(value: Any) -> bool:
    """Return whether an operator/child payload looks credential-bearing."""

    try:
        _scan_secret_material(value)
    except ConfigError:
        return True
    return False


def _validate_environment_allowlist(value: Any, label: str) -> Tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError("{0} must be a JSON array".format(label))
    result = []
    for index, item in enumerate(value):
        name = _require_string(item, "{0}[{1}]".format(label, index))
        if not _ENVIRONMENT_NAME.fullmatch(name):
            raise ConfigError("{0} contains an invalid environment name".format(label))
        if name not in SAFE_ENVIRONMENT_NAMES:
            raise ConfigError(
                "{0} contains a non-allowlisted environment name: {1}".format(
                    label, name
                )
            )
        if name in result:
            raise ConfigError("{0} must not contain duplicates".format(label))
        result.append(name)
    return tuple(result)


def _validate_argv(
    value: Any, label: str, *, allow_placeholders: bool
) -> Tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, list):
        raise ConfigError("{0} must be a JSON argv array, not a command string".format(label))
    if not value:
        raise ConfigError("{0} must not be empty".format(label))
    result = []
    for index, item in enumerate(value):
        argument = _require_string(
            item, "{0}[{1}]".format(label, index), nonempty=(index == 0)
        )
        option = argument.lstrip("-").split("=", 1)[0]
        if argument.startswith("-") and _looks_like_secret_key(option):
            raise ConfigError("{0} must not contain credential arguments".format(label))
        if allow_placeholders:
            _validate_template(argument, "{0}[{1}]".format(label, index))
        elif "{" in argument or "}" in argument:
            raise ConfigError("{0} does not support placeholders".format(label))
        if _contains_parent_reference(argument):
            raise ConfigError("{0} must not contain '..' traversal".format(label))
        result.append(argument)
    return tuple(result)


@dataclass(frozen=True)
class AdapterConfig:
    adapter: str
    adapter_id: str
    role: str
    capabilities: Tuple[str, ...]
    requires_human_approval: bool
    timeout_seconds: float
    argv: Tuple[str, ...] = ()
    environment_allowlist: Tuple[str, ...] = ()
    response_path: Optional[str] = None

    @property
    def must_wait_for_human(self) -> bool:
        return (
            self.adapter == "manual"
            or self.requires_human_approval
            or bool(set(self.capabilities) & SENSITIVE_CAPABILITIES)
        )

    def capability_summary(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "capabilities": list(self.capabilities),
            "requires_human_approval": self.requires_human_approval,
        }

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "adapter": self.adapter,
            "adapter_id": self.adapter_id,
            "role": self.role,
            "capabilities": list(self.capabilities),
            "requires_human_approval": self.requires_human_approval,
            "timeout_seconds": self.timeout_seconds,
        }
        if self.adapter == "command":
            result.update(
                {
                    "argv": list(self.argv),
                    "environment_allowlist": list(self.environment_allowlist),
                    "shell": False,
                }
            )
            if self.response_path is not None:
                result["response_path"] = self.response_path
        return result


@dataclass(frozen=True)
class CheckConfig:
    check_id: str
    argv: Tuple[str, ...]
    cwd: Path
    timeout_seconds: float
    required: bool
    environment_allowlist: Tuple[str, ...]

    def to_dict(self, project_root: Path) -> Dict[str, Any]:
        try:
            cwd = str(self.cwd.relative_to(project_root)) or "."
        except ValueError:
            cwd = str(self.cwd)
        return {
            "check_id": self.check_id,
            "argv": list(self.argv),
            "cwd": cwd,
            "timeout_seconds": self.timeout_seconds,
            "required": self.required,
            "environment_allowlist": list(self.environment_allowlist),
            "shell": False,
        }


@dataclass(frozen=True)
class ChangeCaptureConfig:
    argv: Tuple[str, ...]
    timeout_seconds: float
    environment_allowlist: Tuple[str, ...]
    max_diff_bytes: int
    context_bytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "argv": list(self.argv),
            "timeout_seconds": self.timeout_seconds,
            "environment_allowlist": list(self.environment_allowlist),
            "max_diff_bytes": self.max_diff_bytes,
            "context_bytes": self.context_bytes,
            "shell": False,
        }


@dataclass(frozen=True)
class ProjectConfig:
    schema_version: int
    project_id: str
    project_root: Path
    runs_dir: Path
    implementer: AdapterConfig
    reviewer: AdapterConfig
    checks: Tuple[CheckConfig, ...]
    change_capture: Optional[ChangeCaptureConfig]
    max_iterations: int
    policy: Mapping[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "project_root": str(self.project_root),
            "runs_dir": str(self.runs_dir),
            "implementer": self.implementer.to_dict(),
            "reviewer": self.reviewer.to_dict(),
            "checks": [item.to_dict(self.project_root) for item in self.checks],
            "change_capture": (
                self.change_capture.to_dict()
                if self.change_capture is not None
                else None
            ),
            "max_iterations": self.max_iterations,
            "policy": dict(self.policy),
        }


def _parse_adapter(value: Any, role: str) -> AdapterConfig:
    label = "{0} adapter".format(role)
    data = _require_object(value, label)
    _check_keys(
        data,
        label=label,
        required=(
            "adapter",
            "adapter_id",
            "role",
            "capabilities",
            "requires_human_approval",
            "timeout_seconds",
        ),
        optional=("argv", "environment_allowlist", "response_path", "shell"),
    )
    adapter_type = _require_string(data["adapter"], label + ".adapter")
    if adapter_type not in ADAPTER_TYPES:
        raise ConfigError("{0}.adapter is unsupported".format(label))
    adapter_id = _validate_identifier(data["adapter_id"], label + ".adapter_id")
    configured_role = _require_string(data["role"], label + ".role")
    if configured_role != role or configured_role not in ADAPTER_ROLES:
        raise ConfigError("{0}.role must equal {1}".format(label, role))

    raw_capabilities = data["capabilities"]
    if not isinstance(raw_capabilities, list):
        raise ConfigError("{0}.capabilities must be a JSON array".format(label))
    capabilities = []
    for index, item in enumerate(raw_capabilities):
        capability = _require_string(
            item, "{0}.capabilities[{1}]".format(label, index)
        )
        if capability not in RECOGNIZED_CAPABILITIES:
            raise ConfigError("unknown adapter capability: {0}".format(capability))
        if capability in capabilities:
            raise ConfigError("adapter capabilities must not contain duplicates")
        capabilities.append(capability)

    requires_approval = _require_bool(
        data["requires_human_approval"], label + ".requires_human_approval"
    )
    timeout = _require_positive_number(
        data["timeout_seconds"], label + ".timeout_seconds"
    )
    if "shell" in data:
        shell = _require_bool(data["shell"], label + ".shell")
        if shell:
            raise ConfigError("shell=true is forbidden")

    if adapter_type == "manual":
        forbidden = sorted(
            key
            for key in ("argv", "environment_allowlist", "response_path", "shell")
            if key in data
        )
        if forbidden:
            raise ConfigError(
                "manual adapter has command-only field(s): {0}".format(
                    ", ".join(forbidden)
                )
            )
        return AdapterConfig(
            adapter=adapter_type,
            adapter_id=adapter_id,
            role=configured_role,
            capabilities=tuple(capabilities),
            requires_human_approval=requires_approval,
            timeout_seconds=timeout,
        )

    for required in ("argv", "environment_allowlist"):
        if required not in data:
            raise ConfigError("{0} is missing required field: {1}".format(label, required))
    if "local_process" not in capabilities:
        raise ConfigError("command adapters must declare local_process")
    argv = _validate_argv(data["argv"], label + ".argv", allow_placeholders=True)
    environment = _validate_environment_allowlist(
        data["environment_allowlist"], label + ".environment_allowlist"
    )
    response_path = None
    if "response_path" in data:
        response_path = _require_string(
            data["response_path"], label + ".response_path"
        )
        _validate_template(response_path, label + ".response_path")
        if "{response_path}" in response_path:
            raise ConfigError("response_path template cannot reference itself")
    return AdapterConfig(
        adapter=adapter_type,
        adapter_id=adapter_id,
        role=configured_role,
        capabilities=tuple(capabilities),
        requires_human_approval=requires_approval,
        timeout_seconds=timeout,
        argv=argv,
        environment_allowlist=environment,
        response_path=response_path,
    )


def _parse_check(value: Any, project_root: Path, index: int) -> CheckConfig:
    label = "checks[{0}]".format(index)
    data = _require_object(value, label)
    _check_keys(
        data,
        label=label,
        required=(
            "check_id",
            "argv",
            "cwd",
            "timeout_seconds",
            "required",
            "environment_allowlist",
        ),
        optional=("shell",),
    )
    if "shell" in data:
        shell = _require_bool(data["shell"], label + ".shell")
        if shell:
            raise ConfigError("shell=true is forbidden")
    check_id = _validate_identifier(data["check_id"], label + ".check_id")
    argv = _validate_argv(data["argv"], label + ".argv", allow_placeholders=False)
    raw_cwd = _require_string(data["cwd"], label + ".cwd")
    if _contains_parent_reference(raw_cwd):
        raise ConfigError("{0}.cwd must not contain '..'".format(label))
    candidate = Path(raw_cwd)
    if not candidate.is_absolute():
        candidate = project_root / candidate
    try:
        cwd = candidate.resolve(strict=True)
    except OSError as error:
        raise ConfigError("{0}.cwd is not accessible".format(label)) from error
    if not cwd.is_dir() or not _is_within(cwd, project_root):
        raise ConfigError("{0}.cwd must be project_root or a contained directory".format(label))
    return CheckConfig(
        check_id=check_id,
        argv=argv,
        cwd=cwd,
        timeout_seconds=_require_positive_number(
            data["timeout_seconds"], label + ".timeout_seconds"
        ),
        required=_require_bool(data["required"], label + ".required"),
        environment_allowlist=_validate_environment_allowlist(
            data["environment_allowlist"], label + ".environment_allowlist"
        ),
    )


def _parse_change_capture(value: Any) -> Optional[ChangeCaptureConfig]:
    if value is None:
        return None
    label = "change_capture"
    data = _require_object(value, label)
    _check_keys(
        data,
        label=label,
        required=(
            "argv",
            "timeout_seconds",
            "environment_allowlist",
            "max_diff_bytes",
            "context_bytes",
        ),
        optional=("shell",),
    )
    if "shell" in data:
        shell = _require_bool(data["shell"], label + ".shell")
        if shell:
            raise ConfigError("shell=true is forbidden")
    max_bytes = data["max_diff_bytes"]
    context_bytes = data["context_bytes"]
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ConfigError("change_capture.max_diff_bytes must be a positive integer")
    if (
        isinstance(context_bytes, bool)
        or not isinstance(context_bytes, int)
        or context_bytes <= 0
        or context_bytes > max_bytes
    ):
        raise ConfigError(
            "change_capture.context_bytes must be positive and no larger than max_diff_bytes"
        )
    return ChangeCaptureConfig(
        argv=_validate_argv(
            data["argv"], "change_capture.argv", allow_placeholders=False
        ),
        timeout_seconds=_require_positive_number(
            data["timeout_seconds"], "change_capture.timeout_seconds"
        ),
        environment_allowlist=_validate_environment_allowlist(
            data["environment_allowlist"],
            "change_capture.environment_allowlist",
        ),
        max_diff_bytes=max_bytes,
        context_bytes=context_bytes,
    )


def _parse_policy(value: Any) -> Dict[str, Any]:
    data = dict(_require_object(value, "policy"))
    allowed = {
        "optional_check_failure",
        "external_model",
        "network",
        "credential_access",
        "project_write",
        "production",
        "git_write",
        "docker",
        "package_install",
    }
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError("policy has unknown field(s): {0}".format(", ".join(unknown)))
    optional_failure = data.get("optional_check_failure", "continue")
    if optional_failure not in ("continue", "fail"):
        raise ConfigError("policy.optional_check_failure must be continue or fail")
    controls = {
        "external_model": ("deny", "human_approval"),
        "network": ("deny", "human_approval"),
        "credential_access": ("deny", "human_approval"),
        "project_write": ("allow", "human_approval", "deny"),
        "production": ("deny",),
        "git_write": ("deny",),
        "docker": ("deny",),
        "package_install": ("deny",),
    }
    for key, choices in controls.items():
        if key in data and data[key] not in choices:
            raise ConfigError(
                "policy.{0} must be one of: {1}".format(key, ", ".join(choices))
            )
    data["optional_check_failure"] = optional_failure
    return data


def project_config_from_dict(value: Any) -> ProjectConfig:
    data = _require_object(value, "project config")
    _check_keys(
        data,
        label="project config",
        required=(
            "schema_version",
            "project_id",
            "project_root",
            "runs_dir",
            "implementer",
            "reviewer",
            "checks",
            "change_capture",
            "max_iterations",
            "policy",
        ),
    )
    _scan_secret_material(data)
    schema_version = data["schema_version"]
    if isinstance(schema_version, bool) or schema_version != SCHEMA_VERSION:
        raise ConfigError("schema_version must equal {0}".format(SCHEMA_VERSION))
    project_id = _validate_identifier(data["project_id"], "project_id")
    project_root = _validate_absolute_directory(
        data["project_root"], "project_root", must_exist=True
    )
    runs_dir = _validate_absolute_directory(
        data["runs_dir"], "runs_dir", must_exist=False
    )
    _validate_disjoint_roots(project_root, runs_dir)
    max_iterations = data["max_iterations"]
    if (
        isinstance(max_iterations, bool)
        or not isinstance(max_iterations, int)
        or max_iterations not in (1, 2)
    ):
        raise ConfigError("max_iterations must be explicitly set to 1 or 2")
    raw_checks = data["checks"]
    if not isinstance(raw_checks, list):
        raise ConfigError("checks must be a JSON array")
    checks = tuple(
        _parse_check(item, project_root, index)
        for index, item in enumerate(raw_checks)
    )
    check_ids = [item.check_id for item in checks]
    if len(check_ids) != len(set(check_ids)):
        raise ConfigError("duplicate check_id is not allowed")
    return ProjectConfig(
        schema_version=schema_version,
        project_id=project_id,
        project_root=project_root,
        runs_dir=runs_dir,
        implementer=_parse_adapter(data["implementer"], "implementer"),
        reviewer=_parse_adapter(data["reviewer"], "reviewer"),
        checks=checks,
        change_capture=_parse_change_capture(data["change_capture"]),
        max_iterations=max_iterations,
        policy=_parse_policy(data["policy"]),
    )


def load_project_config(path: Union[str, Path]) -> ProjectConfig:
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ConfigError("project config is unreadable: {0}".format(error)) from error
    return project_config_from_dict(strict_json_loads(text))


def build_clean_environment(names: Sequence[str]) -> Dict[str, str]:
    """Build a minimal child environment without copying the parent wholesale."""

    environment = {
        name: os.environ[name]
        for name in names
        if name in SAFE_ENVIRONMENT_NAMES and name in os.environ
    }
    return environment
