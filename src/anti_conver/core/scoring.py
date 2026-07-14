"""
ARGUE Scoring Framework — 论证严密性六维评分体系。

从 WriteFLow 原 4 维度（概念克制/句子必要性/层次穿透/方案具体性）
重新设计为适合对抗性论证分析的 3 层 6 维框架。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# 六维评分维度定义
# ---------------------------------------------------------------------------

SCORING_DIMENSIONS: Dict[str, Dict[str, Any]] = {
    # ── Tier 1: 基础层 ──
    "前提完备性": {
        "tier": 1,
        "tier_name": "基础层",
        "weight": 1.0,
        "description": "论证的隐含前提是否被显式化？边界条件和适用范围是否清晰？关键概念是否被准确定义？",
        "low_indicators": [
            "关键概念未定义即使用",
            "隐含假设未经审视（如'市场永远有效'）",
            "论证的适用范围和边界条件未说明",
        ],
        "high_indicators": [
            "所有关键概念在首次使用时给出工作定义",
            "隐含假设被显式列出并讨论其合理性",
            "明确标注论证的边界条件和不适用的场景",
        ],
        "eval_focus": "你只检查：这个论证的前提是什么？它们被说出来了吗？概念定义了吗？边界清楚吗？",
    },
    "事实锚定度": {
        "tier": 1,
        "tier_name": "基础层",
        "weight": 1.0,
        "description": "事实性主张是否可追溯到信息来源？数据是否被正确语境化并标注了口径？证据是否原则上可验证？",
        "low_indicators": [
            "关键数据无来源、无口径、无时间",
            "统计数字被剥离上下文后使用",
            "事实性断言无法找到验证途径",
        ],
        "high_indicators": [
            "关键事实标注来源、时间、口径",
            "数据被置于原始语境中理解",
            "区分了一手事实、二手引用和推测",
        ],
        "eval_focus": "你只检查：这个论证的事实基础牢不牢？数字有来源吗？引用可靠吗？有没有把推测当事实？",
    },
    # ── Tier 2: 结构层 ──
    "逻辑链完整性": {
        "tier": 2,
        "tier_name": "结构层",
        "weight": 1.0,
        "description": "推理链条的每一步是否都显式存在？因果关系是否被论证而不仅是断言？是否存在隐藏的逻辑跳跃？",
        "low_indicators": [
            "从 A 直接跳到 C，缺少 B 环节的论证",
            "相关性被当作因果性使用",
            "应然（应该怎样）从实然（实际怎样）中无推理地滑出",
        ],
        "high_indicators": [
            "推理链每一步都被显式写出",
            "因果方向被论证（是 A→B 还是 B→A 还是 C→A+B）",
            "区分了必要条件和充分条件",
        ],
        "eval_focus": "你只检查：从前提能走到结论吗？中间有断掉的环节吗？因果方向对吗？",
    },
    "机制穿透力": {
        "tier": 2,
        "tier_name": "结构层",
        "weight": 1.0,
        "description": "分析是否超越了现象描述，进入了因果机制、结构性驱动力、反馈循环和权力/利益关系的分析？",
        "low_indicators": [
            "只描述现象，不解释原因",
            "用'体制问题''结构性矛盾'等术语替代机制分析",
            "没有说明谁受益、谁承担代价、通过什么渠道",
        ],
        "high_indicators": [
            "揭示了现象背后的因果链条和传导机制",
            "分析了受益者、代价承担者和反馈循环",
            "区分了表层原因和结构性驱动因素",
        ],
        "eval_focus": "你只检查：论证穿透第一层了吗？有没有讲清楚'为什么'和'通过什么渠道'？还是只在描述'是什么'？",
    },
    # ── Tier 3: 坚固层 ──
    "反论覆盖度": {
        "tier": 3,
        "tier_name": "坚固层",
        "weight": 1.0,
        "description": "是否正视并回应了最强有力的反驳？是否考虑了替代解释并论证了为什么排除它们？",
        "low_indicators": [
            "完全未提及任何可能的反驳",
            "只回应了最弱的反驳（稻草人论证）",
            "对替代解释不讨论就直接排除",
        ],
        "high_indicators": [
            "主动提出并正面回应最强反驳（铁人论证）",
            "列出替代解释并用证据逐一排除",
            "承认论证在某些条件下可能不成立",
        ],
        "eval_focus": "你只检查：论证有没有正视最强的反面意见？它是在打稻草人还是在打铁人？替代解释被考虑了吗？",
    },
    "结论节制性": {
        "tier": 3,
        "tier_name": "坚固层",
        "weight": 1.0,
        "description": "结论的断言强度是否与论据的力度成比例？是否承认了局限性和不确定性？是否避免了口号化收尾？",
        "low_indicators": [
            "结论远超论据的支撑范围（过度泛化）",
            "确定性语气掩盖了实际的不确定性",
            "用口号、呼吁、情感表达替代节制性结论",
        ],
        "high_indicators": [
            "结论强度与证据强度匹配",
            "明确标注不确定区间和局限性",
            "区分了'已被证明''有证据支持''推测''待验证'",
        ],
        "eval_focus": "你只检查：结论是不是说得太大了？有没有承认局限性？是不是在喊口号？",
    },
}

MIN_PASSING_SCORE: float = 5.0
MAX_SCORE: float = 10.0
TOTAL_MAX_SCORE: float = float(len(SCORING_DIMENSIONS) * MAX_SCORE)

# Concurrency control for parallel agent calls
DEFAULT_MAX_CONCURRENCY: int = 3


def dimension_names() -> List[str]:
    return list(SCORING_DIMENSIONS.keys())


def tier_dimensions(tier: int) -> List[str]:
    return [n for n, d in SCORING_DIMENSIONS.items() if d["tier"] == tier]


# ---------------------------------------------------------------------------
# Depth Scores dataclass
# ---------------------------------------------------------------------------

@dataclass
class DepthScores:
    """Dynamic depth evaluation across all scoring dimensions."""

    scores: Dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in SCORING_DIMENSIONS:
            self.scores.setdefault(name, 0.0)

    def get(self, dim: str, default: float = 0.0) -> float:
        return self.scores.get(dim, default)

    def total(self) -> float:
        return sum(self.scores.values())

    def average(self) -> float:
        n = len(self.scores)
        return self.total() / n if n else 0.0

    def failed_dimensions(self, threshold: float = MIN_PASSING_SCORE) -> List[str]:
        return [k for k, v in self.scores.items() if v < threshold]

    def passed_dimensions(self, threshold: float = MIN_PASSING_SCORE) -> List[str]:
        return [k for k, v in self.scores.items() if v >= threshold]

    def is_all_passed(self, threshold: float = MIN_PASSING_SCORE) -> bool:
        return all(v >= threshold for v in self.scores.values())

    def to_dict(self) -> Dict[str, float]:
        return dict(self.scores)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "DepthScores":
        return cls(scores={
            name: _coerce_score(raw.get(name, 0))
            for name in SCORING_DIMENSIONS
        })


def _coerce_score(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
