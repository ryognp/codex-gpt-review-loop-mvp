from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from review_loop.adapters.local_command import (
    AdapterError,
    LocalCommandAdapter,
    parse_implementation_response,
)
from review_loop.cli import (
    EXIT_APPROVED,
    EXIT_FAILED,
    EXIT_WAITING_FOR_HUMAN,
    MockReviewLoop,
    main,
)
from review_loop.context_bundle import build_context_bundle
from review_loop.local_execution import ChangeCaptureRunner, LocalCheckRunner
from review_loop.project_config import (
    ConfigError,
    load_project_config,
    project_config_from_dict,
)
from review_loop.run_store import REDACTED, RunStore
from review_loop.state_machine import RunState, WorkflowState


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "tests" / "fixtures" / "local_fixture.py").resolve()


def command_adapter(
    role,
    *,
    behavior="success",
    review_mode="approve",
    counter_name=None,
    capabilities=None,
    requires_approval=False,
    timeout=5,
):
    argv = [
        sys.executable,
        "-B",
        str(FIXTURE),
        "adapter",
        "--role",
        role,
        "--request",
        "{request_path}",
        "--response",
        "{response_path}",
        "--behavior",
        behavior,
        "--review-mode",
        review_mode,
    ]
    if counter_name:
        argv.extend(["--counter-name", counter_name])
    return {
        "adapter": "command",
        "adapter_id": "fixture-{0}".format(role),
        "role": role,
        "capabilities": list(capabilities or ["local_process"]),
        "requires_human_approval": requires_approval,
        "timeout_seconds": timeout,
        "argv": argv,
        "environment_allowlist": ["PATH", "LANG", "TMPDIR"],
        "shell": False,
    }


def manual_adapter(role):
    return {
        "adapter": "manual",
        "adapter_id": "manual-{0}".format(role),
        "role": role,
        "capabilities": [],
        "requires_human_approval": True,
        "timeout_seconds": 300,
    }


class M2FixtureCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "subdir").mkdir()
        self.runs = self.base / "runs"

    def tearDown(self):
        self.temporary.cleanup()

    def config_dict(
        self,
        *,
        implementer=None,
        reviewer=None,
        checks=None,
        change_capture="default",
        policy=None,
        max_iterations=2,
    ):
        if checks is None:
            checks = [self.check("required-check")]
        if change_capture == "default":
            change_capture = self.capture()
        return {
            "schema_version": 1,
            "project_id": "fixture-project",
            "project_root": str(self.project),
            "runs_dir": str(self.runs),
            "implementer": implementer or command_adapter("implementer"),
            "reviewer": reviewer or command_adapter("reviewer"),
            "checks": checks,
            "change_capture": change_capture,
            "max_iterations": max_iterations,
            "policy": policy
            or {
                "optional_check_failure": "continue",
                "external_model": "deny",
                "network": "deny",
                "credential_access": "deny",
                "production": "deny",
                "git_write": "deny",
                "docker": "deny",
                "package_install": "deny",
            },
        }

    def check(
        self,
        check_id,
        *,
        exit_code=0,
        required=True,
        timeout=5,
        sleep=0,
        output=None,
        counter=None,
        secret_output=False,
    ):
        argv = [
            sys.executable,
            "-B",
            str(FIXTURE),
            "check",
            "--exit-code",
            str(exit_code),
            "--sleep",
            str(sleep),
            "--output",
            output or check_id,
        ]
        if counter:
            argv.extend(["--counter", str(counter)])
        if secret_output:
            argv.append("--emit-sensitive")
        return {
            "check_id": check_id,
            "argv": argv,
            "cwd": ".",
            "timeout_seconds": timeout,
            "required": required,
            "environment_allowlist": ["PATH", "LANG", "TMPDIR"],
            "shell": False,
        }

    def capture(
        self, *, mode="text", size=4096, counter=None, timeout=5, sleep=0
    ):
        argv = [
            sys.executable,
            "-B",
            str(FIXTURE),
            "diff",
            "--mode",
            mode,
            "--size",
            str(size),
            "--sleep",
            str(sleep),
        ]
        if counter:
            argv.extend(["--counter", str(counter)])
        return {
            "argv": argv,
            "timeout_seconds": timeout,
            "environment_allowlist": ["PATH", "LANG", "TMPDIR"],
            "max_diff_bytes": 2048,
            "context_bytes": 256,
            "shell": False,
        }

    def write_config(self, data):
        path = self.base / "project-config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def invoke(self, arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = main(arguments)
        return exit_code, json.loads(output.getvalue())

    def start(self, data, run_id="m2-run"):
        config_path = self.write_config(data)
        return self.invoke(
            [
                "start",
                "--project-config",
                str(config_path),
                "--run-id",
                run_id,
                "--task",
                "exercise the M2 local flow",
            ]
        )

    @staticmethod
    def response_envelope(waiting, result, **overrides):
        handoff = waiting["pending_handoff"]
        payload = {
            "schema_version": 1,
            "run_id": waiting["run_id"],
            "gate_id": handoff["gate_id"],
            "role": handoff["role"],
            "iteration": handoff["iteration"],
            "result": result,
        }
        payload.update(overrides)
        return payload


