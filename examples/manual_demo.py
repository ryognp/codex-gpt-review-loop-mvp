"""Run a sample manual handoff and a required check without a model or account."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "manual-demo"
GREETING = "Hello, reviewer!\n"


def run_cli(workspace, *args, expected_exit):
    env = {"PYTHONPATH": str(ROOT / "src")}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "review_loop.cli", *args],
        cwd=workspace,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    if completed.returncode != expected_exit:
        details = completed.stderr + completed.stdout
        raise RuntimeError(f"{args[0]} exited {completed.returncode}: {details}")
    return json.loads(completed.stdout)


def manual_adapter(role):
    return {
        "adapter": "manual",
        "adapter_id": f"demo-{role}",
        "role": role,
        "capabilities": [],
        "requires_human_approval": True,
        "timeout_seconds": 30,
    }


def project_config(project, runs_dir):
    return {
        "schema_version": 1,
        "project_id": "greeting-demo",
        "project_root": str(project),
        "runs_dir": str(runs_dir),
        "implementer": manual_adapter("implementer"),
        "reviewer": manual_adapter("reviewer"),
        "checks": [
            {
                "check_id": "greeting",
                "argv": [sys.executable, "-I", "-B", "check_greeting.py"],
                "cwd": ".",
                "timeout_seconds": 5,
                "required": True,
                "environment_allowlist": [],
                "shell": False,
            }
        ],
        "change_capture": None,
        "max_iterations": 2,
        "policy": {
            "optional_check_failure": "fail",
            "external_model": "deny",
            "network": "deny",
            "credential_access": "deny",
            "project_write": "deny",
            "production": "deny",
            "git_write": "deny",
            "docker": "deny",
            "package_install": "deny",
        },
    }


def exported_request(workspace, run_args, role):
    status = run_cli(workspace, "handoff-export", *run_args, expected_exit=3)
    request_path = Path(status["handoff_export"]["request_json"])
    request = json.loads(request_path.read_text(encoding="utf-8"))
    if status["state"] != "WAITING_FOR_HUMAN" or request["role"] != role:
        raise RuntimeError(f"expected a pending {role} handoff")
    print(f"WAITING_FOR_HUMAN ({role})")
    return request


def response_file(workspace, request, result):
    # Copy the request identity exactly. The result is the only new content.
    fields = ("schema_version", "run_id", "gate_id", "role", "iteration")
    response = {field: request[field] for field in fields}
    response["result"] = result
    path = workspace / f"{request['role']}-response.json"
    path.write_text(json.dumps(response, indent=2), encoding="utf-8")
    return str(path)


def main():
    with tempfile.TemporaryDirectory(prefix="review-loop-demo-") as temporary:
        workspace = Path(temporary).resolve()
        project = workspace / "project"
        project.mkdir()
        message = project / "message.txt"
        message.write_text("Hello!\n", encoding="utf-8")
        (project / "check_greeting.py").write_text(
            "from pathlib import Path\n"
            "actual = Path('message.txt').read_text(encoding='utf-8')\n"
            f"if actual != {GREETING!r}:\n"
            "    raise SystemExit('The greeting does not match.')\n",
            encoding="utf-8",
        )
        runs_dir = workspace / "runs"
        run_args = ["--runs-dir", str(runs_dir), "--run-id", RUN_ID]
        config_path = workspace / "project.json"
        config_path.write_text(
            json.dumps(project_config(project, runs_dir)), encoding="utf-8"
        )
        run_cli(
            workspace,
            "start",
            "--project-config",
            str(config_path),
            "--run-id",
            RUN_ID,
            "--task",
            "Update the greeting in message.txt.",
            expected_exit=3,
        )

        implementer_request = exported_request(workspace, run_args, "implementer")
        # The demo supplies the edit and response a person would normally provide.
        message.write_text(GREETING, encoding="utf-8")
        implementation = response_file(
            workspace,
            implementer_request,
            {"summary": "Updated the greeting.", "changed_files": ["message.txt"]},
        )
        run_cli(
            workspace, "handoff-import", *run_args, "--response", implementation,
            expected_exit=3,
        )

        reviewer_request = exported_request(workspace, run_args, "reviewer")
        review = response_file(
            workspace,
            reviewer_request,
            {
                "verdict": "APPROVE",
                "summary": "The required greeting check passed.",
                "findings": [],
                "recommended_profile": {
                    "model": "manual",
                    "reasoning": "none",
                    "reason": "Fixed demo response.",
                },
            },
        )
        final = run_cli(
            workspace, "handoff-import", *run_args, "--response", review,
            expected_exit=0,
        )
        if final["state"] != "APPROVED" or final["iteration"] != 1:
            raise RuntimeError(f"expected approval on iteration one, got {final}")
        print("APPROVED (1 iteration)")


if __name__ == "__main__":
    main()
