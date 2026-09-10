"""Deterministic, local-only M1 mock scenario definitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from review_loop.adapters.base import (
    Finding,
    ImplementerAdapter,
    ReviewResult,
    ReviewerAdapter,
)
from review_loop.adapters.mock_implementer import MockImplementer
from review_loop.adapters.mock_reviewer import MockReviewer
from review_loop.state_machine import ReviewVerdict


CheckFunction = Callable[[int, Mapping[str, Any]], Mapping[str, Any]]

SCENARIO_NAMES = (
    "immediate_approve",
    "changes_then_approve",
    "check_failure",
    "implementer_failure",
    "reviewer_failure",
    "human_approval_required",
)


@dataclass(frozen=True)
class MockScenario:
    implementer: ImplementerAdapter
    reviewer: ReviewerAdapter
    check: CheckFunction


def passing_check(
    iteration: int, change_summary: Mapping[str, Any]
) -> Mapping[str, Any]:
    del change_summary
    return {
        "passed": True,
        "summary": "mock checks passed for iteration {0}".format(iteration),
        "commands": [],
    }


def failing_check(
    iteration: int, change_summary: Mapping[str, Any]
) -> Mapping[str, Any]:
    del change_summary
    return {
        "passed": False,
        "summary": "deterministic mock check failure at iteration {0}".format(
            iteration
        ),
        "commands": [],
    }


def _review(verdict: ReviewVerdict, summary: str) -> ReviewResult:
    return ReviewResult(verdict=verdict, summary=summary)


def _changes_then_approve_reviewer() -> MockReviewer:
    finding = Finding(
        finding_id="R-001",
        severity="HIGH",
        path="mock/change-1.txt",
        line=1,
        title="Mock blocking finding",
        evidence="the first mock pass intentionally leaves one issue",
        required_fix="apply the deterministic mock correction",
    )
    return MockReviewer(
        responses=(
            ReviewResult(
                verdict=ReviewVerdict.CHANGES_REQUIRED,
                summary="one deterministic correction is required",
                findings=(finding,),
            ),
            _review(ReviewVerdict.APPROVE, "mock correction accepted"),
        )
    )


def create_mock_scenario(name: str) -> MockScenario:
    """Return fresh process-local components for a named deterministic flow."""

    if name not in SCENARIO_NAMES:
        raise ValueError("unsupported mock scenario: {0}".format(name))

    if name == "immediate_approve":
        return MockScenario(
            MockImplementer(),
            MockReviewer(
                responses=(
                    _review(ReviewVerdict.APPROVE, "initial change accepted"),
                )
            ),
            passing_check,
        )
    if name == "changes_then_approve":
        return MockScenario(
            MockImplementer(), _changes_then_approve_reviewer(), passing_check
        )
    if name == "check_failure":
        return MockScenario(
            MockImplementer(), _changes_then_approve_reviewer(), failing_check
        )
    if name == "implementer_failure":
        return MockScenario(
            MockImplementer(fail_on_iterations=(1,)),
            _changes_then_approve_reviewer(),
            passing_check,
        )
    if name == "reviewer_failure":
        return MockScenario(
            MockImplementer(),
            MockReviewer(
                responses=(
                    _review(ReviewVerdict.APPROVE, "unreachable approval"),
                ),
                fail_on_iterations=(1,),
            ),
            passing_check,
        )

    return MockScenario(
        MockImplementer(),
        MockReviewer(
            responses=(
                _review(
                    ReviewVerdict.HUMAN_APPROVAL_REQUIRED,
                    "operator confirmation is required",
                ),
            )
        ),
        passing_check,
    )
