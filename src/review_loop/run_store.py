"""Small, bounded run store with atomic state and append-only events."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from enum import Enum
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from review_loop.state_machine import RunState, WorkflowState, _utc_now


REDACTED = "[REDACTED]"


class RunConsistencyError(ValueError):
    """Raised when state.json and the append-only event history disagree."""

_SECRET_KEY_PARTS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "private_key",
    "access_key",
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"private[_-]?key|password|passwd|secret|token|credential|authorization)"
    r"\b\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_VALUE = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
_SAFE_POLICY_CONTROLS = {
    "credential_access": frozenset({"deny", "human_approval"}),
}


def _is_secret_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    return any(part in normalized for part in _SECRET_KEY_PARTS)


def redact_text(text: str, secret_values: Iterable[str] = ()) -> str:
    """Remove known values and common labelled secret assignments from text."""

    redacted = str(text)
    values = sorted(
        {str(value) for value in secret_values if str(value)},
        key=len,
        reverse=True,
    )
    for value in values:
        redacted = redacted.replace(value, REDACTED)
    # Scrub the complete bearer credential before the generic labelled-value
    # rule can consume only the word "Bearer" and leave its token behind.
    redacted = _BEARER_VALUE.sub(
        lambda match: match.group(1) + REDACTED, redacted
    )
    redacted = _SECRET_ASSIGNMENT.sub(
        lambda match: match.group(1) + REDACTED, redacted
    )
    return redacted


def redact_command(
    command: Sequence[Any], secret_values: Iterable[str] = ()
) -> List[str]:
    """Redact assignment and two-argument secret options in a command vector."""

    result: List[str] = []
    redact_next = False
    for raw_argument in command:
        argument = str(raw_argument)
        if redact_next:
            result.append(REDACTED)
            redact_next = False
            continue

        option_name = argument.lstrip("-")
        if "=" not in option_name and _is_secret_key(option_name):
            result.append(argument)
            redact_next = True
            continue
        result.append(redact_text(argument, secret_values))
    return result


def sanitize_for_storage(
    value: Any, secret_values: Iterable[str] = ()
) -> Any:
    """Return a JSON-compatible copy with secret-like values removed."""

    secrets = tuple(str(item) for item in secret_values if str(item))
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        sanitized: Dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            safe_values = _SAFE_POLICY_CONTROLS.get(key.lower())
            if safe_values is not None and item in safe_values:
                sanitized[key] = item
            elif _is_secret_key(key):
                sanitized[key] = REDACTED
            elif key.lower() == "command" and isinstance(item, (list, tuple)):
                sanitized[key] = redact_command(item, secrets)
            else:
                sanitized[key] = sanitize_for_storage(item, secrets)
        return sanitized
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_for_storage(item, secrets) for item in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value), secrets)


class RunStore:
    """Filesystem persistence scoped to exactly one safe run directory."""

    def __init__(self, runs_root: Union[str, Path], run_id: str) -> None:
        # Reuse state validation so path safety has one definition.
        WorkflowState(run_id=run_id)
        self.runs_root = Path(runs_root).resolve()
        self.run_id = run_id
        self.run_dir = self.runs_root / run_id
        if self.run_dir.is_symlink():
            raise ValueError("run directory must not be a symlink")
        self.state_path = self.run_dir / "state.json"
        self.events_path = self.run_dir / "events.jsonl"

    @property
    def initialized(self) -> bool:
        return self.state_path.is_file()

    def initialize(
        self,
        task: str,
        state: WorkflowState,
        policy: Optional[Mapping[str, Any]] = None,
        baseline: Optional[Mapping[str, Any]] = None,
        secret_values: Iterable[str] = (),
    ) -> None:
        if state.run_id != self.run_id:
            raise ValueError("state run_id does not match the run store")
        if self.run_dir.exists() and any(self.run_dir.iterdir()):
            raise FileExistsError("run directory already contains data")

        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._atomic_write_text(
            self.run_dir / "task.md",
            redact_text(task, secret_values).rstrip() + "\n",
        )
        self.write_json(
            "policy-snapshot.json", policy or {}, secret_values=secret_values
        )
        if baseline is not None:
            self.write_json(
                "baseline.json", baseline, secret_values=secret_values
            )
        self.save_state(state, secret_values=secret_values)
        self.append_event(
            "run_created",
            {"state": state.state.value},
            secret_values=secret_values,
        )

    def save_state(
        self, state: WorkflowState, secret_values: Iterable[str] = ()
    ) -> None:
        if state.run_id != self.run_id:
            raise ValueError("state run_id does not match the run store")
        self._atomic_write_json(
            self.state_path,
            sanitize_for_storage(state.to_dict(), secret_values),
        )

    def load_state(self) -> WorkflowState:
        return WorkflowState.from_dict(self.read_json("state.json"))

    def append_event(
        self,
        event_type: str,
        data: Optional[Mapping[str, Any]] = None,
        secret_values: Iterable[str] = (),
    ) -> None:
        if not event_type:
            raise ValueError("event_type must not be empty")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        record = sanitize_for_storage(
            {
                "timestamp": _utc_now(),
                "run_id": self.run_id,
                "event": event_type,
                "data": dict(data or {}),
            },
            secret_values,
        )
        encoded = (
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        descriptor = os.open(
            str(self.events_path),
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        try:
            view = memoryview(encoded)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("failed to append event")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def read_events(self) -> List[Dict[str, Any]]:
        if not self.events_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.events_path.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def validate_consistency(
        self, state: Optional[WorkflowState] = None
    ) -> WorkflowState:
        """Validate state against event order without changing either file."""

        current = state or self.load_state()
        if current.run_id != self.run_id:
            raise RunConsistencyError("state.json has the wrong run_id")
        try:
            events = self.read_events()
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise RunConsistencyError("events.jsonl is unreadable") from error
        if not events:
            raise RunConsistencyError("events.jsonl has no run_created event")

        derived_state: Optional[RunState] = None
        completed_steps: List[str] = []
        maximum_event_iteration = 0
        for index, record in enumerate(events):
            if not isinstance(record, Mapping):
                raise RunConsistencyError("event {0} is not an object".format(index + 1))
            if record.get("run_id") != self.run_id:
                raise RunConsistencyError(
                    "event {0} has the wrong run_id".format(index + 1)
                )
            event_type = str(record.get("event", ""))
            data = record.get("data", {})
            if not isinstance(data, Mapping):
                raise RunConsistencyError(
                    "event {0} data is not an object".format(index + 1)
                )

            if event_type == "run_created":
                if index != 0 or derived_state is not None:
                    raise RunConsistencyError("run_created must be the first event")
                try:
                    derived_state = RunState(data.get("state"))
                except ValueError as error:
                    raise RunConsistencyError(
                        "run_created contains an invalid state"
                    ) from error
                if derived_state != RunState.CREATED:
                    raise RunConsistencyError("run_created must start in CREATED")
                continue

            if derived_state is None:
                raise RunConsistencyError("event history does not start with run_created")

            if "iteration" in data:
                try:
                    event_iteration = int(data["iteration"])
                except (TypeError, ValueError) as error:
                    raise RunConsistencyError(
                        "event {0} has an invalid iteration".format(index + 1)
                    ) from error
                if event_iteration < 0 or event_iteration > current.max_iterations:
                    raise RunConsistencyError(
                        "event {0} exceeds the iteration budget".format(index + 1)
                    )
                maximum_event_iteration = max(
                    maximum_event_iteration, event_iteration
                )

            if event_type in (
                "state_transition",
                "approval_requested",
                "run_resumed",
            ):
                if data.get("from") != derived_state.value:
                    raise RunConsistencyError(
                        "event {0} transition source disagrees with history".format(
                            index + 1
                        )
                    )
                try:
                    derived_state = RunState(data.get("to"))
                except ValueError as error:
                    raise RunConsistencyError(
                        "event {0} has an invalid transition target".format(
                            index + 1
                        )
                    ) from error
            elif event_type == "integrity_failure":
                derived_state = RunState.FAILED
            elif event_type == "step_completed":
                step_id = str(data.get("step_id", ""))
                if not step_id or step_id in completed_steps:
                    raise RunConsistencyError(
                        "event {0} has an invalid completed step".format(index + 1)
                    )
                if data.get("state") != derived_state.value:
                    raise RunConsistencyError(
                        "event {0} step state disagrees with history".format(
                            index + 1
                        )
                    )
                completed_steps.append(step_id)

        if derived_state != current.state:
            raise RunConsistencyError("state.json disagrees with the latest event state")
        if completed_steps != current.completed_steps:
            raise RunConsistencyError(
                "state.json completed_steps disagree with events.jsonl"
            )
        if maximum_event_iteration != current.iteration:
            raise RunConsistencyError(
                "state.json iteration disagrees with events.jsonl"
            )
        return current

    def write_json(
        self,
        relative_path: Union[str, Path],
        payload: Any,
        secret_values: Iterable[str] = (),
    ) -> Path:
        path = self._scoped_path(relative_path)
        self._atomic_write_json(
            path, sanitize_for_storage(payload, secret_values)
        )
        return path

    def write_json_once(
        self,
        relative_path: Union[str, Path],
        payload: Any,
        secret_values: Iterable[str] = (),
    ) -> Path:
        """Atomically create one immutable JSON record without replacement."""

        path = self._scoped_path(relative_path)
        sanitized = sanitize_for_storage(payload, secret_values)
        text = json.dumps(sanitized, indent=2, sort_keys=True) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=".{0}.".format(path.name),
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            # Linking a fully written same-directory inode gives us both atomic
            # visibility and create-if-absent semantics.  A replay receives
            # FileExistsError and cannot replace the first decision.
            os.link(str(temporary), str(path))
            try:
                directory = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        return path

    def write_text(
        self,
        relative_path: Union[str, Path],
        text: str,
        secret_values: Iterable[str] = (),
    ) -> Path:
        path = self._scoped_path(relative_path)
        self._atomic_write_text(path, redact_text(text, secret_values))
        return path

    def read_json(self, relative_path: Union[str, Path]) -> Any:
        path = self._scoped_path(relative_path)
        return json.loads(path.read_text(encoding="utf-8"))

    def read_text(self, relative_path: Union[str, Path]) -> str:
        return self._scoped_path(relative_path).read_text(encoding="utf-8")

    def write_iteration_json(
        self,
        iteration: int,
        name: str,
        payload: Any,
        secret_values: Iterable[str] = (),
    ) -> Path:
        if not 1 <= iteration <= 2:
            raise ValueError("iteration path must be between 1 and 2")
        if Path(name).name != name or not name.endswith(".json"):
            raise ValueError("iteration result name must be one JSON file")
        relative = Path("iteration-{0:03d}".format(iteration)) / name
        return self.write_json(relative, payload, secret_values=secret_values)

    def record_command_result(
        self,
        iteration: int,
        result: Any,
        secret_values: Iterable[str] = (),
    ) -> Path:
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        relative = Path("iteration-{0:03d}".format(iteration)) / "checks.json"
        path = self._scoped_path(relative)
        existing = {"commands": []}
        if path.exists():
            existing = self.read_json(relative)
        existing.setdefault("commands", []).append(payload)
        return self.write_json(relative, existing, secret_values=secret_values)

    def write_approval_record(
        self,
        gate_id: str,
        payload: Mapping[str, Any],
        secret_values: Iterable[str] = (),
    ) -> Path:
        # WorkflowState applies the same identifier rule to gate IDs.
        probe = WorkflowState(run_id=self.run_id)
        probe.request_human(gate_id)
        return self.write_json(
            Path("approvals") / (gate_id + ".json"),
            payload,
            secret_values=secret_values,
        )

    def read_approval_record(self, gate_id: str) -> Dict[str, Any]:
        return dict(self.read_json(Path("approvals") / (gate_id + ".json")))

    def _scoped_path(self, relative_path: Union[str, Path]) -> Path:
        relative = Path(relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("run-store paths must remain below the run directory")
        candidate = self.run_dir / relative
        try:
            candidate.resolve().relative_to(self.run_dir.resolve())
        except ValueError as error:
            raise ValueError(
                "run-store path resolves outside the run directory"
            ) from error
        return candidate

    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        RunStore._atomic_write_text(path, text)

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=".{0}.".format(path.name),
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(str(temporary), str(path))
            try:
                directory = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                # Some filesystems do not permit directory fsync. The replace
                # itself remains atomic on a single filesystem.
                pass
        except BaseException:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise
