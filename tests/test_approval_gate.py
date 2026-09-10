from pathlib import Path
import tempfile
import unittest

from review_loop.approval_gate import ApprovalAction, ApprovalGate
from review_loop.run_store import RunStore
from review_loop.state_machine import RunState, WorkflowState


class ApprovalGateTests(unittest.TestCase):
    def _active_run(self, temporary: str):
        store = RunStore(Path(temporary) / "runs", "approval-run")
        state = WorkflowState(run_id="approval-run")
        store.initialize("task", state)
        state.transition(RunState.PRECHECK)
        state.start_implementation()
        state.complete_step("implement:1", {"summary": "already done"})
        store.save_state(state)
        return store, state

    def test_risky_action_waits_for_human_then_resumes_same_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, state = self._active_run(temporary)
            gate = ApprovalGate(store)

            decision = gate.request(
                ApprovalAction.PACKAGE_INSTALL,
                state,
                details={"package": "example", "api_key": "gate-secret"},
                gate_id="gate-package-001",
            )

            self.assertFalse(decision.allowed)
            self.assertEqual(state.state, RunState.WAITING_FOR_HUMAN)
            self.assertTrue(state.step_completed("implement:1"))
            record = store.read_approval_record("gate-package-001")
            self.assertEqual(record["status"], "PENDING")
            self.assertNotIn(
                "gate-secret",
                (store.run_dir / "approvals" / "gate-package-001.json").read_text(
                    encoding="utf-8"
                ),
            )

            with self.assertRaises(PermissionError):
                gate.resume(state, "gate-package-001")

            gate.approve("gate-package-001", approved_by="operator")
            resumed = gate.resume(state, "gate-package-001")

            self.assertTrue(resumed.allowed)
            self.assertEqual(state.state, RunState.IMPLEMENTING)
            self.assertTrue(state.step_completed("implement:1"))
            self.assertIsNone(state.pending_gate_id)

    def test_all_declared_boundaries_require_approval(self) -> None:
        for action in ApprovalAction:
            with self.subTest(action=action.value):
                self.assertTrue(ApprovalGate.requires_approval(action))

    def test_non_risky_read_is_allowed_without_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, state = self._active_run(temporary)
            gate = ApprovalGate(store)

            decision = gate.request("read_source", state)

            self.assertTrue(decision.allowed)
            self.assertEqual(state.state, RunState.IMPLEMENTING)
            self.assertEqual(list((store.run_dir / "approvals").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
