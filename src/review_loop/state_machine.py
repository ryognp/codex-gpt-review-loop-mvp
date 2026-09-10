"""Pure workflow state and transition rules for the review loop."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple


MAX_ITERATIONS = 2
STATE_VERSION = 1
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunState(str, Enum):
    CREATED = "CREATED"
    PRECHECK = "PRECHECK"
    IMPLEMENTING = "IMPLEMENTING"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    FIXING = "FIXING"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    APPROVED = "APPROVED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class ReviewVerdict(str, Enum):
    APPROVE = "APPROVE"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    HUMAN_APPROVAL_REQUIRED = "HUMAN_APPROVAL_REQUIRED"
    BLOCKED = "BLOCKED"


TERMINAL_STATES = frozenset(
    {RunState.APPROVED, RunState.BLOCKED, RunState.FAILED}
)

_ACTIVE_STATES = frozenset(
    {
        RunState.CREATED,
        RunState.PRECHECK,
        RunState.IMPLEMENTING,
        RunState.TESTING,
        RunState.REVIEWING,
        RunState.FIXING,
    }
)

_ALLOWED_TRANSITIONS = {
    RunState.CREATED: {
        RunState.PRECHECK,
        RunState.WAITING_FOR_HUMAN,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.PRECHECK: {
        RunState.IMPLEMENTING,
        RunState.WAITING_FOR_HUMAN,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.IMPLEMENTING: {
        RunState.TESTING,
        RunState.WAITING_FOR_HUMAN,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.TESTING: {
        RunState.REVIEWING,
        RunState.WAITING_FOR_HUMAN,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.REVIEWING: {
        RunState.FIXING,
        RunState.WAITING_FOR_HUMAN,
        RunState.APPROVED,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.FIXING: {
        RunState.TESTING,
        RunState.WAITING_FOR_HUMAN,
        RunState.BLOCKED,
        RunState.FAILED,
    },
    RunState.WAITING_FOR_HUMAN: set(_ACTIVE_STATES) | TERMINAL_STATES,
    RunState.APPROVED: set(),
    RunState.BLOCKED: set(),
    RunState.FAILED: set(),
}


class InvalidTransition(ValueError):
    """Raised when a workflow transition violates the state graph."""


class StateInvariantError(ValueError):
    """Raised when persisted state violates a workflow invariant."""


@dataclass
class WorkflowState:
    """Serializable state for one review-loop run."""

    run_id: str
    state: RunState = RunState.CREATED
    iteration: int = 0
    max_iterations: int = MAX_ITERATIONS
    completed_steps: List[str] = field(default_factory=list)
    step_results: Dict[str, Any] = field(default_factory=dict)
    pending_gate_id: Optional[str] = None
    resume_state: Optional[RunState] = None
    blocked_reason: Optional[str] = None
    updated_at: str = field(default_factory=_utc_now)
    version: int = STATE_VERSION

    def __post_init__(self) -> None:
        self.state = RunState(self.state)
        if self.resume_state is not None:
            self.resume_state = RunState(self.resume_state)
        self._validate()

    def _validate(self) -> None:
        if not _SAFE_ID.fullmatch(self.run_id):
            raise StateInvariantError("run_id must be a safe, non-path identifier")
        if self.version != STATE_VERSION:
            raise StateInvariantError(
                "unsupported state version: {0}".format(self.version)
            )
        if not 1 <= self.max_iterations <= MAX_ITERATIONS:
            raise StateInvariantError("max_iterations must be between 1 and 2")
        if not 0 <= self.iteration <= self.max_iterations:
            raise StateInvariantError("iteration exceeds the configured limit")
        if len(self.completed_steps) != len(set(self.completed_steps)):
            raise StateInvariantError("completed_steps must not contain duplicates")
        if self.state == RunState.WAITING_FOR_HUMAN:
            if not self.pending_gate_id or self.resume_state not in _ACTIVE_STATES:
                raise StateInvariantError(
                    "waiting state requires a pending gate and active resume state"
                )
        elif self.pending_gate_id is not None or self.resume_state is not None:
            raise StateInvariantError(
                "gate metadata is valid only while waiting for a human"
            )

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def transition(self, target: RunState) -> Tuple[RunState, RunState]:
        """Move to an explicitly allowed state and return the state pair."""

        target = RunState(target)
        previous = self.state
        if target not in _ALLOWED_TRANSITIONS[previous]:
            raise InvalidTransition(
                "cannot transition from {0} to {1}".format(
                    previous.value, target.value
                )
            )
        if target == RunState.WAITING_FOR_HUMAN and (
            self.pending_gate_id is None or self.resume_state != previous
        ):
            raise InvalidTransition(
                "WAITING_FOR_HUMAN must be entered through request_human"
            )
        if previous == RunState.WAITING_FOR_HUMAN and (
            self.pending_gate_id is not None or self.resume_state is not None
        ):
            raise InvalidTransition(
                "WAITING_FOR_HUMAN must be left through resume_after_approval"
            )
        self.state = target
        self.updated_at = _utc_now()
        self._validate()
        return previous, target

    def start_implementation(self) -> Tuple[RunState, RunState]:
        """Enter the initial implementation iteration from PRECHECK."""

        if self.state != RunState.PRECHECK or self.iteration != 0:
            raise InvalidTransition("initial implementation must follow PRECHECK")
        self.iteration = 1
        return self.transition(RunState.IMPLEMENTING)

    def apply_review(
        self, verdict: ReviewVerdict, summary: str = ""
    ) -> Tuple[RunState, RunState]:
        """Apply one reviewer verdict without permitting a third iteration."""

        if self.state != RunState.REVIEWING:
            raise InvalidTransition("a review verdict requires REVIEWING state")
        verdict = ReviewVerdict(verdict)
        if verdict == ReviewVerdict.APPROVE:
            return self.transition(RunState.APPROVED)
        if verdict == ReviewVerdict.BLOCKED:
            self.blocked_reason = summary or "reviewer reported BLOCKED"
            return self.transition(RunState.BLOCKED)
        if verdict == ReviewVerdict.HUMAN_APPROVAL_REQUIRED:
            gate_id = "review-approval-{0}".format(self.iteration)
            return self.request_human(gate_id)

        if self.iteration >= self.max_iterations:
            self.blocked_reason = (
                "review requested more changes after iteration budget {0}".format(
                    self.max_iterations
                )
            )
            return self.transition(RunState.BLOCKED)
        self.iteration += 1
        return self.transition(RunState.FIXING)

    def fail_closed(self, reason: str) -> Tuple[RunState, RunState]:
        """Stop for an execution or persistence-integrity failure."""

        if not reason:
            raise StateInvariantError("failure reason must not be empty")
        previous = self.state
        self.state = RunState.FAILED
        self.pending_gate_id = None
        self.resume_state = None
        self.blocked_reason = str(reason)
        self.updated_at = _utc_now()
        self._validate()
        return previous, self.state

    def request_human(self, gate_id: str) -> Tuple[RunState, RunState]:
        """Pause an active run and remember the exact state to resume."""

        if self.state not in _ACTIVE_STATES:
            raise InvalidTransition("only an active run can request human approval")
        if not _SAFE_ID.fullmatch(gate_id):
            raise StateInvariantError("gate_id must be a safe, non-path identifier")
        previous = self.state
        self.pending_gate_id = gate_id
        self.resume_state = previous
        return self.transition(RunState.WAITING_FOR_HUMAN)

    def resume_after_approval(
        self, gate_id: str
    ) -> Tuple[RunState, RunState]:
        """Resume the pre-gate state after a matching approval record."""

        if self.state != RunState.WAITING_FOR_HUMAN:
            raise InvalidTransition("run is not waiting for human approval")
        if gate_id != self.pending_gate_id:
            raise StateInvariantError("approval gate does not match pending gate")
        if self.resume_state is None:
            raise StateInvariantError("waiting state has no resume target")
        target = self.resume_state
        self.pending_gate_id = None
        self.resume_state = None
        return self.transition(target)

    def step_completed(self, step_id: str) -> bool:
        return step_id in self.completed_steps

    def complete_step(self, step_id: str, result: Any = None) -> bool:
        """Checkpoint a step once; repeated calls never overwrite its result."""

        if not step_id:
            raise StateInvariantError("step_id must not be empty")
        if step_id in self.completed_steps:
            return False
        self.completed_steps.append(step_id)
        if result is not None:
            self.step_results[step_id] = deepcopy(result)
        self.updated_at = _utc_now()
        return True

    def result_for(self, step_id: str) -> Any:
        return deepcopy(self.step_results.get(step_id))

    def to_dict(self) -> Dict[str, Any]:
        self._validate()
        return {
            "version": self.version,
            "run_id": self.run_id,
            "state": self.state.value,
            "iteration": self.iteration,
            "max_iterations": self.max_iterations,
            "completed_steps": list(self.completed_steps),
            "step_results": deepcopy(self.step_results),
            "pending_gate_id": self.pending_gate_id,
            "resume_state": (
                self.resume_state.value if self.resume_state is not None else None
            ),
            "blocked_reason": self.blocked_reason,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorkflowState":
        return cls(
            version=int(data.get("version", STATE_VERSION)),
            run_id=str(data["run_id"]),
            state=RunState(data["state"]),
            iteration=int(data.get("iteration", 0)),
            max_iterations=int(data.get("max_iterations", MAX_ITERATIONS)),
            completed_steps=list(data.get("completed_steps", [])),
            step_results=dict(data.get("step_results", {})),
            pending_gate_id=data.get("pending_gate_id"),
            resume_state=(
                RunState(data["resume_state"])
                if data.get("resume_state") is not None
                else None
            ),
            blocked_reason=data.get("blocked_reason"),
            updated_at=str(data.get("updated_at", _utc_now())),
        )
