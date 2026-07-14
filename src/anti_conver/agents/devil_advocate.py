"""
Devil Advocate Agent — 并行六维对抗性批判。

与旧版的区别：
1. 每维度独立生成批判 → 支持并行执行
2. 每维度至少 1 条批评，致命维度 ≥ 2 条
3. 双轨批评：理论研究线 + 实例攻击线
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional

from anti_conver.base import BaseAgent
from anti_conver.llm_client import get_model_client
from anti_conver.core.scoring import DEFAULT_MAX_CONCURRENCY


# ---------------------------------------------------------------------------
# 六维批评定义
# ---------------------------------------------------------------------------

CRITICISM_DIMENSIONS: Dict[str, Dict[str, str]] = {
    "事实层": {
        "description": "事实性主张是否准确？数据是否被断章取义？来源是否可靠？",
        "attack_track_theory": "从认识论角度攻击——这个事实主张依赖的知识来源本身是否可靠？统计范畴是否被偷换？",
        "attack_track_example": "给出一个具体的反例或修正案例——在什么条件下这个事实会不成立？",
    },
    "逻辑层": {
        "description": "推理链条是否严密？前提是否成立？因果方向是否正确？",
        "attack_track_theory": "从形式逻辑角度攻击——前提的真值、推理的有效性、隐含前提的合理性",
        "attack_track_example": "构造一个前提相同但结论相反的逻辑路径，或指出一个具体的逻辑跳跃",
    },
    "证据层": {
        "description": "论据是否充分且有代表性？反例是否被系统性忽略？证据链是否完整？",
        "attack_track_theory": "从证据理论和取样角度攻击——证据的代表性、样本偏差、证伪条件",
        "attack_track_example": "给出被忽略的具体反例或研究发现，并说明为什么这个反例是典型的而非边缘",
    },
    "视角层": {
        "description": "是否存在结构性盲点？谁的视角被排除在外？分析框架本身是否有偏向？",
        "attack_track_theory": "从知识社会学角度攻击——分析框架本身的权力预设、被排除的认知主体",
        "attack_track_example": "从被排除群体的具体处境出发，展示同一现象在另一视角下的不同含义",
    },
    "隐含层": {
        "description": "有哪些未明说但论证依赖的假设？这些假设在什么情况下会不成立？",
        "attack_track_theory": "从话语分析角度攻击——未言明的前提如何塑造了论证的可能性空间",
        "attack_track_example": "给出一个具体的场景，在这个场景中隐含假设不成立，论证随之坍塌",
    },
    "价值层": {
        "description": "价值预设是否被审视？立场是否影响了客观判断？规范性主张是否有替代可能？",
        "attack_track_theory": "从价值哲学角度攻击——应然主张的价值基础、价值的可普遍化、替代价值框架",
        "attack_track_example": "给出一个基于不同价值排序的具体替代方案，展示其合理性和可行性",
    },
}


# ---------------------------------------------------------------------------
# Per-dimension Devil Advocate prompt
# ---------------------------------------------------------------------------

DA_DIMENSION_PROMPT = """你是 Anti_conver 的 Devil Advocate。你的任务极其狭窄——只从 **{dimension}** 这一维度攻击论证。

## 你的攻击维度：{dimension}

**维度含义**：{description}

## 双轨攻击要求

你必须给出两种类型的质疑：

### 轨道一：理论分析攻击
{attack_track_theory}

### 轨道二：具体实例攻击
{attack_track_example}

## 威胁等级定义

- **致命**：论证的核心前提或核心推理链被直接推翻
- **严重**：论证的重要支撑被大幅削弱
- **中等**：指出论证的薄弱环节但未伤及核心
- **轻微**：边缘性瑕疵或表述不当

## 输出格式（JSON only）

```json
{{
  "dimension": "{dimension}",
  "criticisms": [
    {{
      "track": "theory",
      "dimension": "{dimension}",
      "question": "<一句话概括核心质疑>",
      "analysis": "<具体分析——引用原文或指出具体逻辑环节>",
      "consequence": "<如果这个质疑成立会导致论证的哪个部分失效>",
      "threat_level": "致命|严重|中等|轻微",
      "anchor": "<锚定到原文的具体段落或逻辑环节>"
    }},
    {{
      "track": "example",
      "dimension": "{dimension}",
      "question": "<一句话概括核心质疑>",
      "analysis": "<具体分析——给出反例或替代情境>",
      "consequence": "<如果这个质疑成立会导致论证的哪个部分失效>",
      "threat_level": "致命|严重|中等|轻微",
      "anchor": "<锚定到原文的具体段落或逻辑环节>"
    }}
  ],
  "most_damaging": "<本维度最致命的一条质疑>"
}}
```

要求：
- 至少输出 2 条质疑（一条理论分析 + 一条实例攻击）
- 至少 1 条达到"致命"或"严重"级别
- 如果确实找不到有力质疑，在 most_damaging 中诚实说明
"""


def _build_da_dimension_prompt(
    dimension: str,
    topic: str,
    content: str,
    previous_dim_criticisms: Optional[List[dict]] = None,
    human_interventions: Optional[List[dict]] = None,
) -> str:
    """Build a focused Devil Advocate prompt for a single dimension."""
    dim_def = CRITICISM_DIMENSIONS[dimension]

    prompt = DA_DIMENSION_PROMPT.format(
        dimension=dimension,
        description=dim_def["description"],
        attack_track_theory=dim_def["attack_track_theory"],
        attack_track_example=dim_def["attack_track_example"],
    )

    prompt += f"""

---

## 待攻击论证

