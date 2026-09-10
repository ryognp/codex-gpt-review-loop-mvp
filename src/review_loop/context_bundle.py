"""Pure construction of the bounded context passed to a reviewer."""

from __future__ import annotations

from copy import deepcopy
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence

from review_loop.run_store import sanitize_for_storage


_BLOCKING_SEVERITIES = frozenset({"BLOCKER", "HIGH"})
_RESOLVED_STATUSES = frozenset({"CLOSED", "FIXED", "RESOLVED"})
_FINDING_FIELDS = (
    "id",
    "severity",
    "path",
    "line",
    "title",
    "evidence",
    "required_fix",
)
_OMITTED_CONTEXT_KEYS = frozenset(
    {
        "stdout",
        "stderr",
        "raw_stdout",
        "raw_stderr",
        "full_stdout",
        "full_stderr",
        "conversation_history",
        "all_iterations",
        "step_results",
        "command",
        "commands",
        "adapter_execution",
    }
)
_MAX_CONTEXT_STRING = 8192
_MAX_CONTEXT_ITEMS = 64


def unresolved_blocking_findings(
    previous_review: Optional[Mapping[str, Any]],
    resolved_finding_ids: Sequence[str] = (),
) -> Sequence[Dict[str, Any]]:
    """Return only unresolved BLOCKER/HIGH findings from one prior review."""

    if not previous_review:
        return ()
    resolved_ids = {str(item) for item in resolved_finding_ids}
    result = []
    for raw_finding in previous_review.get("findings", ()):
        finding = dict(raw_finding)
        finding_id = str(finding.get("id", ""))
        status = str(finding.get("status", "")).upper()
        if str(finding.get("severity", "")).upper() not in _BLOCKING_SEVERITIES:
            continue
        if finding_id in resolved_ids or finding.get("resolved") is True:
            continue
        if status in _RESOLVED_STATUSES:
            continue
        result.append(
            {
                field: deepcopy(finding[field])
                for field in _FINDING_FIELDS
                if field in finding
            }
        )
    return tuple(result)


def _state_value(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _short_state_summary(run_state: Any) -> Dict[str, Any]:
    if isinstance(run_state, Mapping):
        source = run_state
    else:
        source = {
            "run_id": getattr(run_state, "run_id"),
            "state": getattr(run_state, "state"),
            "iteration": getattr(run_state, "iteration"),
            "max_iterations": getattr(run_state, "max_iterations"),
            "completed_steps": getattr(run_state, "completed_steps", ()),
        }

    iteration = int(source.get("iteration", 0))
    max_iterations = int(source.get("max_iterations", 0))
    return {
        "run_id": str(source.get("run_id", "")),
        "state": str(_state_value(source.get("state", ""))),
        "iteration": iteration,
        "max_iterations": max_iterations,
        "iterations_remaining": max(0, max_iterations - iteration),
        "completed_step_count": len(source.get("completed_steps", ())),
    }


def _bounded_context_value(value: Any, key: str = "") -> Any:
    """Remove raw logs/secrets and cap nested context without mutating input."""

    sanitized = sanitize_for_storage(value)
    if isinstance(sanitized, Mapping):
        result: Dict[str, Any] = {}
        for raw_key, item in sanitized.items():
            item_key = str(raw_key)
            if item_key.lower() in _OMITTED_CONTEXT_KEYS:
                continue
            result[item_key] = _bounded_context_value(item, item_key)
        return result
    if isinstance(sanitized, list):
        return [
            _bounded_context_value(item, key)
            for item in sanitized[:_MAX_CONTEXT_ITEMS]
        ]
    if isinstance(sanitized, str):
        limit = 1024 if key.lower() in ("stdout_tail", "stderr_tail") else _MAX_CONTEXT_STRING
        return sanitized[:limit]
    return deepcopy(sanitized)


def build_context_bundle(
    *,
    original_task: str,
    policy_snapshot: Mapping[str, Any],
    current_change_summary: Mapping[str, Any],
    current_checks_summary: Mapping[str, Any],
    previous_review: Optional[Mapping[str, Any]],
    run_state: Any,
    resolved_finding_ids: Sequence[str] = (),
    adapter_summary: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the complete, history-free reviewer input for one iteration."""

    result = {
        "original_task": _bounded_context_value(str(original_task)),
        "policy_snapshot": _bounded_context_value(dict(policy_snapshot)),
        "current_change_summary": _bounded_context_value(
            dict(current_change_summary)
        ),
        "current_checks_summary": _bounded_context_value(
            dict(current_checks_summary)
        ),
        "unresolved_blocking_findings": list(
            _bounded_context_value(
                list(
                    unresolved_blocking_findings(
                        previous_review,
                        resolved_finding_ids=resolved_finding_ids,
                    )
                )
            )
        ),
        "run_state_summary": _short_state_summary(run_state),
    }
    if adapter_summary is not None:
        result["adapter_summary"] = _bounded_context_value(
            dict(adapter_summary)
        )
    return result


# Descriptive alias retained for callers that prefer the reviewer-specific name.
build_review_context = build_context_bundle
