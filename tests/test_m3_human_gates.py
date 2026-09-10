from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from review_loop.approval_gate import (
    ApprovalBinding,
    BoundApprovalGate,
)
from review_loop.capability_discovery import (
    ProbeCapture,
    candidate_by_name,
    discover_local_model_clis,
    run_read_only_probe,
)
from review_loop.cli import (
    EXIT_APPROVED,
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_WAITING_FOR_HUMAN,
    main,
)
from review_loop.external_smoke import (
    ExternalSmokeError,
    SMOKE_GATE_ID,
    external_smoke_status,
    prepare_external_smoke,
    resume_external_smoke,
    synthetic_reviewer_request,
)
from review_loop.run_store import RunStore


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "tests" / "fixtures" / "external_smoke_fixture.py").resolve()


class M3FixtureCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.project = self.base / "protected-project"
        self.project.mkdir()
        (self.project / "unchanged.txt").write_text("stable\n", encoding="utf-8")
        self.runs = self.base / "runs"

    def tearDown(self):
        self.temporary.cleanup()

    def profile(self, run_id, behavior="valid", timeout=2.0):
        executable = str(Path(sys.executable).resolve(strict=True))
        consumption = (
            self.runs
            / run_id
            / "approvals"
            / SMOKE_GATE_ID
            / "consumption.json"
        )
        template = [
            executable,
            "-B",
            str(FIXTURE),
            "--request",
            "{request_path}",
            "--response",
            "{response_path}",
            "--consumption",
            str(consumption),
            "--behavior",
            behavior,
        ]
        if behavior == "mutate":
            template.extend(["--protected-project", str(self.project)])
        claude_envelope = behavior.startswith("claude-")
        return {
            "profile_schema_version": 1,
            "cli_name": "fixture",
            "executable_path": executable,
            "command_template": template,
            "response_mode": (
                "claude_stdout_json" if claude_envelope else "direct_json_file"
            ),
            "supported_non_interactive_mode": "fixture argv",
            "request_input_method": "run-owned synthetic request file",
            "response_output_method": (
                "synthetic Claude stdout JSON envelope"
                if claude_envelope
                else "run-owned direct JSON file"
            ),
            "cwd_behavior": "inherits the exact run-owned synthetic cwd",
            "capabilities": ["local_process", "external_model", "network"],
            "timeout_seconds": timeout,
            "nested_codex_child": False,
        }

    def discovery(self, run_id, behavior="valid", timeout=2.0):
        profile = self.profile(run_id, behavior=behavior, timeout=timeout)
        return {
            "schema_version": 1,
            "lookup": "fixture",
            "allowed_probe_scope": ["--version", "--help"],
            "candidates": [],
            "selected_cli": "fixture",
            "selected_profile": profile,
            "selection_priority": ["claude", "codex", "manual_handoff"],
            "manual_handoff_fallback": False,
            "model_execution_count": 0,
            "login_command_count": 0,
            "sensitive_input_count": 0,
        }

    def prepare(self, run_id="m3-run", behavior="valid", timeout=2.0, expiry=1800):
        return prepare_external_smoke(
            runs_dir=self.runs,
            run_id=run_id,
            protected_project_root=self.project,
            discovery=self.discovery(run_id, behavior=behavior, timeout=timeout),
            expires_in_seconds=expiry,
            allow_test_profile=True,
            gate_id=SMOKE_GATE_ID,
        )

    def store(self, run_id="m3-run"):
        return RunStore(self.runs, run_id)

    def approve(self, run_id="m3-run"):
        store = self.store(run_id)
        gate = BoundApprovalGate(store)
        view = gate.describe(SMOKE_GATE_ID)
        return gate.approve(
            SMOKE_GATE_ID,
            digest=view["action_digest"],
            role="reviewer",
            iteration=1,
            capabilities=["network", "local_process", "external_model"],
            acknowledged=True,
        )

    def login_handoff(self, run_id):
        self.prepare(run_id=run_id, behavior="claude-login")
        self.approve(run_id)
        result = resume_external_smoke(self.store(run_id))
        self.assertEqual(result["state"], "WAITING_FOR_HUMAN")
        self.assertEqual(result["manual_handoff"]["status"], "PENDING")
        return result

    @staticmethod
    def manual_review_result(verdict="APPROVE", findings=None):
        return {
            "verdict": verdict,
            "summary": "manual synthetic review completed",
            "findings": list(findings or []),
            "recommended_profile": {
                "model": "manual",
                "reasoning": "none",
                "reason": "operator handoff",
            },
        }

    def write_manual_response(self, waiting, result=None, **overrides):
        handoff = waiting["manual_handoff"]
        payload = {
            "schema_version": 1,
            "run_id": waiting["run_id"],
            "gate_id": handoff["gate_id"],
            "role": handoff["role"],
            "iteration": handoff["iteration"],
            "result": result or self.manual_review_result(),
        }
        payload.update(overrides)
        response = Path(handoff["response_json"])
        response.write_text(json.dumps(payload), encoding="utf-8")
        response.chmod(0o600)
        return response, payload

    def import_handoff(self, run_id, response):
        return self.invoke(
            [
                "handoff-import",
                "--runs-dir",
                str(self.runs),
                "--run-id",
                run_id,
                "--response",
                str(response),
            ]
        )

    @staticmethod
    def invoke(arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(arguments)
        return code, json.loads(output.getvalue())


class ExactApprovalGateTests(M3FixtureCase):
    def test_request_is_atomic_unique_bound_and_unexecuted(self):
        prepared = self.prepare()
        self.assertEqual(prepared["state"], "WAITING_FOR_HUMAN")
        self.assertEqual(prepared["external_child_execution_count"], 0)
        store = self.store()
        request = store.read_json(
            Path("approvals") / SMOKE_GATE_ID / "request.json"
        )
        required = {
            "schema_version",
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
            "created_at",
            "expires_at",
            "status",
            "resolution_count",
            "consumption_count",
        }
        self.assertTrue(required.issubset(request))
        self.assertEqual(request["status"], "PENDING")
        self.assertEqual(request["resolution_count"], 0)
        self.assertEqual(request["consumption_count"], 0)
        self.assertEqual(
            set(request["capabilities"]),
            {"local_process", "external_model", "network"},
        )
        self.assertIsInstance(request["redacted_command"], list)
        self.assertNotIn("fictional/widget.py", json.dumps(request["redacted_command"]))
        self.assertFalse(
            (store.run_dir / "approvals" / SMOKE_GATE_ID / "resolution.json").exists()
        )
        self.assertFalse(
            (store.run_dir / "approvals" / SMOKE_GATE_ID / "consumption.json").exists()
        )
        with self.assertRaises(ExternalSmokeError):
            self.prepare()

    def test_approve_requires_every_exact_binding_and_one_resolution(self):
        self.prepare()
        gate = BoundApprovalGate(self.store())
        view = gate.describe(SMOKE_GATE_ID)
        invalid = (
            {"digest": "0" * 64},
            {"role": "implementer"},
            {"iteration": 2},
            {"capabilities": ["local_process", "external_model"]},
            {"acknowledged": False},
        )
        base = {
            "digest": view["action_digest"],
            "role": "reviewer",
            "iteration": 1,
            "capabilities": ["local_process", "external_model", "network"],
            "acknowledged": True,
        }
        for mutation in invalid:
            values = dict(base)
            values.update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(
                (ValueError, PermissionError)
            ):
                gate.approve(SMOKE_GATE_ID, **values)
        gate.approve(SMOKE_GATE_ID, **base)
        self.assertEqual(gate.describe(SMOKE_GATE_ID)["resolution_count"], 1)
        with self.assertRaises(ValueError):
            gate.approve(SMOKE_GATE_ID, **base)

    def test_expired_denied_and_duplicate_resolution_fail_closed(self):
        self.prepare()
        gate = BoundApprovalGate(self.store())
        request = gate.read_request(SMOKE_GATE_ID)
        future = datetime.fromisoformat(request["expires_at"]) + timedelta(seconds=1)
        view = gate.describe(SMOKE_GATE_ID)
        with self.assertRaises(ValueError):
            gate.approve(
                SMOKE_GATE_ID,
                digest=view["action_digest"],
                role="reviewer",
                iteration=1,
                capabilities=view["capabilities"],
                acknowledged=True,
                now=future,
            )
        self.assertEqual(gate.describe(SMOKE_GATE_ID, now=future)["status"], "EXPIRED")
        self.assertEqual(gate.describe(SMOKE_GATE_ID)["resolution_count"], 0)

        other = "denied-run"
        self.prepare(run_id=other)
        denied_gate = BoundApprovalGate(self.store(other))
        denied_gate.deny(SMOKE_GATE_ID)
        self.assertEqual(denied_gate.describe(SMOKE_GATE_ID)["status"], "DENIED")
        denied_view = denied_gate.describe(SMOKE_GATE_ID)
        with self.assertRaises(ValueError):
            denied_gate.approve(
                SMOKE_GATE_ID,
                digest=denied_view["action_digest"],
                role="reviewer",
                iteration=1,
                capabilities=denied_view["capabilities"],
                acknowledged=True,
            )

    def test_forbidden_capabilities_and_login_options_are_rejected(self):
        executable = str(Path(sys.executable).resolve(strict=True))
        values = {
            "run_id": "binding-run",
            "gate_id": "binding-gate",
            "role": "reviewer",
            "iteration": 1,
            "requested_action": "synthetic",
            "capabilities": ["local_process", "external_model", "network"],
            "argv": [executable, "--help"],
            "executable_path": executable,
            "cwd": str(self.base),
            "request_payload_digest": "a" * 64,
        }
        for capabilities in (
            ["local_process", "credential_access"],
            ["local_process", "unknown"],
        ):
            with self.subTest(capabilities=capabilities), self.assertRaises(ValueError):
                ApprovalBinding.create(**dict(values, capabilities=capabilities))
        with self.assertRaises(ValueError):
            ApprovalBinding.create(
                **dict(values, argv=[executable, "login"])
            )


class CapabilityDiscoveryTests(M3FixtureCase):
    def _executables(self):
        claude = self.base / "claude"
        codex = self.base / "codex"
        for path in (claude, codex):
            path.write_text("#!/bin/sh\n", encoding="utf-8")
            path.chmod(0o700)
        return {"claude": str(claude), "codex": str(codex)}

    @staticmethod
    def _probe(command, _timeout):
        argv = tuple(command)
        if argv[-1] == "--version":
            output = "{0} 1.0\n".format(Path(argv[0]).name)
        elif Path(argv[0]).name == "claude":
            output = (
                "Usage: claude [options] [prompt]\n"
                "--print\n--output-format <format> text or json\n--json-schema <schema>\n"
                "--tools <tools> Use \"\" to disable all tools\n"
                "--no-session-persistence\n"
            )
        elif len(argv) == 2:
            output = "Usage: codex [options]\n  exec  Run non-interactively\n"
        else:
            output = (
                "Usage: codex exec [options] [prompt]\n"
                "--sandbox <MODE> read-only\n"
                "--output-last-message <FILE>\n--skip-git-repo-check\n--ephemeral\n"
            )
        return ProbeCapture(argv, 0, False, output, "")

    def test_supported_discovery_prefers_claude_and_never_models_or_logs_in(self):
        executables = self._executables()
        discovery = discover_local_model_clis(
            locator=lambda name: executables.get(name),
            probe=self._probe,
        )
        self.assertEqual(discovery["selected_cli"], "claude")
        self.assertEqual(discovery["model_execution_count"], 0)
        self.assertEqual(discovery["login_command_count"], 0)
        self.assertEqual(discovery["sensitive_input_count"], 0)
        for candidate in discovery["candidates"]:
            self.assertTrue(Path(candidate["executable_path"]).is_absolute())
            for command in candidate["probe_commands"]:
                self.assertIn(command[-1], ("--version", "--help"))

    def test_missing_and_ambiguous_help_are_unsupported(self):
        missing = discover_local_model_clis(locator=lambda _name: None, probe=self._probe)
        self.assertIsNone(missing["selected_profile"])
        self.assertFalse(candidate_by_name(missing, "claude")["supported"])

        executables = self._executables()

        def ambiguous(command, _timeout):
            return ProbeCapture(tuple(command), 0, False, "Usage only\n", "")

        result = discover_local_model_clis(
            locator=lambda name: executables.get(name), probe=ambiguous
        )
        self.assertIsNone(result["selected_profile"])
        self.assertTrue(result["manual_handoff_fallback"])

    def test_probe_allowlist_rejects_any_model_request_shape(self):
        with self.assertRaises(ValueError):
            run_read_only_probe(("/bin/echo", "send a model request"), 1)


class ExternalSmokeTests(M3FixtureCase):
    def test_synthetic_request_has_bounded_fictional_diff_and_no_project_code(self):
        request = synthetic_reviewer_request()
        lines = request["synthetic_diff"].splitlines()
        self.assertGreaterEqual(len(lines), 10)
        self.assertLessEqual(len(lines), 30)
        self.assertIn("fictional/widget.py", request["synthetic_diff"])
        self.assertNotIn(str(ROOT), json.dumps(request))
        self.assertNotIn(str(self.project), json.dumps(request))

    def test_fresh_runs_get_fresh_gate_action_command_and_request_digests(self):
        first_id = "fresh-bindings-one"
        second_id = "fresh-bindings-two"
        first = prepare_external_smoke(
            runs_dir=self.runs,
            run_id=first_id,
            protected_project_root=self.project,
            discovery=self.discovery(first_id),
            allow_test_profile=True,
        )
        second = prepare_external_smoke(
            runs_dir=self.runs,
            run_id=second_id,
            protected_project_root=self.project,
            discovery=self.discovery(second_id),
            allow_test_profile=True,
        )
        first_gate = first["approval_gate"]
        second_gate = second["approval_gate"]
        self.assertNotEqual(first_gate["gate_id"], second_gate["gate_id"])
        self.assertNotEqual(first_gate["gate_id"], SMOKE_GATE_ID)
        for key in (
            "action_digest",
            "exact_argv_digest",
            "request_payload_digest",
        ):
            self.assertNotEqual(first_gate[key], second_gate[key])
        for run_id in (first_id, second_id):
            request = self.store(run_id).read_json(Path("synthetic") / "request.json")
            self.assertEqual(request["request_id"], run_id)

    def test_discovered_claude_envelopes_extract_only_the_strict_inner_review(self):
        for behavior, expected_path in (
            ("claude-envelope-valid", "$.result"),
            ("claude-structured-valid", "$.structured_output"),
        ):
            run_id = "valid-{0}".format(behavior)
            with self.subTest(behavior=behavior):
                self.prepare(run_id=run_id, behavior=behavior)
                self.approve(run_id)
                result = resume_external_smoke(self.store(run_id))
                self.assertEqual(result["state"], "APPROVED")
                metadata = self.store(run_id).read_json("command-metadata.json")
                self.assertTrue(metadata["response_valid"])
                self.assertEqual(metadata["response_extraction_path"], expected_path)
                self.assertIsNone(metadata["parse_error"])
                self.assertIsNone(metadata["schema_validation_error"])

    def test_invalid_claude_envelope_and_invalid_inner_review_are_rejected(self):
        cases = (
            (
                "claude-envelope-invalid",
                "EXTERNAL_CLI_ENVELOPE_EXTRACTION_FAILED",
                None,
            ),
            (
                "claude-inner-invalid",
                "STRUCTURED_REVIEW_SCHEMA_MISMATCH",
                "$.result",
            ),
        )
        for behavior, classification, extraction_path in cases:
            run_id = "invalid-{0}".format(behavior)
            with self.subTest(behavior=behavior):
                self.prepare(run_id=run_id, behavior=behavior)
                self.approve(run_id)
                result = resume_external_smoke(self.store(run_id))
                self.assertEqual(result["state"], "FAILED")
                metadata = self.store(run_id).read_json("command-metadata.json")
                self.assertFalse(metadata["response_valid"])
                self.assertEqual(metadata["failure_classification"], classification)
                self.assertEqual(
                    metadata["response_extraction_path"], extraction_path
                )
                if behavior == "claude-inner-invalid":
                    self.assertIsNotNone(metadata["schema_validation_error"])

    def test_login_envelope_returns_manual_handoff_and_never_replays_child(self):
        run_id = "login-envelope-regression"
        prepared = self.prepare(run_id=run_id, behavior="claude-login")
        self.assertEqual(prepared["external_child_execution_count"], 0)
        self.approve(run_id)
        result = resume_external_smoke(self.store(run_id))
        self.assertEqual(result["state"], "WAITING_FOR_HUMAN")
        self.assertEqual(
            result["final_verdict"],
            "MVP_M3_EXTERNAL_SMOKE_WAITING_FOR_MANUAL_HANDOFF",
        )
        metadata = self.store(run_id).read_json("command-metadata.json")
        self.assertEqual(metadata["failure_classification"], "LOGIN_OR_PERMISSION_REQUIRED")
        self.assertEqual(metadata["exit_code"], 1)
        self.assertFalse(metadata["timed_out"])
        self.assertEqual(metadata["stderr_bytes"], 0)
        self.assertEqual(metadata["response_extraction_path"], "$.result")
        self.assertEqual(metadata["external_child_execution_count"], 1)
        self.assertEqual(metadata["retry_count"], 0)
        self.assertEqual(
            BoundApprovalGate(self.store(run_id)).describe(SMOKE_GATE_ID)["status"],
            "CONSUMED",
        )
        before = self.store(run_id).read_json("command-metadata.json")
        repeated = resume_external_smoke(self.store(run_id))
        self.assertEqual(repeated["state"], "WAITING_FOR_HUMAN")
        self.assertEqual(repeated["external_child_execution_count"], 1)
        self.assertEqual(
            self.store(run_id).read_json("command-metadata.json"), before
        )

    def test_manual_handoff_approve_imports_once_without_replaying_child(self):
        run_id = "manual-fallback-approve"
        waiting = self.login_handoff(run_id)
        store = self.store(run_id)
        metadata_before = store.read_json("command-metadata.json")
        response, expected_envelope = self.write_manual_response(waiting)
        response_before = response.read_bytes()
        response_stat_before = response.lstat()

        code, imported = self.import_handoff(run_id, response)

        self.assertEqual(code, EXIT_APPROVED)
        self.assertEqual(imported["state"], "APPROVED")
        self.assertEqual(
            imported["final_verdict"],
            "MVP_M3_HUMAN_GATES_AND_MANUAL_FALLBACK_COMPLETE",
        )
        self.assertEqual(imported["imported_result"], expected_envelope["result"])
        self.assertEqual(imported["handoff_status"], "CONSUMED")
        self.assertEqual(imported["manual_handoff_import_count"], 1)
        self.assertEqual(imported["manual_handoff_consumption_count"], 1)
        self.assertTrue(imported["response_valid"])
        self.assertTrue(imported["manual_response_valid"])
        self.assertTrue(imported["manual_handoff_fallback_completed"])
        self.assertFalse(imported["automatic_response_valid"])
        self.assertFalse(imported["automatic_external_smoke_completed"])
        self.assertEqual(imported["external_child_execution_count"], 1)
        self.assertEqual(imported["retry_count"], 0)
        self.assertEqual(response.read_bytes(), response_before)
        self.assertEqual(response.lstat().st_ino, response_stat_before.st_ino)
        self.assertEqual(response.lstat().st_mode & 0o777, 0o600)
        self.assertEqual(store.read_json("command-metadata.json"), metadata_before)

        external_gate = BoundApprovalGate(store).describe(SMOKE_GATE_ID)
        self.assertEqual(external_gate["resolution_count"], 1)
        self.assertEqual(external_gate["consumption_count"], 1)
        completed = [
            event["data"]["step_id"]
            for event in store.read_events()
            if event["event"] == "step_completed"
        ]
        self.assertEqual(completed.count("external-smoke:1"), 1)
        self.assertEqual(completed.count("external-smoke-manual-review:1"), 1)
        self.assertEqual(len(completed), 2)

        observed_paths = [
            store.run_dir / "state.json",
            store.run_dir / "events.jsonl",
            store.run_dir / "command-metadata.json",
            store.run_dir / "final-summary.md",
            store.run_dir / "approvals" / "handoff-reviewer-001.json",
            store.run_dir / "iteration-001" / "review.json",
            response,
        ]
        snapshot = {path: path.read_bytes() for path in observed_paths}
        duplicate_code, duplicate = self.import_handoff(run_id, response)
        self.assertEqual(duplicate_code, EXIT_FAILED)
        self.assertIn("already consumed", duplicate["error"])
        self.assertEqual(
            {path: path.read_bytes() for path in observed_paths}, snapshot
        )

    def test_manual_handoff_identity_mismatches_are_rejected_without_consumption(self):
        mutations = (
            {"run_id": "wrong-run"},
            {"gate_id": "handoff-implementer-001"},
            {"role": "implementer"},
            {"iteration": 2},
        )
        for index, mutation in enumerate(mutations):
            run_id = "manual-identity-{0}".format(index)
            with self.subTest(mutation=mutation):
                waiting = self.login_handoff(run_id)
                store = self.store(run_id)
                response, _payload = self.write_manual_response(
                    waiting, **mutation
                )
                state_before = (store.run_dir / "state.json").read_bytes()
                events_before = (store.run_dir / "events.jsonl").read_bytes()
                gate_path = (
                    store.run_dir / "approvals" / "handoff-reviewer-001.json"
                )
                gate_before = gate_path.read_bytes()

                code, _result = self.import_handoff(run_id, response)

                self.assertEqual(code, EXIT_FAILED)
                self.assertEqual((store.run_dir / "state.json").read_bytes(), state_before)
                self.assertEqual((store.run_dir / "events.jsonl").read_bytes(), events_before)
                self.assertEqual(gate_path.read_bytes(), gate_before)
                self.assertEqual(store.load_state().state.value, "WAITING_FOR_HUMAN")
                self.assertEqual(
                    store.read_approval_record("handoff-reviewer-001")["status"],
                    "PENDING",
                )
                self.assertEqual(
                    store.read_json("command-metadata.json")[
                        "external_child_execution_count"
                    ],
                    1,
                )

    def test_manual_handoff_escaped_symlink_response_is_rejected(self):
        run_id = "manual-path-escape"
        waiting = self.login_handoff(run_id)
        store = self.store(run_id)
        handoff = waiting["manual_handoff"]
        outside = self.base / "escaped-response.json"
        outside.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "run_id": run_id,
                    "gate_id": handoff["gate_id"],
                    "role": "reviewer",
                    "iteration": 1,
                    "result": self.manual_review_result(),
                }
            ),
            encoding="utf-8",
        )
        response = Path(handoff["response_json"])
        response.symlink_to(outside)
        state_before = (store.run_dir / "state.json").read_bytes()
        events_before = (store.run_dir / "events.jsonl").read_bytes()

        code, rejected = self.import_handoff(run_id, response)

        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("regular non-symlink", rejected["error"])
        self.assertEqual((store.run_dir / "state.json").read_bytes(), state_before)
        self.assertEqual((store.run_dir / "events.jsonl").read_bytes(), events_before)
        self.assertEqual(
            store.read_approval_record("handoff-reviewer-001")["status"],
            "PENDING",
        )

    def test_manual_handoff_invalid_responses_fail_closed(self):
        cases = (
            ("malformed", "{"),
            (
                "unknown-verdict",
                {"result": self.manual_review_result("UNKNOWN")},
            ),
            (
                "extra-result-field",
                {
                    "result": {
                        **self.manual_review_result(),
                        "automatic_external_smoke_completed": True,
                    }
                },
            ),
            ("extra-envelope-field", {"mode": "external_smoke"}),
        )
        for index, (label, invalid) in enumerate(cases):
            run_id = "manual-invalid-{0}".format(index)
            with self.subTest(case=label):
                waiting = self.login_handoff(run_id)
                store = self.store(run_id)
                if isinstance(invalid, str):
                    response = Path(waiting["manual_handoff"]["response_json"])
                    response.write_text(invalid, encoding="utf-8")
                    response.chmod(0o600)
                else:
                    response, _payload = self.write_manual_response(
                        waiting, **invalid
                    )
                state_before = (store.run_dir / "state.json").read_bytes()
                gate_path = (
                    store.run_dir / "approvals" / "handoff-reviewer-001.json"
                )
                gate_before = gate_path.read_bytes()

                code, _rejected = self.import_handoff(run_id, response)

                self.assertEqual(code, EXIT_FAILED)
                self.assertEqual((store.run_dir / "state.json").read_bytes(), state_before)
                self.assertEqual(gate_path.read_bytes(), gate_before)
                self.assertEqual(store.load_state().state.value, "WAITING_FOR_HUMAN")

    def test_manual_handoff_nonapprove_verdicts_never_retry_external_child(self):
        finding = {
            "id": "manual-finding-1",
            "severity": "HIGH",
            "path": "fictional/widget.py",
            "line": 7,
            "title": "Manual finding",
            "evidence": "Synthetic evidence",
            "required_fix": "Resolve the synthetic issue",
        }
        for verdict in ("CHANGES_REQUIRED", "BLOCKED"):
            run_id = "manual-{0}".format(verdict.lower().replace("_", "-"))
            with self.subTest(verdict=verdict):
                waiting = self.login_handoff(run_id)
                response, _payload = self.write_manual_response(
                    waiting,
                    self.manual_review_result(verdict, [finding]),
                )
                code, result = self.import_handoff(run_id, response)
                self.assertEqual(code, EXIT_BLOCKED)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(result["external_child_execution_count"], 1)
                self.assertEqual(result["retry_count"], 0)
                self.assertFalse(result["automatic_external_smoke_completed"])
                self.assertEqual(result["manual_handoff_consumption_count"], 1)
                stored = self.store(run_id).read_json("iteration-001/review.json")
                self.assertEqual(stored["findings"], [finding])

        human_id = "manual-human-approval-required"
        waiting = self.login_handoff(human_id)
        response, _payload = self.write_manual_response(
            waiting, self.manual_review_result("HUMAN_APPROVAL_REQUIRED")
        )
        code, result = self.import_handoff(human_id, response)
        self.assertEqual(code, EXIT_WAITING_FOR_HUMAN)
        self.assertEqual(result["state"], "WAITING_FOR_HUMAN")
        self.assertNotEqual(result["pending_gate_id"], "handoff-reviewer-001")
        self.assertEqual(result["manual_handoff_consumption_count"], 1)
        self.assertEqual(result["external_child_execution_count"], 1)
        self.assertEqual(result["retry_count"], 0)
        new_gate = self.store(human_id).read_approval_record(
            result["pending_gate_id"]
        )
        self.assertEqual(new_gate["action"], "review_decision")
        self.assertEqual(new_gate["status"], "PENDING")
        self.assertEqual(
            self.store(human_id).read_approval_record("handoff-reviewer-001")[
                "status"
            ],
            "CONSUMED",
        )

    def test_terminal_external_smoke_without_pending_handoff_rejects_import(self):
        run_id = "terminal-no-handoff"
        self.prepare(run_id=run_id, behavior="valid")
        self.approve(run_id)
        completed = resume_external_smoke(self.store(run_id))
        self.assertEqual(completed["state"], "APPROVED")
        store = self.store(run_id)
        response = self.base / "terminal-response.json"
        response.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "run_id": run_id,
                    "gate_id": "handoff-reviewer-001",
                    "role": "reviewer",
                    "iteration": 1,
                    "result": self.manual_review_result(),
                }
            ),
            encoding="utf-8",
        )
        state_before = (store.run_dir / "state.json").read_bytes()
        metadata_before = store.read_json("command-metadata.json")

        code, rejected = self.import_handoff(run_id, response)

        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("no pending manual handoff", rejected["error"])
        self.assertEqual((store.run_dir / "state.json").read_bytes(), state_before)
        self.assertEqual(store.read_json("command-metadata.json"), metadata_before)

    def test_approved_child_runs_once_after_consumption_and_never_replays(self):
        self.prepare()
        self.approve()
        result = resume_external_smoke(self.store())
        self.assertEqual(result["state"], "APPROVED")
        self.assertEqual(result["external_child_execution_count"], 1)
        self.assertEqual(result["retry_count"], 0)
        self.assertTrue(result["response_valid"])
        self.assertEqual(result["approval_gate"]["resolution_count"], 1)
        self.assertEqual(result["approval_gate"]["consumption_count"], 1)
        self.assertTrue((self.store().run_dir / "strict-response.json").is_file())
        repeated = resume_external_smoke(self.store())
        self.assertEqual(repeated["external_child_execution_count"], 1)
        regular_files = [path for path in self.store().run_dir.rglob("*") if path.is_file()]
        self.assertLessEqual(len(regular_files), 15)

    def test_prechild_failure_does_not_consume_or_start(self):
        self.prepare()
        self.approve()
        preexisting = self.store().run_dir / "synthetic" / "child-response.json"
        preexisting.write_text("{}", encoding="utf-8")
        with self.assertRaises(ExternalSmokeError):
            resume_external_smoke(self.store())
        gate = BoundApprovalGate(self.store()).describe(SMOKE_GATE_ID)
        self.assertEqual(gate["consumption_count"], 0)
        self.assertEqual(external_smoke_status(self.store())["external_child_execution_count"], 0)

    def test_nonzero_timeout_malformed_and_wrong_schema_fail_closed_once(self):
        cases = (
            ("nonzero", 2.0),
            ("timeout", 0.05),
            ("malformed", 2.0),
            ("wrong-schema", 2.0),
        )
        for behavior, timeout in cases:
            run_id = "failure-{0}".format(behavior)
            with self.subTest(behavior=behavior):
                self.prepare(run_id=run_id, behavior=behavior, timeout=timeout)
                self.approve(run_id)
                result = resume_external_smoke(self.store(run_id))
                self.assertEqual(result["state"], "FAILED")
                self.assertEqual(result["external_child_execution_count"], 1)
                self.assertEqual(result["retry_count"], 0)
                self.assertFalse(result["response_valid"])
                self.assertEqual(result["approval_gate"]["consumption_count"], 1)
                metadata = self.store(run_id).read_json("command-metadata.json")
                if behavior == "nonzero":
                    self.assertEqual(metadata["failure_classification"], "CHILD_NONZERO")
                elif behavior == "timeout":
                    self.assertEqual(metadata["failure_classification"], "CHILD_TIMEOUT")

    def test_failed_run_is_terminal_and_does_not_resume_or_replay(self):
        run_id = "failed-old-run-regression"
        self.prepare(run_id=run_id, behavior="nonzero")
        self.approve(run_id)
        first = resume_external_smoke(self.store(run_id))
        metadata = self.store(run_id).read_json("command-metadata.json")
        self.assertEqual(first["state"], "FAILED")
        repeated = resume_external_smoke(self.store(run_id))
        self.assertEqual(repeated["state"], "FAILED")
        self.assertEqual(repeated["external_child_execution_count"], 1)
        self.assertEqual(self.store(run_id).read_json("command-metadata.json"), metadata)

    def test_sensitive_response_is_scrubbed_and_project_mutation_is_detected(self):
        sensitive_id = "sensitive-run"
        self.prepare(run_id=sensitive_id, behavior="sensitive")
        self.approve(sensitive_id)
        sensitive = resume_external_smoke(self.store(sensitive_id))
        self.assertEqual(sensitive["state"], "FAILED")
        run_text = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in self.store(sensitive_id).run_dir.rglob("*")
            if path.is_file()
        )
        self.assertNotIn("fixture-sensitive-value", run_text)

        mutation_id = "mutation-run"
        self.prepare(run_id=mutation_id, behavior="mutate")
        self.approve(mutation_id)
        mutated = resume_external_smoke(self.store(mutation_id))
        self.assertEqual(mutated["state"], "FAILED")
        metadata = self.store(mutation_id).read_json("command-metadata.json")
        self.assertGreater(metadata["project_mutation_count"], 0)

    def test_cli_approve_list_resume_and_no_acknowledgement_fail_closed(self):
        run_id = "cli-smoke"
        prepared = self.prepare(run_id=run_id)
        view = prepared["approval_gate"]
        common = ["--runs-dir", str(self.runs), "--run-id", run_id]
        approve = [
            "approve",
            *common,
            "--gate-id",
            SMOKE_GATE_ID,
            "--digest",
            view["action_digest"],
            "--role",
            "reviewer",
            "--iteration",
            "1",
            "--capability",
            "local_process",
            "--capability",
            "external_model",
            "--capability",
            "network",
        ]
        failed_code, failed = self.invoke(approve)
        self.assertEqual(failed_code, EXIT_FAILED)
        self.assertIn("acknowledgement", failed["error"])
        approved_code, approved = self.invoke(approve + ["--acknowledge"])
        self.assertEqual(approved_code, EXIT_APPROVED)
        self.assertEqual(approved["external_child_execution_count"], 0)

        list_code, listed = self.invoke(["approvals", *common])
        self.assertEqual(list_code, EXIT_APPROVED)
        self.assertEqual(listed["approvals"][0]["status"], "APPROVED")
        resume_code, resumed = self.invoke(["resume", *common])
        self.assertEqual(resume_code, EXIT_APPROVED)
        self.assertEqual(resumed["external_child_execution_count"], 1)
        second_code, second = self.invoke(["resume", *common])
        self.assertEqual(second_code, EXIT_APPROVED)
        self.assertEqual(second["external_child_execution_count"], 1)


if __name__ == "__main__":
    unittest.main()