class ProjectConfigTests(M2FixtureCase):
    def test_valid_config_is_accepted_without_creating_runs(self):
        config = load_project_config(self.write_config(self.config_dict()))
        self.assertEqual(config.project_root, self.project)
        self.assertEqual(config.runs_dir, self.runs)
        self.assertEqual(config.max_iterations, 2)
        self.assertFalse(self.runs.exists())

    def test_unknown_field_is_rejected(self):
        data = self.config_dict()
        data["scheduler"] = "forbidden"
        with self.assertRaises(ConfigError):
            project_config_from_dict(data)

    def test_relative_and_symlink_project_roots_are_rejected(self):
        relative = self.config_dict()
        relative["project_root"] = "relative/project"
        with self.assertRaises(ConfigError):
            project_config_from_dict(relative)

        link = self.base / "project-link"
        link.symlink_to(self.project, target_is_directory=True)
        symlinked = self.config_dict()
        symlinked["project_root"] = str(link)
        with self.assertRaises(ConfigError):
            project_config_from_dict(symlinked)

    def test_string_argv_shell_and_parent_traversal_are_rejected(self):
        string_argv = self.config_dict()
        string_argv["implementer"]["argv"] = "python child.py"
        with self.assertRaises(ConfigError):
            project_config_from_dict(string_argv)

        shell = self.config_dict()
        shell["checks"][0]["shell"] = True
        with self.assertRaises(ConfigError):
            project_config_from_dict(shell)

        traversal = self.config_dict()
        traversal["reviewer"]["response_path"] = "../response.json"
        with self.assertRaises(ConfigError):
            project_config_from_dict(traversal)

    def test_secret_duplicate_check_and_unknown_capability_are_rejected(self):
        secret = self.config_dict()
        secret["api_key"] = "do-not-store-this"
        with self.assertRaises(ConfigError):
            project_config_from_dict(secret)

        duplicate = self.config_dict()
        duplicate["checks"].append(deepcopy(duplicate["checks"][0]))
        with self.assertRaises(ConfigError):
            project_config_from_dict(duplicate)

        unknown = self.config_dict()
        unknown["reviewer"]["capabilities"] = ["local_process", "docker"]
        with self.assertRaises(ConfigError):
            project_config_from_dict(unknown)

    def test_project_and_runs_roots_must_not_overlap(self):
        data = self.config_dict()
        data["runs_dir"] = str(self.project / "runs")
        with self.assertRaises(ConfigError):
            project_config_from_dict(data)


