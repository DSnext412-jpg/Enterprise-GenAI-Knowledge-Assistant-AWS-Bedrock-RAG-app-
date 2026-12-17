"""HTTP plumbing for API Gateway (REST) and Lambda Function URL events."""

from __future__ import annotations

import base64
import json
from typing import Any

from .config import get_settings
from .errors import ValidationError
from .log import get_logger

log = get_logger("assistant.http")

_JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}


def cors_headers(origin: str | None = None) -> dict[str, str]:
    allowed = get_settings().allowed_origins
    if "*" in allowed:
        allow_origin = "*"
    elif origin and origin in allowed:
        allow_origin = origin
    else:
        allow_origin = allowed[0] if allowed else "null"
    return {
        "Access-Control-Allow-Origin": allow_origin,
        "Access-Control-Allow-Headers": "authorization,content-type,x-request-id",
        "Access-Control-Allow-Methods": "OPTIONS,GET,POST,DELETE",
        "Vary": "Origin",
    }


def json_response(
    status_code: int,
    body: Any,
    *,
    origin: str | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    merged = {**_JSON_HEADERS, **cors_headers(origin)}
    if headers:
        merged.update(headers)
    return {
        "statusCode": status_code,
        "headers": merged,
        "body": json.dumps(body, default=str),
        "isBase64Encoded": False,
    }


def parse_body(event: dict[str, Any]) -> dict[str, Any]:
    """Return the request body as a dict for REST APIs, HTTP APIs and Function URLs."""
    raw = event.get("body")
    if raw is None:
        return {}
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    if isinstance(raw, (dict, list)):
        return raw if isinstance(raw, dict) else {"data": raw}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError("Request body is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("Request body must be a JSON object")
    return parsed


def header(event: dict[str, Any], name: str) -> str:
    headers = event.get("headers") or {}
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value or ""
    return ""


def path_param(event: dict[str, Any], name: str) -> str:
    return str((event.get("pathParameters") or {}).get(name) or "")


def query_param(event: dict[str, Any], name: str, default: str = "") -> str:
    params = event.get("queryStringParameters") or {}
    value = params.get(name)
    return str(value) if value not in (None, "") else default


def request_origin(event: dict[str, Any]) -> str | None:
    return header(event, "origin") or None


def is_preflight(event: dict[str, Any]) -> bool:
    """REST APIs answer preflight in API Gateway, but Function URLs do not."""
    method = (event.get("requestContext", {}).get("http", {}) or {}).get("method") or event.get(
        "httpMethod"
    )
    return (method or "").upper() == "OPTIONS"


def error_response(exc: Exception, *, origin: str | None = None) -> dict[str, Any]:
    from .errors import AssistantError

    if isinstance(exc, AssistantError):
        if exc.status_code >= 500:
            log.error("request failed", extra={"event": "request.failed", "error_code": exc.code}, exc_info=True)
        else:
            log.info("request rejected", extra={"event": "request.rejected", "error_code": exc.code})
        return json_response(exc.status_code, exc.to_dict(), origin=origin)

    log.error("unhandled error", extra={"event": "request.crashed"}, exc_info=True)
    return json_response(
        500,
        {"error": "internal_error", "message": "The assistant hit an unexpected error."},
        origin=origin,
    )
