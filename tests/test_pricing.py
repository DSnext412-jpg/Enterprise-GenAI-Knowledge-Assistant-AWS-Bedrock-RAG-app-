from assistant_core.pricing import estimate_cost, normalize_model_id, price_for


def test_inference_profile_prefix_is_normalised():
    assert normalize_model_id("us.anthropic.claude-sonnet-4-20250514-v1:0") == "anthropic.claude-sonnet-4-20250514-v1:0"
    assert normalize_model_id("eu.amazon.nova-lite-v1:0") == "amazon.nova-lite-v1:0"
    assert normalize_model_id("amazon.nova-micro-v1:0") == "amazon.nova-micro-v1:0"


def test_known_models_resolve_with_prefix():
    price, known = price_for("us.anthropic.claude-sonnet-4-20250514-v1:0")
    assert known
    assert price.input_per_1k == 0.003
    assert price.output_per_1k == 0.015


def test_unknown_model_uses_conservative_default_and_is_flagged():
    price, known = price_for("acme.super-model-v9")
    assert known is False
    assert price.input_per_1k > 0


def test_estimate_cost_is_proportional_to_tokens():
    cheap = estimate_cost("amazon.nova-micro-v1:0", 1000, 1000)
    expensive = estimate_cost("us.anthropic.claude-sonnet-4-20250514-v1:0", 1000, 1000)
    assert cheap < expensive
    assert estimate_cost("amazon.nova-micro-v1:0", 0, 0) == 0.0
    assert estimate_cost("amazon.nova-micro-v1:0", 1000, 0) == price_for("amazon.nova-micro-v1:0")[0].input_per_1k
