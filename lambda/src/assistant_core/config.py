"""Environment driven configuration.

Every tunable in the assistant lives here so that a single deployment package
can run in dev / staging / prod by changing environment variables only. Nothing
in this module talks to AWS, which keeps it cheap to import inside tests.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Model defaults
# ---------------------------------------------------------------------------
# NOTE: foundation model ids and inference-profile ids differ per region and
# change over time. Run `python scripts/check_models.py` after deploying to
# confirm every id below is available in your account, or override with the
# MODEL_* environment variables set in infra/stacks/assistant_stack.py.
DEFAULT_MODELS: dict[str, str] = {
    "fast": "amazon.nova-micro-v1:0",
    "balanced": "amazon.nova-lite-v1:0",
    "deep": "us.anthropic.claude-sonnet-4-20250514-v1:0",
    "judge": "us.anthropic.claude-3-5-haiku-20241022-v1:0",
}

# Ordered list of tiers to try when the primary model fails. The router walks
# this chain on throttling / model-unavailable errors before giving up.
DEFAULT_FALLBACK_CHAIN: dict[str, list[str]] = {
    "fast": ["fast", "balanced"],
    "balanced": ["balanced", "deep", "fast"],
    "deep": ["deep", "balanced"],
}


def _get(env: Mapping[str, str], name: str, default: str = "") -> str:
    raw = env.get(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw or default


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(_get(env, name, str(default)))
    except ValueError:
        return default


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(_get(env, name, str(default)))
    except ValueError:
        return default


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    return _get(env, name, "true" if default else "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _json(env: Mapping[str, str], name: str, default: Any) -> Any:
    raw = _get(env, name)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the runtime configuration."""

    stage: str
    region: str
    metrics_namespace: str

    # Storage
    document_bucket: str
    documents_table: str
    conversations_table: str
    feedback_table: str
    evaluations_table: str
    audit_table: str
    cache_table: str
    vector_table: str

    # Vector store
    vector_backend: str
    opensearch_endpoint: str
    opensearch_index: str
    opensearch_service: str
    embedding_model_id: str
    embedding_dimension: int

    # Models
    model_fast: str
    model_balanced: str
    model_deep: str
    model_judge: str
    fallback_chain: dict[str, list[str]]
    enable_prompt_cache: bool
    budget_usd_per_request: float

    # Retrieval
    top_k: int
    knn_k: int
    keyword_k: int
    rrf_k: int
    min_relevance: float
    enable_rerank: bool
    rerank_model_id: str
    rerank_top_n: int
    enable_query_expansion: bool
    context_token_budget: int
    max_context_chunks: int
    chunk_tokens: int
    chunk_overlap_tokens: int

    # Safety
    guardrail_id: str
    guardrail_version: str
    pii_policy: str
    max_query_chars: int

    # Caching / conversation
    cache_enabled: bool
    cache_ttl_seconds: int
    history_turns: int

    # Platform
    user_pool_id: str
    allowed_origins: list[str]
    log_level: str

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = env if env is not None else os.environ

        endpoint = _get(env, "OPENSEARCH_ENDPOINT").rstrip("/")
        if endpoint and not endpoint.startswith("http"):
            endpoint = f"https://{endpoint}"

        vector_backend = _get(env, "VECTOR_BACKEND", "opensearch" if endpoint else "dynamodb").lower()

        origins = _get(env, "ALLOWED_ORIGINS", "*")
        allowed_origins = [o.strip() for o in origins.split(",") if o.strip()] or ["*"]

        pii_policy = _get(env, "PII_POLICY", "redact").lower()
        if pii_policy not in {"off", "log", "redact", "block"}:
            pii_policy = "redact"

        return cls(
            stage=_get(env, "STAGE", "dev"),
            region=_get(env, "AWS_REGION", _get(env, "AWS_DEFAULT_REGION", "us-east-1")),
            metrics_namespace=_get(env, "METRICS_NAMESPACE", "GenAI/Assistant"),
            document_bucket=_get(env, "DOCUMENT_BUCKET"),
            documents_table=_get(env, "DOCUMENTS_TABLE", "documents"),
            conversations_table=_get(env, "CONVERSATIONS_TABLE", "conversations"),
            feedback_table=_get(env, "FEEDBACK_TABLE", "feedback"),
            evaluations_table=_get(env, "EVALUATIONS_TABLE", "evaluations"),
            audit_table=_get(env, "AUDIT_TABLE", "audit"),
            cache_table=_get(env, "CACHE_TABLE", "response-cache"),
            vector_table=_get(env, "VECTOR_TABLE", "chunk-vectors"),
            vector_backend=vector_backend,
            opensearch_endpoint=endpoint,
            opensearch_index=_get(env, "OPENSEARCH_INDEX", "document-chunks"),
            opensearch_service=_get(env, "OPENSEARCH_SERVICE", "es"),
            embedding_model_id=_get(env, "EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0"),
            embedding_dimension=_int(env, "EMBEDDING_DIMENSION", 1024),
            model_fast=_get(env, "MODEL_FAST", DEFAULT_MODELS["fast"]),
            model_balanced=_get(env, "MODEL_BALANCED", DEFAULT_MODELS["balanced"]),
            model_deep=_get(env, "MODEL_DEEP", DEFAULT_MODELS["deep"]),
            model_judge=_get(env, "MODEL_JUDGE", DEFAULT_MODELS["judge"]),
            fallback_chain=_json(env, "FALLBACK_CHAIN", DEFAULT_FALLBACK_CHAIN),
            enable_prompt_cache=_bool(env, "ENABLE_PROMPT_CACHE", False),
            budget_usd_per_request=_float(env, "BUDGET_USD_PER_REQUEST", 0.05),
            top_k=_int(env, "RETRIEVAL_TOP_K", 8),
            knn_k=_int(env, "KNN_K", 50),
            keyword_k=_int(env, "KEYWORD_K", 50),
            rrf_k=_int(env, "RRF_K", 60),
            min_relevance=_float(env, "MIN_RELEVANCE", 0.0),
            enable_rerank=_bool(env, "ENABLE_RERANK", False),
            rerank_model_id=_get(env, "RERANK_MODEL_ID", "amazon.rerank-v1:0"),
            rerank_top_n=_int(env, "RERANK_TOP_N", 20),
            enable_query_expansion=_bool(env, "ENABLE_QUERY_EXPANSION", False),
            context_token_budget=_int(env, "CONTEXT_TOKEN_BUDGET", 6000),
            max_context_chunks=_int(env, "MAX_CONTEXT_CHUNKS", 8),
            chunk_tokens=_int(env, "CHUNK_TOKENS", 500),
            chunk_overlap_tokens=_int(env, "CHUNK_OVERLAP_TOKENS", 80),
            guardrail_id=_get(env, "GUARDRAIL_ID"),
            guardrail_version=_get(env, "GUARDRAIL_VERSION", "DRAFT"),
            pii_policy=pii_policy,
            max_query_chars=_int(env, "MAX_QUERY_CHARS", 8000),
            cache_enabled=_bool(env, "CACHE_ENABLED", True),
            cache_ttl_seconds=_int(env, "CACHE_TTL_SECONDS", 3600),
            history_turns=_int(env, "HISTORY_TURNS", 6),
            user_pool_id=_get(env, "USER_POOL_ID"),
            allowed_origins=allowed_origins,
            log_level=_get(env, "LOG_LEVEL", "INFO").upper(),
        )

    # ------------------------------------------------------------------
    @property
    def tier_models(self) -> dict[str, str]:
        return {
            "fast": self.model_fast,
            "balanced": self.model_balanced,
            "deep": self.model_deep,
        }

    @property
    def guardrail_enabled(self) -> bool:
        return bool(self.guardrail_id)

    @property
    def uses_opensearch(self) -> bool:
        return self.vector_backend == "opensearch" and bool(self.opensearch_endpoint)

    def model_for_tier(self, tier: str) -> str:
        return self.tier_models.get(tier, self.model_balanced)

    def chain_for(self, tier: str) -> list[str]:
        chain = self.fallback_chain.get(tier) or [tier]
        # Never let a misconfigured chain drop the requested tier entirely.
        return [tier] + [t for t in chain if t != tier]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings (cached; env vars are read once per container)."""
    return Settings.from_env()
