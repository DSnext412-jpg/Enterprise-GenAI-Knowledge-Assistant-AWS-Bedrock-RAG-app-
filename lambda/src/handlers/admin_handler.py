"""Admin / governance endpoints (all require membership of the ``admin`` group).

Routes (all GET, dispatched on the API Gateway resource path):

* ``/admin/metrics``         - CloudWatch performance + cost, quality and feedback summaries, corpus stats
* ``/admin/audit``           - most recent audit-trail records
* ``/admin/audit/verify``    - recompute the audit hash chain for a day
* ``/admin/documents``       - indexed documents with metadata
* ``/admin/config``          - non-secret runtime configuration (model routing, limits)
"""

from __future__ import annotations

from assistant_core import __version__
from assistant_core.api_http import error_response, is_preflight, json_response, query_param, request_origin
from assistant_core.auth import extract_principal, require_admin
from assistant_core.config import get_settings
from assistant_core.log import bind_request, get_logger
from assistant_core.monitoring import get_dashboard_metrics, summarize_series
from assistant_core.repository import (
    AuditRepository,
    DocumentRepository,
    EvaluationRepository,
    FeedbackRepository,
)
from assistant_core.vectorstore import build_vector_store

log = get_logger("handlers.admin")


def _route(event: dict) -> str:
    raw = str(event.get("resource") or event.get("rawPath") or event.get("path") or "")
    return "/" + raw.strip("/")


def _int_param(event: dict, name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(query_param(event, name, str(default)) or default)))
    except ValueError:
        return default


def handler(event: dict, context) -> dict:
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)

    try:
        principal = extract_principal(event)
        require_admin(principal)
        bind_request(user_id=principal.user_id)

        settings = get_settings()
        route = _route(event)

        if route == "/admin/metrics":
            return json_response(200, _metrics(event, settings), origin=origin)

        if route == "/admin/audit/verify":
            audit = AuditRepository(settings)
            partition = query_param(event, "date", "") or None
            return json_response(200, audit.verify_chain(partition), origin=origin)

        if route == "/admin/audit":
            audit = AuditRepository(settings)
            return json_response(200, {"items": audit.recent(limit=_int_param(event, "limit", 50, 1, 100))}, origin=origin)

        if route == "/admin/documents":
            documents = DocumentRepository(settings)
            return json_response(200, {"items": documents.list_recent(limit=_int_param(event, "limit", 50, 1, 200))}, origin=origin)

        if route == "/admin/config":
            return json_response(
                200,
                {
                    "version": __version__,
                    "stage": settings.stage,
                    "tiers": settings.tier_models,
                    "fallback_chain": settings.fallback_chain,
                    "judge_model": settings.model_judge,
                    "embedding_model": settings.embedding_model_id,
                    "embedding_dimension": settings.embedding_dimension,
                    "vector_backend": settings.vector_backend,
                    "guardrail_enabled": settings.guardrail_enabled,
                    "pii_policy": settings.pii_policy,
                    "retrieval": {
                        "top_k": settings.top_k,
                        "knn_k": settings.knn_k,
                        "keyword_k": settings.keyword_k,
                        "rrf_k": settings.rrf_k,
                        "rerank": settings.enable_rerank,
                        "query_expansion": settings.enable_query_expansion,
                        "context_token_budget": settings.context_token_budget,
                    },
                    "chunking": {"chunk_tokens": settings.chunk_tokens, "overlap_tokens": settings.chunk_overlap_tokens},
                    "cache": {"enabled": settings.cache_enabled, "ttl_seconds": settings.cache_ttl_seconds},
                    "budget_usd_per_request": settings.budget_usd_per_request,
                },
                origin=origin,
            )

        return json_response(404, {"error": "not_found", "message": f"Unknown admin route: {route}"}, origin=origin)

    except Exception as exc:  # noqa: BLE001
        return error_response(exc, origin=origin)


def _metrics(event: dict, settings) -> dict:
    hours = _int_param(event, "hours", 24, 1, 336)
    days = _int_param(event, "days", 7, 1, 90)

    performance = get_dashboard_metrics(hours=hours, settings=settings)

    feedback = {}
    evaluations = {}
    corpus = {"documents": 0, "chunks": 0}
    try:
        feedback = FeedbackRepository(settings).summary(days=days)
    except Exception as exc:  # noqa: BLE001
        feedback = {"error": str(exc)[:200]}
    try:
        evaluations = EvaluationRepository(settings).summary(days=days)
    except Exception as exc:  # noqa: BLE001
        evaluations = {"error": str(exc)[:200]}
    try:
        documents = DocumentRepository(settings).list_recent(limit=500)
        corpus = {
            "documents": len(documents),
            "chunks": int(performance.get("metrics", {}).get("Chunks", 0) or 0),
            "total_tokens": sum(int(d.get("total_tokens", 0)) for d in documents),
            "by_classification": _count_by(documents, "classification"),
        }
        corpus["chunks"] = _safe_chunk_count(settings)
    except Exception as exc:  # noqa: BLE001
        corpus = {"error": str(exc)[:200]}

    return {
        "window_hours": hours,
        "window_days": days,
        "performance": performance,
        "series_rows": summarize_series(performance.get("series", {})),
        "quality": evaluations,
        "feedback": feedback,
        "corpus": corpus,
    }


def _count_by(items: list[dict], key: str) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        value = str(item.get(key) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def _safe_chunk_count(settings) -> int:
    try:
        return build_vector_store(settings).count()
    except Exception:  # noqa: BLE001
        return 0
