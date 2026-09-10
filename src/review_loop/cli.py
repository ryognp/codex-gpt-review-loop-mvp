"""Dependency-free operator CLI for mock and configured local flows."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence
from uuid import uuid4

from review_loop.adapters.base import (
    ImplementerAdapter,
    ReviewResult,
    ReviewerAdapter,
)
from review_loop.adapters.local_command import (
    HandoffRequired,
    LocalCommandAdapter,
)
from review_loop.adapters.mock_implementer import MockImplementer
from review_loop.adapters.mock_reviewer import MockReviewer
from review_loop.approval_gate import ApprovalAction, ApprovalGate
from review_loop.approval_gate import BoundApprovalGate
from review_loop.capability_discovery import discover_local_model_clis
from review_loop.context_bundle import (
    build_review_context,
    unresolved_blocking_findings,
)
from review_loop.handoff import HandoffError, HandoffManager
from review_loop.external_smoke import (
    ExternalSmokeError,
    complete_external_smoke_handoff,
    external_smoke_status,
    prepare_external_smoke,
    refresh_external_smoke_summary,
    resume_external_smoke,
)
from review_loop.local_execution import ChangeCaptureRunner, LocalCheckRunner
from review_loop.project_config import (
    ConfigError,
    ProjectConfig,
    load_project_config,
    project_config_from_dict,
)
from review_loop.run_store import (
    RunConsistencyError,
    RunStore,
    redact_text,
)
from review_loop.scenarios import (
    SCENARIO_NAMES,
    create_mock_scenario,
    passing_check,
)
from review_loop.state_machine import RunState, WorkflowState


CheckFunction = Callable[[int, Mapping[str, Any]], Mapping[str, Any]]

EXIT_APPROVED = 0
EXIT_FAILED = 1
EXIT_INTERRUPTED = 2
EXIT_WAITING_FOR_HUMAN = 3
EXIT_BLOCKED = 4

EXIT_CODE_BY_STATE = {
    RunState.APPROVED: EXIT_APPROVED,
    RunState.FAILED: EXIT_FAILED,
    RunState.WAITING_FOR_HUMAN: EXIT_WAITING_FOR_HUMAN,
    RunState.BLOCKED: EXIT_BLOCKED,
}


def exit_code_for_state(state: RunState) -> int:
    """Map a persisted workflow state to the documented process exit code."""

    return EXIT_CODE_BY_STATE.get(RunState(state), EXIT_INTERRUPTED)


class MockReviewLoop:
    """Small local orchestrator with durable, non-replaying checkpoints."""

    def __init__(
        self,
        store: RunStore,
        implementer: ImplementerAdapter,
        reviewer: ReviewerAdapter,
        check: CheckFunction = passing_check,
        local_checks: Optional[LocalCheckRunner] = None,
        change_capture: Optional[ChangeCaptureRunner] = None,
        adapter_summary: Optional[Mapping[str, Any]] = None,
        project_config_snapshot: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.store = store
        self.implementer = implementer
        self.reviewer = reviewer
        self.check = check
        self.local_checks = local_checks
        self.change_capture = change_capture
        self.adapter_summary = dict(adapter_summary or {})
        self.project_config_snapshot = (
            dict(project_config_snapshot)
            if project_config_snapshot is not None
            else None
        )
        self.policy: Dict[str, Any] = {}

    def run(
        self,
        task: str,
        policy: Optional[Mapping[str, Any]] = None,
        pause_after_step: Optional[str] = None,
    ) -> WorkflowState:
        if self.store.initialized:
            try:
                state = self.store.load_state()
            except (OSError, UnicodeError, ValueError, KeyError) as error:
                state = WorkflowState(run_id=self.store.run_id)
                return self._fail_persistence(state, task, error)
            try:
                self.store.validate_consistency(state)
                task = self.store.read_text("task.md").rstrip("\n")
                self.policy = dict(
                    self.store.read_json("policy-snapshot.json")
                )
            except (
                OSError,
                UnicodeError,
                ValueError,
                KeyError,
                RunConsistencyError,
            ) as error:
                return self._fail_persistence(state, task, error)
        else:
            self.policy = dict(policy or {})
            max_iterations = int(self.policy.get("max_iterations", 2))
            state = WorkflowState(
                run_id=self.store.run_id, max_iterations=max_iterations
            )
            self.store.initialize(
                task=task, state=state, policy=self.policy
            )
            if self.project_config_snapshot is not None:
                self.store.write_json(
                    "project-config.json", self.project_config_snapshot
                )
            # Adapters receive the same redacted task that was durably stored.
            task = self.store.read_text("task.md").rstrip("\n")

        while not state.is_terminal and state.state != RunState.WAITING_FOR_HUMAN:
            if state.state == RunState.CREATED:
                self._persist_transition(
                    state.transition(RunState.PRECHECK), state
                )
                continue

            if state.state == RunState.PRECHECK:
                step_id = "precheck"
                if not state.step_completed(step_id):
                    state.complete_step(step_id, {"passed": True})
                    self._persist_step(state, step_id)
                if pause_after_step == step_id:
                    return state
                self._persist_transition(state.start_implementation(), state)
                continue

            if state.state in (RunState.IMPLEMENTING, RunState.FIXING):
                prefix = (
                    "implement"
                    if state.state == RunState.IMPLEMENTING
                    else "fix"
                )
                step_id = "{0}:{1}".format(prefix, state.iteration)
                if not state.step_completed(step_id):
                    try:
                        result = self.implementer.implement(
                            task=task,
                            iteration=state.iteration,
                            unresolved_findings=self._unresolved_findings(state),
                        ).to_dict()
                    except HandoffRequired as handoff:
                        self._export_handoff(state, step_id, handoff)
                        continue
                    except Exception as error:
                        self._record_failed_step(
                            state,
                            step_id,
                            "change-summary.json",
                            "implementer",
                            error,
                        )
                        continue
                    execution = self._adapter_execution(self.implementer)
                    if execution is not None:
                        result["adapter_execution"] = execution
                    self.store.write_iteration_json(
                        state.iteration, "change-summary.json", result
                    )
                    state.complete_step(step_id, result)
                    self._persist_step(state, step_id)
                if pause_after_step == step_id:
                    return state
                self._persist_transition(
                    state.transition(RunState.TESTING), state
                )
                continue

            if state.state == RunState.TESTING:
                if self.local_checks is not None:
                    if self._run_local_testing(state, pause_after_step):
                        return state
                    continue
                step_id = "test:{0}".format(state.iteration)
                if not state.step_completed(step_id):
                    change = self._current_change_summary(state)
                    try:
                        checks = dict(self.check(state.iteration, change))
                    except Exception as error:
                        self._record_failed_step(
                            state,
                            step_id,
                            "checks.json",
                            "check runner",
                            error,
                        )
                        continue
                    self.store.write_iteration_json(
                        state.iteration, "checks.json", checks
                    )
                    state.complete_step(step_id, checks)
                    self._persist_step(state, step_id)
                checks = dict(state.result_for(step_id) or {})
                if pause_after_step == step_id:
                    return state
                if checks.get("passed") is not True:
                    reason = str(
                        checks.get("summary", "checks did not report passed=true")
                    )
                    self._persist_transition(state.fail_closed(reason), state)
                    continue
                self._persist_transition(
                    state.transition(RunState.REVIEWING), state
                )
                continue

            if state.state == RunState.REVIEWING:
                step_id = "review:{0}".format(state.iteration)
                if not state.step_completed(step_id):
                    context = build_review_context(
                        original_task=task,
                        policy_snapshot=self.policy,
                        current_change_summary=self._current_change_summary(
                            state
                        ),
                        current_checks_summary=self._current_checks_summary(
                            state
                        ),
                        previous_review=self._previous_review(state),
                        run_state=state,
                        adapter_summary=(
                            self.adapter_summary
                            if self.adapter_summary
                            else None
                        ),
                    )
                    try:
                        review = self.reviewer.review_bundle(context)
                        review_data = review.to_dict()
                    except HandoffRequired as handoff:
                        self._export_handoff(state, step_id, handoff)
                        continue
                    except Exception as error:
                        self._record_failed_step(
                            state,
                            step_id,
                            "review.json",
                            "reviewer",
                            error,
                        )
                        continue
                    execution = self._adapter_execution(self.reviewer)
                    if execution is not None:
                        self._record_adapter_evidence(
                            state, "reviewer", execution
                        )
                    self.store.write_iteration_json(
                        state.iteration, "review.json", review_data
                    )
                    state.complete_step(step_id, review_data)
                    self._persist_step(state, step_id)
                else:
                    review = ReviewResult.from_dict(state.result_for(step_id))
                if pause_after_step == step_id:
                    return state

                if review.verdict.value == "HUMAN_APPROVAL_REQUIRED":
                    approval_step = "human-approval:{0}".format(
                        state.iteration
                    )
                    if state.step_completed(
                        approval_step
                    ) or self._approved_review_record_exists(state.iteration):
                        if state.complete_step(
                            approval_step,
                            {
                                "gate_id": "review-approval-{0}".format(
                                    state.iteration
                                )
                            },
                        ):
                            self._persist_step(state, approval_step)
                        self._persist_transition(
                            state.apply_review(
                                "APPROVE", "human approval granted"
                            ),
                            state,
                        )
                    else:
                        ApprovalGate(self.store).request(
                            ApprovalAction.REVIEW_DECISION,
                            state,
                            details={"review_summary": review.summary},
                            gate_id="review-approval-{0}".format(
                                state.iteration
                            ),
                        )
                else:
                    self._persist_transition(
                        state.apply_review(review.verdict, review.summary), state
                    )
                continue

            raise RuntimeError(
                "unhandled workflow state: {0}".format(state.state)
            )

        if state.is_terminal or state.state == RunState.WAITING_FOR_HUMAN:
            self._write_final_summary(state, task)
        return state

    def _run_local_testing(
        self,
        state: WorkflowState,
        pause_after_step: Optional[str],
    ) -> bool:
        """Run checkpointed checks then change capture; return true if paused."""

        local_checks = self.local_checks
        if local_checks is None:
            raise RuntimeError("local check runner is not configured")
        check_step = "checks:{0}".format(state.iteration)
        if not state.step_completed(check_step):
            try:
                checks = local_checks.run(state.iteration)
            except Exception as error:
                self._record_failed_step(
                    state,
                    check_step,
                    "checks.json",
                    "check runner",
                    error,
                )
                return False
            self.store.write_iteration_json(
                state.iteration, "checks.json", checks
            )
            state.complete_step(check_step, checks)
            self._persist_step(state, check_step)
        checks = dict(state.result_for(check_step) or {})
        if pause_after_step == check_step:
            return True
        if checks.get("passed") is not True:
            reason = str(
                checks.get("summary", "local checks did not pass")
            )
            self._persist_transition(state.fail_closed(reason), state)
            return False

        capture_summary: Optional[Mapping[str, Any]] = None
        if self.change_capture is not None:
            capture_step = "capture:{0}".format(state.iteration)
            if not state.step_completed(capture_step):
                try:
                    capture = self.change_capture.run(state.iteration)
                except Exception as error:
                    message = redact_text(str(error)) or "unspecified failure"
                    capture = {
                        "passed": False,
                        "status": "FAILED",
                        "summary": message,
                        "error_type": type(error).__name__,
                    }
                    stored_change = self.store.read_json(
                        Path("iteration-{0:03d}".format(state.iteration))
                        / "change-summary.json"
                    )
                    stored_change["change_capture"] = capture
                    self.store.write_iteration_json(
                        state.iteration, "change-summary.json", stored_change
                    )
                    state.complete_step(capture_step, capture)
                    self._persist_step(state, capture_step)
                    self._persist_transition(
                        state.fail_closed(
                            "change capture failed: {0}".format(message)
                        ),
                        state,
                    )
                    return False
                stored_change = self.store.read_json(
                    Path("iteration-{0:03d}".format(state.iteration))
                    / "change-summary.json"
                )
                stored_change["change_capture"] = capture
                self.store.write_iteration_json(
                    state.iteration, "change-summary.json", stored_change
                )
                state.complete_step(capture_step, capture)
                self._persist_step(state, capture_step)
            capture = dict(state.result_for(capture_step) or {})
            capture_summary = dict(capture.get("context_summary", {}))
            if pause_after_step == capture_step:
                return True
            if capture.get("passed") is not True:
                self._persist_transition(
                    state.fail_closed(
                        str(capture.get("summary", "change capture failed"))
                    ),
                    state,
                )
                return False

        test_step = "test:{0}".format(state.iteration)
        if not state.step_completed(test_step):
            test_result: Dict[str, Any] = {
                "passed": True,
                "summary": checks.get("summary", "local checks passed"),
                "context_summary": dict(
                    checks.get("context_summary", {})
                ),
            }
            if capture_summary is not None:
                test_result["change_capture"] = dict(capture_summary)
            state.complete_step(test_step, test_result)
            self._persist_step(state, test_step)
        if pause_after_step == test_step:
            return True
        self._persist_transition(
            state.transition(RunState.REVIEWING), state
        )
        return False

    def _export_handoff(
        self,
        state: WorkflowState,
        step_id: str,
        handoff: HandoffRequired,
    ) -> None:
        adapter = self.implementer if handoff.role == "implementer" else self.reviewer
        summary_method = getattr(adapter, "capability_summary", None)
        adapter_summary = summary_method() if callable(summary_method) else {
            "role": handoff.role,
            "capabilities": [],
            "requires_human_approval": True,
        }
        adapter_summary = dict(adapter_summary)
        adapter_summary["execution_count"] = int(
            getattr(adapter, "execution_count", 0)
        )
        HandoffManager(self.store).export(
            state,
            role=handoff.role,
            step_id=step_id,
            request=handoff.request,
            reason=handoff.reason,
            adapter_summary=adapter_summary,
        )

    @staticmethod
    def _adapter_execution(adapter: Any) -> Optional[Mapping[str, Any]]:
        method = getattr(adapter, "execution_evidence", None)
        if callable(method):
            return dict(method())
        return None

    def _record_adapter_evidence(
        self,
        state: WorkflowState,
        role: str,
        execution: Mapping[str, Any],
    ) -> None:
        relative = Path("iteration-{0:03d}".format(state.iteration)) / "checks.json"
        if not (self.store.run_dir / relative).is_file():
            return
        checks = self.store.read_json(relative)
        checks.setdefault("adapter_executions", {})[role] = dict(execution)
        self.store.write_iteration_json(state.iteration, "checks.json", checks)

    def _record_failed_step(
        self,
        state: WorkflowState,
        step_id: str,
        evidence_name: str,
        component: str,
        error: Exception,
    ) -> None:
        message = redact_text(str(error)) or "unspecified failure"
        result = {
            "status": "FAILED",
            "component": component,
            "error_type": type(error).__name__,
            "summary": message,
        }
        if component in ("implementer", "reviewer"):
            adapter = (
                self.implementer
                if component == "implementer"
                else self.reviewer
            )
            execution = self._adapter_execution(adapter)
            if execution is not None:
                result["adapter_execution"] = execution
        self.store.write_iteration_json(
            state.iteration, evidence_name, result
        )
        state.complete_step(step_id, result)
        self._persist_step(state, step_id)
        self._persist_transition(
            state.fail_closed("{0} failed: {1}".format(component, message)),
            state,
        )

    def _fail_persistence(
        self, state: WorkflowState, task: str, error: Exception
    ) -> WorkflowState:
        reason = "run persistence consistency failure: {0}".format(
            redact_text(str(error)) or type(error).__name__
        )
        previous, current = state.fail_closed(reason)
        self.store.save_state(state)
        self.store.append_event(
            "integrity_failure",
            {
                "from": previous.value,
                "to": current.value,
                "iteration": state.iteration,
                "reason": reason,
            },
        )
        self.store.write_text(
            "final-summary.md", self._render_final_summary(state, task)
        )
        return state

    def _persist_transition(
        self,
        transition: Sequence[RunState],
        state: WorkflowState,
    ) -> None:
        previous, current = transition
        self.store.save_state(state)
        self.store.append_event(
            "state_transition",
            {
                "from": previous.value,
                "to": current.value,
                "iteration": state.iteration,
            },
        )

    def _persist_step(self, state: WorkflowState, step_id: str) -> None:
        self.store.save_state(state)
        self.store.append_event(
            "step_completed",
            {
                "step_id": step_id,
                "state": state.state.value,
                "iteration": state.iteration,
            },
        )

    def _write_final_summary(
        self, state: WorkflowState, task: str
    ) -> None:
        step_id = "summary:{0}".format(state.state.value)
        summary_path = self.store.run_dir / "final-summary.md"
        if state.step_completed(step_id):
            self.store.write_text(
                "final-summary.md",
                self._render_final_summary(state, task),
            )
            return
        self.store.write_text(
            "final-summary.md", self._render_final_summary(state, task)
        )
        state.complete_step(step_id, {"state": state.state.value})
        self._persist_step(state, step_id)

    def _render_final_summary(
        self, state: WorkflowState, task: str
    ) -> str:
        check_lines = []
        for iteration in range(1, state.iteration + 1):
            checks = dict(
                state.result_for("test:{0}".format(iteration))
                or state.result_for("checks:{0}".format(iteration))
                or {}
            )
            if checks.get("passed") is True:
                outcome = "PASS"
            elif checks.get("passed") is False:
                outcome = "FAIL"
            elif checks.get("status") == "FAILED":
                outcome = "ERROR"
            else:
                outcome = "NOT RUN"
            detail = str(checks.get("summary", "no check summary"))
            check_lines.append(
                "- Iteration {0}: {1} — {2}".format(
                    iteration, outcome, detail
                )
            )
        if not check_lines:
            check_lines.append("- No checks completed.")

        latest_review = None
        for iteration in range(state.iteration, 0, -1):
            candidate = state.result_for("review:{0}".format(iteration))
            if isinstance(candidate, Mapping) and "findings" in candidate:
                latest_review = candidate
                break
        findings = unresolved_blocking_findings(latest_review)
        finding_lines = []
        for finding in findings:
            finding_lines.append(
                "- {0} [{1}]: {2} — required fix: {3}".format(
                    finding.get("id", "unknown"),
                    finding.get("severity", "unknown"),
                    finding.get("title", "untitled"),
                    finding.get("required_fix", "unspecified"),
                )
            )
        if not finding_lines:
            finding_lines.append("- None.")

        if state.state == RunState.WAITING_FOR_HUMAN:
            try:
                gate_record = self.store.read_approval_record(
                    state.pending_gate_id or ""
                )
            except (OSError, UnicodeError, ValueError, KeyError):
                gate_record = {}
            if gate_record.get("action") == ApprovalAction.MANUAL_HANDOFF.value:
                details = gate_record.get("details", {})
                response_path = (
                    details.get("response_json", "<response.json>")
                    if isinstance(details, Mapping)
                    else "<response.json>"
                )
                human_action = (
                    "Review the pending handoff, create `{0}`, then run "
                    "`loopctl handoff-import --runs-dir {1} --run-id {2} "
                    "--response {0}`."
                ).format(
                    response_path,
                    self.store.runs_root,
                    state.run_id,
                )
            else:
                human_action = (
                    "Approve pending gate `{0}` and run `loopctl resume --approve`."
                ).format(state.pending_gate_id)
        else:
            human_action = "None."

        lines = [
            "# Review loop final summary",
            "",
            "- Run ID: `{0}`".format(state.run_id),
            "- Final state: `{0}`".format(state.state.value),
            "- Iterations consumed: `{0}` of `{1}`".format(
                state.iteration, state.max_iterations
            ),
            "- Evidence directory: `{0}`".format(
                self.store.run_dir.resolve()
            ),
            "",
            "## Task",
            "",
            task.strip() or "(empty task)",
            "",
            "## Checks summary",
            "",
        ]
        lines.extend(check_lines)
        lines.extend(
            [
                "",
                "## Unresolved blocking findings",
                "",
            ]
        )
        lines.extend(finding_lines)
        lines.extend(
            [
                "",
                "## Human action required",
                "",
                human_action,
                "",
                "## Stop reason",
                "",
                state.blocked_reason or "None.",
                "",
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def _previous_review(
        state: WorkflowState,
    ) -> Optional[Mapping[str, Any]]:
        if state.iteration <= 1:
            return None
        previous = state.result_for(
            "review:{0}".format(state.iteration - 1)
        )
        return previous if isinstance(previous, Mapping) else None

    @classmethod
    def _unresolved_findings(
        cls, state: WorkflowState
    ) -> Sequence[Mapping[str, Any]]:
        return unresolved_blocking_findings(cls._previous_review(state))

    @staticmethod
    def _current_change_summary(state: WorkflowState) -> Dict[str, Any]:
        initial = state.result_for("implement:{0}".format(state.iteration))
        correction = state.result_for("fix:{0}".format(state.iteration))
        result = dict(correction or initial or {})
        capture = state.result_for("capture:{0}".format(state.iteration))
        if isinstance(capture, Mapping):
            result["change_capture"] = dict(
                capture.get("context_summary", {})
            )
        return result

    @staticmethod
    def _current_checks_summary(state: WorkflowState) -> Dict[str, Any]:
        local = state.result_for("checks:{0}".format(state.iteration))
        if isinstance(local, Mapping):
            return dict(local.get("context_summary", {}))
        return dict(
            state.result_for("test:{0}".format(state.iteration)) or {}
        )

    def _approved_review_record_exists(self, iteration: int) -> bool:
        gate_id = "review-approval-{0}".format(iteration)
        try:
            record = self.store.read_approval_record(gate_id)
        except (OSError, UnicodeError, ValueError, KeyError):
            return False
        return record.get("status") == "APPROVED"


def _add_runs_dir(
    parser: argparse.ArgumentParser,
    default: Optional[Path] = Path("runs"),
) -> None:
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=default,
        help="run storage root (default: ./runs)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loopctl",
        description="Bounded local implementation/review operator flow",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser(
        "start",
        aliases=["mock-run"],
        help="start one mock or configured M2 local run",
    )
    _add_runs_dir(start, default=None)
    start.add_argument("--run-id")
    start.add_argument("--task", required=True)
    start.add_argument(
        "--project-config",
        "--config",
        dest="project_config",
        type=Path,
        help="strict M2 single-project JSON config",
    )
    start.add_argument(
        "--scenario",
        choices=SCENARIO_NAMES,
        default=None,
    )

    status = subparsers.add_parser("status", help="show one stored run state")
    _add_runs_dir(status)
    status.add_argument("--run-id", required=True)

    resume = subparsers.add_parser(
        "resume", help="resume an interrupted or human-waiting run"
    )
    _add_runs_dir(resume)
    resume.add_argument("--run-id", required=True)
    resume.add_argument(
        "--approve",
        action="store_true",
        help="explicitly approve the pending human gate before resuming",
    )
    resume.add_argument("--approved-by", default="operator")

    listing = subparsers.add_parser(
        "list", aliases=["list-runs"], help="list stored runs"
    )
    _add_runs_dir(listing)

    summary = subparsers.add_parser(
        "summary",
        aliases=["final-summary"],
        help="display a run's final-summary.md",
    )
    _add_runs_dir(summary)
    summary.add_argument("--run-id", required=True)

    handoff_export = subparsers.add_parser(
        "handoff-export",
        help="show or reach the pending run-owned manual handoff",
    )
    _add_runs_dir(handoff_export)
    handoff_export.add_argument("--run-id", required=True)

    handoff_import = subparsers.add_parser(
        "handoff-import",
        help="strictly import and consume one manual response.json",
    )
    _add_runs_dir(handoff_import)
    handoff_import.add_argument("--run-id", required=True)
    handoff_import.add_argument("--response", required=True, type=Path)

    approvals = subparsers.add_parser(
        "approvals", help="list exact M3 approval gates for one run"
    )
    _add_runs_dir(approvals)
    approvals.add_argument("--run-id", required=True)

    approve = subparsers.add_parser(
        "approve", help="resolve one exact M3 approval gate"
    )
    _add_runs_dir(approve)
    approve.add_argument("--run-id", required=True)
    approve.add_argument("--gate-id", required=True)
    approve.add_argument("--digest", required=True)
    approve.add_argument("--role", choices=("implementer", "reviewer"), required=True)
    approve.add_argument("--iteration", type=int, required=True)
    approve.add_argument("--capability", action="append", required=True)
    approve.add_argument(
        "--acknowledge",
        action="store_true",
        help="confirm the displayed exact action and capability set",
    )

    deny = subparsers.add_parser("deny", help="deny one pending M3 approval gate")
    _add_runs_dir(deny)
    deny.add_argument("--run-id", required=True)
    deny.add_argument("--gate-id", required=True)
    deny.add_argument("--reason", default="operator denied the requested action")

    smoke_prepare = subparsers.add_parser(
        "smoke-prepare",
        help="discover a supported local CLI and prepare a synthetic M3 smoke gate",
    )
    smoke_prepare.add_argument("--runs-dir", required=True, type=Path)
    smoke_prepare.add_argument("--run-id")
    smoke_prepare.add_argument("--project-root", required=True, type=Path)
    smoke_prepare.add_argument("--expires-in-seconds", type=float, default=1800.0)
    return parser


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "run-{0}-{1}".format(stamp, uuid4().hex[:8])


def _state_payload(
    state: WorkflowState, store: RunStore, scenario: Optional[str] = None
) -> Dict[str, Any]:
    payload = state.to_dict()
    payload["exit_code"] = exit_code_for_state(state.state)
    payload["evidence_directory"] = str(store.run_dir.resolve())
    try:
        policy = dict(store.read_json("policy-snapshot.json"))
    except (OSError, UnicodeError, ValueError, TypeError):
        policy = {}
    if policy.get("mode") == "local":
        payload["mode"] = "local"
        payload["project_id"] = policy.get("project_id")
    elif policy.get("mode") == "external_smoke":
        payload["mode"] = "external_smoke"
        payload["project_id"] = policy.get("project_id")
        try:
            smoke = external_smoke_status(store)
            payload["approval_gate"] = smoke["approval_gate"]
            payload["operator_commands"] = smoke["operator_commands"]
            payload["external_child_execution_count"] = smoke[
                "external_child_execution_count"
            ]
            payload["retry_count"] = smoke["retry_count"]
            payload["response_valid"] = smoke["response_valid"]
            payload["final_verdict"] = smoke["final_verdict"]
            payload["next_action"] = smoke["next_action"]
            payload["manual_handoff"] = smoke["manual_handoff"]
            payload["handoff_status"] = smoke["handoff_status"]
            payload["manual_response_valid"] = smoke[
                "manual_response_valid"
            ]
            payload["automatic_response_valid"] = smoke[
                "automatic_response_valid"
            ]
            payload["manual_handoff_import_count"] = smoke[
                "manual_handoff_import_count"
            ]
            payload["manual_handoff_consumption_count"] = smoke[
                "manual_handoff_consumption_count"
            ]
            payload["manual_handoff_fallback_completed"] = smoke[
                "manual_handoff_fallback_completed"
            ]
            payload["automatic_external_smoke_completed"] = smoke[
                "automatic_external_smoke_completed"
            ]
        except (OSError, UnicodeError, ValueError, KeyError, ExternalSmokeError):
            payload["approval_gate"] = {"status": "UNREADABLE"}
    elif scenario is not None:
        payload["scenario"] = scenario
    if state.state == RunState.WAITING_FOR_HUMAN and state.pending_gate_id:
        try:
            record = store.read_approval_record(state.pending_gate_id)
            if record.get("action") == ApprovalAction.MANUAL_HANDOFF.value:
                payload["pending_handoff"] = HandoffManager(store).describe(
                    state.pending_gate_id
                )
        except (OSError, UnicodeError, ValueError, KeyError):
            payload["pending_handoff"] = {"status": "UNREADABLE"}
    return payload


def _print_json(payload: Mapping[str, Any]) -> None:
    print(json.dumps(dict(payload), indent=2, sort_keys=True))


def _print_error(message: str, run_id: Optional[str] = None) -> int:
    payload: Dict[str, Any] = {
        "error": redact_text(message),
        "exit_code": EXIT_FAILED,
    }
    if run_id is not None:
        payload["run_id"] = run_id
    _print_json(payload)
    return EXIT_FAILED


def _scenario_name(store: RunStore) -> str:
    try:
        policy = dict(store.read_json("policy-snapshot.json"))
    except (OSError, UnicodeError, ValueError, TypeError):
        return "changes_then_approve"
    return str(policy.get("scenario", "changes_then_approve"))


def _is_local_run(store: RunStore) -> bool:
    try:
        policy = dict(store.read_json("policy-snapshot.json"))
    except (OSError, UnicodeError, ValueError, TypeError):
        return False
    return policy.get("mode") == "local"


def _is_external_smoke_run(store: RunStore) -> bool:
    try:
        policy = dict(store.read_json("policy-snapshot.json"))
    except (OSError, UnicodeError, ValueError, TypeError):
        return False
    return policy.get("mode") == "external_smoke"


def _make_loop(store: RunStore, scenario_name: str) -> MockReviewLoop:
    scenario = create_mock_scenario(scenario_name)
    return MockReviewLoop(
        store,
        scenario.implementer,
        scenario.reviewer,
        scenario.check,
    )


def _load_stored_project_config(store: RunStore) -> ProjectConfig:
    config = project_config_from_dict(store.read_json("project-config.json"))
    if config.runs_dir != store.runs_root:
        raise ConfigError("stored runs_dir does not match the selected run root")
    return config


def _make_local_loop(
    store: RunStore,
    config: ProjectConfig,
    *,
    include_config_snapshot: bool = False,
) -> MockReviewLoop:
    implementer = LocalCommandAdapter(
        config.implementer, config.project_root, store
    )
    reviewer = LocalCommandAdapter(config.reviewer, config.project_root, store)
    local_checks = LocalCheckRunner(
        config.project_root,
        store.run_dir,
        config.checks,
        config.policy,
    )
    capture = (
        ChangeCaptureRunner(
            config.project_root, store.run_dir, config.change_capture
        )
        if config.change_capture is not None
        else None
    )
    return MockReviewLoop(
        store,
        implementer,
        reviewer,
        local_checks=local_checks,
        change_capture=capture,
        adapter_summary={
            "implementer": implementer.capability_summary(),
            "reviewer": reviewer.capability_summary(),
        },
        project_config_snapshot=(
            config.to_dict() if include_config_snapshot else None
        ),
    )


def _start(args: argparse.Namespace) -> int:
    run_id = args.run_id or _new_run_id()
    if args.project_config is not None:
        if args.scenario is not None:
            return _print_error(
                "--scenario cannot be combined with --project-config",
                run_id=run_id,
            )
        try:
            config = load_project_config(args.project_config)
        except ConfigError as error:
            return _print_error(str(error), run_id=run_id)
        if args.runs_dir is not None and args.runs_dir.resolve() != config.runs_dir:
            return _print_error(
                "--runs-dir must match project config runs_dir", run_id=run_id
            )
        store = RunStore(config.runs_dir, run_id)
        if store.run_dir.exists() and any(store.run_dir.iterdir()):
            return _print_error("run already exists", run_id=run_id)
        loop = _make_local_loop(
            store, config, include_config_snapshot=True
        )
        policy = dict(config.policy)
        policy.update(
            {
                "max_iterations": config.max_iterations,
                "mode": "local",
                "project_id": config.project_id,
            }
        )
        try:
            state = loop.run(args.task, policy=policy)
        except (OSError, ValueError) as error:
            return _print_error(str(error), run_id=run_id)
        _print_json(_state_payload(state, store))
        return exit_code_for_state(state.state)

    scenario_name = args.scenario or "changes_then_approve"
    runs_dir = args.runs_dir or Path("runs")
    store = RunStore(runs_dir, run_id)
    if store.run_dir.exists() and any(store.run_dir.iterdir()):
        return _print_error("run already exists", run_id=run_id)
    loop = _make_loop(store, scenario_name)
    state = loop.run(
        args.task,
        policy={"max_iterations": 2, "scenario": scenario_name},
    )
    _print_json(_state_payload(state, store, scenario_name))
    return exit_code_for_state(state.state)


def _status(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    try:
        state = store.load_state()
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(_state_payload(state, store, _scenario_name(store)))
    return exit_code_for_state(state.state)


def _resume(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    if _is_external_smoke_run(store):
        if args.approve:
            return _print_error(
                "M3 external smoke requires the exact approve command before resume",
                run_id=args.run_id,
            )
        try:
            current = external_smoke_status(store)
            gate_status = current["approval_gate"]["status"]
            if current["state"] == RunState.WAITING_FOR_HUMAN.value:
                if gate_status == "APPROVED":
                    current = resume_external_smoke(store)
                elif gate_status in ("PENDING", "EXPIRED", "DENIED"):
                    _print_json(current)
                    return EXIT_WAITING_FOR_HUMAN
                else:
                    return _print_error(
                        "external smoke approval cannot be consumed or replayed",
                        run_id=args.run_id,
                    )
            _print_json(current)
            return exit_code_for_state(RunState(current["state"]))
        except (
            OSError,
            UnicodeError,
            ValueError,
            KeyError,
            PermissionError,
            ExternalSmokeError,
            RunConsistencyError,
        ) as error:
            return _print_error(str(error), run_id=args.run_id)
    try:
        if _is_local_run(store):
            loop = _make_local_loop(store, _load_stored_project_config(store))
            scenario_name = None
        else:
            scenario_name = _scenario_name(store)
            loop = _make_loop(store, scenario_name)
    except (OSError, ValueError, ConfigError) as error:
        return _print_error(str(error), run_id=args.run_id)

    state = loop.run("")
    if state.state == RunState.WAITING_FOR_HUMAN and args.approve:
        gate_id = state.pending_gate_id
        if gate_id is None:
            return _print_error(
                "waiting run has no pending gate", run_id=args.run_id
            )
        try:
            gate = ApprovalGate(store)
            approval_record = store.read_approval_record(gate_id)
            if (
                approval_record.get("action")
                == ApprovalAction.MANUAL_HANDOFF.value
            ):
                return _print_error(
                    "manual/capability handoffs require handoff-import; "
                    "M2 does not approve external execution",
                    run_id=args.run_id,
                )
            if approval_record.get("status") == "PENDING":
                gate.approve(gate_id, approved_by=args.approved_by)
            elif approval_record.get("status") != "APPROVED":
                raise ValueError("approval gate has an invalid status")
            gate.resume(state, gate_id)
            approval_step = "human-approval:{0}".format(state.iteration)
            if state.complete_step(
                approval_step,
                {"gate_id": gate_id, "approved_by": args.approved_by},
            ):
                store.save_state(state)
                store.append_event(
                    "step_completed",
                    {
                        "step_id": approval_step,
                        "state": state.state.value,
                        "iteration": state.iteration,
                    },
                )
            state = loop.run("")
        except (OSError, ValueError, PermissionError) as error:
            return _print_error(str(error), run_id=args.run_id)

    _print_json(_state_payload(state, store, scenario_name))
    return exit_code_for_state(state.state)


def _list_runs(args: argparse.Namespace) -> int:
    runs_dir = Path(args.runs_dir).resolve()
    result = []
    if runs_dir.is_dir():
        for state_path in sorted(runs_dir.glob("*/state.json")):
            run_id = state_path.parent.name
            try:
                state = RunStore(runs_dir, run_id).load_state()
                result.append(
                    {
                        "run_id": state.run_id,
                        "state": state.state.value,
                        "iteration": state.iteration,
                        "updated_at": state.updated_at,
                    }
                )
            except (OSError, UnicodeError, ValueError, KeyError):
                result.append({"run_id": run_id, "state": "CORRUPT"})
    _print_json({"runs": result})
    return EXIT_APPROVED


def _summary(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    summary_path = store.run_dir / "final-summary.md"
    if not summary_path.is_file():
        return _print_error("final summary not found", run_id=args.run_id)
    try:
        state = store.load_state()
        print(summary_path.read_text(encoding="utf-8"), end="")
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        return _print_error(str(error), run_id=args.run_id)
    return exit_code_for_state(state.state)


def _handoff_export(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    is_local = _is_local_run(store)
    is_external_smoke = _is_external_smoke_run(store)
    if not is_local and not is_external_smoke:
        return _print_error(
            "handoff-export requires an M2 local or M3 external smoke run",
            run_id=args.run_id,
        )
    try:
        if is_local:
            loop = _make_local_loop(store, _load_stored_project_config(store))
            state = loop.run("")
        else:
            state = store.validate_consistency()
        if state.state != RunState.WAITING_FOR_HUMAN or not state.pending_gate_id:
            return _print_error(
                "run has no pending manual handoff", run_id=args.run_id
            )
        record = store.read_approval_record(state.pending_gate_id)
        if record.get("action") != ApprovalAction.MANUAL_HANDOFF.value:
            return _print_error(
                "pending gate is not a manual handoff", run_id=args.run_id
            )
        payload = _state_payload(state, store)
        payload["handoff_export"] = HandoffManager(store).describe(
            state.pending_gate_id
        )
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(payload)
    return exit_code_for_state(state.state)


def _handoff_import(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    try:
        policy = dict(store.read_json("policy-snapshot.json"))
        mode = policy.get("mode")
        if mode == "local":
            config = _load_stored_project_config(store)
        elif mode == "external_smoke":
            config = None
        else:
            raise HandoffError(
                "stored run mode cannot complete a pending manual handoff"
            )
        state = store.validate_consistency()
        imported = HandoffManager(store).import_response(
            state, args.response
        )
        if mode == "local":
            if config is None:
                raise HandoffError("stored local project config is missing")
            loop = _make_local_loop(store, config)
            state = loop.run("")
        else:
            complete_external_smoke_handoff(store, state, imported)
            state = store.validate_consistency()
        payload = _state_payload(state, store)
        payload["handoff_import"] = imported
        payload["imported_result"] = imported["result"]
        payload["handoff_status"] = imported["handoff_status"]
        payload["manual_handoff_import_count"] = imported[
            "manual_handoff_import_count"
        ]
        payload["manual_handoff_consumption_count"] = imported[
            "manual_handoff_consumption_count"
        ]
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        HandoffError,
        ExternalSmokeError,
        RunConsistencyError,
    ) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(payload)
    return exit_code_for_state(state.state)


def _approvals(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    try:
        gates = BoundApprovalGate(store).list_requests()
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(
        {
            "run_id": args.run_id,
            "approvals": gates,
            "external_child_execution_count": (
                external_smoke_status(store)["external_child_execution_count"]
                if _is_external_smoke_run(store)
                else 0
            ),
        }
    )
    return EXIT_APPROVED


def _approve(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    try:
        state = store.validate_consistency()
        if state.state != RunState.WAITING_FOR_HUMAN:
            raise ValueError("run is not waiting for human approval")
        if state.pending_gate_id != args.gate_id:
            raise ValueError("gate_id does not match the run's pending gate")
        gate = BoundApprovalGate(store)
        gate.approve(
            args.gate_id,
            digest=args.digest,
            role=args.role,
            iteration=args.iteration,
            capabilities=args.capability,
            acknowledged=args.acknowledge,
        )
        if _is_external_smoke_run(store):
            refresh_external_smoke_summary(store)
            payload = external_smoke_status(store)
        else:
            payload = {
                "run_id": args.run_id,
                "state": state.state.value,
                "approval_gate": gate.describe(args.gate_id),
                "external_child_execution_count": 0,
            }
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        PermissionError,
        RunConsistencyError,
        ExternalSmokeError,
    ) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(payload)
    return EXIT_APPROVED


def _deny(args: argparse.Namespace) -> int:
    store = RunStore(args.runs_dir, args.run_id)
    if not store.initialized:
        return _print_error("run not found", run_id=args.run_id)
    try:
        state = store.validate_consistency()
        if state.state != RunState.WAITING_FOR_HUMAN:
            raise ValueError("run is not waiting for human approval")
        if state.pending_gate_id != args.gate_id:
            raise ValueError("gate_id does not match the run's pending gate")
        gate = BoundApprovalGate(store)
        gate.deny(args.gate_id, reason=args.reason)
        if _is_external_smoke_run(store):
            refresh_external_smoke_summary(store)
            payload = external_smoke_status(store)
        else:
            payload = {
                "run_id": args.run_id,
                "state": state.state.value,
                "approval_gate": gate.describe(args.gate_id),
                "external_child_execution_count": 0,
            }
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        PermissionError,
        RunConsistencyError,
        ExternalSmokeError,
    ) as error:
        return _print_error(str(error), run_id=args.run_id)
    _print_json(payload)
    return EXIT_APPROVED


def _smoke_prepare(args: argparse.Namespace) -> int:
    run_id = args.run_id or _new_run_id()
    try:
        discovery = discover_local_model_clis()
        if discovery.get("selected_profile") is None:
            _print_json(
                {
                    "run_id": run_id,
                    "state": "UNSUPPORTED",
                    "capability_discovery": discovery,
                    "selected_adapter_profile": "manual_handoff",
                    "external_child_execution_count": 0,
                    "retry_count": 0,
                    "final_verdict": "MVP_M3_CLI_DISCOVERY_UNSUPPORTED",
                }
            )
            return EXIT_FAILED
        payload = prepare_external_smoke(
            runs_dir=args.runs_dir,
            run_id=run_id,
            protected_project_root=args.project_root,
            discovery=discovery,
            expires_in_seconds=args.expires_in_seconds,
        )
        payload["capability_discovery"] = {
            "candidates": discovery["candidates"],
            "selected_cli": discovery["selected_cli"],
            "model_execution_count": discovery["model_execution_count"],
            "login_command_count": discovery["login_command_count"],
            "sensitive_input_count": discovery["sensitive_input_count"],
        }
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        PermissionError,
        ExternalSmokeError,
    ) as error:
        return _print_error(str(error), run_id=run_id)
    _print_json(payload)
    return EXIT_WAITING_FOR_HUMAN


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in ("start", "mock-run"):
        return _start(args)
    if args.command == "status":
        return _status(args)
    if args.command == "resume":
        return _resume(args)
    if args.command in ("list", "list-runs"):
        return _list_runs(args)
    if args.command in ("summary", "final-summary"):
        return _summary(args)
    if args.command == "handoff-export":
        return _handoff_export(args)
    if args.command == "handoff-import":
        return _handoff_import(args)
    if args.command == "approvals":
        return _approvals(args)
    if args.command == "approve":
        return _approve(args)
    if args.command == "deny":
        return _deny(args)
    if args.command == "smoke-prepare":
        return _smoke_prepare(args)
    raise AssertionError("unhandled command: {0}".format(args.command))


if __name__ == "__main__":
    raise SystemExit(main())
