"""Deterministic reviewer that requests one fix and then approves by default."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from review_loop.adapters.base import (
    Finding,
    RecommendedProfile,
    ReviewResult,
    ReviewerAdapter,
)
from review_loop.state_machine import ReviewVerdict


def _default_responses() -> Sequence[ReviewResult]:
    return (
        ReviewResult(
            verdict=ReviewVerdict.CHANGES_REQUIRED,
            summary="one deterministic correction is required",
            findings=(
                Finding(
                    finding_id="R-001",
                    severity="HIGH",
                    path="mock/change-1.txt",
                    line=1,
                    title="Mock blocking finding",
                    evidence="the first mock pass intentionally leaves one issue",
                    required_fix="apply the deterministic mock correction",
                ),
            ),
            recommended_profile=RecommendedProfile(),
        ),
        ReviewResult(
            verdict=ReviewVerdict.APPROVE,
            summary="mock correction accepted",
            findings=(),
            recommended_profile=RecommendedProfile(),
        ),
    )


class MockReviewer(ReviewerAdapter):
    def __init__(
        self,
        responses: Optional[Sequence[ReviewResult]] = None,
        fail_on_iterations: Sequence[int] = (),
    ) -> None:
        self._responses = tuple(
            responses if responses is not None else _default_responses()
        )
        if not self._responses:
            raise ValueError("mock reviewer requires at least one response")
        self._fail_on_iterations = frozenset(int(item) for item in fail_on_iterations)
        self.calls = 0
        self.call_iterations = []

    def review(
        self,
        task: str,
        iteration: int,
        change_summary: Mapping[str, Any],
        checks: Mapping[str, Any],
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ReviewResult:
        del task, change_summary, checks, unresolved_findings
        self.calls += 1
        self.call_iterations.append(iteration)
        if iteration in self._fail_on_iterations:
            raise RuntimeError(
                "deterministic mock reviewer failure at iteration {0}".format(
                    iteration
                )
            )
        index = iteration - 1
        if index < 0 or index >= len(self._responses):
            raise RuntimeError("mock reviewer response sequence is exhausted")
        return self._responses[index]
