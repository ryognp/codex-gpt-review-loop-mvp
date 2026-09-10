"""Small standard-library child process used only by M2 temporary projects."""

import argparse
import json
import os
from pathlib import Path
import sys
import time


def _increment(path):
    current = int(path.read_text(encoding="utf-8")) if path.exists() else 0
    path.write_text(str(current + 1), encoding="utf-8")


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def run_adapter(args):
    request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    project_root = Path(request["project_root"])
    if args.counter_name:
        _increment(project_root / args.counter_name)
    if args.behavior == "sleep":
        time.sleep(2)
    if args.behavior == "nonzero":
        print("fixture adapter failed", file=sys.stderr)
        return 9
    if args.behavior == "missing":
        return 0

    response = Path(args.response)
    if args.behavior == "malformed":
        response.parent.mkdir(parents=True, exist_ok=True)
        response.write_text("{not-json", encoding="utf-8")
        return 0
    if args.behavior == "schema-invalid":
        _write_json(response, {"summary": "missing required fields"})
        return 0

    iteration = int(request["iteration"])
    if args.role == "implementer":
        changed = "artifact-{0}.txt".format(iteration)
        (project_root / changed).write_text(
            "fixture iteration {0}\n".format(iteration), encoding="utf-8"
        )
        payload = {
            "summary": "fixture implementation {0}".format(iteration),
            "changed_files": [changed],
        }
    else:
        if args.review_mode == "changes-then-approve" and iteration == 1:
            verdict = "CHANGES_REQUIRED"
            findings = [
                {
                    "id": "FIXTURE-1",
                    "severity": "HIGH",
                    "path": "artifact-1.txt",
                    "line": 1,
                    "title": "fixture correction",
                    "evidence": "first fixture pass",
                    "required_fix": "run the second bounded iteration",
                }
            ]
        else:
            verdict = "APPROVE"
            findings = []
        payload = {
            "verdict": verdict,
            "summary": "fixture review {0}".format(iteration),
            "findings": findings,
            "recommended_profile": {
                "model": "local-fixture",
                "reasoning": "none",
                "reason": "deterministic M2 test",
            },
        }
    if args.behavior == "sensitive-response":
        payload["summary"] = "api_key=fixture-response-value"
    _write_json(response, payload)
    if args.behavior == "secret-log":
        print("token=fixture-log-value")
        print("Authorization: Bearer fixture-bearer-value", file=sys.stderr)
    return 0


def run_check(args):
    if args.counter:
        _increment(Path(args.counter))
    print(args.output, flush=True)
    if args.emit_sensitive:
        print("api_key=fixture-check-value", flush=True)
    if args.show_env:
        print(os.environ.get(args.show_env, "ABSENT"), flush=True)
    if args.sleep:
        time.sleep(args.sleep)
    if args.exit_code:
        print("fixture check failed", file=sys.stderr)
    return args.exit_code


def run_diff(args):
    if args.counter:
        _increment(Path(args.counter))
    if args.sleep:
        time.sleep(args.sleep)
    if args.mode == "fail":
        print("fixture diff failed", file=sys.stderr)
        return 7
    if args.mode == "binary":
        sys.stdout.buffer.write(b"binary\x00change\xff")
        return 0
    if args.mode == "large":
        sys.stdout.write("D" * args.size)
        return 0
    sys.stdout.write("--- before\n+++ after\n@@ -1 +1 @@\n-old\n+new\n")
    return 0


def build_parser():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="action", required=True)

    adapter = subparsers.add_parser("adapter")
    adapter.add_argument("--role", choices=("implementer", "reviewer"), required=True)
    adapter.add_argument("--request", required=True)
    adapter.add_argument("--response", required=True)
    adapter.add_argument(
        "--behavior",
        choices=(
            "success",
            "nonzero",
            "sleep",
            "missing",
            "malformed",
            "schema-invalid",
            "secret-log",
            "sensitive-response",
        ),
        default="success",
    )
    adapter.add_argument(
        "--review-mode",
        choices=("approve", "changes-then-approve"),
        default="approve",
    )
    adapter.add_argument("--counter-name")

    check = subparsers.add_parser("check")
    check.add_argument("--counter")
    check.add_argument("--exit-code", type=int, default=0)
    check.add_argument("--sleep", type=float, default=0)
    check.add_argument("--output", default="fixture check output")
    check.add_argument("--emit-sensitive", action="store_true")
    check.add_argument("--show-env")

    diff = subparsers.add_parser("diff")
    diff.add_argument("--mode", choices=("text", "large", "binary", "fail"), default="text")
    diff.add_argument("--size", type=int, default=4096)
    diff.add_argument("--sleep", type=float, default=0)
    diff.add_argument("--counter")
    return parser


def main():
    args = build_parser().parse_args()
    if args.action == "adapter":
        return run_adapter(args)
    if args.action == "check":
        return run_check(args)
    return run_diff(args)


if __name__ == "__main__":
    raise SystemExit(main())
