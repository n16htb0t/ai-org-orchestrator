"""Model routing: provider-independent tiers, per-kind overrides, complexity escalation, fallback chain."""
from __future__ import annotations

from dataclasses import dataclass

TIERS = ("cheap", "standard", "strong")


@dataclass
class Route:
    tier: str
    model: str
    fallback: str | None
    budget_usd: float


class ModelRouter:
    def __init__(self, policy: dict):
        r = policy["routing"]
        self.provider = r["provider"]
        self.models = r["tiers"][self.provider]
        self.kind_tier = {"gate_review_high": "strong", "gate_qa_review": "standard", "gate_supervisor": "cheap",
                          "resolve_conflict": "standard", **r.get("kind_tier", {})}
        self.escalate_at = int(r.get("escalate_complexity", 4))
        self.task_budget = policy["budgets"]["task_usd"]

    @staticmethod
    def assess_complexity(title: str, description: str, acceptance: list[str]) -> int:
        """Cheap heuristic used when the planner did not set complexity."""
        text = f"{title} {description} {' '.join(acceptance)}".lower()
        score = 1 + min(2, len(acceptance) // 3) + min(1, len(text) // 1200)
        if any(w in text for w in ("architecture", "security", "concurren", "distributed", "migration", "auth", "algorithm")):
            score += 1
        if any(w in text for w in ("typo", "rename", "format", "readme", "docs only")):
            score -= 1
        return max(1, min(5, score))

    def route(self, dept_tier: str, kind: str, complexity: int, purpose: str | None = None) -> Route:
        tier = self.kind_tier.get(purpose or kind, dept_tier)
        if complexity >= self.escalate_at and tier != "strong" and (purpose or kind) not in self.kind_tier:
            tier = TIERS[TIERS.index(tier) + 1]
        idx = TIERS.index(tier)
        fallback = self.models[TIERS[idx - 1]] if idx > 0 else None
        return Route(tier, self.models[tier], fallback, float(self.task_budget[tier]))

    def downgrade(self, route: Route) -> Route | None:
        """Alternative route after repeated provider failure on the primary model."""
        idx = TIERS.index(route.tier)
        if idx == 0:
            return None
        t = TIERS[idx - 1]
        return Route(t, self.models[t], None, float(self.task_budget[t]))
