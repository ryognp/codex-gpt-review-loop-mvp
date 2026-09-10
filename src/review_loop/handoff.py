"""Run-owned manual request export and exactly-once response import."""

from __future__ import annotations

import json
from pathlib import Path
import stat
from typing import Any, Dict, Mapping, Union

from review_loop.adapters.local_command import (
    AdapterError,
    parse_implementation_response,
    parse_review_response,
)
from review_loop.approval_gate import ApprovalAction, ApprovalGate
from review_loop.project_config import contains_secret_material, strict_json_loads
from review_loop.run_store import RunStore, sanitize_for_storage
from review_loop.state_machine import RunState, WorkflowState, _utc_now


HANDOFF_SCHEMA_VERSION = 1
MAX_HANDOFF_RESPONSE_BYTES = 1024 * 1024
_RESPONSE_FIELDS = frozenset(
    {"schema_version", "run_id", "gate_id", "role", "iteration", "result"}
)


class HandoffError(ValueError):
    """Raised for mismatched, unsafe, or already-consumed handoffs."""


class HandoffManager:
    def __init__(self, store: RunStore) -> None:
        self.store = store

    @staticmethod
    def gate_id(role: str, iteration: int) -> str:
        if role not in ("implementer", "reviewer"):
            raise HandoffError("handoff role must be implementer or reviewer")
        if iteration not in (1, 2):
            raise HandoffError("handoff iteration must be 1 or 2")
        return "handoff-{0}-{1:03d}".format(role, iteration)

    def export(
        self,
        state: WorkflowState,
        *,
        role: str,
        step_id: str,
        request: Mapping[str, Any],
        reason: str,
        adapter_summary: Mapping[str, Any],
    ) -> Dict[str, Any]:
        gate_id = self.gate_id(role, state.iteration)
        relative_dir = Path("handoffs") / gate_id
        request_json = relative_dir / "request.json"
        request_markdown = relative_dir / "request.md"
        envelope = sanitize_for_storage(
            {
                "schema_version": HANDOFF_SCHEMA_VERSION,
                "run_id": state.run_id,
                "gate_id": gate_id,
                "role": role,
                "iteration": state.iteration,
                "adapter": dict(adapter_summary),
                "request": dict(request),
            }
        )

        if state.state == RunState.WAITING_FOR_HUMAN:
            if state.pending_gate_id != gate_id:
                raise HandoffError("run is waiting on a different human gate")
            record = self.store.read_approval_record(gate_id)
            if record.get("action") != ApprovalAction.MANUAL_HANDOFF.value:
                raise HandoffError("pending gate is not a manual handoff")
            return self.describe(gate_id)
        if state.is_terminal:
            raise HandoffError("terminal run cannot export a handoff")

        self.store.write_json(request_json, envelope)
        self.store.write_text(
            request_markdown,
            self._render_request_markdown(envelope, reason),
        )
        decision = ApprovalGate(self.store).request(
            ApprovalAction.MANUAL_HANDOFF,
            state,
            gate_id=gate_id,
            details={
                "role": role,
                "iteration": state.iteration,
                "step_id": step_id,
                "reason": reason,
                "request_json": str((self.store.run_dir / request_json).resolve()),
                "request_md": str(
                    (self.store.run_dir / request_markdown).resolve()
                ),
                "response_json": str(
                    (self.store.run_dir / relative_dir / "response.json").resolve()
                ),
                "adapter": dict(adapter_summary),
            },
        )
        if decision.allowed:
            raise HandoffError("manual handoff gate was unexpectedly bypassed")
        return self.describe(gate_id)

    def describe(self, gate_id: str) -> Dict[str, Any]:
        record = self.store.read_approval_record(gate_id)
        details = record.get("details", {})
        if not isinstance(details, Mapping):
            raise HandoffError("handoff record details are invalid")
        return {
            "gate_id": gate_id,
            "status": record.get("status"),
            "import_count": record.get("import_count", 0),
            "consumption_count": record.get("consumption_count", 0),
            "response_valid": record.get("response_valid"),
            "role": details.get("role"),
            "iteration": details.get("iteration"),
            "step_id": details.get("step_id"),
            "reason": details.get("reason"),
            "request_json": details.get("request_json"),
            "request_md": details.get("request_md"),
            "response_json": details.get("response_json"),
            "adapter": details.get("adapter"),
        }

    def import_response(
        self, state: WorkflowState, source: Union[str, Path]
    ) -> Dict[str, Any]:
        source_path = Path(source)
        try:
            source_stat = source_path.lstat()
        except OSError as error:
            raise HandoffError("handoff response is unreadable: {0}".format(error)) from error
        if stat.S_ISLNK(source_stat.st_mode) or not stat.S_ISREG(source_stat.st_mode):
            raise HandoffError("handoff response must be a regular non-symlink file")
        try:
            raw = source_path.read_bytes()
        except OSError as error:
            raise HandoffError("handoff response is unreadable: {0}".format(error)) from error
        if len(raw) > MAX_HANDOFF_RESPONSE_BYTES:
            self._scrub_if_run_owned(source_path)
            raise HandoffError("handoff response exceeds the size limit")
        try:
            payload = strict_json_loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as error:
            self._scrub_if_run_owned(source_path)
            raise HandoffError("handoff response is malformed JSON: {0}".format(error)) from error
        if contains_secret_material(payload):
            self._scrub_if_run_owned(source_path)
            raise HandoffError("handoff response contains secret-like material")
        if not isinstance(payload, Mapping):
            raise HandoffError("handoff response must be a JSON object")
        missing = sorted(_RESPONSE_FIELDS - set(payload))
        unknown = sorted(set(payload) - _RESPONSE_FIELDS)
        if missing or unknown:
            detail = []
            if missing:
                detail.append("missing " + ", ".join(missing))
            if unknown:
                detail.append("unknown " + ", ".join(unknown))
            raise HandoffError("invalid handoff response fields: {0}".format("; ".join(detail)))
        if payload["schema_version"] != HANDOFF_SCHEMA_VERSION or isinstance(
            payload["schema_version"], bool
        ):
            raise HandoffError("handoff schema_version is invalid")
        if payload["run_id"] != self.store.run_id or payload["run_id"] != state.run_id:
            raise HandoffError("handoff run_id does not match")
        gate_id = payload["gate_id"]
        if not isinstance(gate_id, str):
            raise HandoffError("handoff gate_id must be a string")

        if state.state != RunState.WAITING_FOR_HUMAN or not state.pending_gate_id:
            try:
                completed = self.store.read_approval_record(gate_id)
            except (OSError, UnicodeError, ValueError, KeyError):
                completed = {}
            if (
                completed.get("action") == ApprovalAction.MANUAL_HANDOFF.value
                and completed.get("status") == "CONSUMED"
            ):
                raise HandoffError("handoff response was already consumed")
            raise HandoffError("run has no pending manual handoff")
        if state.pending_gate_id != gate_id:
            raise HandoffError("handoff gate_id does not match the pending gate")

        try:
            record = self.store.read_approval_record(state.pending_gate_id)
        except (OSError, UnicodeError, ValueError, KeyError) as error:
            raise HandoffError("pending handoff gate does not exist") from error
        details = record.get("details", {})
        if not isinstance(details, Mapping):
            raise HandoffError("handoff gate details are invalid")
        if record.get("action") != ApprovalAction.MANUAL_HANDOFF.value:
            raise HandoffError("pending gate is not a manual handoff")
        if record.get("status") != "PENDING":
            if record.get("status") == "CONSUMED":
                raise HandoffError("handoff response was already consumed")
            raise HandoffError("pending handoff is not importable")
        prior_consumption_count = record.get("consumption_count", 0)
        if (
            isinstance(prior_consumption_count, bool)
            or not isinstance(prior_consumption_count, int)
            or prior_consumption_count != 0
        ):
            raise HandoffError("pending handoff consumption accounting is invalid")

        role = payload["role"]
        iteration = payload["iteration"]
        if role not in ("implementer", "reviewer"):
            raise HandoffError("handoff role is invalid")
        if isinstance(iteration, bool) or not isinstance(iteration, int):
            raise HandoffError("handoff iteration is invalid")
        if role != details.get("role"):
            raise HandoffError("handoff role does not match")
        if iteration != details.get("iteration") or iteration != state.iteration:
            raise HandoffError("handoff iteration does not match")
        expected_gate_id = self.gate_id(role, iteration)
        if gate_id != expected_gate_id:
            raise HandoffError("handoff gate_id is not canonical")
        step_id = details.get("step_id")
        if not isinstance(step_id, str) or not step_id:
            raise HandoffError("handoff step_id is invalid")
        if state.step_completed(step_id):
            raise HandoffError("handoff target step is already complete")

        response_relative = Path("handoffs") / gate_id / "response.json"
        response_path = self._expected_response_path(
            gate_id, details, response_relative
        )
        response_exists = response_path.exists() or response_path.is_symlink()
        if response_exists:
            try:
                source_resolved = source_path.resolve(strict=True)
            except OSError as error:
                raise HandoffError(
                    "handoff response is unreadable: {0}".format(error)
                ) from error
            if source_resolved != response_path:
                raise HandoffError("handoff response file already exists")

        try:
            if role == "implementer":
                result = parse_implementation_response(
                    payload["result"], self._project_root_from_request(gate_id)
                )
                evidence_name = "change-summary.json"
            else:
                result = parse_review_response(payload["result"])
                evidence_name = "review.json"
        except AdapterError as error:
            raise HandoffError(str(error)) from error

        # An already run-owned response is the immutable operator input.  Do not
        # replace it during consumption.  M2 also supports importing an external
        # staging file; create the canonical run-owned copy exactly once there.
        if not response_exists:
            try:
                self.store.write_json_once(response_relative, dict(payload))
            except FileExistsError as error:
                raise HandoffError("handoff response file already exists") from error

        gate = ApprovalGate(self.store)
        gate.approve(gate_id, approved_by="manual-handoff-import")
        gate.resume(state, gate_id)

        result_data = result.to_dict()
        self.store.write_iteration_json(iteration, evidence_name, result_data)
        if not state.complete_step(step_id, result_data):
            raise HandoffError("handoff target step is already complete")
        self.store.save_state(state)
        self.store.append_event(
            "step_completed",
            {
                "step_id": step_id,
                "state": state.state.value,
                "iteration": state.iteration,
            },
        )

        consumed_record = self.store.read_approval_record(gate_id)
        consumed_record["status"] = "CONSUMED"
        consumed_record["consumed_at"] = _utc_now()
        consumed_record["response_json"] = str(response_path)
        consumed_record["response_valid"] = True
        consumed_record["import_count"] = 1
        consumed_record["consumption_count"] = 1
        self.store.write_approval_record(gate_id, consumed_record)
        self.store.append_event(
            "handoff_consumed",
            {
                "gate_id": gate_id,
                "role": role,
                "iteration": iteration,
                "import_count": 1,
                "consumption_count": 1,
            },
        )
        return {
            "run_id": state.run_id,
            "gate_id": gate_id,
            "role": role,
            "iteration": iteration,
            "step_id": step_id,
            "response_json": str(response_path),
            "result": result_data,
            "response_valid": True,
            "handoff_status": "CONSUMED",
            "manual_handoff_import_count": 1,
            "manual_handoff_consumption_count": 1,
        }

    def _expected_response_path(
        self,
        gate_id: str,
        details: Mapping[str, Any],
        response_relative: Path,
    ) -> Path:
        run_root = self.store.run_dir.resolve(strict=True)
        expected_directory = run_root / "handoffs" / gate_id
        try:
            resolved_directory = expected_directory.resolve(strict=True)
        except OSError as error:
            raise HandoffError("handoff response directory is invalid") from error
        if resolved_directory != expected_directory:
            raise HandoffError("handoff response directory escapes the run")
        try:
            resolved_directory.relative_to(run_root)
        except ValueError as error:
            raise HandoffError("handoff response directory escapes the run") from error

        expected_path = run_root / response_relative
        recorded_path = details.get("response_json")
        if not isinstance(recorded_path, str) or Path(recorded_path) != expected_path:
            raise HandoffError("handoff response path does not match the pending contract")
        return expected_path

    def _scrub_if_run_owned(self, source_path: Path) -> None:
        try:
            source_path.resolve().relative_to(self.store.run_dir.resolve())
        except (OSError, ValueError):
            return
        if source_path.is_symlink():
            return
        source_path.write_text("[REDACTED]\n", encoding="utf-8")

    def _project_root_from_request(self, gate_id: str) -> Path:
        request = self.store.read_json(Path("handoffs") / gate_id / "request.json")
        try:
            request_root = request["request"]["project_root"]
            configured_root = self.store.read_json("project-config.json")[
                "project_root"
            ]
        except (KeyError, TypeError) as error:
            raise HandoffError("handoff request has no project_root") from error
        path = Path(configured_root).resolve(strict=True)
        if not path.is_dir():
            raise HandoffError("handoff project_root is invalid")
        if Path(request_root).resolve(strict=True) != path:
            raise HandoffError("handoff request project_root does not match config")
        return path

    @staticmethod
    def _render_request_markdown(
        envelope: Mapping[str, Any], reason: str
    ) -> str:
        role = envelope.get("role", "unknown")
        if role == "implementer":
            result_shape: Dict[str, Any] = {
                "summary": "describe the completed implementation",
                "changed_files": ["relative/path"],
            }
        else:
            result_shape = {
                "verdict": "APPROVE",
                "summary": "describe the review outcome",
                "findings": [],
                "recommended_profile": {
                    "model": "manual",
                    "reasoning": "none",
                    "reason": "operator handoff",
                },
            }
        response_shape = {
            "schema_version": HANDOFF_SCHEMA_VERSION,
            "run_id": envelope.get("run_id"),
            "gate_id": envelope.get("gate_id"),
            "role": role,
            "iteration": envelope.get("iteration"),
            "result": result_shape,
        }
        return "\n".join(
            [
                "# Manual review-loop handoff",
                "",
                "Reason: {0}".format(reason),
                "",
                "Review the request below and create a UTF-8 `response.json`.",
                "Do not include credentials, API keys, tokens, passwords, or secrets.",
                "",
                "## Request",
                "",
                "```json",
                json.dumps(dict(envelope), indent=2, sort_keys=True),
                "```",
                "",
                "## Response envelope",
                "",
                "Use these exact envelope fields and replace the example values.",
                "",
                "```json",
                json.dumps(response_shape, indent=2, sort_keys=True),
                "```",
                "",
            ]
        )