class LocalCommandAdapterTests(M2FixtureCase):
    def make_adapter(self, role, adapter_data):
        data = self.config_dict(
            implementer=adapter_data if role == "implementer" else None,
            reviewer=adapter_data if role == "reviewer" else None,
            checks=[],
            change_capture=None,
        )
        config = project_config_from_dict(data)
        store = RunStore(self.runs, "adapter-unit")
        state = WorkflowState(run_id="adapter-unit", iteration=1)
        store.initialize("adapter task", state)
        selected = config.implementer if role == "implementer" else config.reviewer
        return LocalCommandAdapter(selected, self.project, store), store

    def test_fixture_implementer_and_reviewer_succeed(self):
        implementer, _store = self.make_adapter(
            "implementer", command_adapter("implementer")
        )
        result = implementer.implement("task", 1, ())
        self.assertEqual(result.changed_files, ("artifact-1.txt",))
        self.assertEqual(implementer.execution_count, 1)

        with tempfile.TemporaryDirectory() as second:
            base = Path(second).resolve()
            project = base / "project"
            project.mkdir()
            runs = base / "runs"
            data = self.config_dict(reviewer=command_adapter("reviewer"), checks=[], change_capture=None)
            data["project_root"] = str(project)
            data["runs_dir"] = str(runs)
            config = project_config_from_dict(data)
            store = RunStore(runs, "reviewer-unit")
            store.initialize("review", WorkflowState(run_id="reviewer-unit", iteration=1))
            reviewer = LocalCommandAdapter(config.reviewer, project, store)
            review = reviewer.review_bundle(
                {
                    "original_task": "task",
                    "current_change_summary": {},
                    "current_checks_summary": {"passed": True},
                    "unresolved_blocking_findings": [],
                    "run_state_summary": {"iteration": 1},
                }
            )
            self.assertEqual(review.verdict.value, "APPROVE")
            self.assertEqual(reviewer.execution_count, 1)

    def test_nonzero_timeout_missing_malformed_and_invalid_fail_closed(self):
        cases = (
            ("nonzero", 5),
            ("sleep", 0.05),
            ("missing", 5),
            ("malformed", 5),
            ("schema-invalid", 5),
        )
        for behavior, timeout in cases:
            with self.subTest(behavior=behavior), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary).resolve()
                project = base / "project"
                project.mkdir()
                runs = base / "runs"
                data = self.config_dict(
                    implementer=command_adapter(
                        "implementer", behavior=behavior, timeout=timeout
                    ),
                    checks=[],
                    change_capture=None,
                )
                data["project_root"] = str(project)
                data["runs_dir"] = str(runs)
                config = project_config_from_dict(data)
                store = RunStore(runs, "failure")
                store.initialize("task", WorkflowState(run_id="failure", iteration=1))
                adapter = LocalCommandAdapter(config.implementer, project, store)
                with self.assertRaises(AdapterError):
                    adapter.implement("task", 1, ())
                self.assertEqual(adapter.execution_count, 1)
                if behavior == "sleep":
                    self.assertTrue(adapter.last_execution.timed_out)

    def test_unknown_placeholder_response_escape_and_changed_path_are_rejected(self):
        data = self.config_dict()
        data["implementer"]["argv"].append("{unknown}")
        with self.assertRaises(ConfigError):
            project_config_from_dict(data)

        escaped = command_adapter("implementer", counter_name="should-not-run.count")
        escaped["response_path"] = str(self.base / "outside.json")
        adapter, _store = self.make_adapter("implementer", escaped)
        with self.assertRaises(AdapterError):
            adapter.implement("task", 1, ())
        self.assertEqual(adapter.execution_count, 0)
        self.assertFalse((self.project / "should-not-run.count").exists())

        with self.assertRaises(AdapterError):
            parse_implementation_response(
                {"summary": "escape", "changed_files": ["../outside.txt"]},
                self.project,
            )

    def test_stdout_stderr_metadata_and_secret_redaction_are_retained(self):
        adapter, store = self.make_adapter(
            "implementer",
            command_adapter("implementer", behavior="secret-log"),
        )
        adapter.implement("task", 1, ())
        evidence = adapter.execution_evidence()
        command = evidence["command"]
        self.assertEqual(
            set(command),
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
        persisted = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in store.run_dir.rglob("*")
            if path.is_file()
        )
        self.assertNotIn("fixture-log-value", persisted)
        self.assertNotIn("fixture-bearer-value", persisted)
        self.assertIn(REDACTED, persisted)

    def test_secret_like_child_response_is_rejected_and_scrubbed(self):
        adapter, store = self.make_adapter(
            "implementer",
            command_adapter("implementer", behavior="sensitive-response"),
        )
        with self.assertRaises(AdapterError):
            adapter.implement("task", 1, ())
        persisted = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in store.run_dir.rglob("*")
            if path.is_file()
        )
        self.assertNotIn("fixture-response-value", persisted)
        self.assertIn(REDACTED, persisted)


