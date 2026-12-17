"""DynamoDB persistence layer.

One repository per access pattern. Every write goes through ``_clean`` so that
Python floats never reach the DynamoDB serialiser (it rejects them), and every
timestamp is epoch milliseconds for cheap range queries.

The audit repository is append-only and hash-chained: each record stores the
hash of its predecessor, so deleting or editing a record breaks the chain and
becomes detectable. That is the difference between "we log things" and "we can
show a regulator the log was not edited".
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from .config import Settings, get_settings
from .log import get_logger

log = get_logger("assistant.repository")

GENESIS_HASH = "0" * 64


def now_ms() -> int:
    return int(time.time() * 1000)


def _clean(value: Any) -> Any:
    """Recursively convert values into DynamoDB-safe types."""
    if isinstance(value, float):
        return Decimal(str(round(value, 8)))
    if isinstance(value, bool) or value is None or isinstance(value, (str, int, Decimal, bytes)):
        return value
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value]
    return str(value)


def _plain(value: Any) -> Any:
    """Convert DynamoDB types back into plain JSON-friendly Python types."""
    if isinstance(value, Decimal):
        return float(value) if value % 1 else int(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class _Repository:
    def __init__(self, settings: Settings, table: Any = None) -> None:
        self.settings = settings
        self._table = table
        self._resource: Any = None

    @property
    def resource(self) -> Any:
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=self.settings.region)
        return self._resource

    def table(self, name_attribute: str) -> Any:
        if self._table is None:
            self._table = self.resource.Table(getattr(self.settings, name_attribute))
        return self._table


class DocumentRepository(_Repository):
    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    def put(self, metadata: dict) -> dict:
        item = _clean({**metadata, "updated_at": now_ms()})
        self.table("documents_table").put_item(Item=item)
        return metadata

    def get(self, document_id: str) -> dict | None:
        response = self.table("documents_table").get_item(Key={"document_id": document_id})
        item = response.get("Item")
        return _plain(item) if item else None

    def delete(self, document_id: str) -> None:
        self.table("documents_table").delete_item(Key={"document_id": document_id})

    def list_recent(self, limit: int = 50) -> list[dict]:
        scan_kwargs: dict[str, Any] = {"Limit": max(limit * 4, 100)}
        items: list[dict] = []
        while True:
            response = self.table("documents_table").scan(**scan_kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key or len(items) >= limit * 4:
                break
            scan_kwargs["ExclusiveStartKey"] = last_key
        cleaned = [_plain(item) for item in items]
        cleaned.sort(key=lambda i: i.get("updated_at", 0), reverse=True)
        return cleaned[:limit]


class ConversationRepository(_Repository):
    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    def append_turn(
        self,
        *,
        conversation_id: str,
        role: str,
        content: str,
        user_id: str = "",
        request_id: str = "",
        citations: list[dict] | None = None,
        model_id: str = "",
        ttl_days: int = 90,
    ) -> None:
        timestamp = now_ms()
        item = _clean(
            {
                "conversation_id": conversation_id,
                "timestamp": timestamp,
                "role": role,
                "content": content,
                "user_id": user_id,
                "request_id": request_id,
                "model_id": model_id,
                "citations": citations or [],
                "expires_at": int(time.time()) + ttl_days * 86400,
            }
        )
        self.table("conversations_table").put_item(Item=item)

    def history(self, conversation_id: str, limit: int = 12) -> list[dict]:
        kwargs = {
            "KeyConditionExpression": Key("conversation_id").eq(conversation_id),
            "ScanIndexForward": False,
            "Limit": max(1, limit),
        }
        response = self.table("conversations_table").query(**kwargs)
        items = [_plain(item) for item in response.get("Items", [])]
        return list(reversed(items))

    def list_for_user(self, user_id: str, limit: int = 25) -> list[dict]:
        try:
            response = self.table("conversations_table").query(
                IndexName="user_id-index",
                KeyConditionExpression=Key("user_id").eq(user_id),
                ScanIndexForward=False,
                Limit=limit,
            )
            return [_plain(item) for item in response.get("Items", [])]
        except Exception as exc:  # noqa: BLE001 - GSI may not exist in dev tables
            log.warning("conversation lookup by user failed", extra={"event": "conversations.gsi_missing", "error": str(exc)[:200]})
            return []


class FeedbackRepository(_Repository):
    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    def record(
        self,
        *,
        request_id: str,
        conversation_id: str,
        rating: int,
        user_id: str = "",
        comment: str = "",
        tags: list[str] | None = None,
        model_id: str = "",
    ) -> dict:
        item = {
            "feedback_id": str(uuid.uuid4()),
            "request_id": request_id,
            "conversation_id": conversation_id,
            "rating": int(rating),
            "user_id": user_id,
            "comment": (comment or "")[:2000],
            "tags": tags or [],
            "model_id": model_id,
            "created_at": now_ms(),
        }
        self.table("feedback_table").put_item(Item=_clean(item))
        return item

    def recent(self, limit: int = 100) -> list[dict]:
        response = self.table("feedback_table").scan(Limit=max(limit, 100))
        items = [_plain(item) for item in response.get("Items", [])]
        items.sort(key=lambda i: i.get("created_at", 0), reverse=True)
        return items[:limit]

    def summary(self, days: int = 7) -> dict:
        cutoff = now_ms() - days * 86400 * 1000
        items = [item for item in self.recent(limit=500) if item.get("created_at", 0) >= cutoff]

        total = len(items)
        positive = sum(1 for i in items if i.get("rating", 0) >= 4)
        negative = sum(1 for i in items if i.get("rating", 0) <= 2)
        ratings = [i.get("rating", 0) for i in items]

        by_tag: dict[str, int] = {}
        for item in items:
            for tag in item.get("tags", []) or []:
                by_tag[tag] = by_tag.get(tag, 0) + 1

        return {
            "window_days": days,
            "count": total,
            "average_rating": round(sum(ratings) / total, 2) if total else 0.0,
            "positive_rate": round(positive / total, 3) if total else 0.0,
            "negative_rate": round(negative / total, 3) if total else 0.0,
            "by_tag": dict(sorted(by_tag.items(), key=lambda kv: kv[1], reverse=True)[:10]),
            "recent": items[:20],
        }


class EvaluationRepository(_Repository):
    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    def record(self, evaluation: dict) -> dict:
        item = {**evaluation, "created_at": evaluation.get("created_at") or now_ms()}
        self.table("evaluations_table").put_item(Item=_clean(item))
        return item

    def get(self, request_id: str) -> dict | None:
        response = self.table("evaluations_table").get_item(Key={"request_id": request_id})
        item = response.get("Item")
        return _plain(item) if item else None

    def recent(self, limit: int = 100) -> list[dict]:
        response = self.table("evaluations_table").scan(Limit=max(limit, 100))
        items = [_plain(item) for item in response.get("Items", [])]
        items.sort(key=lambda i: i.get("created_at", 0), reverse=True)
        return items[:limit]

    def summary(self, days: int = 7) -> dict:
        cutoff = now_ms() - days * 86400 * 1000
        items = [item for item in self.recent(limit=500) if item.get("created_at", 0) >= cutoff]
        scored = [i for i in items if isinstance(i.get("overall_score"), (int, float))]

        def mean(key: str) -> float:
            values = [i[key] for i in scored if isinstance(i.get(key), (int, float))]
            return round(sum(values) / len(values), 2) if values else 0.0

        return {
            "window_days": days,
            "count": len(items),
            "scored_count": len(scored),
            "average_overall": mean("overall_score"),
            "average_faithfulness": mean("faithfulness"),
            "average_relevance": mean("relevance"),
            "average_completeness": mean("completeness"),
            "average_citation_support": mean("citation_support"),
            "below_threshold": sum(1 for i in scored if i.get("overall_score", 10) < 7),
        }


class AuditRepository(_Repository):
    """Append-only, hash-chained audit trail."""

    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    @staticmethod
    def _partition(ts_ms: int | None = None) -> str:
        ts_ms = ts_ms or now_ms()
        return time.strftime("%Y-%m-%d", time.gmtime(ts_ms / 1000))

    def append(
        self,
        *,
        event_type: str,
        actor: str,
        action: str,
        outcome: str = "success",
        details: dict | None = None,
        request_id: str = "",
    ) -> dict:
        table = self.table("audit_table")
        partition = self._partition()

        for attempt in range(3):
            previous = table.query(
                KeyConditionExpression=Key("partition").eq(partition),
                ScanIndexForward=False,
                Limit=1,
            ).get("Items", [])
            prev_hash = previous[0]["record_hash"] if previous else GENESIS_HASH
            seq = int(previous[0]["seq"]) + 1 if previous else 1

            timestamp = now_ms()
            body = {
                "partition": partition,
                "seq": seq,
                "audit_id": f"{partition}-{seq:08d}",
                "timestamp": timestamp,
                "event_type": event_type,
                "actor": actor,
                "action": action,
                "outcome": outcome,
                "request_id": request_id,
                "details": details or {},
                "prev_hash": prev_hash,
            }
            body["record_hash"] = hashlib.sha256(
                (prev_hash + json.dumps(body, sort_keys=True, default=str)).encode("utf-8")
            ).hexdigest()

            try:
                table.put_item(
                    Item=_clean(body),
                    ConditionExpression="attribute_not_exists(#p) AND attribute_not_exists(#s)",
                    ExpressionAttributeNames={"#p": "partition", "#s": "seq"},
                )
                return body
            except Exception as exc:  # noqa: BLE001 - retry on write race
                if "ConditionalCheckFailed" not in str(exc) or attempt == 2:
                    log.error("audit write failed", extra={"event": "audit.failed", "error": str(exc)[:200]})
                    raise
                time.sleep(0.05 * (attempt + 1))

        raise RuntimeError("unreachable")

    def recent(self, limit: int = 50) -> list[dict]:
        table = self.table("audit_table")
        partition = self._partition()
        items = table.query(
            KeyConditionExpression=Key("partition").eq(partition),
            ScanIndexForward=False,
            Limit=max(1, min(limit, 100)),
        ).get("Items", [])
        result = [_plain(item) for item in items]
        if len(result) < limit:
            yesterday = self._partition(now_ms() - 86400 * 1000)
            try:
                more = table.query(
                    KeyConditionExpression=Key("partition").eq(yesterday),
                    ScanIndexForward=False,
                    Limit=limit - len(result),
                ).get("Items", [])
                result.extend(_plain(item) for item in more)
            except Exception:  # noqa: BLE001
                pass
        return result

    def verify_chain(self, partition: str | None = None) -> dict:
        """Recompute the chain and report the first break, if any."""
        partition = partition or self._partition()
        items = self.table("audit_table").query(
            KeyConditionExpression=Key("partition").eq(partition),
            ScanIndexForward=True,
        ).get("Items", [])
        prev_hash = GENESIS_HASH
        for item in items:
            body = {k: v for k, v in item.items() if k != "record_hash"}
            expected = hashlib.sha256(
                (prev_hash + json.dumps(_plain(body), sort_keys=True, default=str)).encode("utf-8")
            ).hexdigest()
            if expected != item.get("record_hash"):
                return {"valid": False, "partition": partition, "broken_at": _plain(item).get("seq"), "count": len(items)}
            prev_hash = item["record_hash"]
        return {"valid": True, "partition": partition, "count": len(items)}


class ResponseCache(_Repository):
    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        super().__init__(settings or get_settings(), table)

    def get(self, cache_key: str) -> dict | None:
        try:
            response = self.table("cache_table").get_item(Key={"cache_key": cache_key})
        except Exception as exc:  # noqa: BLE001 - cache is optional
            log.warning("cache read failed", extra={"event": "cache.read_failed", "error": str(exc)[:200]})
            return None
        item = response.get("Item")
        if not item:
            return None
        if int(item.get("expires_at", 0)) < int(time.time()):
            return None
        return _plain(item.get("payload"))

    def put(self, cache_key: str, payload: dict, ttl_seconds: int) -> None:
        try:
            self.table("cache_table").put_item(
                Item=_clean(
                    {
                        "cache_key": cache_key,
                        "payload": payload,
                        "created_at": now_ms(),
                        "expires_at": int(time.time()) + max(60, ttl_seconds),
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("cache write failed", extra={"event": "cache.write_failed", "error": str(exc)[:200]})


def make_cache_key(*parts: Any) -> str:
    normalized = "|".join(str(p).strip().lower() for p in parts)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
