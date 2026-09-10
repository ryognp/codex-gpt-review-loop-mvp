"""Stable adapter interfaces for future local model integrations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Sequence

from review_loop.state_machine import ReviewVerdict


@dataclass(frozen=True)
class Finding:
    finding_id: str
    severity: str
    path: str
    line: int
    title: str
    evidence: str
    required_fix: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.finding_id,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "title": self.title,
            "evidence": self.evidence,
            "required_fix": self.required_fix,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Finding":
        return cls(
            finding_id=str(data["id"]),
            severity=str(data["severity"]),
            path=str(data.get("path", "")),
            line=int(data.get("line", 0)),
            title=str(data.get("title", "")),
            evidence=str(data.get("evidence", "")),
            required_fix=str(data.get("required_fix", "")),
        )


@dataclass(frozen=True)
class RecommendedProfile:
    model: str = "mock"
    reasoning: str = "none"
    reason: str = "deterministic local test adapter"

    def to_dict(self) -> Dict[str, str]:
        return {
            "model": self.model,
            "reasoning": self.reasoning,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecommendedProfile":
        return cls(
            model=str(data.get("model", "")),
            reasoning=str(data.get("reasoning", "")),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class ImplementationResult:
    summary: str
    changed_files: Sequence[str] = field(default_factory=tuple)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary,
            "changed_files": list(self.changed_files),
        }


@dataclass(frozen=True)
class ReviewResult:
    verdict: ReviewVerdict
    summary: str
    findings: Sequence[Finding] = field(default_factory=tuple)
    recommended_profile: RecommendedProfile = field(
        default_factory=RecommendedProfile
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "summary": self.summary,
            "findings": [finding.to_dict() for finding in self.findings],
            "recommended_profile": self.recommended_profile.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewResult":
        return cls(
            verdict=ReviewVerdict(data["verdict"]),
            summary=str(data.get("summary", "")),
            findings=tuple(
                Finding.from_dict(item) for item in data.get("findings", [])
            ),
            recommended_profile=RecommendedProfile.from_dict(
                data.get("recommended_profile", {})
            ),
        )


class ImplementerAdapter(ABC):
    """Future implementers receive only the current bounded context."""

    @abstractmethod
    def implement(
        self,
        task: str,
        iteration: int,
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ImplementationResult:
        raise NotImplementedError


class ReviewerAdapter(ABC):
    """Future reviewers consume the current change and check summaries."""

    def review_bundle(self, context_bundle: Mapping[str, Any]) -> ReviewResult:
        """Consume the M1 bounded bundle while preserving the M0 interface."""

        run_state = dict(context_bundle.get("run_state_summary", {}))
        return self.review(
            task=str(context_bundle.get("original_task", "")),
            iteration=int(run_state.get("iteration", 0)),
            change_summary=dict(
                context_bundle.get("current_change_summary", {})
            ),
            checks=dict(context_bundle.get("current_checks_summary", {})),
            unresolved_findings=tuple(
                context_bundle.get("unresolved_blocking_findings", ())
            ),
        )

    @abstractmethod
    def review(
        self,
        task: str,
        iteration: int,
        change_summary: Mapping[str, Any],
        checks: Mapping[str, Any],
        unresolved_findings: Sequence[Mapping[str, Any]],
    ) -> ReviewResult:
        raise NotImplementedError
