"""Query complexity analysis and dynamic model routing.

The router answers one question: *how much model does this query actually
need?* Over-provisioning burns money; under-provisioning produces shallow or
hallucinated answers. The scorer is deliberately transparent - every point of
complexity is attributable to a named signal, and the explanation is returned to
the client and surfaced in the admin dashboard so routing can be tuned with
evidence instead of vibes.

The routing decision also carries a *fallback chain*: an ordered list of tiers
the pipeline may try if the chosen model is throttled or unavailable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Settings, get_settings
from .pricing import estimate_cost
from .tokens import estimate_tokens, word_count

# Tier boundaries on the 0..1 complexity scale.
FAST_THRESHOLD = 0.32
DEEP_THRESHOLD = 0.62

# Hard ceilings per tier. Kept well below model maxima so a single response can
# never blow the per-request budget.
TIER_MAX_TOKENS = {"fast": 512, "balanced": 1200, "deep": 2400}
TIER_TEMPERATURE = {"fast": 0.1, "balanced": 0.2, "deep": 0.3}

_PATTERNS: dict[str, re.Pattern[str]] = {
    "comparison": re.compile(
        r"\b(compare|versus|vs\.?|difference between|better than|pros and cons|trade-?offs?)\b", re.I
    ),
    "analysis": re.compile(
        r"\b(analy[sz]e|evaluate|assess|implications?|root cause|why does|why is|impact of|"
        r"recommend|strategy|architect(ure)?)\b",
        re.I,
    ),
    "summarization": re.compile(r"\b(summar(ise|ize|y)|tl;?dr|overview|key points|brief me|digest)\b", re.I),
    "procedural": re.compile(r"\b(how (do|can|should) (i|we|you)|steps? to|walk me through|process for|guide)\b", re.I),
    "troubleshooting": re.compile(r"\b(error|fail(s|ed|ing)?|broken|not working|debug|troubleshoot|issue with|why isn't)\b", re.I),
    "numeric": re.compile(r"\b(calculate|how many|how much|percent(age)?|total|estimate|cost of|budget)\b", re.I),
    "code": re.compile(r"(```|\bdef \b|\bfunction\b|\bclass \b|\bapi\b|\bjson\b|\bsql\b|\bregex\b)", re.I),
    "definition": re.compile(r"^\s*(what is|what are|who is|define|meaning of)\b", re.I),
    "multi_hop": re.compile(r"\b(and then|after that|both|as well as|also|plus|along with|including)\b", re.I),
    "chit_chat": re.compile(
        r"^\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening))\b(?:\s+there)?[\s!.?]*$",
        re.I,
    ),
}

_QUESTION_TYPE_WEIGHT = {
    "chit_chat": 0.00,
    "definition": 0.05,
    "factual_lookup": 0.12,
    "procedural": 0.30,
    "summarization": 0.38,
    "numeric": 0.42,
    "troubleshooting": 0.48,
    "code": 0.50,
    "comparison": 0.55,
    "analysis": 0.65,
}


@dataclass
class QueryFeatures:
    tokens: int
    words: int
    question_type: str
    complexity: float
    signals: list[str] = field(default_factory=list)
    multi_hop: bool = False
    is_chit_chat: bool = False
    history_turns: int = 0
    retrieval_confidence: float = 0.0

    def to_dict(self) -> dict:
        return {
            "tokens": self.tokens,
            "words": self.words,
            "question_type": self.question_type,
            "complexity": round(self.complexity, 3),
            "signals": list(self.signals),
            "multi_hop": self.multi_hop,
            "history_turns": self.history_turns,
            "retrieval_confidence": round(self.retrieval_confidence, 3),
        }


@dataclass
class RoutingDecision:
    tier: str
    model_id: str
    chain: list[str]
    max_tokens: int
    temperature: float
    reason: str
    features: QueryFeatures
    estimated_input_tokens: int
    estimated_cost_usd: float
    downgraded_for_budget: bool = False

    def to_dict(self) -> dict:
        return {
            "tier": self.tier,
            "model": self.model_id,
            "chain": list(self.chain),
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "reason": self.reason,
            "complexity": round(self.features.complexity, 3),
            "question_type": self.features.question_type,
            "signals": list(self.features.signals),
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "downgraded_for_budget": self.downgraded_for_budget,
        }


def _classify(query: str) -> str:
    if _PATTERNS["chit_chat"].search(query):
        return "chit_chat"
    for name in (
        "comparison",
        "analysis",
        "summarization",
        "troubleshooting",
        "numeric",
        "procedural",
        "code",
        "definition",
    ):
        if _PATTERNS[name].search(query):
            return name
    return "factual_lookup"


def analyze_query(
    query: str,
    *,
    history_turns: int = 0,
    retrieval_confidence: float = 0.0,
) -> QueryFeatures:
    """Score the intrinsic complexity of a query.

    ``retrieval_confidence`` is the mean relevance of the top retrieved chunks
    (0..1). Weak retrieval is a signal that the question is unusual for the
    corpus and deserves a stronger model, not just a louder refusal.
    """
    query = (query or "").strip()
    tokens = estimate_tokens(query)
    words = word_count(query)
    question_type = _classify(query)
    signals: list[str] = []
    score = _QUESTION_TYPE_WEIGHT.get(question_type, 0.12)
    signals.append(f"type={question_type}")

    if tokens > 400:
        score += 0.25
        signals.append("long_query")
    elif tokens > 120:
        score += 0.12
        signals.append("medium_query")

    multi_hop = bool(_PATTERNS["multi_hop"].search(query)) and words > 8
    if multi_hop:
        score += 0.15
        signals.append("multi_hop")

    if query.count("?") > 1:
        score += 0.1
        signals.append("multiple_questions")

    if history_turns >= 3:
        score += 0.08
        signals.append("deep_conversation")

    if retrieval_confidence and retrieval_confidence < 0.35:
        score += 0.12
        signals.append("weak_retrieval")
    elif retrieval_confidence >= 0.7:
        score -= 0.05
        signals.append("strong_retrieval")

    score = max(0.0, min(1.0, score))
    return QueryFeatures(
        tokens=tokens,
        words=words,
        question_type=question_type,
        complexity=score,
        signals=signals,
        multi_hop=multi_hop,
        is_chit_chat=question_type == "chit_chat",
        history_turns=history_turns,
        retrieval_confidence=retrieval_confidence,
    )


def tier_for_complexity(complexity: float) -> str:
    if complexity < FAST_THRESHOLD:
        return "fast"
    if complexity < DEEP_THRESHOLD:
        return "balanced"
    return "deep"


def _max_tokens_for(tier: str, question_type: str) -> int:
    base = TIER_MAX_TOKENS.get(tier, 1024)
    if question_type == "summarization":
        return int(base * 1.5)
    if question_type in {"chit_chat", "definition", "factual_lookup"}:
        return int(base * 0.7)
    return base


def select_model(
    features: QueryFeatures,
    *,
    prompt_tokens: int = 0,
    settings: Settings | None = None,
    override: str | None = None,
) -> RoutingDecision:
    """Pick a tier, enforce the per-request budget, and build the fallback chain."""
    settings = settings or get_settings()

    if override and override in settings.tier_models:
        tier = override
        reason = f"caller requested '{override}'"
    else:
        tier = tier_for_complexity(features.complexity)
        reason = f"complexity {features.complexity:.2f} -> {tier}"

    max_tokens = _max_tokens_for(tier, features.question_type)
    temperature = TIER_TEMPERATURE.get(tier, 0.2)

    def cost_of(candidate_tier: str) -> float:
        return estimate_cost(
            settings.model_for_tier(candidate_tier),
            prompt_tokens,
            _max_tokens_for(candidate_tier, features.question_type),
        )

    downgraded = False
    budget = settings.budget_usd_per_request
    if budget > 0 and override is None and cost_of(tier) > budget:
        # Walk down to the most capable tier whose worst-case spend fits. If
        # even the cheapest tier does not fit, use it anyway: refusing to route
        # would be worse than a slight budget overshoot.
        ladder = ("fast", "balanced", "deep")
        affordable = [candidate for candidate in ladder if cost_of(candidate) <= budget]
        target = affordable[-1] if affordable else ladder[0]
        if target != tier:
            tier = target
            downgraded = True
            reason += f"; downgraded to {target} to stay within ${budget:.4f}"
            max_tokens = _max_tokens_for(tier, features.question_type)
            temperature = TIER_TEMPERATURE.get(tier, 0.2)

    return RoutingDecision(
        tier=tier,
        model_id=settings.model_for_tier(tier),
        chain=settings.chain_for(tier),
        max_tokens=max_tokens,
        temperature=temperature,
        reason=reason,
        features=features,
        estimated_input_tokens=prompt_tokens,
        estimated_cost_usd=cost_of(tier),
        downgraded_for_budget=downgraded,
    )


def next_fallback(decision: RoutingDecision, attempted: list[str], settings: Settings) -> tuple[str, str] | None:
    """Return ``(tier, model_id)`` for the next untried tier in the chain."""
    for tier in decision.chain:
        if tier in attempted:
            continue
        model_id = settings.model_for_tier(tier)
        if model_id in attempted:
            continue
        return tier, model_id
    return None