class LocalChecksAndCaptureTests(M2FixtureCase):
    def test_child_environment_contains_only_explicitly_allowed_parent_names(self):
        check = self.check("environment")
        check["argv"].extend(["--show-env", "M2_UNLISTED_VALUE"])
        config = project_config_from_dict(
            self.config_dict(checks=[check], change_capture=None)
        )
        runner = LocalCheckRunner(
            self.project, self.runs / "environment", config.checks, config.policy
        )
        with mock.patch.dict(
            os.environ, {"M2_UNLISTED_VALUE": "must-not-be-copied"}
        ):
            result = runner.run(1)
        stdout = Path(result["checks"][0]["command"]["stdout_path"]).read_text()
        self.assertIn("ABSENT", stdout)
        self.assertNotIn("must-not-be-copied", stdout)

    def test_checks_execute_in_order_and_required_failure_stops(self):
        config = project_config_from_dict(
            self.config_dict(
                checks=[
                    self.check("first", output="FIRST"),
                    self.check("stop", exit_code=4, output="SECOND"),
                    self.check("never", output="THIRD"),
                ],
                change_capture=None,
            )
        )
        runner = LocalCheckRunner(
            self.project, self.runs / "check-run", config.checks, config.policy
        )
        result = runner.run(1)
        self.assertFalse(result["passed"])
        self.assertEqual(
            [item["check_id"] for item in result["checks"]],
            ["first", "stop"],
        )
        stdout = (self.runs / "check-run" / "iteration-001" / "stdout.log").read_text(encoding="utf-8")
        self.assertLess(stdout.index("FIRST"), stdout.index("SECOND"))
        self.assertNotIn("THIRD", stdout)

    def test_optional_failure_policy_can_continue_or_fail(self):
        for policy_value, expected in (("continue", True), ("fail", False)):
            with self.subTest(policy=policy_value):
                data = self.config_dict(
                    checks=[self.check("optional", exit_code=2, required=False)],
                    change_capture=None,
                    policy={"optional_check_failure": policy_value},
                )
                config = project_config_from_dict(data)
                runner = LocalCheckRunner(
                    self.project,
                    self.runs / policy_value,
                    config.checks,
                    config.policy,
                )
                self.assertEqual(runner.run(1)["passed"], expected)

    def test_check_timeout_is_captured_and_logs_are_redacted(self):
        data = self.config_dict(
            checks=[
                self.check(
                    "timeout",
                    timeout=0.2,
                    sleep=2,
                    secret_output=True,
                )
            ],
            change_capture=None,
        )
        config = project_config_from_dict(data)
        runner = LocalCheckRunner(
            self.project, self.runs / "timeout", config.checks, config.policy
        )
        result = runner.run(1)
        command = result["checks"][0]["command"]
        self.assertFalse(result["passed"])
        self.assertTrue(command["timed_out"])
        stdout = Path(command["stdout_path"]).read_text(encoding="utf-8")
        self.assertNotIn("fixture-check-value", stdout)
        self.assertIn(REDACTED, stdout)

    def test_diff_patch_is_saved_and_size_binary_summaries_are_bounded(self):
        for mode, binary, truncated in (
            ("text", False, False),
            ("large", False, True),
            ("binary", True, False),
        ):
            with self.subTest(mode=mode):
                data = self.config_dict(
                    checks=[],
                    change_capture=self.capture(mode=mode, size=5000),
                )
                config = project_config_from_dict(data)
                run_dir = self.runs / mode
                result = ChangeCaptureRunner(
                    self.project, run_dir, config.change_capture
                ).run(1)
                self.assertTrue(result["passed"])
                self.assertEqual(result["binary"], binary)
                self.assertEqual(result["truncated"], truncated)
                diff = run_dir / "iteration-001" / "diff.patch"
                self.assertTrue(diff.is_file())
                self.assertLessEqual(diff.stat().st_size, 2048)
                if binary or truncated:
                    self.assertNotIn("diff", result["context_summary"])
                else:
                    self.assertLessEqual(
                        len(result["context_summary"]["diff"].encode()), 256
                    )

    def test_change_capture_nonzero_and_timeout_are_fail_closed(self):
        cases = (
            (self.capture(mode="fail"), False),
            (self.capture(timeout=0.05, sleep=2), True),
        )
        for index, (capture_data, timed_out) in enumerate(cases):
            with self.subTest(timed_out=timed_out):
                data = self.config_dict(checks=[], change_capture=capture_data)
                config = project_config_from_dict(data)
                result = ChangeCaptureRunner(
                    self.project,
                    self.runs / "capture-failure-{0}".format(index),
                    config.change_capture,
                ).run(1)
                self.assertFalse(result["passed"])
                self.assertEqual(
                    result["command"]["timed_out"], timed_out
                )

    def test_context_excludes_full_logs_and_bounds_tail_and_diff(self):
        bundle = build_context_bundle(
            original_task="task",
            policy_snapshot={"network": "deny"},
            current_change_summary={
                "summary": "change",
                "stdout": "RAW-CHANGE-LOG",
                "change_capture": {"diff": "D" * 20000},
            },
            current_checks_summary={
                "passed": True,
                "stdout": "RAW-CHECK-LOG",
                "stdout_tail": "T" * 5000,
            },
            previous_review=None,
            run_state=WorkflowState(run_id="bounded-context"),
            adapter_summary={
                "reviewer": {"role": "reviewer", "capabilities": ["local_process"]}
            },
        )
        encoded = json.dumps(bundle)
        self.assertNotIn("RAW-CHANGE-LOG", encoded)
        self.assertNotIn("RAW-CHECK-LOG", encoded)
        self.assertEqual(len(bundle["current_checks_summary"]["stdout_tail"]), 1024)
        self.assertEqual(
            len(bundle["current_change_summary"]["change_capture"]["diff"]),
            8192,
        )
        self.assertEqual(
            bundle["adapter_summary"]["reviewer"]["role"], "reviewer"
        )


