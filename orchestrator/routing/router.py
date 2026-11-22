"""Model routing: provider-independent tiers, per-kind overrides, complexity escalation, fallback chain,
plus provider selection: a default provider, per-department overrides and an ordered failover list.

Policy shapes (both supported):
  * registry:  [providers.<name>] type=... tiers={cheap=..,standard=..,strong=..}; [routing] provider=<name>,
               failover=[<name>, ...]; [routing.department_provider] <dept> = <name>
  * legacy:    [routing] provider = "claude-cli" | "anthropic-api" | "mock"; [routing.tiers.<provider>]
A provider's tiers come from its [providers.<name>].tiers, else from [routing.tiers.<name>]."""
from __future__ import annotations

from dataclasses import dataclass, replace

TIERS = ("cheap", "standard", "strong")


@dataclass
class Route:
    tier: str
    model: str
    fallback: str | None
    budget_usd: float
    provider: str | None = None


class ModelRouter:
    def __init__(self, policy: dict):
        r = policy["routing"]
        self.provider = r["provider"]
        self.legacy_tiers: dict = dict(r.get("tiers", {}))
        self.providers: dict = {k: v for k, v in (policy.get("providers") or {}).items()
                                if isinstance(v, dict) and v.get("enabled", True)}
        self.models = self.tiers_for(self.provider)
        self.failover: list[str] = [p for p in r.get("failover", []) if self.usable(p)]
        self.department_provider: dict = {k: v for k, v in r.get("department_provider", {}).items() if self.usable(v)}
        self.kind_tier = {"gate_review_high": "strong", "gate_qa_review": "standard", "gate_supervisor": "cheap",
                          "resolve_conflict": "standard", "gate_compare": "strong", **r.get("kind_tier", {})}
        self.escalate_at = int(r.get("escalate_complexity", 4))
        b = policy.get("budgets", {})
        # money limits off (default): no per-call cap (0 = unlimited for providers)
        self.task_budget = b.get("task_usd", {}) if b.get("enabled", False) else {}

    # ------------------------------------------------------------ providers
    def tiers_for(self, provider: str) -> dict:
        cfg = self.providers.get(provider) or {}
        tiers = cfg.get("tiers") or self.legacy_tiers.get(provider)
        if not tiers:
            raise KeyError(f"no model tiers for provider {provider!r} ([providers.{provider}].tiers or "
                           f"[routing.tiers.{provider}])")
        return tiers

    def usable(self, provider: str) -> bool:
        return provider in self.providers or provider in self.legacy_tiers

    def model_for(self, provider: str, tier: str) -> str:
        return self.tiers_for(provider)[tier]

    def provider_for(self, department: str | None) -> str:
        return self.department_provider.get(department or "", self.provider)

    def provider_chain(self, department: str | None) -> list[str]:
        """Primary provider for the department, then the failover list (deduplicated, order kept)."""
        chain = [self.provider_for(department)]
        for p in self.failover:
            if p not in chain:
                chain.append(p)
        return chain

    def for_provider(self, route: Route, provider: str) -> Route:
        """Same tier and budget, models taken from `provider`'s tiers."""
        idx = TIERS.index(route.tier)
        fallback = self.model_for(provider, TIERS[idx - 1]) if idx > 0 else None
        return replace(route, model=self.model_for(provider, route.tier), fallback=fallback, provider=provider)

    # -------------------------------------------------------------- routing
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

    def route(self, dept_tier: str, kind: str, complexity: int, purpose: str | None = None,
              provider: str | None = None) -> Route:
        tier = self.kind_tier.get(purpose or kind, dept_tier)
        if complexity >= self.escalate_at and tier != "strong" and (purpose or kind) not in self.kind_tier:
            tier = TIERS[TIERS.index(tier) + 1]
        idx = TIERS.index(tier)
        models = self.tiers_for(provider) if provider else self.models
        fallback = models[TIERS[idx - 1]] if idx > 0 else None
        return Route(tier, models[tier], fallback, float(self.task_budget.get(tier, 0.0)), provider or self.provider)

    def downgrade(self, route: Route) -> Route | None:
        """Alternative route after repeated provider failure on the primary model."""
        idx = TIERS.index(route.tier)
        if idx == 0:
            return None
        t = TIERS[idx - 1]
        models = self.tiers_for(route.provider) if route.provider else self.models
        return Route(t, models[t], None, float(self.task_budget.get(t, 0.0)), route.provider)
