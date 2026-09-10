from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review_loop.adapters.mock_implementer import MockImplementer
from review_loop.adapters.mock_reviewer import MockReviewer
from review_loop.approval_gate import ApprovalGate
from review_loop.cli import (
    EXIT_APPROVED,
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_WAITING_FOR_HUMAN,
    MockReviewLoop,
    exit_code_for_state,
    main,
)
from review_loop.context_bundle import build_context_bundle
from review_loop.run_store import REDACTED, RunStore
from review_loop.scenarios import SCENARIO_NAMES, create_mock_scenario
from review_loop.state_machine import RunState, WorkflowState


class OperatorFlowTests(unittest.TestCase):
    def _invoke_json(self, arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = main(arguments)
        return exit_code, json.loads(output.getvalue())

    def test_all_six_cli_scenarios_have_state_aligned_exit_codes(self) -> None:
        expected = {
            "immediate_approve": (RunState.APPROVED, EXIT_APPROVED),
            "changes_then_approve": (RunState.APPROVED, EXIT_APPROVED),
            "check_failure": (RunState.FAILED, EXIT_FAILED),
            "implementer_failure": (RunState.FAILED, EXIT_FAILED),
            "reviewer_failure": (RunState.FAILED, EXIT_FAILED),
            "human_approval_required": (
                RunState.WAITING_FOR_HUMAN,
                EXIT_WAITING_FOR_HUMAN,
            ),
        }
        self.assertEqual(set(SCENARIO_NAMES), set(expected))
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = str(Path(temporary) / "runs")
            for scenario, (state, wanted_exit) in expected.items():
                with self.subTest(scenario=scenario):
                    exit_code, payload = self._invoke_json(
                        [
                            "start",
                            "--runs-dir",
                            runs_dir,
                            "--run-id",
                            scenario,
                            "--task",
                            "exercise {0}".format(scenario),
                            "--scenario",
                            scenario,
                        ]
                    )
                    self.assertEqual(exit_code, wanted_exit)
                    self.assertEqual(payload["exit_code"], wanted_exit)
                    self.assertEqual(payload["state"], state.value)
                    stored = RunStore(Path(runs_dir), scenario)
                    self.assertEqual(
                        stored.validate_consistency().state, state
                    )

    def test_changes_then_approve_writes_only_bounded_iteration_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = Path(temporary) / "runs"
            exit_code, payload = self._invoke_json(
                [
                    "start",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "bounded-evidence",
                    "--task",
                    "make one correction",
                    "--scenario",
                    "changes_then_approve",
                ]
            )

            self.assertEqual(exit_code, EXIT_APPROVED)
            self.assertEqual(payload["iteration"], 2)
            run_dir = runs_dir / "bounded-evidence"
            self.assertFalse((run_dir / "baseline.json").exists())
            for iteration in (1, 2):
                names = {
                    path.name
                    for path in (run_dir / "iteration-{0:03d}".format(iteration)).iterdir()
                }
                self.assertEqual(
                    names,
                    {"change-summary.json", "checks.json", "review.json"},
                )

    def test_failures_are_fail_closed_at_the_originating_component(self) -> None:
        expected_artifact = {
            "implementer_failure": "change-summary.json",
            "reviewer_failure": "review.json",
        }
        with tempfile.TemporaryDirectory() as temporary:
            for scenario_name, artifact in expected_artifact.items():
                with self.subTest(scenario=scenario_name):
                    scenario = create_mock_scenario(scenario_name)
                    store = RunStore(
                        Path(temporary) / scenario_name / "runs", scenario_name
                    )
                    state = MockReviewLoop(
                        store,
                        scenario.implementer,
                        scenario.reviewer,
                        scenario.check,
                    ).run(
                        "fail deterministically",
                        policy={
                            "max_iterations": 2,
                            "scenario": scenario_name,
                        },
                    )

                    self.assertEqual(state.state, RunState.FAILED)
                    result = store.read_json(
                        Path("iteration-001") / artifact
                    )
                    self.assertEqual(result["status"], "FAILED")
                    self.assertEqual(state.iteration, 1)

    def test_check_failure_never_calls_the_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            scenario = create_mock_scenario("check_failure")
            store = RunStore(Path(temporary) / "runs", "check-failure")

            state = MockReviewLoop(
                store,
                scenario.implementer,
                scenario.reviewer,
                scenario.check,
            ).run(
                "fail checks",
                policy={"max_iterations": 2, "scenario": "check_failure"},
            )

            self.assertEqual(state.state, RunState.FAILED)
            self.assertEqual(scenario.reviewer.calls, 0)
            self.assertFalse(
                (store.run_dir / "iteration-001" / "review.json").exists()
            )

    def test_human_wait_resumes_in_a_new_process_without_replay(self) -> None:
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = Path(temporary) / "runs"
            exit_code, waiting = self._invoke_json(
                [
                    "start",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "human-resume",
                    "--task",
                    "pause for an operator",
                    "--scenario",
                    "human_approval_required",
                ]
            )
            self.assertEqual(exit_code, EXIT_WAITING_FOR_HUMAN)
            self.assertEqual(waiting["state"], "WAITING_FOR_HUMAN")
            store = RunStore(runs_dir, "human-resume")
            original_events = store.events_path.read_bytes()

            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(root / "src")
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "review_loop.cli",
                    "resume",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "human-resume",
                    "--approve",
                    "--approved-by",
                    "test-operator",
                ],
                cwd=str(root),
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )

            self.assertEqual(completed.returncode, EXIT_APPROVED, completed.stderr)
            resumed = json.loads(completed.stdout)
            self.assertEqual(resumed["run_id"], "human-resume")
            self.assertEqual(resumed["state"], "APPROVED")
            self.assertEqual(resumed["iteration"], 1)
            self.assertTrue(store.events_path.read_bytes().startswith(original_events))
            completed_steps = [
                event["data"]["step_id"]
                for event in store.read_events()
                if event["event"] == "step_completed"
            ]
            self.assertEqual(completed_steps.count("implement:1"), 1)
            self.assertEqual(completed_steps.count("review:1"), 1)

    def test_resume_recovers_after_gate_resume_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = Path(temporary) / "runs"
            store = RunStore(runs_dir, "gate-checkpoint")
            scenario = create_mock_scenario("human_approval_required")
            waiting = MockReviewLoop(
                store,
                scenario.implementer,
                scenario.reviewer,
                scenario.check,
            ).run(
                "recover an approved gate",
                policy={
                    "max_iterations": 2,
                    "scenario": "human_approval_required",
                },
            )
            gate_id = waiting.pending_gate_id
            self.assertIsNotNone(gate_id)
            gate = ApprovalGate(store)
            gate.approve(gate_id or "", approved_by="operator")
            gate.resume(waiting, gate_id or "")

            exit_code, resumed = self._invoke_json(
                [
                    "resume",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "gate-checkpoint",
                ]
            )

            self.assertEqual(exit_code, EXIT_APPROVED)
            self.assertEqual(resumed["state"], "APPROVED")
            self.assertEqual(resumed["iteration"], 1)

    def test_fresh_objects_resume_after_review_without_repeating_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "fresh-objects")
            first = create_mock_scenario("changes_then_approve")
            paused = MockReviewLoop(
                store, first.implementer, first.reviewer, first.check
            ).run(
                "resume a correction",
                policy={
                    "max_iterations": 2,
                    "scenario": "changes_then_approve",
                },
                pause_after_step="review:1",
            )
            self.assertEqual(paused.state, RunState.REVIEWING)
            self.assertEqual(first.reviewer.call_iterations, [1])

            fresh = create_mock_scenario("changes_then_approve")
            resumed = MockReviewLoop(
                store, fresh.implementer, fresh.reviewer, fresh.check
            ).run("ignored replacement task")

            self.assertEqual(resumed.state, RunState.APPROVED)
            self.assertEqual(resumed.iteration, 2)
            self.assertEqual(fresh.implementer.call_iterations, [2])
            self.assertEqual(fresh.reviewer.call_iterations, [2])
            self.assertFalse((store.run_dir / "iteration-003").exists())

    def test_cli_resumes_an_active_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = Path(temporary) / "runs"
            store = RunStore(runs_dir, "active-checkpoint")
            scenario = create_mock_scenario("changes_then_approve")
            paused = MockReviewLoop(
                store,
                scenario.implementer,
                scenario.reviewer,
                scenario.check,
            ).run(
                "resume through the CLI",
                policy={
                    "max_iterations": 2,
                    "scenario": "changes_then_approve",
                },
                pause_after_step="implement:1",
            )
            self.assertEqual(paused.state, RunState.IMPLEMENTING)

            exit_code, resumed = self._invoke_json(
                [
                    "resume",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "active-checkpoint",
                ]
            )

            self.assertEqual(exit_code, EXIT_APPROVED)
            self.assertEqual(resumed["state"], "APPROVED")
            completed_steps = [
                event["data"]["step_id"]
                for event in store.read_events()
                if event["event"] == "step_completed"
            ]
            self.assertEqual(completed_steps.count("implement:1"), 1)
            self.assertFalse((store.run_dir / "iteration-003").exists())

    def test_each_review_receives_a_fresh_bounded_context(self) -> None:
        class CapturingReviewer(MockReviewer):
            def __init__(self):
                super().__init__()
                self.contexts = []

            def review_bundle(self, context_bundle):
                self.contexts.append(context_bundle)
                return super().review_bundle(context_bundle)

        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "captured-context")
            reviewer = CapturingReviewer()
            state = MockReviewLoop(
                store, MockImplementer(), reviewer
            ).run(
                "capture bounded context",
                policy={"max_iterations": 2, "network": "deny"},
            )

            self.assertEqual(state.state, RunState.APPROVED)
            self.assertEqual(len(reviewer.contexts), 2)
            self.assertEqual(
                reviewer.contexts[0]["unresolved_blocking_findings"], []
            )
            self.assertEqual(
                [
                    item["id"]
                    for item in reviewer.contexts[1][
                        "unresolved_blocking_findings"
                    ]
                ],
                ["R-001"],
            )
            for context in reviewer.contexts:
                self.assertNotIn(
                    "step_results", context["run_state_summary"]
                )

    def test_state_event_contradiction_stops_failed_without_adapter_replay(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "contradiction")
            first_implementer = MockImplementer()
            first_reviewer = MockReviewer()
            MockReviewLoop(store, first_implementer, first_reviewer).run(
                "detect tampering", pause_after_step="implement:1"
            )
            tampered = store.read_json("state.json")
            tampered["completed_steps"].append("not-in-events")
            store.state_path.write_text(
                json.dumps(tampered), encoding="utf-8"
            )

            fresh_implementer = MockImplementer()
            fresh_reviewer = MockReviewer()
            state = MockReviewLoop(
                store, fresh_implementer, fresh_reviewer
            ).run("do not use this task")

            self.assertEqual(state.state, RunState.FAILED)
            self.assertEqual(fresh_implementer.calls, 0)
            self.assertEqual(fresh_reviewer.calls, 0)
            self.assertEqual(store.load_state().state, RunState.FAILED)
            self.assertEqual(store.read_events()[-1]["event"], "integrity_failure")

    def test_context_bundle_excludes_history_resolved_and_nonblocking_findings(self) -> None:
        state = WorkflowState(run_id="context", iteration=2)
        state.completed_steps.extend(["implement:1", "review:1"])
        previous_review = {
            "conversation_history": "must-not-leak",
            "all_iterations": ["old body"],
            "findings": [
                {"id": "R-1", "severity": "HIGH", "title": "open"},
                {"id": "R-2", "severity": "LOW", "title": "minor"},
                {
                    "id": "R-3",
                    "severity": "BLOCKER",
                    "title": "fixed",
                    "status": "RESOLVED",
                },
            ],
        }

        bundle = build_context_bundle(
            original_task="current task",
            policy_snapshot={"network": "deny"},
            current_change_summary={"summary": "current delta"},
            current_checks_summary={"passed": True},
            previous_review=previous_review,
            run_state=state,
        )

        self.assertEqual(
            set(bundle),
            {
                "original_task",
                "policy_snapshot",
                "current_change_summary",
                "current_checks_summary",
                "unresolved_blocking_findings",
                "run_state_summary",
            },
        )
        self.assertEqual(
            [item["id"] for item in bundle["unresolved_blocking_findings"]],
            ["R-1"],
        )
        encoded = json.dumps(bundle)
        self.assertNotIn("must-not-leak", encoded)
        self.assertNotIn("old body", encoded)
        self.assertNotIn("step_results", bundle["run_state_summary"])

    def test_final_summary_is_sufficient_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = Path(temporary) / "runs"
            secret = "operator-secret-value"
            exit_code, _ = self._invoke_json(
                [
                    "start",
                    "--runs-dir",
                    str(runs_dir),
                    "--run-id",
                    "summary-run",
                    "--task",
                    "update docs with api_key={0}".format(secret),
                    "--scenario",
                    "immediate_approve",
                ]
            )
            self.assertEqual(exit_code, EXIT_APPROVED)
            summary = (
                runs_dir / "summary-run" / "final-summary.md"
            ).read_text(encoding="utf-8")
            for label in (
                "Run ID",
                "Task",
                "Final state",
                "Iterations consumed",
                "Checks summary",
                "Unresolved blocking findings",
                "Human action required",
                "Evidence directory",
            ):
                self.assertIn(label, summary)
            self.assertNotIn(secret, summary)
            self.assertIn(REDACTED, summary)

    def test_list_status_and_summary_commands_are_operator_facing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runs_dir = str(Path(temporary) / "runs")
            self._invoke_json(
                [
                    "start",
                    "--runs-dir",
                    runs_dir,
                    "--run-id",
                    "operator-view",
                    "--task",
                    "show operator views",
                    "--scenario",
                    "immediate_approve",
                ]
            )

            status_code, status = self._invoke_json(
                [
                    "status",
                    "--runs-dir",
                    runs_dir,
                    "--run-id",
                    "operator-view",
                ]
            )
            list_code, listing = self._invoke_json(
                ["list", "--runs-dir", runs_dir]
            )
            summary_output = io.StringIO()
            with redirect_stdout(summary_output):
                summary_code = main(
                    [
                        "summary",
                        "--runs-dir",
                        runs_dir,
                        "--run-id",
                        "operator-view",
                    ]
                )

            self.assertEqual(status_code, EXIT_APPROVED)
            self.assertEqual(status["state"], "APPROVED")
            self.assertEqual(list_code, EXIT_APPROVED)
            self.assertEqual(listing["runs"][0]["run_id"], "operator-view")
            self.assertEqual(summary_code, EXIT_APPROVED)
            self.assertIn("# Review loop final summary", summary_output.getvalue())

    def test_exit_mapping_covers_terminal_waiting_and_interrupted_states(self) -> None:
        self.assertEqual(exit_code_for_state(RunState.APPROVED), EXIT_APPROVED)
        self.assertEqual(exit_code_for_state(RunState.FAILED), EXIT_FAILED)
        self.assertEqual(
            exit_code_for_state(RunState.WAITING_FOR_HUMAN),
            EXIT_WAITING_FOR_HUMAN,
        )
        self.assertEqual(exit_code_for_state(RunState.BLOCKED), EXIT_BLOCKED)
        self.assertEqual(
            exit_code_for_state(RunState.IMPLEMENTING), EXIT_INTERRUPTED
        )


if __name__ == "__main__":
    unittest.main()