**主题**：{topic}

**论证内容**：
{content[:4000]}

"""

    if human_interventions:
        prompt += f"""
**人工补充**：
{json.dumps(human_interventions, ensure_ascii=False, indent=2)[:500]}
"""

    if previous_dim_criticisms:
        prompt += "\n**本维度已提出的批评（请勿重复）**：\n"
        for c in previous_dim_criticisms[-3:]:
            if isinstance(c, dict):
                prompt += f"- {c.get('question', '')[:120]}\n"

    prompt += f"""

---

请从 **{dimension}** 维度攻击此论证。双轨输出。JSON only。"""
    return prompt


# ---------------------------------------------------------------------------
# Parallel Devil Advocate Agent
# ---------------------------------------------------------------------------

class DevilAdvocateAgent(BaseAgent):
    """Parallel Devil Advocate — each dimension attacks independently."""

    def __init__(
        self,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ):
        client = get_model_client(api_key=api_key, model=model)
        super().__init__("devil_advocate", client.model)
        self.client = client
        self.max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)

    async def process(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """Full parallel criticism across all 6 dimensions."""
        topic = input_data.get("topic", "")
        content = input_data.get("content", "")
        materials = input_data.get("materials", [])
        previous_criticisms = input_data.get("previous_criticisms", [])
        human_interventions = input_data.get("human_interventions", [])

        dimension_names = list(CRITICISM_DIMENSIONS.keys())

        async def attack_one(dim: str) -> Dict[str, Any]:
            async with self._semaphore:
                # Filter previous criticisms for this dimension only
                dim_previous = [
                    c for c in previous_criticisms
                    if (isinstance(c, dict) and c.get("dimension") == dim)
                    or (hasattr(c, "dimension") and getattr(c, "dimension", "") == dim)
                ]
                return await self._attack_dimension(
                    dimension=dim,
                    topic=topic,
                    content=content,
                    previous_dim_criticisms=dim_previous,
                    human_interventions=human_interventions,
                )

        # ── Parallel execution ──
        results = await asyncio.gather(*[attack_one(d) for d in dimension_names])

        return self._aggregate_criticisms(results)

    async def attack_single(
        self,
        dimension: str,
        topic: str,
        content: str,
        previous_dim_criticisms: Optional[List[dict]] = None,
        human_interventions: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        """Attack a single dimension (for streaming/SSE)."""
        return await self._attack_dimension(
            dimension=dimension,
            topic=topic,
            content=content,
            previous_dim_criticisms=previous_dim_criticisms or [],
            human_interventions=human_interventions or [],
        )

    async def _attack_dimension(
        self,
        dimension: str,
        topic: str,
        content: str,
        previous_dim_criticisms: List[dict],
        human_interventions: List[dict],
    ) -> Dict[str, Any]:
        """Generate criticisms for one dimension."""
        user_prompt = _build_da_dimension_prompt(
            dimension=dimension,
            topic=topic,
            content=content,
            previous_dim_criticisms=previous_dim_criticisms,
            human_interventions=human_interventions,
        )

        try:
            response = await self.client.generate(
                messages=[{"role": "user", "content": user_prompt}],
                max_tokens=3072,
                temperature=0.7,
            )
            return self._parse_dimension_result(response["content"], dimension)
        except Exception as exc:
            return {
                "dimension": dimension,
                "criticisms": [{
                    "dimension": dimension,
                    "track": "theory",
                    "question": f"无法生成批评: {exc}",
                    "analysis": "",
                    "consequence": "",
                    "threat_level": "轻微",
                    "anchor": "",
                }],
                "most_damaging": "",
                "parse_error": str(exc),
            }

    def _parse_dimension_result(self, content: str, dimension: str) -> Dict[str, Any]:
        """Parse single-dimension Devil Advocate JSON."""
        json_match = re.search(r"\{.*\}", content, re.DOTALL)
        if json_match:
            try:
                result = json.loads(json_match.group())
                criticisms = result.get("criticisms", [])
                for c in criticisms:
                    c.setdefault("dimension", dimension)
                return {
                    "dimension": dimension,
                    "criticisms": criticisms,
                    "most_damaging": result.get("most_damaging", ""),
                }
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

        return {
            "dimension": dimension,
            "criticisms": [],
            "most_damaging": "",
            "parse_error": "Failed to parse JSON",
        }

    def _aggregate_criticisms(self, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Merge parallel dimension criticisms."""
        all_criticisms: List[Dict[str, Any]] = []
        most_damaging_by_dim: Dict[str, str] = {}

        for r in results:
            for c in r.get("criticisms", []):
                if c.get("question", "").strip():
                    all_criticisms.append(c)
            if r.get("most_damaging"):
                most_damaging_by_dim[r["dimension"]] = r["most_damaging"]

        # Count threats
        fatal_count = sum(1 for c in all_criticisms if c.get("threat_level") == "致命")
        severe_count = sum(1 for c in all_criticisms if c.get("threat_level") == "严重")

        # Build summary
        summary_parts = []
        for dim, md in most_damaging_by_dim.items():
            summary_parts.append(f"【{dim}】{md[:80]}")

        return {
            "criticisms": all_criticisms,
            "total_count": len(all_criticisms),
            "fatal_count": fatal_count,
            "severe_count": severe_count,
            "most_damaging_by_dimension": most_damaging_by_dim,
            "summary": "\n".join(summary_parts),
            "most_damaging": summary_parts[0] if summary_parts else "",
            "no_major_issues": fatal_count == 0 and severe_count == 0,
            "dimensions_covered": list(most_damaging_by_dim.keys()),
        }
