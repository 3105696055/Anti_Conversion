"""
Quality Gate — 基于 ARGUE 六维评分框架的通过判定。

支持动态维度配置，不再硬编码特定维度名称。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from anti_conver.core.scoring import (
    SCORING_DIMENSIONS,
    MIN_PASSING_SCORE,
    MAX_SCORE,
)


@dataclass
class GateResult:
    """Gate decision result."""

    passed: bool
    reason: str
    scores: Dict[str, float]
    total_score: float = 0.0
    average_score: float = 0.0
    failed_dimensions: List[str] = field(default_factory=list)
    excellent_dimensions: List[str] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)
    depth_questions: List[dict] = field(default_factory=list)
    dimension_reasonings: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "reason": self.reason,
            "scores": self.scores,
            "total_score": self.total_score,
            "average_score": self.average_score,
            "failed_dimensions": self.failed_dimensions,
            "excellent_dimensions": self.excellent_dimensions,
            "recommendations": self.recommendations,
            "depth_questions": self.depth_questions,
        }


class QualityGate:
    """Evaluates whether an argument passes the depth threshold."""

    def __init__(
        self,
        pass_threshold: float = MIN_PASSING_SCORE,
        excellent_threshold: float = 8.0,
        dimensions: Optional[Dict[str, dict]] = None,
    ):
        self.pass_threshold = pass_threshold
        self.excellent_threshold = excellent_threshold
        self.dimensions = dimensions or SCORING_DIMENSIONS

    def evaluate(
        self,
        scores: Dict[str, float],
        depth_questions: Optional[List[dict]] = None,
        dimension_reasonings: Optional[Dict[str, str]] = None,
    ) -> GateResult:
        """Evaluate whether argument passes quality gate.

        Two failure modes:
        1. shallow_dimensions — any dimension < pass_threshold
        2. unanswered_depth_questions — any depth_question with status "missing"
        """
        normalized_scores = self._normalize_scores(scores)
        total = sum(normalized_scores.values())
        avg = total / len(normalized_scores) if normalized_scores else 0.0

        failed_dims = [
            dim for dim, score in normalized_scores.items()
            if score < self.pass_threshold
        ]
        excellent_dims = [
            dim for dim, score in normalized_scores.items()
            if score >= self.excellent_threshold
        ]

        normalized_dq = self._normalize_dq(depth_questions or [])
        blocking_dq = [q for q in normalized_dq if q.get("status") == "missing"]

        reasonings = dimension_reasonings or {}

        # ── Failure: shallow dimensions ──
        if failed_dims:
            recs = []
            for dim in failed_dims:
                dim_name = dim
                dim_def = self.dimensions.get(dim, {})
                tier = dim_def.get("tier_name", "")
                prefix = f"[{tier}] " if tier else ""
                reasoning = reasonings.get(dim, "")
                recs.append(
                    f"{prefix}{dim_name} ({normalized_scores[dim]:.0f}/10): "
                    f"{reasoning[:120] if reasoning else '需要深化'}"
                )
            recs.append("请针对以上维度深化论证后重新提交。")

            return GateResult(
                passed=False,
                reason="shallow_dimensions",
                scores=normalized_scores,
                total_score=total,
                average_score=avg,
                failed_dimensions=failed_dims,
                excellent_dimensions=excellent_dims,
                recommendations=recs,
                depth_questions=normalized_dq,
                dimension_reasonings=reasonings,
            )

        # ── Failure: unanswered depth questions ──
        if blocking_dq:
            recs = []
            for q in blocking_dq:
                dim = q.get("source_dimension", "")
                recs.append(
                    f"【{dim}】{q.get('question', '未命名追问')[:100]}"
                    f" — {q.get('why_it_matters', '')[:80]}"
                )

            return GateResult(
                passed=False,
                reason="unanswered_depth_questions",
                scores=normalized_scores,
                total_score=total,
                average_score=avg,
                failed_dimensions=[],
                excellent_dimensions=excellent_dims,
                recommendations=recs or ["仍有关键追问缺失。"],
                depth_questions=normalized_dq,
                dimension_reasonings=reasonings,
            )

        # ── Pass ──
        return GateResult(
            passed=True,
            reason="depth_passed",
            scores=normalized_scores,
            total_score=total,
            average_score=avg,
            failed_dimensions=[],
            excellent_dimensions=excellent_dims,
            recommendations=["全部维度通过深度标准，且没有缺失的关键追问。"],
            depth_questions=normalized_dq,
            dimension_reasonings=reasonings,
        )

    def _normalize_scores(self, scores: Dict[str, float]) -> Dict[str, float]:
        """Ensure all expected dimensions exist and are numeric."""
        normalized: Dict[str, float] = {}
        for dim in self.dimensions:
            try:
                normalized[dim] = float(scores.get(dim, 0))
            except (TypeError, ValueError):
                normalized[dim] = 0.0
        return normalized

    @staticmethod
    def _normalize_dq(questions: List[dict]) -> List[dict]:
        """Normalize depth questions, filtering invalid entries."""
        valid_statuses = {"answered", "not_deep_enough", "missing"}
        normalized = []
        for q in questions:
            if not isinstance(q, dict):
                continue
            status = str(q.get("status", "missing")).strip()
            normalized.append({
                "target": str(q.get("target", "mechanism")).strip(),
                "question": str(q.get("question", "")).strip(),
                "why_it_matters": str(q.get("why_it_matters", "")).strip(),
                "status": status if status in valid_statuses else "missing",
                "required_revision": str(q.get("required_revision", "")).strip(),
                "source_dimension": str(q.get("source_dimension", "")).strip(),
            })
        return [q for q in normalized if q["question"]]
