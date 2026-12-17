"""Token streaming over an API Gateway WebSocket API.

Why a WebSocket instead of a Function URL? Lambda response streaming
(``InvokeMode: RESPONSE_STREAM``) is only implemented by the **Node.js** managed
runtime. On Python it would fail at invoke time, so this project streams over a
WebSocket API, which the Python runtime supports fully.

Protocol (JSON frames, one object per message)::

    client -> server (first message)
    {"action": "query", "token": "<cognito access token>", "query": "..." }

    server -> client
    {"event": "start",   "data": {"request_id": "...", "conversation_id": "..."}}
    {"event": "meta",    "data": {"model": "...", "tier": "...", "citations": [...]}}
    {"event": "delta",   "data": {"text": "partial answer"}}
    {"event": "done",    "data": { ...same shape as POST /query... }}
    {"event": "error",   "data": {"error": "code", "message": "..."}}

The token travels in the message body (never in a URL, so it does not end up in
access logs) and is validated with ``cognito-idp:GetUser`` before any retrieval
or model call. ``$connect`` accepts the socket but trusts nothing until that
first frame arrives.
"""

from __future__ import annotations

import json

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from assistant_core.auth import principal_from_token
from assistant_core.config import get_settings
from assistant_core.errors import AssistantError
from assistant_core.log import bind_request, get_logger
from assistant_core.pipeline import QueryPipeline, QueryRequest

log = get_logger("handlers.stream")

_pipeline: QueryPipeline | None = None
_management = None


def _get_pipeline() -> QueryPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = QueryPipeline()
    return _pipeline


def _management_client(event: dict):
    """Client for the ``@connections`` API of this WebSocket stage."""
    global _management
    if _management is None:
        context = event.get("requestContext") or {}
        domain = context.get("domainName", "")
        stage = context.get("stage", "")
        _management = boto3.client(
            "apigatewaymanagementapi",
            endpoint_url=f"https://{domain}/{stage}",
        )
    return _management


def _send(client, connection_id: str, payload: dict) -> bool:
    """Post one frame. Returns False when the client has gone away."""
    try:
        client.post_to_connection(
            ConnectionId=connection_id,
            Data=json.dumps(payload, default=str).encode("utf-8"),
        )
        return True
    except ClientError as exc:
        code = str((exc.response or {}).get("Error", {}).get("Code", ""))
        if code in {"GoneException", "LimitExceededException"}:
            log.info("stream connection closed", extra={"event": "stream.disconnected", "code": code})
            return False
        log.warning("stream send failed", extra={"event": "stream.send_failed", "code": code})
        return False
    except BotoCoreError:
        log.warning("stream send failed", extra={"event": "stream.send_failed"}, exc_info=True)
        return False


def handler(event: dict, context) -> dict:
    """Entry point for every WebSocket route ($connect, $disconnect, $default)."""
    route = str((event.get("requestContext") or {}).get("routeKey", ""))
    if route in {"$connect", "$disconnect"}:
        # Nothing to authenticate or persist: identity comes with the first
        # query frame. Connections are closed by API Gateway on idle timeout.
        return {"statusCode": 200}
    return _handle_query(event)


def _handle_query(event: dict) -> dict:
    context = event.get("requestContext") or {}
    connection_id = str(context.get("connectionId", ""))
    if not connection_id:
        return {"statusCode": 400}

    client = _management_client(event)

    def send(payload: dict) -> bool:
        return _send(client, connection_id, payload)

    body: dict = {}
    raw = event.get("body")
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                body = parsed
        except json.JSONDecodeError:
            send({"event": "error", "data": {"error": "invalid_request", "message": "Message must be JSON."}})
            return {"statusCode": 200}

    try:
        settings = get_settings()
        principal = principal_from_token(str(body.get("token") or ""), settings.region)
        payload = {key: value for key, value in body.items() if key not in {"token", "action"}}
        request = QueryRequest.from_payload(payload)
    except AssistantError as exc:
        log.info("stream request rejected", extra={"event": "request.rejected", "error_code": exc.code})
        send({"event": "error", "data": exc.to_dict()})
        return {"statusCode": 200}
    except Exception:  # noqa: BLE001
        log.error("stream setup crashed", extra={"event": "stream.crashed"}, exc_info=True)
        send({"event": "error", "data": {"error": "internal_error", "message": "The assistant hit an unexpected error."}})
        return {"statusCode": 200}

    bind_request(user_id=principal.user_id)
    try:
        for frame in _get_pipeline().stream(request, principal):
            if not send(frame):
                break
    except AssistantError as exc:
        send({"event": "error", "data": exc.to_dict()})
    except Exception:  # noqa: BLE001
        log.error("stream crashed", extra={"event": "stream.crashed"}, exc_info=True)
        send({"event": "error", "data": {"error": "internal_error", "message": "The assistant hit an unexpected error."}})
    return {"statusCode": 200}
