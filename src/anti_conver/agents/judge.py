"""
Judge Agent — 并行六维判浅评估。

与旧版的区别：
1. 改为 6 维度 ARGUE 框架（原为 4 维 WriteFLow 风格）
2. 每维度独立生成评估 prompt → 支持并行执行
3. 每维度输出独立 score + reasoning + depth_questions
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional

from anti_conver.base import BaseAgent
from anti_conver.llm_client import get_model_client
from anti_conver.core.scoring import (
    SCORING_DIMENSIONS,
    MIN_PASSING_SCORE,
    DEFAULT_MAX_CONCURRENCY,
)


# ---------------------------------------------------------------------------
# 维度专属 Judge prompt（用于并行评估）
# ---------------------------------------------------------------------------

DIMENSION_JUDGE_PROMPT = """你是 Anti_conver 的 Judge。你的任务极其狭窄——只评估论证在一个特定维度上的表现。

## 你要评估的维度：{dimension}

**维度定义**：{description}

**低分信号**（出现这些说明论证在此维度薄弱）：
{low_indicators}

**高分信号**（出现这些说明论证在此维度扎实）：
{high_indicators}

## 评分规则

- 1-10 分，5 分是及格线
- 不要在脑中做"综合评估"——只盯住这一个维度
- 如果论证在这个维度上几乎没有努力 → 1-4 分
- 如果论证在这个维度上有努力但不充分 → 5-6 分
- 如果论证在这个维度上扎实 → 7-8 分
- 如果论证在这个维度上几乎无可挑剔 → 9-10 分

## 输出格式（JSON only）

```json
{{
  "dimension": "{dimension}",
  "score": <1-10>,
  "reasoning": "<为什么给这个分数——引用原文具体段落或逻辑环节>",
  "depth_questions": [
    {{
      "target": "premise/fact/logic/mechanism/counterargument/conclusion",
      "question": "<本维度内必须回答的具体追问>",
      "why_it_matters": "<为什么这个问题关系论证的可信度>",
      "status": "missing|not_deep_enough|answered"
    }}
  ]
}}
```

注意：depth_questions 只提本维度相关的追问，不要越界。status 用 "missing" 表示完全没涉及，"not_deep_enough" 表示涉及但不深入，"answered" 表示已充分讨论。
"""


def _build_dimension_prompt(
    dimension: str,
    topic: str,
    content: str,
    novelty_assets: Optional[List[dict]] = None,
    previous_criticisms: Optional[List[dict]] = None,
    human_interventions: Optional[List[dict]] = None,
) -> str:
    """Build a focused evaluation prompt for a single dimension."""
    dim_def = SCORING_DIMENSIONS[dimension]
    low = "\n".join(f"- {x}" for x in dim_def["low_indicators"])
    high = "\n".join(f"- {x}" for x in dim_def["high_indicators"])

    prompt = DIMENSION_JUDGE_PROMPT.format(
        dimension=dimension,
        description=dim_def["description"],
        low_indicators=low,
        high_indicators=high,
    )

    prompt += f"""

---

## 待评估论证

**主题**：{topic}

**论证内容**：
{content[:4000]}

**新意资产**：
{json.dumps(novelty_assets or [], ensure_ascii=False, indent=2)[:500]}
"""

    if human_interventions:
        prompt += f"""
**人工补充**：
{json.dumps(human_interventions, ensure_ascii=False, indent=2)[:500]}
"""

    if previous_criticisms:
        prompt += "\n**已有批评**（本维度相关）：\n"
        for c in previous_criticisms[-3:]:
            if isinstance(c, dict):
                prompt += f"- {c.get('question', '')[:100]}\n"

    prompt += f"""

---

