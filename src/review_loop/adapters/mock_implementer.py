"""Deterministic in-memory implementer used only by tests and the mock CLI."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from review_loop.adapters.base import ImplementationResult, ImplementerAdapter


class MockImplementer(ImplementerAdapter):
    def __init__(
        self,
        summaries: Optional[Sequence[str]] = None,
        fail_on_iterations: Sequence[int] = (),
    ) -> None:
        self._summaries = tuple(
            summaries
            if summaries is not None
            else ("initial mock implementation", "mock correction")
        )
        if not self._summaries:
            raise ValueError("mock implementer requires at least one summary")
        self._fail_on_iterations = frozenset(int(item) for item in fail_on_iterations)
        self.calls = 0
        self.call_iterations = []

    def implement(
        self,
        task: str,
        iteration: int,
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ImplementationResult:
        del task, unresolved_findings
        self.calls += 1
        self.call_iterations.append(iteration)
        if iteration in self._fail_on_iterations:
            raise RuntimeError(
                "deterministic mock implementer failure at iteration {0}".format(
                    iteration
                )
            )
        index = min(max(iteration - 1, 0), len(self._summaries) - 1)
        summary = self._summaries[index]
        return ImplementationResult(
            summary=summary,
            changed_files=("mock/change-{0}.txt".format(iteration),),
        )
