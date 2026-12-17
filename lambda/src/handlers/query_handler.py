"""Synchronous query endpoint (``POST /query``).

The REST route is protected by the API Gateway Cognito authorizer. Streaming
lives in ``handlers/stream_handler.py`` because the managed Lambda Python
runtime cannot do Function URL response streaming; it uses a WebSocket API
instead.

The pipeline is created once per container and reused across warm invocations.
"""

from __future__ import annotations

from assistant_core.api_http import error_response, is_preflight, json_response, parse_body, request_origin
from assistant_core.auth import extract_principal
from assistant_core.config import get_settings
from assistant_core.pipeline import QueryPipeline, QueryRequest

_pipeline: QueryPipeline | None = None


def _get_pipeline() -> QueryPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = QueryPipeline()
    return _pipeline


def handler(event: dict, context) -> dict:
    """Synchronous query endpoint."""
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)

    try:
        settings = get_settings()
        principal = extract_principal(event, region=settings.region)
        request = QueryRequest.from_payload(parse_body(event))
        result = _get_pipeline().run(request, principal)
        return json_response(200, result.to_dict(), origin=origin)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc, origin=origin)