请仅针对 **{dimension}** 这一维度给出评分。输出 JSON。"""
    return prompt


# ---------------------------------------------------------------------------
# Parallel Judge Agent
# ---------------------------------------------------------------------------

class JudgeAgent(BaseAgent):
    """Parallel Judge — evaluates each dimension independently."""

    def __init__(
        self,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ):
        client = get_model_client(api_key=api_key, model=model)
        super().__init__("judge", client.model)
        self.client = client
        self.max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)

    async def process(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """Full parallel evaluation across all dimensions."""
        topic = input_data.get("topic", "")
        content = input_data.get("content", "")
        novelty_assets = input_data.get("novelty_assets", [])
        previous_criticisms = input_data.get("previous_criticisms", [])
        human_interventions = input_data.get("human_interventions", [])

        dimension_names = list(SCORING_DIMENSIONS.keys())

        async def evaluate_one(dim: str) -> Dict[str, Any]:
            async with self._semaphore:
                return await self._evaluate_dimension(
                    dimension=dim,
                    topic=topic,
                    content=content,
                    novelty_assets=novelty_assets,
                    previous_criticisms=previous_criticisms,
                    human_interventions=human_interventions,
                )

        # ── Parallel execution ──
        results = await asyncio.gather(*[evaluate_one(d) for d in dimension_names])

        return self._aggregate_results(results, dimension_names)

    async def evaluate_single(
        self,
        dimension: str,
        topic: str,
        content: str,
        novelty_assets: Optional[List[dict]] = None,
        previous_criticisms: Optional[List[dict]] = None,
        human_interventions: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        """Evaluate a single dimension (for streaming/SSE)."""
        return await self._evaluate_dimension(
            dimension=dimension,
            topic=topic,
            content=content,
            novelty_assets=novelty_assets or [],
            previous_criticisms=previous_criticisms or [],
            human_interventions=human_interventions or [],
        )

    async def _evaluate_dimension(
        self,
        dimension: str,
        topic: str,
        content: str,
        novelty_assets: List[dict],
        previous_criticisms: List[dict],
        human_interventions: List[dict],
    ) -> Dict[str, Any]:
        """Evaluate one dimension via LLM."""
        user_prompt = _build_dimension_prompt(
            dimension=dimension,
            topic=topic,
            content=content,
            novelty_assets=novelty_assets,
            previous_criticisms=previous_criticisms,
            human_interventions=human_interventions,
        )

        try:
            response = await self.client.generate(
                messages=[{"role": "user", "content": user_prompt}],
                max_tokens=2048,
                temperature=0.3,
            )
            return self._parse_dimension_result(response["content"], dimension)
        except Exception as exc:
            return {
                "dimension": dimension,
                "score": 0.0,
                "reasoning": f"评估失败: {exc}",
                "depth_questions": [],
                "parse_error": str(exc),
            }

    def _parse_dimension_result(self, content: str, dimension: str) -> Dict[str, Any]:
        """Parse single-dimension JSON result."""
        json_match = re.search(r"\{.*\}", content, re.DOTALL)
        if json_match:
            try:
                result = json.loads(json_match.group())
                score = self._coerce_score(result.get("score", 0))
                return {
                    "dimension": result.get("dimension", dimension),
                    "score": score,
                    "reasoning": str(result.get("reasoning", "")),
                    "depth_questions": self._normalize_dq(result.get("depth_questions", [])),
                }
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

        return {
            "dimension": dimension,
            "score": 0.0,
            "reasoning": "无法解析评估结果",
            "depth_questions": [],
            "parse_error": "Failed to parse JSON",
        }

    def _aggregate_results(
        self, results: List[Dict[str, Any]], dimension_names: List[str]
    ) -> Dict[str, Any]:
        """Merge parallel dimension results into unified evaluation."""
        scores: Dict[str, float] = {}
        reasonings: Dict[str, str] = {}
        all_dq: List[Dict[str, Any]] = []

        for r in results:
            dim = r.get("dimension", "")
            scores[dim] = r.get("score", 0.0)
            reasonings[dim] = r.get("reasoning", "")
            for dq in r.get("depth_questions", []):
                dq["source_dimension"] = dim
                all_dq.append(dq)

        # Fill any missing dimensions
        for dim in dimension_names:
            scores.setdefault(dim, 0.0)

        failed = [dim for dim, s in scores.items() if s < MIN_PASSING_SCORE]
        total = sum(scores.values())
        blocking_dq = [dq for dq in all_dq if dq.get("status") == "missing"]
        passed = not failed and not blocking_dq

        pass_reason = "depth_passed"
        if failed:
            pass_reason = "shallow_dimensions"
        elif blocking_dq:
            pass_reason = "unanswered_depth_questions"

        recommendations = []
        for dim in failed:
            recommendations.append(f"【{dim}】{reasonings.get(dim, '需要深化')}")

        return {
            "quality_scores": scores,
            "total_score": total,
            "average_score": total / len(dimension_names) if dimension_names else 0,
            "passed": passed,
            "pass_reason": pass_reason,
            "failed_dimensions": failed,
            "excellent_dimensions": [
                dim for dim, s in scores.items() if s >= 8.0
            ],
            "dimension_reasonings": reasonings,
            "depth_questions": all_dq,
            "recommendations": recommendations,
            "key_issues": [
                f"{dim}: {reasonings.get(dim, '')}" for dim in failed
            ],
            "verdict": "通过" if passed else "需要修改",
        }

    @staticmethod
    def _normalize_dq(questions: Any) -> List[Dict[str, Any]]:
        if not isinstance(questions, list):
            return []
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
            })
        return [q for q in normalized if q["question"]]

    @staticmethod
    def _coerce_score(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
