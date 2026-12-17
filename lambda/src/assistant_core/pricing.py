"""Model price book and cost estimation.

Prices are public on-demand list prices in USD per 1,000 tokens, captured at the
time of writing. They *change*, and negotiated pricing / provisioned throughput
are different again, so:

* ``price_for`` returns a ``known`` flag. Unknown models fall back to a
  conservative default and are reported as estimated, never silently trusted.
* Real spend reporting uses the ``usage`` block from Bedrock, not the estimate.
  The estimate exists only to make routing and budget decisions *before* a call.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input_per_1k: float
    output_per_1k: float


# fmt: off
PRICES: dict[str, Price] = {
    # Amazon Nova
    "amazon.nova-micro-v1:0": Price(0.000035, 0.00014),
    "amazon.nova-lite-v1:0": Price(0.00006, 0.00024),
    "amazon.nova-pro-v1:0": Price(0.0008, 0.0032),
    # Amazon Titan
    "amazon.titan-text-express-v1": Price(0.0002, 0.0006),
    "amazon.titan-text-lite-v1": Price(0.00015, 0.0002),
    # Anthropic Claude 3.x / 4.x
    "anthropic.claude-3-haiku-20240307-v1:0": Price(0.00025, 0.00125),
    "anthropic.claude-3-5-haiku-20241022-v1:0": Price(0.0008, 0.004),
    "anthropic.claude-3-5-sonnet-20241022-v2:0": Price(0.003, 0.015),
    "anthropic.claude-3-7-sonnet-20250219-v1:0": Price(0.003, 0.015),
    "anthropic.claude-sonnet-4-20250514-v1:0": Price(0.003, 0.015),
    "anthropic.claude-opus-4-20250514-v1:0": Price(0.015, 0.075),
    # Embeddings (output tokens are not billed)
    "amazon.titan-embed-text-v2:0": Price(0.00002, 0.0),
    "amazon.titan-embed-text-v1": Price(0.0001, 0.0),
    "cohere.embed-english-v3": Price(0.0001, 0.0),
    "cohere.embed-multilingual-v3": Price(0.0001, 0.0),
}
# fmt: on

DEFAULT_PRICE = Price(0.003, 0.015)

_INFERENCE_PROFILE_PREFIXES = ("us.", "eu.", "apac.", "global.", "us-gov.")


def normalize_model_id(model_id: str) -> str:
    """Strip a cross-region inference profile prefix (``us.``, ``eu.``, ...)."""
    model_id = (model_id or "").strip()
    for prefix in _INFERENCE_PROFILE_PREFIXES:
        if model_id.startswith(prefix):
            return model_id[len(prefix) :]
    return model_id


def price_for(model_id: str) -> tuple[Price, bool]:
    """Return ``(price, known)`` for a model id, tolerating profile prefixes."""
    if not model_id:
        return DEFAULT_PRICE, False
    normalized = normalize_model_id(model_id)
    if normalized in PRICES:
        return PRICES[normalized], True
    # Fall back to a prefix match so version bumps such as
    # "anthropic.claude-sonnet-4-20250514-v1:1" still resolve.
    for key, price in PRICES.items():
        if normalized.startswith(key.rsplit(":", 1)[0]):
            return price, True
    return DEFAULT_PRICE, False


def estimate_cost(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Estimated USD cost for a single call."""
    price, _ = price_for(model_id)
    return round(
        (max(0, input_tokens) / 1000.0) * price.input_per_1k
        + (max(0, output_tokens) / 1000.0) * price.output_per_1k,
        8,
    )


def estimate_embedding_cost(model_id: str, tokens: int) -> float:
    price, _ = price_for(model_id)
    return round((max(0, tokens) / 1000.0) * price.input_per_1k, 8)


def blended_cost_per_1k(model_id: str) -> float:
    """Rough cost of 1K input + 1K output, used by the router's budget guard."""
    price, _ = price_for(model_id)
    return price.input_per_1k + price.output_per_1k
