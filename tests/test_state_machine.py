from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from review_loop.adapters.base import ReviewResult
from review_loop.adapters.mock_implementer import MockImplementer
from review_loop.adapters.mock_reviewer import MockReviewer
from review_loop.cli import MockReviewLoop, main
from review_loop.run_store import RunStore
from review_loop.state_machine import (
    InvalidTransition,
    ReviewVerdict,
    RunState,
    WorkflowState,
)


def review(verdict: ReviewVerdict, summary: str) -> ReviewResult:
    return ReviewResult(verdict=verdict, summary=summary)


class WorkflowStateTests(unittest.TestCase):
    def test_required_transition_path_with_one_fix(self) -> None:
        state = WorkflowState(run_id="transition-path")
        observed = [state.state]

        state.transition(RunState.PRECHECK)
        observed.append(state.state)
        state.start_implementation()
        observed.append(state.state)
        state.transition(RunState.TESTING)
        observed.append(state.state)
        state.transition(RunState.REVIEWING)
        observed.append(state.state)
        state.apply_review(ReviewVerdict.CHANGES_REQUIRED)
        observed.append(state.state)
        state.transition(RunState.TESTING)
        observed.append(state.state)
        state.transition(RunState.REVIEWING)
        observed.append(state.state)
        state.apply_review(ReviewVerdict.APPROVE)
        observed.append(state.state)

        self.assertEqual(
            observed,
            [
                RunState.CREATED,
                RunState.PRECHECK,
                RunState.IMPLEMENTING,
                RunState.TESTING,
                RunState.REVIEWING,
                RunState.FIXING,
                RunState.TESTING,
                RunState.REVIEWING,
                RunState.APPROVED,
            ],
        )
        self.assertEqual(state.iteration, 2)

    def test_iteration_budget_blocks_a_third_attempt(self) -> None:
        state = WorkflowState(run_id="bounded-iterations")
        state.transition(RunState.PRECHECK)
        state.start_implementation()
        state.transition(RunState.TESTING)
        state.transition(RunState.REVIEWING)
        state.apply_review(ReviewVerdict.CHANGES_REQUIRED)
        state.transition(RunState.TESTING)
        state.transition(RunState.REVIEWING)

        state.apply_review(ReviewVerdict.CHANGES_REQUIRED)

        self.assertEqual(state.state, RunState.BLOCKED)
        self.assertEqual(state.iteration, 2)
        self.assertIn("iteration budget 2", state.blocked_reason or "")
        with self.assertRaises(InvalidTransition):
            state.transition(RunState.FIXING)

    def test_human_wait_remembers_and_restores_active_state(self) -> None:
        state = WorkflowState(run_id="human-wait")
        state.transition(RunState.PRECHECK)
        state.start_implementation()
        state.complete_step("implement:1", {"summary": "already complete"})

        state.request_human("gate-001")

        self.assertEqual(state.state, RunState.WAITING_FOR_HUMAN)
        self.assertEqual(state.resume_state, RunState.IMPLEMENTING)
        self.assertTrue(state.step_completed("implement:1"))

        state.resume_after_approval("gate-001")

        self.assertEqual(state.state, RunState.IMPLEMENTING)
        self.assertTrue(state.step_completed("implement:1"))

    def test_waiting_state_requires_the_human_gate_method(self) -> None:
        state = WorkflowState(run_id="guarded-wait")

        with self.assertRaises(InvalidTransition):
            state.transition(RunState.WAITING_FOR_HUMAN)

        self.assertEqual(state.state, RunState.CREATED)


class MockEndToEndTests(unittest.TestCase):
    def test_mock_loop_runs_one_correction_and_approves(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "mock-e2e")
            implementer = MockImplementer()
            reviewer = MockReviewer()

            state = MockReviewLoop(store, implementer, reviewer).run(
                "perform a deterministic mock change"
            )

            self.assertEqual(state.state, RunState.APPROVED)
            self.assertEqual(state.iteration, 2)
            self.assertEqual(implementer.calls, 2)
            self.assertEqual(reviewer.calls, 2)
            transitions = [
                event["data"]["to"]
                for event in store.read_events()
                if event["event"] == "state_transition"
            ]
            self.assertEqual(
                transitions,
                [
                    "PRECHECK",
                    "IMPLEMENTING",
                    "TESTING",
                    "REVIEWING",
                    "FIXING",
                    "TESTING",
                    "REVIEWING",
                    "APPROVED",
                ],
            )
            self.assertTrue((store.run_dir / "final-summary.md").is_file())
            self.assertTrue(
                (store.run_dir / "iteration-002" / "review.json").is_file()
            )

    def test_module_cli_runs_mock_flow_and_reports_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = str(Path(temporary) / "runs")
            output = io.StringIO()
            with redirect_stdout(output):
                exit_code = main(
                    [
                        "mock-run",
                        "--runs-dir",
                        runs_dir,
                        "--run-id",
                        "cli-run",
                        "--task",
                        "exercise the mock CLI",
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual(json.loads(output.getvalue())["state"], "APPROVED")

            output = io.StringIO()
            with redirect_stdout(output):
                status_code = main(
                    [
                        "status",
                        "--runs-dir",
                        runs_dir,
                        "--run-id",
                        "cli-run",
                    ]
                )

            self.assertEqual(status_code, 0)
            self.assertEqual(json.loads(output.getvalue())["state"], "APPROVED")

    def test_resume_does_not_repeat_a_completed_implementer_step(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "resume-run")
            implementer = MockImplementer()
            reviewer = MockReviewer(
                responses=(review(ReviewVerdict.APPROVE, "done"),)
            )
            loop = MockReviewLoop(store, implementer, reviewer)

            paused = loop.run(
                "resume safely", pause_after_step="implement:1"
            )
            self.assertEqual(paused.state, RunState.IMPLEMENTING)
            self.assertEqual(implementer.calls, 1)

            resumed = MockReviewLoop(store, implementer, reviewer).run(
                "resume safely"
            )

            self.assertEqual(resumed.state, RunState.APPROVED)
            self.assertEqual(implementer.calls, 1)
            completed_events = [
                event
                for event in store.read_events()
                if event["event"] == "step_completed"
                and event["data"]["step_id"] == "implement:1"
            ]
            self.assertEqual(len(completed_events), 1)

    def test_mock_loop_never_runs_more_than_two_implementations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "blocked-e2e")
            implementer = MockImplementer()
            reviewer = MockReviewer(
                responses=(
                    review(ReviewVerdict.CHANGES_REQUIRED, "first correction"),
                    review(ReviewVerdict.CHANGES_REQUIRED, "still blocked"),
                )
            )

            state = MockReviewLoop(store, implementer, reviewer).run("bounded")

            self.assertEqual(state.state, RunState.BLOCKED)
            self.assertEqual(state.iteration, 2)
            self.assertEqual(implementer.calls, 2)
            self.assertEqual(reviewer.calls, 2)


if __name__ == "__main__":
    unittest.main()
