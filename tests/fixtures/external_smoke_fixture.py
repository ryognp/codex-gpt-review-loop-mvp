"""Deterministic child used only by M3 temporary-directory smoke tests."""

import argparse
import json
from pathlib import Path
import sys
import time


def valid_response():
    return {
        "verdict": "APPROVE",
        "summary": "synthetic fixture review accepted",
        "findings": [],
        "recommended_profile": {
            "model": "fixture-model",
            "reasoning": "none",
            "reason": "deterministic M3 fixture",
        },
    }


def claude_envelope(*, result=None, structured_output=None, is_error=False):
    """Synthetic clone of the discovered Claude ``--output-format json`` envelope."""

    envelope = {
        "api_error_status": None,
        "duration_api_ms": 0,
        "duration_ms": 1,
        "fast_mode_disabled_reason": "fixture",
        "fast_mode_state": "off",
        "is_error": is_error,
        "modelUsage": {},
        "num_turns": 1,
        "permission_denials": [],
        "queued_turn_count": 0,
        "result": result,
        "session_id": "00000000-0000-0000-0000-000000000000",
        "stop_reason": "stop_sequence",
        "subagent_stats": {},
        "subtype": "success",
        "terminal_reason": "api_error" if is_error else "success",
        "total_cost_usd": 0,
        "type": "result",
        "usage": {},
        "uuid": "00000000-0000-0000-0000-000000000000",
    }
    if structured_output is not None:
        envelope["structured_output"] = structured_output
    return envelope


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--response", required=True)
    parser.add_argument("--consumption", required=True)
    parser.add_argument("--behavior", required=True)
    parser.add_argument("--protected-project")
    args = parser.parse_args()

    if not Path(args.consumption).is_file():
        print("consumption evidence was not present before child start", file=sys.stderr)
        return 14
    request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    if request.get("request_kind") != "synthetic_reviewer_smoke":
        print("request was not synthetic", file=sys.stderr)
        return 15
    if args.behavior == "timeout":
        time.sleep(2)
    if args.behavior == "nonzero":
        print("fixture external failure", file=sys.stderr)
        return 9
    if args.behavior == "claude-login":
        print(
            json.dumps(
                claude_envelope(
                    result="Not logged in · Please run /login", is_error=True
                )
            )
        )
        return 1
    if args.behavior == "claude-envelope-valid":
        print(json.dumps(claude_envelope(result=json.dumps(valid_response()))))
        return 0
    if args.behavior == "claude-structured-valid":
        print(
            json.dumps(
                claude_envelope(
                    result="unused", structured_output=valid_response()
                )
            )
        )
        return 0
    if args.behavior == "claude-envelope-invalid":
        envelope = claude_envelope(result=None)
        envelope.pop("result")
        print(json.dumps(envelope))
        return 0
    if args.behavior == "claude-inner-invalid":
        print(
            json.dumps(
                claude_envelope(result=json.dumps({"verdict": "APPROVE"}))
            )
        )
        return 0
    if args.behavior == "mutate":
        Path(args.protected_project, "unexpected.txt").write_text(
            "unexpected mutation\n", encoding="utf-8"
        )

    response = Path(args.response)
    response.parent.mkdir(parents=True, exist_ok=True)
    if args.behavior == "malformed":
        response.write_text("{bad-json", encoding="utf-8")
    elif args.behavior == "wrong-schema":
        response.write_text(json.dumps({"verdict": "APPROVE"}), encoding="utf-8")
    elif args.behavior == "sensitive":
        payload = valid_response()
        payload["summary"] = "api_key=fixture-sensitive-value"
        response.write_text(json.dumps(payload), encoding="utf-8")
    else:
        response.write_text(json.dumps(valid_response()), encoding="utf-8")
    print("fixture external child completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
