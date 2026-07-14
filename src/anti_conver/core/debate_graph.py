"""
Debate Graph - Tracks the lifecycle of criticisms and arguments.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, List
from datetime import datetime, timezone


@dataclass
class Criticism:
    """A single criticism/critique item."""
    criticism_id: str
    dimension: str  # factual/logical/evidential/perspectival/implicit/value
    question: str  # Core question (one sentence)
    analysis: str  # Specific analysis points
    consequence: str  # Consequence if this criticism holds
    threat_level: str  # fatal/severe/moderate/minor

    # Lifecycle tracking
    created_round: int
    current_round: int
    validity: str = "pending"  # pending/valid/invalid/partial
    defense_response: str = ""
    is_resolved: bool = False
    resolution_type: str = ""  # conceded/rebutted/persisted

    # Dependencies
    follow_up_from: Optional[str] = None
    linked_arguments: List[str] = field(default_factory=list)


@dataclass
class DebateTurn:
    """One round of debate."""
    turn_id: str
    round_number: int
    agent_id: str
    criticisms: List[Criticism] = field(default_factory=list)
    defenses: List[str] = field(default_factory=list)
    judge_assessment: Optional[dict] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class DepthQuestion:
    """A depth question bound to a specific argument element."""
    target: str  # case/structure/solution/mechanism/counterargument
    question: str
    why_it_matters: str
    status: str  # answered/not_deep_enough/missing
    required_revision: str = ""
    created_round: int = 0


class DebateGraph:
    """
    Debate Graph - Manages the full lifecycle of criticisms.

    Core functions:
    1. Track each criticism from creation to resolution
    2. Avoid duplicate criticisms
    3. Detect discussion convergence
    4. Distinguish surface consensus from real resolution
    """

    def __init__(self):
        self.turns: List[DebateTurn] = []
        self._criticisms: dict[str, Criticism] = {}
        self._active_criticisms: dict[str, Criticism] = {}
        self._resolved_criticisms: dict[str, Criticism] = {}

    @property
    def total_criticisms(self) -> int:
        return len(self._criticisms)

    @property
    def active_count(self) -> int:
        return len(self._active_criticisms)

    @property
    def resolved_count(self) -> int:
        return len(self._resolved_criticisms)

    def add_turn(self, turn: DebateTurn) -> None:
        """Add a debate turn."""
        self.turns.append(turn)

        for c in turn.criticisms:
            if c.criticism_id not in self._criticisms:
                self._criticisms[c.criticism_id] = c
                self._active_criticisms[c.criticism_id] = c

        for c_id in self._active_criticisms:
            self._criticisms[c_id].current_round = turn.round_number

    def add_defense(
        self,
        criticism_id: str,
        defense: str,
        validity: str,
        resolution_type: str
    ) -> bool:
        """Add defense and resolve a criticism."""
        if criticism_id not in self._active_criticisms:
            return False

        c = self._active_criticisms[criticism_id]
        c.defense_response = defense
        c.validity = validity
        c.resolution_type = resolution_type
        c.is_resolved = True

        del self._active_criticisms[criticism_id]
        self._resolved_criticisms[criticism_id] = c
        return True

    def get_unresolved_criticisms(self) -> List[Criticism]:
        """Get all unresolved criticisms."""
        return list(self._active_criticisms.values())

    def get_criticisms_by_dimension(self, dimension: str) -> List[Criticism]:
        """Get criticisms by dimension."""
        return [c for c in self._criticisms.values() if c.dimension == dimension]

    def get_round_criticisms(self, round_num: int) -> List[Criticism]:
        """Get criticisms created in a specific round."""
        return [c for c in self._criticisms.values() if c.created_round == round_num]

    def get_round_active_criticisms(self, round_num: int) -> List[Criticism]:
        """Get active criticisms from a specific round."""
        return [c for c in self._active_criticisms.values() if c.created_round == round_num]

    def is_duplicate(self, question: str, threshold: float = 0.8) -> bool:
        """Check if a question is a duplicate of an existing criticism."""
        q_words = set(question.lower().split())

        for c in self._criticisms.values():
            c_words = set(c.question.lower().split())
            intersection = q_words & c_words
            union = q_words | c_words
            if union and len(intersection) / len(union) > threshold:
                return True

        return False

    def check_convergence(self) -> tuple[bool, str]:
        """
        Check if discussion has converged.

        Returns:
            (is_converged, reason)
        """
        if not self.turns:
            return False, "no_discussion_yet"

        last_turn = self.turns[-1]

        # All criticisms resolved
        if self.active_count == 0:
            return True, "all_criticisms_resolved"

        # No new criticisms for 2 consecutive rounds
        if len(self.turns) >= 2:
            current_round = last_turn.round_number
            if current_round >= 2:
                round_1_active = self.get_round_active_criticisms(current_round - 1)
                round_2_active = self.get_round_active_criticisms(current_round)

                if len(round_1_active) == 0 and len(round_2_active) == 0:
                    return True, "no_new_criticisms_for_2_rounds"

        # All active criticisms are minor
        if all(c.threat_level in ["中等", "轻微", "moderate", "minor"] for c in self._active_criticisms.values()):
            return True, "only_minor_criticisms_remain"

        return False, "active_criticisms_remain"

    def get_summary(self) -> dict:
        """Get debate summary."""
        return {
            "total_rounds": len(self.turns),
            "total_criticisms": self.total_criticisms,
            "active_criticisms": self.active_count,
            "resolved_criticisms": self.resolved_count,
            "by_dimension": {
                dim: len(self.get_criticisms_by_dimension(dim))
                for dim in set(c.dimension for c in self._criticisms.values())
            },
            "by_threat_level": {
                level: len([c for c in self._criticisms.values() if c.threat_level == level])
                for level in ["致命", "严重", "中等", "轻微", "fatal", "severe", "moderate", "minor"]
            },
        }

    def get_unresolved_for_next_round(self) -> List[Criticism]:
        """Get criticisms that need to be addressed in the next round."""
        return [
            c for c in self._active_criticisms.values()
            if c.resolution_type != "conceded"
        ]


class ConvergenceChecker:
    """Convergence detection utilities."""

    @staticmethod
    def check_quality_convergence(score_history: List[dict]) -> bool:
        """
        Check if quality scores have converged.

        Args:
            score_history: List of score dicts from each round

        Returns:
            True if converged (avg diff between last 2 rounds < 0.5)
        """
        if len(score_history) < 2:
            return False

        recent = score_history[-2:]
        scores1 = recent[0]
        scores2 = recent[1]

        keys = set(scores1.keys()) & set(scores2.keys())
        if not keys:
            return False

        diffs = [abs(scores1[k] - scores2[k]) for k in keys]
        avg_diff = sum(diffs) / len(diffs)

        # 5% threshold (on 1-10 scale)
        return avg_diff < 0.5

    @staticmethod
    def check_discussion_convergence(debate_graph: DebateGraph) -> tuple[bool, str, dict]:
        """
        Check if discussion has converged.

        Returns:
            (is_converged, reason, details)
        """
        details = debate_graph.get_summary()

        is_converged, reason = debate_graph.check_convergence()
        if is_converged:
            return True, reason, details

        return False, "not_converged", details
