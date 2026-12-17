"""Document ingestion handler.

Invoked two ways:

* ``POST /documents`` (admin) - on-demand ingest of an object already in S3,
  or ``{"action": "reindex"}`` to re-embed everything.
* S3 ``ObjectCreated`` event - automatic ingest when a file lands in the bucket.
"""

from __future__ import annotations

import json
from urllib.parse import unquote_plus

from assistant_core.api_http import error_response, is_preflight, json_response, parse_body, request_origin
from assistant_core.auth import extract_principal, require_admin
from assistant_core.config import get_settings
from assistant_core.errors import ValidationError
from assistant_core.ingestion import IngestionPipeline
from assistant_core.log import bind_request, get_logger

log = get_logger("handlers.documents")

_pipeline: IngestionPipeline | None = None


def _get_pipeline() -> IngestionPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = IngestionPipeline()
    return _pipeline


def handler(event: dict, context) -> dict:
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)

    try:
        # ---- S3 event path -------------------------------------------
        records = event.get("Records")
        if isinstance(records, list) and records and "s3" in (records[0] or {}):
            return _handle_s3_records(records)

        # ---- API path ---------------------------------------------------
        principal = extract_principal(event)
        require_admin(principal)
        bind_request(user_id=principal.user_id)

        body = parse_body(event)
        action = str(body.get("action") or "ingest").lower()

        if action == "reindex":
            summary = _get_pipeline().reindex_all(limit=int(body.get("limit") or 200), actor=principal.user_id)
            return json_response(200, {"action": "reindex", **summary}, origin=origin)

        bucket = str(body.get("bucket") or get_settings().document_bucket)
        key = str(body.get("key") or body.get("document_key") or "").strip()
        if not key:
            raise ValidationError("'key' (the S3 object key) is required")

        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        for field in ("classification", "allowed_groups", "owner", "department", "tags"):
            if field in body and field not in metadata:
                metadata[field] = body[field]

        result = _get_pipeline().ingest(
            bucket=bucket,
            key=key,
            metadata=metadata,
            classification=str(body.get("classification") or metadata.get("classification") or "internal"),
            allowed_groups=body.get("allowed_groups"),
            actor=principal.user_id,
            force=bool(body.get("force", False)),
        )
        return json_response(200, result.to_dict(), origin=origin)

    except Exception as exc:  # noqa: BLE001
        return error_response(exc, origin=origin)


def _handle_s3_records(records: list[dict]) -> dict:
    pipeline = _get_pipeline()
    results = []
    failed = 0

    for record in records:
        s3_info = (record or {}).get("s3") or {}
        bucket = (s3_info.get("bucket") or {}).get("name", "")
        # S3 event notification keys are URL-encoded (spaces arrive as "+").
        key = unquote_plus((s3_info.get("object") or {}).get("key", ""))
        if not bucket or not key:
            continue
        try:
            result = pipeline.ingest(bucket=bucket, key=key, actor="s3-event")
            results.append({"key": key, "ok": True, **result.to_dict()})
        except Exception as exc:  # noqa: BLE001 - one bad file must not fail the batch
            failed += 1
            log.error("s3 ingest failed", extra={"event": "ingest.failed", "key": key, "error": str(exc)[:300]}, exc_info=True)
            results.append({"key": key, "ok": False, "error": str(exc)[:300]})

    status = 200 if failed == 0 else (207 if failed < len(records) else 500)
    return {"statusCode": status, "body": json.dumps({"processed": len(results), "failed": failed, "results": results})}
