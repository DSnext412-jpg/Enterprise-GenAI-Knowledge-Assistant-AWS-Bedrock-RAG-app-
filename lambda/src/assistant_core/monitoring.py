"""Read-side helpers for the admin dashboard.

Metrics are *written* via EMF (see ``metrics.py``) and read back here with
``GetMetricData``. Keeping the read path separate means the dashboard can be
powered by the same numbers that drive the alarms, with no second source of
truth.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import boto3

from .config import Settings, get_settings
from .log import get_logger

log = get_logger("assistant.monitoring")


def _metric_queries(namespace: str, stage: str) -> list[dict]:
    dims = [{"Name": "Stage", "Value": stage}]

    def stat(metric: str, stat_name: str = "Sum") -> dict:
        return {
            "Namespace": namespace,
            "MetricName": metric,
            "Dimensions": dims,
        }

    return [
        {"Id": "queries", "Label": "Queries", "MetricStat": {"Metric": stat("QueryCount"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "cost", "Label": "Cost USD", "MetricStat": {"Metric": stat("CostUsd"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "latency_avg", "Label": "Latency avg ms", "MetricStat": {"Metric": stat("LatencyMs"), "Period": 3600, "Stat": "Average"}},
        {"Id": "latency_p95", "Label": "Latency p95 ms", "MetricStat": {"Metric": stat("LatencyMs"), "Period": 3600, "Stat": "p95"}},
        {"Id": "cache_hits", "Label": "Cache hits", "MetricStat": {"Metric": stat("CacheHit"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "blocked", "Label": "Blocked", "MetricStat": {"Metric": stat("Blocked"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "fallbacks", "Label": "Fallbacks", "MetricStat": {"Metric": stat("FallbackUsed"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "input_tokens", "Label": "Input tokens", "MetricStat": {"Metric": stat("InputTokens"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "output_tokens", "Label": "Output tokens", "MetricStat": {"Metric": stat("OutputTokens"), "Period": 3600, "Stat": "Sum"}},
        {"Id": "retrieval_avg", "Label": "Retrieval avg ms", "MetricStat": {"Metric": stat("RetrievalLatencyMs"), "Period": 3600, "Stat": "Average"}},
        {"Id": "feedback_rating", "Label": "Feedback rating", "MetricStat": {"Metric": stat("FeedbackRating"), "Period": 3600, "Stat": "Average"}},
        {"Id": "ingest_failures", "Label": "Ingest failures", "MetricStat": {"Metric": stat("IngestFailures"), "Period": 3600, "Stat": "Sum"}},
    ]


def get_dashboard_metrics(
    *,
    hours: int = 24,
    settings: Settings | None = None,
    client=None,
) -> dict:
    settings = settings or get_settings()
    hours = max(1, min(int(hours), 24 * 14))
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)

    empty = {
        "window_hours": hours,
        "metrics": {},
        "series": {},
        "available": False,
    }

    try:
        cw = client or boto3.client("cloudwatch", region_name=settings.region)
        response = cw.get_metric_data(
            MetricDataQueries=_metric_queries(settings.metrics_namespace, settings.stage),
            StartTime=start,
            EndTime=end,
            ScanBy="TimestampAscending",
        )
    except Exception as exc:  # noqa: BLE001 - dashboard must render even without metrics perms
        log.warning("cloudwatch query failed", extra={"event": "monitoring.query_failed", "error": str(exc)[:200]})
        return {**empty, "error": str(exc)[:200]}

    metrics: dict[str, float] = {}
    series: dict[str, list[dict]] = {}
    for result in response.get("MetricDataResults", []):
        label = result.get("Label") or result.get("Id", "")
        values = [float(v) for v in result.get("Values", [])]
        timestamps = result.get("Timestamps", [])
        metrics[label] = round(sum(values), 6) if label in {"Queries", "Cost USD", "Cache hits", "Blocked", "Fallbacks", "Input tokens", "Output tokens", "Ingest failures"} else (
            round(sum(values) / len(values), 2) if values else 0.0
        )
        series[label] = [
            {"timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts), "value": round(float(value), 4)}
            for ts, value in zip(timestamps, values)
        ]

    return {
        "window_hours": hours,
        "metrics": metrics,
        "series": series,
        "available": True,
    }


def summarize_series(series: dict) -> list[dict]:
    """Merge per-metric hourly series into chart-friendly rows."""
    by_hour: dict[str, dict] = {}
    for label, points in series.items():
        for point in points:
            bucket = point["timestamp"][:13] + ":00:00+00:00"
            row = by_hour.setdefault(bucket, {"hour": bucket})
            row[label] = point["value"]
    return [by_hour[key] for key in sorted(by_hour)]
