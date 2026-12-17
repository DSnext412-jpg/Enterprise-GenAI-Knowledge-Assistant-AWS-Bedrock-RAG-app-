"""CloudWatch metrics via the Embedded Metric Format (EMF).

EMF lets a Lambda publish up to 100 metrics per invocation by writing a single
JSON line to stdout. No PutMetricData call, no extra IAM round trip, no added
latency in the hot path, and it works even when the function times out mid-way
because the log line is already flushed.

Metric names are stable because dashboards and alarms reference them.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .config import get_settings

HIGH_RESOLUTION_METRICS = True
_STANDARD_UNIT = "Count"


def _unit_for(value: Any) -> str:
    if isinstance(value, bool):
        return "Count"
    if isinstance(value, int):
        return "Count"
    return _STANDARD_UNIT


def emit(
    metrics: dict[str, float | int],
    dimensions: dict[str, str] | None = None,
    *,
    namespace: str | None = None,
) -> None:
    """Write one EMF document to stdout.

    ``dimensions`` becomes the CloudWatch dimension set. Keep the number of
    distinct dimension *values* low: CloudWatch charges per unique time series.
    """
    if not metrics:
        return

    settings = get_settings()
    namespace = namespace or settings.metrics_namespace
    dims = {"Stage": settings.stage}
    if dimensions:
        dims.update(dimensions)

    numeric = {k: float(v) for k, v in metrics.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if not numeric:
        return

    document: dict[str, Any] = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [list(dims.keys())],
                    "Metrics": [{"Name": name, "Unit": _unit_for(value)} for name, value in numeric.items()],
                }
            ],
        }
    }
    document.update(dims)
    document.update(numeric)
    print(json.dumps(document), flush=True)


def emit_query_metrics(
    *,
    latency_ms: float,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    tier: str,
    model_id: str,
    cache_hit: bool,
    blocked: bool,
    fallback_used: bool,
    chunks_used: int,
    retrieval_ms: float,
) -> None:
    metrics = {
        "QueryCount": 1,
        "LatencyMs": latency_ms,
        "RetrievalLatencyMs": retrieval_ms,
        "InputTokens": input_tokens,
        "OutputTokens": output_tokens,
        "CostUsd": cost_usd,
        "CacheHit": int(cache_hit),
        "Blocked": int(blocked),
        "FallbackUsed": int(fallback_used),
        "ChunksUsed": chunks_used,
    }
    # Two EMF documents: one with the Stage dimension only, which is what the
    # dashboard, alarms and the admin API query, and one with Tier/Model for
    # drill-down. CloudWatch treats different dimension sets as different time
    # series, so emitting only the detailed one would make the aggregates
    # invisible.
    emit(metrics)
    emit(metrics, {"Tier": tier, "Model": model_id})


def emit_ingest_metrics(
    *,
    chunks: int,
    tokens: int,
    latency_ms: float,
    failed: bool,
) -> None:
    emit(
        {
            "DocumentsIngested": 0 if failed else 1,
            "IngestFailures": 1 if failed else 0,
            "ChunksIndexed": chunks,
            "TokensEmbedded": tokens,
            "IngestLatencyMs": latency_ms,
        }
    )


def emit_feedback_metrics(*, rating: int) -> None:
    emit({"FeedbackCount": 1, "FeedbackRating": rating})
