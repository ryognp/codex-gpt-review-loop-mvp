import json
from pathlib import Path
import sys
import tempfile
import unittest

from review_loop.command_runner import CommandResult, CommandRunner
from review_loop.run_store import REDACTED, RunStore
from review_loop.state_machine import RunState, WorkflowState


class RunStoreTests(unittest.TestCase):
    def test_state_is_replaced_atomically_without_leftover_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "atomic-state")
            state = WorkflowState(run_id="atomic-state")
            store.initialize("task", state)
            state.transition(RunState.PRECHECK)

            store.save_state(state)

            loaded = store.load_state()
            self.assertEqual(loaded.state, RunState.PRECHECK)
            leftovers = list(store.run_dir.glob(".state.json.*.tmp"))
            self.assertEqual(leftovers, [])

    def test_events_are_appended_as_independent_json_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "append-events")
            store.initialize("task", WorkflowState(run_id="append-events"))
            initial_size = store.events_path.stat().st_size

            store.append_event("first", {"number": 1})
            size_after_first = store.events_path.stat().st_size
            store.append_event("second", {"number": 2})

            self.assertGreater(size_after_first, initial_size)
            self.assertGreater(store.events_path.stat().st_size, size_after_first)
            events = store.read_events()
            self.assertEqual([item["event"] for item in events[-2:]], ["first", "second"])

    def test_secret_values_are_absent_from_all_persisted_records(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "redacted-run")
            state = WorkflowState(run_id="redacted-run")
            store.initialize(
                "task includes api_key=task-secret",
                state,
                policy={"api_key": "policy-secret", "network": "deny"},
            )
            state.complete_step(
                "sensitive-result",
                {"access_token": "state-secret", "safe": "visible"},
            )
            store.save_state(state)
            store.append_event(
                "sensitive",
                {
                    "password": "event-secret",
                    "message": "Authorization: Bearer bearer-secret",
                },
            )
            result = CommandResult(
                command=("tool", "--token", "command-secret"),
                cwd=str(store.run_dir),
                exit_code=0,
                timed_out=False,
                duration=0.01,
                stdout_path="stdout.log",
                stderr_path="stderr.log",
            )
            store.record_command_result(1, result)

            persisted = "\n".join(
                path.read_text(encoding="utf-8")
                for path in store.run_dir.rglob("*")
                if path.is_file()
            )
            for secret in (
                "task-secret",
                "policy-secret",
                "state-secret",
                "event-secret",
                "bearer-secret",
                "command-secret",
            ):
                self.assertNotIn(secret, persisted)
            self.assertIn(REDACTED, persisted)
            self.assertIn("visible", persisted)

    def test_command_result_contract_is_stored_with_required_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = RunStore(Path(temporary) / "runs", "command-contract")
            store.initialize("task", WorkflowState(run_id="command-contract"))
            result = CommandResult(
                command=("python3", "-V"),
                cwd=str(store.run_dir),
                exit_code=0,
                timed_out=False,
                duration=0.25,
                stdout_path="stdout.log",
                stderr_path="stderr.log",
            )

            store.record_command_result(1, result)
            stored = store.read_json("iteration-001/checks.json")["commands"][0]

            self.assertEqual(
                set(stored),
                {
                    "command",
                    "cwd",
                    "exit_code",
                    "timed_out",
                    "duration",
                    "stdout_path",
                    "stderr_path",
                },
            )

    def test_command_runner_redacts_logs_and_never_uses_a_shell(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            project.mkdir()
            output = project / "run-output"
            runner = CommandRunner(project)

            result = runner.run(
                [
                    sys.executable,
                    "-c",
                    "print('token=runner-secret')",
                ],
                cwd=project,
                output_dir=output,
                timeout=10,
                secret_values=("runner-secret",),
            )

            self.assertEqual(result.exit_code, 0)
            self.assertFalse(result.timed_out)
            self.assertGreaterEqual(result.duration, 0)
            self.assertNotIn("runner-secret", " ".join(result.command))
            self.assertNotIn(
                "runner-secret",
                Path(result.stdout_path).read_text(encoding="utf-8"),
            )
            self.assertIn(
                REDACTED, Path(result.stdout_path).read_text(encoding="utf-8")
            )

    def test_json_examples_and_schemas_are_well_formed(self) -> None:
        root = Path(__file__).resolve().parents[1]
        paths = list((root / "schemas").glob("*.json")) + list(
            (root / "config").glob("*.json")
        )
        self.assertEqual(len(paths), 5)
        for path in paths:
            with self.subTest(path=path.name):
                self.assertIsInstance(
                    json.loads(path.read_text(encoding="utf-8")), dict
                )


if __name__ == "__main__":
    unittest.main()
