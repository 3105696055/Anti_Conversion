"""
AntiConver — 并行对抗性分析引擎。

基于 ARGUE 六维评分框架 + 六维平行 Devil Advocate。

核心变化（v2）：
- 六维并行 Judge（每个维度独立 LLM 调用 → asyncio.gather）
- 六维并行 Devil Advocate（每个维度独立攻击 → asyncio.gather）
- 逐维度回调支持（为 SSE 流式推送做准备）
- 中间文本存档（每轮分析结果持久化）
- 可配置并发数（Semaphore 控制）
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from anti_conver.agents.judge import JudgeAgent
from anti_conver.agents.devil_advocate import DevilAdvocateAgent
from anti_conver.core.debate_graph import DebateGraph, DebateTurn, Criticism
from anti_conver.core.quality_gate import QualityGate, GateResult
from anti_conver.core.scoring import (
    SCORING_DIMENSIONS,
    MIN_PASSING_SCORE,
    DepthScores,
)
from anti_conver.llm_client import get_model_client


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class TraceEvent:
    """One observable step in the adversarial analysis."""
    stage: str
    agent: str
    round_number: Optional[int] = None
    dimension: Optional[str] = None
    input_summary: Dict[str, Any] = field(default_factory=dict)
    output: Any = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "agent": self.agent,
            "round": self.round_number,
            "dimension": self.dimension,
            "input_summary": self.input_summary,
            "output": self.output,
            "created_at": self.created_at,
        }


@dataclass
class RoundRecord:
    """Persistent record of one analysis round."""
    round_number: int
    scores: Dict[str, float]
    total_score: float
    gate_result: GateResult
    criticisms: List[Dict[str, Any]] = field(default_factory=list)
    depth_questions: List[Dict[str, Any]] = field(default_factory=list)
    dimension_reasonings: Dict[str, str] = field(default_factory=dict)
    trace_events: List[TraceEvent] = field(default_factory=list)
    timestamp: str = field(default_factory=utc_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "round_number": self.round_number,
            "scores": self.scores,
            "total_score": self.total_score,
            "passed": self.gate_result.passed,
            "reason": self.gate_result.reason,
            "failed_dimensions": self.gate_result.failed_dimensions,
            "criticisms": self.criticisms,
            "depth_questions": self.depth_questions,
            "dimension_reasonings": self.dimension_reasonings,
            "timestamp": self.timestamp,
        }


@dataclass
class AnalysisResult:
    """Result of an adversarial analysis session."""
    task_id: str = ""
    topic: str = ""
    passed: bool = False
    pass_reason: str = ""
    scores: Dict[str, float] = field(default_factory=dict)
    total_score: float = 0.0
    rounds: int = 0
    criticisms: List[Dict[str, Any]] = field(default_factory=list)
    depth_questions: List[Dict[str, Any]] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)
    trace_events: List[TraceEvent] = field(default_factory=list)
    round_records: List[RoundRecord] = field(default_factory=list)
    converged: bool = False
    convergence_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "topic": self.topic,
            "passed": self.passed,
            "pass_reason": self.pass_reason,
            "scores": self.scores,
            "total_score": self.total_score,
            "rounds": self.rounds,
            "criticisms": self.criticisms,
            "depth_questions": self.depth_questions,
            "recommendations": self.recommendations,
            "trace_events": [e.to_dict() for e in self.trace_events],
            "round_records": [r.to_dict() for r in self.round_records],
            "converged": self.converged,
            "convergence_reason": self.convergence_reason,
        }


# ---------------------------------------------------------------------------
# Callback types
# ---------------------------------------------------------------------------

# Called when a single dimension's Judge evaluation completes
DimensionScoreCallback = Callable[[int, str, float, str], Any]
# Called when a single dimension's criticism completes
DimensionCriticismCallback = Callable[[int, str, List[Dict[str, Any]]], Any]
# Called for each trace event
TraceCallback = Callable[[TraceEvent], Any]
# Called for progress events
ProgressCallback = Callable[[Dict[str, Any]], Any]


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class AntiConver:
    """
    Parallel adversarial analysis engine.

    Architecture:
    ┌──────────┐    ┌──────────┐    ┌──────────┐
    │ Judge(D1) │    │ Judge(D2) │    │ Judge(D6) │  ← 6 parallel Judge calls
    └────┬─────┘    └────┬─────┘    └────┬─────┘
         │               │               │
         └───────────┬───┴───────────────┘
                     │ aggregate
                     ▼
              ┌─────────────┐
              │ QualityGate  │
              └──────┬──────┘
                     │ FAILED
                     ▼
    ┌──────────┐    ┌──────────┐    ┌──────────┐
    │  DA(D1)   │    │  DA(D2)   │    │  DA(D6)  │  ← 6 parallel DA calls
    └────┬─────┘    └────┬─────┘    └────┬─────┘
         │               │               │
         └───────────┬───┴───────────────┘
                     │ aggregate
                     ▼
              ┌─────────────┐
              │  User Revise │
              └──────┬──────┘
                     │ loop until converge or max_rounds
    """

    def __init__(
        self,
        max_rounds: int = 5,
        min_rounds: int = 2,
        max_concurrency: int = 3,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ):
        self.max_rounds = max_rounds
        self.min_rounds = min_rounds
        self.max_concurrency = max_concurrency
        self.judge = JudgeAgent(
            api_key=api_key,
            model=model,
            max_concurrency=max_concurrency,
        )
        self.devil_advocate = DevilAdvocateAgent(
            api_key=api_key,
            model=model,
            max_concurrency=max_concurrency,
        )
        self.gate = QualityGate()

    # ── Public API ────────────────────────────────────────────────────

    async def analyze(
        self,
        topic: str,
        content: str,
        novelty_assets: Optional[List[Dict[str, Any]]] = None,
        materials: Optional[List[Dict[str, Any]]] = None,
        human_interventions: Optional[List[Dict[str, Any]]] = None,
        progress_callback: Optional[ProgressCallback] = None,
        trace_callback: Optional[TraceCallback] = None,
        dimension_score_callback: Optional[DimensionScoreCallback] = None,
        dimension_criticism_callback: Optional[DimensionCriticismCallback] = None,
    ) -> AnalysisResult:
        """
        Run parallel adversarial analysis.

        Args:
            topic: The argument topic
            content: The argument content
            novelty_assets: Novelty claims/assets
            materials: Reference materials
            human_interventions: Runtime human inputs
            progress_callback: Called for phase transitions
            trace_callback: Called for each trace event
            dimension_score_callback: Called when each dimension score arrives
            dimension_criticism_callback: Called when each dimension criticism arrives

        Returns:
            AnalysisResult with full analysis history
        """
        task_id = str(uuid.uuid4())
        interventions = list(human_interventions or [])
        trace_events: List[TraceEvent] = []
        round_records: List[RoundRecord] = []
        debate_graph = DebateGraph()
        gate_result: Optional[GateResult] = None
        completed_rounds = 0
        all_criticisms: List[Dict[str, Any]] = []

        def record_trace(
            stage: str,
            agent: str,
            round_number: Optional[int] = None,
            dimension: Optional[str] = None,
            input_summary: Optional[Dict[str, Any]] = None,
            output: Any = None,
        ) -> TraceEvent:
            event = TraceEvent(
                stage=stage,
                agent=agent,
                round_number=round_number,
                dimension=dimension,
                input_summary=input_summary or {},
                output=output or {},
            )
            trace_events.append(event)
            if trace_callback:
                feedback = trace_callback(event)
                if feedback and isinstance(feedback, dict):
                    interventions.append(feedback)
            return event

        def emit(step: str, label: str, status: str, message: str = "", round_number: Optional[int] = None) -> None:
            if progress_callback:
                progress_callback({
                    "step": step,
                    "label": label,
                    "status": status,
                    "message": message,
                    "round_number": round_number,
                })

        novelty_assets = novelty_assets or []
        materials = materials or []

        # ── Main adversarial loop ──────────────────────────────────

        for round_num in range(1, self.max_rounds + 1):
            completed_rounds = round_num

            # ═══ Phase 1: Parallel Judge (6 dimensions) ═══
            emit("judge", "Judge", "started", f"Round {round_num}", round_num)

            judge_input = {
                "topic": topic,
                "content": content,
                "novelty_assets": novelty_assets,
                "previous_criticisms": all_criticisms,
                "human_interventions": interventions,
            }

            # Run all dimensions in parallel via the Judge agent
            judge_output = await self.judge.process(judge_input)

            # Extract dimension-level results for callbacks
            dim_reasonings = judge_output.get("dimension_reasonings", {})
            quality_scores = judge_output.get("quality_scores", {})

            # Fire per-dimension callbacks
            for dim, score in quality_scores.items():
                if dimension_score_callback:
                    try:
                        dimension_score_callback(
                            round_num, dim, score,
                            dim_reasonings.get(dim, "")
                        )
                    except Exception:
                        pass  # Don't let callback errors break the engine

            record_trace(
                stage="judge", agent="judge", round_number=round_num,
                input_summary={"content_chars": len(content)},
                output={
                    "scores": quality_scores,
                    "passed": judge_output.get("passed"),
                    "dimension_reasonings": dim_reasonings,
                },
            )

            # ═══ Phase 2: Gate ═══
            gate_result = self.gate.evaluate(
                scores=quality_scores,
                depth_questions=judge_output.get("depth_questions", []),
                dimension_reasonings=dim_reasonings,
            )

            emit(
                "judge", "Judge", "completed",
                f"passed={gate_result.passed}, score={gate_result.total_score:.1f}/{len(SCORING_DIMENSIONS)*10}",
                round_num,
            )

            # ── Round record (intermediate text archive) ──
            round_records.append(RoundRecord(
                round_number=round_num,
                scores=quality_scores,
                total_score=gate_result.total_score,
                gate_result=gate_result,
                depth_questions=gate_result.depth_questions,
                dimension_reasonings=dim_reasonings,
            ))

            # ═══ Check: passed + min_rounds + converged? ═══
            if gate_result.passed and round_num >= self.min_rounds:
                is_converged, conv_reason = debate_graph.check_convergence()
                if is_converged:
                    break

            # ═══ Phase 3: Parallel Devil Advocate (6 dimensions) ═══
            if not gate_result.passed:
                emit("devil_advocate", "Devil Advocate", "started", "", round_num)

                # Collect previous criticisms for dedup
                previous_criticisms = []
                for turn in debate_graph.turns:
                    for c in turn.criticisms:
                        previous_criticisms.append({
                            "dimension": c.dimension,
                            "question": c.question,
                        })

                da_output = await self.devil_advocate.process({
                    "task_id": task_id,
                    "round": round_num,
                    "content": content,
                    "topic": topic,
                    "materials": materials,
                    "previous_criticisms": previous_criticisms,
                    "human_interventions": interventions,
                })

                round_criticisms = da_output.get("criticisms", [])
                all_criticisms.extend(round_criticisms)

                # Fire per-dimension criticism callbacks
                # Group by dimension
                dim_crit_map: Dict[str, List[Dict]] = {}
                for c in round_criticisms:
                    dim = c.get("dimension", "unknown")
                    dim_crit_map.setdefault(dim, []).append(c)

                for dim, crits in dim_crit_map.items():
                    if dimension_criticism_callback:
                        try:
                            dimension_criticism_callback(round_num, dim, crits)
                        except Exception:
                            pass

                # Update debate graph
                turn = DebateTurn(
                    turn_id=str(uuid.uuid4()),
                    round_number=round_num,
                    agent_id="devil_advocate",
                    criticisms=[
                        Criticism(
                            criticism_id=f"C{len(debate_graph.turns) * 10 + i + 1}",
                            dimension=c.get("dimension", "unknown"),
                            question=c.get("question", ""),
                            analysis=c.get("analysis", ""),
                            consequence=c.get("consequence", ""),
                            threat_level=c.get("threat_level", "中等"),
                            created_round=round_num,
                            current_round=round_num,
                        )
                        for i, c in enumerate(round_criticisms)
                    ],
                )
                debate_graph.add_turn(turn)

                record_trace(
                    stage="devil_advocate", agent="devil_advocate",
                    round_number=round_num,
                    input_summary={"content_chars": len(content)},
                    output={
                        "criticisms_count": len(round_criticisms),
                        "fatal_count": da_output.get("fatal_count", 0),
                        "severe_count": da_output.get("severe_count", 0),
                    },
                )

                emit(
                    "devil_advocate", "Devil Advocate", "completed",
                    f"{len(round_criticisms)} criticisms ({da_output.get('fatal_count', 0)} fatal)",
                    round_num,
                )

                # Update round record with criticisms
                round_records[-1].criticisms = round_criticisms
                round_records[-1].trace_events = list(trace_events)

                # Check convergence
                is_converged, conv_reason = debate_graph.check_convergence()
                if is_converged:
                    break

        # ── Build result ────────────────────────────────────────────

        # Flatten all criticisms from debate graph
        all_graph_criticisms = []
        for turn in debate_graph.turns:
            for c in turn.criticisms:
                all_graph_criticisms.append({
                    "dimension": c.dimension,
                    "question": c.question,
                    "analysis": c.analysis,
                    "consequence": c.consequence,
                    "threat_level": c.threat_level,
                    "is_resolved": c.is_resolved,
                    "resolution_type": c.resolution_type,
                })

        final_scores = gate_result.scores if gate_result else {}
        is_converged, conv_reason = debate_graph.check_convergence()

        return AnalysisResult(
            task_id=task_id,
            topic=topic,
            passed=gate_result.passed if gate_result else False,
            pass_reason=gate_result.reason if gate_result else "unknown",
            scores=final_scores,
            total_score=gate_result.total_score if gate_result else 0.0,
            rounds=completed_rounds,
            criticisms=all_graph_criticisms or all_criticisms,
            depth_questions=gate_result.depth_questions if gate_result else [],
            recommendations=gate_result.recommendations if gate_result else [],
            trace_events=trace_events,
            round_records=round_records,
            converged=is_converged,
            convergence_reason=conv_reason,
        )

    # ── Convenience: single-round analysis ──────────────────────────

    async def single_round(
        self,
        topic: str,
        content: str,
        novelty_assets: Optional[List[Dict[str, Any]]] = None,
        previous_criticisms: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run a single round of Judge + Gate (no Devil Advocate)."""
        judge_output = await self.judge.process({
            "topic": topic,
            "content": content,
            "novelty_assets": novelty_assets or [],
            "previous_criticisms": previous_criticisms or [],
        })

        quality_scores = judge_output.get("quality_scores", {})
        gate_result = self.gate.evaluate(
            scores=quality_scores,
            depth_questions=judge_output.get("depth_questions", []),
            dimension_reasonings=judge_output.get("dimension_reasonings", {}),
        )

        return {
            "scores": quality_scores,
            "total_score": gate_result.total_score,
            "passed": gate_result.passed,
            "reason": gate_result.reason,
            "failed_dimensions": gate_result.failed_dimensions,
            "depth_questions": gate_result.depth_questions,
            "recommendations": gate_result.recommendations,
            "dimension_reasonings": judge_output.get("dimension_reasonings", {}),
        }
