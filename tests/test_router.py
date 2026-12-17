from assistant_core.router import (
    FAST_THRESHOLD,
    DEEP_THRESHOLD,
    analyze_query,
    next_fallback,
    select_model,
    tier_for_complexity,
)

from tests.fakes import make_settings


def test_small_talk_is_fast_tier():
    features = analyze_query("hello there")
    assert features.question_type == "chit_chat"
    assert features.is_chit_chat
    decision = select_model(features, prompt_tokens=20, settings=make_settings())
    assert decision.tier == "fast"


def test_simple_lookup_is_not_routed_deep():
    features = analyze_query("What is the expense limit for hotels?")
    assert features.complexity < DEEP_THRESHOLD
    decision = select_model(features, prompt_tokens=400, settings=make_settings())
    assert decision.tier in {"fast", "balanced"}


def test_comparison_with_technical_terms_routes_deep():
    query = (
        "Compare the architecture and security implications of the two data retention "
        "approaches, including the trade-offs for the analytics platform and why the "
        "current implementation was chosen over the alternative."
    )
    features = analyze_query(query)
    assert features.question_type in {"comparison", "analysis"}
    assert features.complexity >= DEEP_THRESHOLD
    decision = select_model(features, prompt_tokens=2500, settings=make_settings())
    assert decision.tier == "deep"
    assert decision.model_id == "deep-model"


def test_weak_retrieval_raises_complexity():
    baseline = analyze_query("How do I request production access?", retrieval_confidence=0.9)
    weak = analyze_query("How do I request production access?", retrieval_confidence=0.1)
    assert weak.complexity > baseline.complexity
    assert "weak_retrieval" in weak.signals


def test_override_wins():
    features = analyze_query("hello")
    decision = select_model(features, prompt_tokens=10, settings=make_settings(), override="deep")
    assert decision.tier == "deep"


def test_budget_guard_downgrades_expensive_tiers():
    settings = make_settings(BUDGET_USD_PER_REQUEST="0.000001")
    features = analyze_query(
        "Compare the architecture and security implications of both approaches and "
        "explain the trade-offs in detail, including why the current implementation "
        "was chosen and what would need to change."
    )
    decision = select_model(features, prompt_tokens=5000, settings=settings)
    assert decision.tier != "deep"
    assert decision.downgraded_for_budget


def test_fallback_chain_skips_attempted_models():
    settings = make_settings()
    features = analyze_query("hello")
    decision = select_model(features, prompt_tokens=10, settings=settings)
    assert decision.chain[0] == "fast"

    fallback = next_fallback(decision, ["fast-model"], settings)
    assert fallback is not None
    tier, model_id = fallback
    assert tier == "balanced"
    assert model_id == "balanced-model"

    assert next_fallback(decision, ["fast-model", "balanced-model", "deep-model"], settings) is None


def test_tier_thresholds_are_ordered():
    assert tier_for_complexity(0.0) == "fast"
    assert tier_for_complexity(FAST_THRESHOLD) == "balanced"
    assert tier_for_complexity(DEEP_THRESHOLD) == "deep"