class LocalFlowAndHandoffTests(M2FixtureCase):
    def test_adapter_failure_persists_fail_closed_command_metadata(self):
        data = self.config_dict(
            implementer=command_adapter("implementer", behavior="nonzero")
        )
        exit_code, payload = self.start(data, run_id="adapter-failure")
        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(payload["state"], "FAILED")
        failure = RunStore(self.runs, "adapter-failure").read_json(
            "iteration-001/change-summary.json"
        )
        command = failure["adapter_execution"]["command"]
        self.assertEqual(command["exit_code"], 9)
        self.assertFalse(command["timed_out"])
        self.assertEqual(Path(command["cwd"]), self.project)

    def test_command_flow_approves_and_uses_at_most_ten_iteration_files(self):
        exit_code, payload = self.start(self.config_dict())
        self.assertEqual(exit_code, EXIT_APPROVED)
        self.assertEqual(payload["state"], "APPROVED")
        iteration = self.runs / "m2-run" / "iteration-001"
        self.assertEqual(
            {path.name for path in iteration.iterdir() if path.is_file()},
            {
                "implementer-request.json",
                "implementer-response.json",
                "reviewer-request.json",
                "reviewer-response.json",
                "stdout.log",
                "stderr.log",
                "change-summary.json",
                "checks.json",
                "diff.patch",
                "review.json",
            },
        )
        self.assertEqual(
            set(json.loads((iteration / "review.json").read_text())),
            {"verdict", "summary", "findings", "recommended_profile"},
        )
        checks = json.loads((iteration / "checks.json").read_text())
        self.assertIn("reviewer", checks["adapter_executions"])
        store = RunStore(self.runs, "m2-run")
        steps = [
            event["data"]["step_id"]
            for event in store.read_events()
            if event["event"] == "step_completed"
        ]
        self.assertLess(steps.index("implement:1"), steps.index("checks:1"))
        self.assertLess(steps.index("checks:1"), steps.index("capture:1"))
        self.assertLess(steps.index("capture:1"), steps.index("review:1"))

    def test_changes_required_runs_one_fix_then_approves(self):
        data = self.config_dict(
            reviewer=command_adapter(
                "reviewer", review_mode="changes-then-approve"
            )
        )
        exit_code, payload = self.start(data)
        self.assertEqual(exit_code, EXIT_APPROVED)
        self.assertEqual(payload["iteration"], 2)
        self.assertTrue((self.project / "artifact-2.txt").is_file())
        self.assertFalse((self.runs / "m2-run" / "iteration-003").exists())

    def test_required_check_failure_never_executes_reviewer(self):
        data = self.config_dict(
            reviewer=command_adapter("reviewer", counter_name="reviewer.count"),
            checks=[self.check("required", exit_code=3)],
        )
        exit_code, payload = self.start(data)
        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(payload["state"], "FAILED")
        self.assertFalse((self.project / "reviewer.count").exists())
        self.assertFalse(
            (self.runs / "m2-run" / "iteration-001" / "review.json").exists()
        )

    def test_change_capture_failure_never_executes_reviewer(self):
        data = self.config_dict(
            reviewer=command_adapter("reviewer", counter_name="reviewer.count"),
            change_capture=self.capture(mode="fail"),
        )
        exit_code, payload = self.start(data, run_id="capture-failure")
        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(payload["state"], "FAILED")
        self.assertFalse((self.project / "reviewer.count").exists())
        change = RunStore(self.runs, "capture-failure").read_json(
            "iteration-001/change-summary.json"
        )
        self.assertFalse(change["change_capture"]["passed"])

    def test_external_and_network_capabilities_wait_without_execution(self):
        for capability in ("external_model", "network", "credential_access"):
            with self.subTest(capability=capability), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary).resolve()
                project = base / "project"
                project.mkdir()
                runs = base / "runs"
                adapter_data = command_adapter(
                    "implementer",
                    counter_name="external.count",
                    capabilities=["local_process", capability],
                    requires_approval=False,
                )
                data = self.config_dict(implementer=adapter_data)
                data["project_root"] = str(project)
                data["runs_dir"] = str(runs)
                config = project_config_from_dict(data)
                store = RunStore(runs, "gated")
                implementer = LocalCommandAdapter(
                    config.implementer, project, store
                )
                reviewer = LocalCommandAdapter(config.reviewer, project, store)
                state = MockReviewLoop(
                    store,
                    implementer,
                    reviewer,
                    local_checks=LocalCheckRunner(
                        project, store.run_dir, config.checks, config.policy
                    ),
                    project_config_snapshot=config.to_dict(),
                ).run(
                    "gated task",
                    policy={
                        "max_iterations": 2,
                        "mode": "local",
                        "project_id": "fixture-project",
                    },
                )
                self.assertEqual(state.state, RunState.WAITING_FOR_HUMAN)
                self.assertEqual(implementer.execution_count, 0)
                self.assertFalse((project / "external.count").exists())

    def test_resume_approve_cannot_execute_a_gated_adapter(self):
        data = self.config_dict(
            implementer=command_adapter(
                "implementer",
                counter_name="must-not-run.count",
                capabilities=["local_process", "external_model"],
            )
        )
        start_code, waiting = self.start(data, run_id="approval-blocked")
        self.assertEqual(start_code, EXIT_WAITING_FOR_HUMAN)
        resume_code, response = self.invoke(
            [
                "resume",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "approval-blocked",
                "--approve",
            ]
        )
        self.assertEqual(resume_code, EXIT_FAILED)
        self.assertIn("handoff-import", response["error"])
        self.assertFalse((self.project / "must-not-run.count").exists())
        self.assertEqual(
            RunStore(self.runs, "approval-blocked").load_state().state,
            RunState.WAITING_FOR_HUMAN,
        )

    def test_implementer_handoff_import_resumes_same_run_and_consumes_once(self):
        data = self.config_dict(implementer=manual_adapter("implementer"))
        exit_code, waiting = self.start(data, run_id="manual-implementer")
        self.assertEqual(exit_code, EXIT_WAITING_FOR_HUMAN)
        self.assertEqual(waiting["state"], "WAITING_FOR_HUMAN")
        self.assertEqual(waiting["pending_handoff"]["role"], "implementer")
        self.assertTrue(Path(waiting["pending_handoff"]["request_json"]).is_file())
        self.assertTrue(Path(waiting["pending_handoff"]["request_md"]).is_file())
        status_code, status = self.invoke(
            [
                "status",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "manual-implementer",
            ]
        )
        self.assertEqual(status_code, EXIT_WAITING_FOR_HUMAN)
        self.assertEqual(status["pending_handoff"]["role"], "implementer")
        summary_output = io.StringIO()
        with redirect_stdout(summary_output):
            summary_code = main(
                [
                    "summary",
                    "--runs-dir",
                    str(self.runs),
                    "--run-id",
                    "manual-implementer",
                ]
            )
        self.assertEqual(summary_code, EXIT_WAITING_FOR_HUMAN)
        self.assertIn("handoff-import", summary_output.getvalue())

        export_code, exported = self.invoke(
            [
                "handoff-export",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "manual-implementer",
            ]
        )
        self.assertEqual(export_code, EXIT_WAITING_FOR_HUMAN)
        self.assertEqual(
            exported["handoff_export"]["gate_id"],
            waiting["pending_handoff"]["gate_id"],
        )

        response = self.base / "operator-response.json"
        response.write_text(
            json.dumps(
                self.response_envelope(
                    waiting,
                    {
                        "summary": "manual implementation complete",
                        "changed_files": [],
                    },
                )
            ),
            encoding="utf-8",
        )
        import_code, resumed = self.invoke(
            [
                "handoff-import",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "manual-implementer",
                "--response",
                str(response),
            ]
        )
        self.assertEqual(import_code, EXIT_APPROVED)
        self.assertEqual(resumed["run_id"], "manual-implementer")
        self.assertEqual(resumed["state"], "APPROVED")
        store = RunStore(self.runs, "manual-implementer")
        completed = [
            event["data"]["step_id"]
            for event in store.read_events()
            if event["event"] == "step_completed"
        ]
        self.assertEqual(completed.count("implement:1"), 1)

        duplicate_code, duplicate = self.invoke(
            [
                "handoff-import",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "manual-implementer",
                "--response",
                str(response),
            ]
        )
        self.assertEqual(duplicate_code, EXIT_FAILED)
        self.assertIn("already consumed", duplicate["error"])

    def test_reviewer_handoff_resume_does_not_repeat_implementation_or_checks(self):
        implement_count = "implement.count"
        check_count = self.project / "check.count"
        diff_count = self.project / "diff.count"
        data = self.config_dict(
            implementer=command_adapter(
                "implementer", counter_name=implement_count
            ),
            reviewer=manual_adapter("reviewer"),
            checks=[self.check("required", counter=check_count)],
            change_capture=self.capture(counter=diff_count),
        )
        exit_code, waiting = self.start(data, run_id="manual-reviewer")
        self.assertEqual(exit_code, EXIT_WAITING_FOR_HUMAN)
        self.assertEqual(waiting["pending_handoff"]["role"], "reviewer")
        self.assertEqual((self.project / implement_count).read_text(), "1")
        self.assertEqual(check_count.read_text(), "1")
        self.assertEqual(diff_count.read_text(), "1")

        response = self.base / "review-response.json"
        response.write_text(
            json.dumps(
                self.response_envelope(
                    waiting,
                    {
                        "verdict": "APPROVE",
                        "summary": "manual review approved",
                        "findings": [],
                        "recommended_profile": {
                            "model": "manual",
                            "reasoning": "none",
                            "reason": "operator handoff",
                        },
                    },
                )
            ),
            encoding="utf-8",
        )
        import_code, resumed = self.invoke(
            [
                "handoff-import",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "manual-reviewer",
                "--response",
                str(response),
            ]
        )
        self.assertEqual(import_code, EXIT_APPROVED)
        self.assertEqual(resumed["state"], "APPROVED")
        self.assertEqual((self.project / implement_count).read_text(), "1")
        self.assertEqual(check_count.read_text(), "1")
        self.assertEqual(diff_count.read_text(), "1")

    def test_handoff_identity_mismatch_and_secret_input_are_rejected(self):
        exit_code, waiting = self.start(
            self.config_dict(implementer=manual_adapter("implementer")),
            run_id="identity",
        )
        self.assertEqual(exit_code, EXIT_WAITING_FOR_HUMAN)
        valid_result = {"summary": "done", "changed_files": []}
        mutations = (
            {"run_id": "wrong-run"},
            {"gate_id": "handoff-reviewer-001"},
            {"role": "reviewer"},
            {"iteration": 2},
        )
        for index, mutation in enumerate(mutations):
            response = self.base / "invalid-{0}.json".format(index)
            response.write_text(
                json.dumps(
                    self.response_envelope(waiting, valid_result, **mutation)
                ),
                encoding="utf-8",
            )
            code, _payload = self.invoke(
                [
                    "handoff-import",
                    "--runs-dir",
                    str(self.runs),
                    "--run-id",
                    "identity",
                    "--response",
                    str(response),
                ]
            )
            self.assertEqual(code, EXIT_FAILED)

        secret = self.base / "secret-response.json"
        secret.write_text(
            json.dumps(
                self.response_envelope(
                    waiting,
                    {"summary": "api_key=do-not-store", "changed_files": []},
                )
            ),
            encoding="utf-8",
        )
        code, payload = self.invoke(
            [
                "handoff-import",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                "identity",
                "--response",
                str(secret),
            ]
        )
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("secret-like", payload["error"])
        run_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (self.runs / "identity").rglob("*")
            if path.is_file()
        )
        self.assertNotIn("do-not-store", run_text)


if __name__ == "__main__":
    unittest.main()
