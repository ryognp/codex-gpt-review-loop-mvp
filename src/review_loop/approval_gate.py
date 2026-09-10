"""Explicit, persisted human approval checkpoints."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from uuid import uuid4

from review_loop.project_config import contains_secret_material
from review_loop.run_store import RunStore, redact_command, redact_text
from review_loop.state_machine import RunState, WorkflowState, _utc_now


class ApprovalAction(str, Enum):
    CREDENTIAL_ACCESS = "credential_access"
    NETWORK_ENABLE = "network_enable"
    PACKAGE_INSTALL = "package_install"
    DESTRUCTIVE_FILE_OPERATION = "destructive_file_operation"
    PRODUCTION_DATABASE = "production_database"
    GIT_WRITE = "git_write"
    DEPLOYMENT = "deployment"
    DOCKER = "docker"
    OUTSIDE_PROJECT_WRITE = "outside_project_write"
    SECURITY_POLICY_CHANGE = "security_policy_change"
    ITERATION_BUDGET_EXCEEDED = "iteration_budget_exceeded"
    REVIEW_DECISION = "review_decision"
    MANUAL_HANDOFF = "manual_handoff"


RISKY_ACTIONS = frozenset(action.value for action in ApprovalAction)


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    gate_id: Optional[str]
    state: RunState


class ApprovalGate:
    def __init__(self, store: RunStore) -> None:
        self.store = store

    @staticmethod
    def requires_approval(action: Union[ApprovalAction, str]) -> bool:
        value = action.value if isinstance(action, ApprovalAction) else str(action)
        return value in RISKY_ACTIONS

    def request(
        self,
        action: Union[ApprovalAction, str],
        state: WorkflowState,
        details: Optional[Mapping[str, Any]] = None,
        gate_id: Optional[str] = None,
        secret_values: Iterable[str] = (),
    ) -> GateDecision:
        action_value = (
            action.value if isinstance(action, ApprovalAction) else str(action)
        )
        if not self.requires_approval(action_value):
            return GateDecision(allowed=True, gate_id=None, state=state.state)

        resolved_gate_id = gate_id or "gate-{0}".format(uuid4().hex)
        resume_state = state.state
        previous, current = state.request_human(resolved_gate_id)
        record: Dict[str, Any] = {
            "run_id": state.run_id,
            "gate_id": resolved_gate_id,
            "action": action_value,
            "status": "PENDING",
            "requested_at": _utc_now(),
            "resume_state": resume_state.value,
            "details": dict(details or {}),
        }
        self.store.write_approval_record(
            resolved_gate_id, record, secret_values=secret_values
        )
        self.store.save_state(state, secret_values=secret_values)
        self.store.append_event(
            "approval_requested",
            {
                "gate_id": resolved_gate_id,
                "action": action_value,
                "from": previous.value,
                "to": current.value,
            },
            secret_values=secret_values,
        )
        return GateDecision(
            allowed=False, gate_id=resolved_gate_id, state=state.state
        )

    def approve(
        self,
        gate_id: str,
        approved_by: str = "human",
        secret_values: Iterable[str] = (),
    ) -> Dict[str, Any]:
        record = self.store.read_approval_record(gate_id)
        if record.get("status") != "PENDING":
            raise ValueError("approval gate is not pending")
        record["status"] = "APPROVED"
        record["approved_at"] = _utc_now()
        record["approved_by"] = approved_by
        self.store.write_approval_record(
            gate_id, record, secret_values=secret_values
        )
        self.store.append_event(
            "approval_granted",
            {"gate_id": gate_id, "approved_by": approved_by},
            secret_values=secret_values,
        )
        return record

    def resume(
        self,
        state: WorkflowState,
        gate_id: str,
        secret_values: Iterable[str] = (),
    ) -> GateDecision:
        record = self.store.read_approval_record(gate_id)
        if record.get("status") != "APPROVED":
            raise PermissionError("human approval has not been granted")
        previous, current = state.resume_after_approval(gate_id)
        self.store.save_state(state, secret_values=secret_values)
        self.store.append_event(
            "run_resumed",
            {
                "gate_id": gate_id,
                "from": previous.value,
                "to": current.value,
            },
            secret_values=secret_values,
        )
        return GateDecision(allowed=True, gate_id=gate_id, state=state.state)


BOUND_APPROVAL_SCHEMA_VERSION = 1
BOUND_APPROVAL_CAPABILITIES = frozenset(
    {"local_process", "external_model", "network"}
)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_FIELDS = frozenset(
    {
        "schema_version",
        "run_id",
        "gate_id",
        "role",
        "iteration",
        "requested_action",
        "capabilities",
        "exact_argv_digest",
        "command_digest",
        "executable_path",
        "cwd",
        "request_payload_digest",
        "action_digest",
        "redacted_command",
        "created_at",
        "expires_at",
        "status",
        "resolution_count",
        "consumption_count",
    }
)


def canonical_digest(value: Any) -> str:
    """Return a stable SHA-256 digest for a JSON-compatible value."""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("{0} must be an ISO-8601 string".format(label))
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("{0} is invalid".format(label)) from error
    if parsed.tzinfo is None:
        raise ValueError("{0} must include a timezone".format(label))
    return parsed.astimezone(timezone.utc)


def _now_utc(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("approval clock must be timezone-aware")
    return current.astimezone(timezone.utc)


@dataclass(frozen=True)
class ApprovalBinding:
    """Exact external action values covered by one human decision."""

    run_id: str
    gate_id: str
    role: str
    iteration: int
    requested_action: str
    capabilities: Tuple[str, ...]
    argv: Tuple[str, ...]
    executable_path: str
    cwd: str
    request_payload_digest: str
    redacted_command: Tuple[str, ...]

    def __post_init__(self) -> None:
        # Reuse workflow validation for safe path-component identifiers.
        WorkflowState(run_id=self.run_id)
        probe = WorkflowState(run_id=self.run_id)
        probe.request_human(self.gate_id)
        if self.role not in ("implementer", "reviewer"):
            raise ValueError("approval role must be implementer or reviewer")
        if isinstance(self.iteration, bool) or self.iteration not in (1, 2):
            raise ValueError("approval iteration must be 1 or 2")
        if not self.requested_action or "\x00" in self.requested_action:
            raise ValueError("requested_action must be a non-empty plain string")
        if not self.argv or any(
            not isinstance(item, str) or "\x00" in item for item in self.argv
        ):
            raise ValueError("approval argv must be a non-empty string sequence")
        if contains_secret_material(list(self.argv)):
            raise ValueError("approval argv contains sensitive-looking material")
        for argument in self.argv[1:]:
            option = argument.lower().lstrip("-").split("=", 1)[0]
            if option in (
                "login",
                "auth",
                "authenticate",
                "api-key",
                "api_key",
                "password",
                "token",
                "credential",
            ):
                raise ValueError("approval argv contains a forbidden login/secret option")
        executable = Path(self.executable_path)
        if not executable.is_absolute():
            raise ValueError("approval executable_path must be absolute")
        if self.argv[0] != self.executable_path:
            raise ValueError("approval argv[0] must equal executable_path")
        cwd = Path(self.cwd)
        if not cwd.is_absolute():
            raise ValueError("approval cwd must be absolute")
        if not _DIGEST.fullmatch(self.request_payload_digest):
            raise ValueError("request_payload_digest must be a SHA-256 digest")
        capabilities = tuple(self.capabilities)
        if len(capabilities) != len(set(capabilities)):
            raise ValueError("approval capabilities must not contain duplicates")
        unknown = set(capabilities) - BOUND_APPROVAL_CAPABILITIES
        if unknown:
            raise ValueError(
                "approval contains forbidden or unknown capabilities: {0}".format(
                    ", ".join(sorted(unknown))
                )
            )
        if not capabilities:
            raise ValueError("approval capabilities must not be empty")
        if len(self.redacted_command) != len(self.argv):
            raise ValueError("redacted command must preserve argv arity")

    @property
    def exact_argv_digest(self) -> str:
        return canonical_digest(list(self.argv))

    def action_values(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "gate_id": self.gate_id,
            "role": self.role,
            "iteration": self.iteration,
            "requested_action": self.requested_action,
            "capabilities": sorted(self.capabilities),
            "exact_argv_digest": self.exact_argv_digest,
            "executable_path": self.executable_path,
            "cwd": self.cwd,
            "request_payload_digest": self.request_payload_digest,
        }

    @property
    def action_digest(self) -> str:
        return canonical_digest(self.action_values())

    @classmethod
    def create(
        cls,
        *,
        run_id: str,
        gate_id: str,
        role: str,
        iteration: int,
        requested_action: str,
        capabilities: Sequence[str],
        argv: Sequence[str],
        executable_path: Union[str, Path],
        cwd: Union[str, Path],
        request_payload_digest: str,
        redacted_payload_indexes: Iterable[int] = (),
    ) -> "ApprovalBinding":
        exact_argv = tuple(str(item) for item in argv)
        redacted = redact_command(exact_argv)
        for index in redacted_payload_indexes:
            if index < 0 or index >= len(redacted):
                raise ValueError("redacted payload index is outside argv")
            redacted[index] = "[SYNTHETIC_REQUEST]"
        return cls(
            run_id=run_id,
            gate_id=gate_id,
            role=role,
            iteration=iteration,
            requested_action=requested_action,
            capabilities=tuple(str(item) for item in capabilities),
            argv=exact_argv,
            executable_path=str(executable_path),
            cwd=str(cwd),
            request_payload_digest=request_payload_digest,
            redacted_command=tuple(redacted),
        )


class BoundApprovalGate:
    """Immutable, exact-binding, single-resolution and single-use approval."""

    def __init__(self, store: RunStore) -> None:
        self.store = store

    @staticmethod
    def _request_path(gate_id: str) -> Path:
        return Path("approvals") / gate_id / "request.json"

    @staticmethod
    def _resolution_path(gate_id: str) -> Path:
        return Path("approvals") / gate_id / "resolution.json"

    @staticmethod
    def _consumption_path(gate_id: str) -> Path:
        return Path("approvals") / gate_id / "consumption.json"

    def exists(self, gate_id: str) -> bool:
        return (self.store.run_dir / self._request_path(gate_id)).is_file()

    def create_request(
        self,
        binding: ApprovalBinding,
        state: WorkflowState,
        *,
        expires_in_seconds: float = 1800,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if binding.run_id != self.store.run_id or state.run_id != self.store.run_id:
            raise ValueError("approval run_id does not match the run store")
        if state.state == RunState.WAITING_FOR_HUMAN or state.is_terminal:
            raise ValueError("approval request requires one active run state")
        if (
            isinstance(expires_in_seconds, bool)
            or not isinstance(expires_in_seconds, (int, float))
            or expires_in_seconds <= 0
        ):
            raise ValueError("approval expiry must be positive")
        legacy = self.store.run_dir / "approvals" / (binding.gate_id + ".json")
        gate_dir = self.store.run_dir / "approvals" / binding.gate_id
        if legacy.exists() or gate_dir.exists():
            raise FileExistsError("approval gate_id already exists")

        created = _now_utc(now)
        expires = created + timedelta(seconds=float(expires_in_seconds))
        request = {
            "schema_version": BOUND_APPROVAL_SCHEMA_VERSION,
            **binding.action_values(),
            "command_digest": binding.exact_argv_digest,
            "action_digest": binding.action_digest,
            "redacted_command": list(binding.redacted_command),
            "created_at": created.isoformat(),
            "expires_at": expires.isoformat(),
            "status": "PENDING",
            "resolution_count": 0,
            "consumption_count": 0,
        }
        self.store.write_json_once(self._request_path(binding.gate_id), request)
        previous, current = state.request_human(binding.gate_id)
        self.store.save_state(state)
        self.store.append_event(
            "approval_requested",
            {
                "gate_id": binding.gate_id,
                "action_digest": binding.action_digest,
                "from": previous.value,
                "to": current.value,
                "iteration": state.iteration,
            },
        )
        return request

    def read_request(self, gate_id: str) -> Dict[str, Any]:
        request = dict(self.store.read_json(self._request_path(gate_id)))
        if set(request) != _REQUEST_FIELDS:
            raise ValueError("approval request fields are invalid")
        if request.get("schema_version") != BOUND_APPROVAL_SCHEMA_VERSION:
            raise ValueError("approval request schema_version is invalid")
        if request.get("run_id") != self.store.run_id or request.get("gate_id") != gate_id:
            raise ValueError("approval request identity is invalid")
        if request.get("status") != "PENDING":
            raise ValueError("approval request initial status is invalid")
        if request.get("resolution_count") != 0 or request.get("consumption_count") != 0:
            raise ValueError("approval request initial counts are invalid")
        capabilities = request.get("capabilities")
        if not isinstance(capabilities, list) or len(capabilities) != len(set(capabilities)):
            raise ValueError("approval request capabilities are invalid")
        if set(capabilities) - BOUND_APPROVAL_CAPABILITIES:
            raise ValueError("approval request capabilities are forbidden")
        for key in (
            "exact_argv_digest",
            "command_digest",
            "request_payload_digest",
            "action_digest",
        ):
            if not isinstance(request.get(key), str) or not _DIGEST.fullmatch(request[key]):
                raise ValueError("approval request {0} is invalid".format(key))
        if request["command_digest"] != request["exact_argv_digest"]:
            raise ValueError("approval command digests disagree")
        action_values = {
            key: request[key]
            for key in (
                "run_id",
                "gate_id",
                "role",
                "iteration",
                "requested_action",
                "capabilities",
                "exact_argv_digest",
                "executable_path",
                "cwd",
                "request_payload_digest",
            )
        }
        action_values["capabilities"] = sorted(action_values["capabilities"])
        if canonical_digest(action_values) != request["action_digest"]:
            raise ValueError("approval request action digest is invalid")
        created = _parse_utc(request.get("created_at"), "created_at")
        expires = _parse_utc(request.get("expires_at"), "expires_at")
        if expires <= created:
            raise ValueError("approval request expiry is invalid")
        redacted = request.get("redacted_command")
        if not isinstance(redacted, list) or not all(isinstance(x, str) for x in redacted):
            raise ValueError("approval redacted command is invalid")
        return request

    def _read_optional(self, path: Path) -> Optional[Dict[str, Any]]:
        absolute = self.store.run_dir / path
        if not absolute.exists():
            return None
        return dict(self.store.read_json(path))

    def describe(
        self, gate_id: str, *, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        request = self.read_request(gate_id)
        resolution = self._read_optional(self._resolution_path(gate_id))
        consumption = self._read_optional(self._consumption_path(gate_id))
        resolution_count = 1 if resolution is not None else 0
        consumption_count = 1 if consumption is not None else 0
        status = "PENDING"
        if consumption is not None:
            status = "CONSUMED"
        elif resolution is not None:
            status = str(resolution.get("decision", "INVALID"))
        if consumption is None and _now_utc(now) >= _parse_utc(
            request["expires_at"], "expires_at"
        ):
            status = "EXPIRED"
        return {
            "schema_version": request["schema_version"],
            "run_id": request["run_id"],
            "gate_id": gate_id,
            "role": request["role"],
            "iteration": request["iteration"],
            "requested_action": request["requested_action"],
            "capabilities": list(request["capabilities"]),
            "exact_argv_digest": request["exact_argv_digest"],
            "request_payload_digest": request["request_payload_digest"],
            "action_digest": request["action_digest"],
            "executable_path": request["executable_path"],
            "cwd": request["cwd"],
            "redacted_command": list(request["redacted_command"]),
            "created_at": request["created_at"],
            "expires_at": request["expires_at"],
            "status": status,
            "resolution_count": resolution_count,
            "consumption_count": consumption_count,
        }

    def list_requests(self, *, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        approvals = self.store.run_dir / "approvals"
        if not approvals.is_dir():
            return []
        return [
            self.describe(path.parent.name, now=now)
            for path in sorted(approvals.glob("*/request.json"))
        ]

    def approve(
        self,
        gate_id: str,
        *,
        digest: str,
        role: str,
        iteration: int,
        capabilities: Sequence[str],
        acknowledged: bool,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if acknowledged is not True:
            raise PermissionError("operator acknowledgement is required")
        request = self.read_request(gate_id)
        view = self.describe(gate_id, now=now)
        if view["status"] != "PENDING":
            raise ValueError("approval gate is not pending")
        if digest not in (
            request["action_digest"],
            request["request_payload_digest"],
        ):
            raise PermissionError("approval digest does not match")
        if role != request["role"]:
            raise PermissionError("approval role does not match")
        if isinstance(iteration, bool) or iteration != request["iteration"]:
            raise PermissionError("approval iteration does not match")
        supplied = tuple(str(item) for item in capabilities)
        if len(supplied) != len(set(supplied)) or set(supplied) != set(
            request["capabilities"]
        ):
            raise PermissionError("approval capability set does not match")
        resolved = _now_utc(now).isoformat()
        resolution = {
            "schema_version": BOUND_APPROVAL_SCHEMA_VERSION,
            "run_id": request["run_id"],
            "gate_id": gate_id,
            "decision": "APPROVED",
            "role": request["role"],
            "iteration": request["iteration"],
            "requested_action": request["requested_action"],
            "capabilities": list(request["capabilities"]),
            "exact_argv_digest": request["exact_argv_digest"],
            "request_payload_digest": request["request_payload_digest"],
            "action_digest": request["action_digest"],
            "operator_acknowledged": True,
            "resolved_by": "operator",
            "resolved_at": resolved,
            "resolution_count": 1,
        }
        self.store.write_json_once(self._resolution_path(gate_id), resolution)
        self.store.append_event(
            "approval_granted",
            {
                "gate_id": gate_id,
                "action_digest": request["action_digest"],
                "resolution_count": 1,
            },
        )
        return resolution

    def deny(
        self,
        gate_id: str,
        *,
        reason: str = "operator denied the requested action",
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if contains_secret_material(str(reason)):
            raise ValueError("denial reason contains sensitive-looking material")
        request = self.read_request(gate_id)
        if self.describe(gate_id, now=now)["status"] != "PENDING":
            raise ValueError("approval gate is not pending")
        resolution = {
            "schema_version": BOUND_APPROVAL_SCHEMA_VERSION,
            "run_id": request["run_id"],
            "gate_id": gate_id,
            "decision": "DENIED",
            "role": request["role"],
            "iteration": request["iteration"],
            "requested_action": request["requested_action"],
            "capabilities": list(request["capabilities"]),
            "exact_argv_digest": request["exact_argv_digest"],
            "request_payload_digest": request["request_payload_digest"],
            "action_digest": request["action_digest"],
            "operator_acknowledged": True,
            "resolved_by": "operator",
            "resolved_at": _now_utc(now).isoformat(),
            "resolution_count": 1,
            "reason": redact_text(reason),
        }
        self.store.write_json_once(self._resolution_path(gate_id), resolution)
        self.store.append_event(
            "approval_denied",
            {"gate_id": gate_id, "resolution_count": 1},
        )
        return resolution

    @staticmethod
    def _compare_binding(request: Mapping[str, Any], binding: ApprovalBinding) -> None:
        current = binding.action_values()
        for key in (
            "run_id",
            "gate_id",
            "role",
            "iteration",
            "requested_action",
            "exact_argv_digest",
            "executable_path",
            "cwd",
            "request_payload_digest",
        ):
            if request.get(key) != current.get(key):
                raise PermissionError("approved action {0} changed".format(key))
        if set(request.get("capabilities", [])) != set(current["capabilities"]):
            raise PermissionError("approved action capability set changed")
        if request.get("action_digest") != binding.action_digest:
            raise PermissionError("approved action digest changed")

    def preflight(
        self,
        binding: ApprovalBinding,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        request = self.read_request(binding.gate_id)
        view = self.describe(binding.gate_id, now=now)
        if view["status"] != "APPROVED":
            raise PermissionError("approval is not valid for child execution")
        if view["resolution_count"] != 1 or view["consumption_count"] != 0:
            raise PermissionError("approval resolution/consumption count is invalid")
        self._compare_binding(request, binding)
        resolution = self._read_optional(self._resolution_path(binding.gate_id))
        if resolution is None or resolution.get("decision") != "APPROVED":
            raise PermissionError("approval resolution is invalid")
        for key in (
            "run_id",
            "gate_id",
            "role",
            "iteration",
            "requested_action",
            "capabilities",
            "exact_argv_digest",
            "request_payload_digest",
            "action_digest",
        ):
            expected = request[key]
            actual = resolution.get(key)
            if key == "capabilities":
                if set(actual or []) != set(expected):
                    raise PermissionError("approval resolution capabilities changed")
            elif actual != expected:
                raise PermissionError("approval resolution binding changed")
        return view

    def resume_state(
        self, state: WorkflowState, gate_id: str
    ) -> GateDecision:
        self.preflight_for_resume(gate_id)
        previous, current = state.resume_after_approval(gate_id)
        self.store.save_state(state)
        self.store.append_event(
            "run_resumed",
            {
                "gate_id": gate_id,
                "from": previous.value,
                "to": current.value,
                "iteration": state.iteration,
            },
        )
        return GateDecision(True, gate_id, state.state)

    def preflight_for_resume(self, gate_id: str) -> Dict[str, Any]:
        view = self.describe(gate_id)
        if view["status"] != "APPROVED":
            raise PermissionError("approval is not valid for resume")
        if view["resolution_count"] != 1 or view["consumption_count"] != 0:
            raise PermissionError("approval cannot be resumed or replayed")
        return view

    def consume(
        self,
        binding: ApprovalBinding,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        request = self.read_request(binding.gate_id)
        self.preflight(binding, now=now)
        consumption = {
            "schema_version": BOUND_APPROVAL_SCHEMA_VERSION,
            "run_id": binding.run_id,
            "gate_id": binding.gate_id,
            "role": binding.role,
            "iteration": binding.iteration,
            "requested_action": binding.requested_action,
            "capabilities": sorted(binding.capabilities),
            "exact_argv_digest": binding.exact_argv_digest,
            "request_payload_digest": binding.request_payload_digest,
            "action_digest": binding.action_digest,
            "consumed_at": _now_utc(now).isoformat(),
            "consumption_count": 1,
            "child_execution_budget": 1,
            "retry_budget": 0,
        }
        if consumption["action_digest"] != request["action_digest"]:
            raise PermissionError("approval changed before consumption")
        self.store.write_json_once(
            self._consumption_path(binding.gate_id), consumption
        )
        self.store.append_event(
            "approval_consumed",
            {
                "gate_id": binding.gate_id,
                "action_digest": binding.action_digest,
                "consumption_count": 1,
                "child_execution_budget": 1,
                "retry_budget": 0,
            },
        )
        return consumption
