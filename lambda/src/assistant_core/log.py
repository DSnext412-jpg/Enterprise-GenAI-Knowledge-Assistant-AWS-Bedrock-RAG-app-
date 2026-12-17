"""Structured JSON logging with per-request context.

Lambda already ships logs to CloudWatch, so the goal here is not transport but
*shape*: one JSON object per line with stable keys, which makes CloudWatch
Logs Insights queries and metric filters trivial.

Example Insights query::

    fields @timestamp, level, event, latency_ms, model_id, tier
    | filter event = "query.completed"
    | stats avg(latency_ms), sum(cost_usd) by tier
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from contextvars import ContextVar
from typing import Any

_request_id: ContextVar[str] = ContextVar("request_id", default="")
_user_id: ContextVar[str] = ContextVar("user_id", default="")
_conversation_id: ContextVar[str] = ContextVar("conversation_id", default="")

_RESERVED = {
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "module",
    "msecs",
    "message",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "thread",
    "threadName",
    "taskName",
}


def bind_request(request_id: str = "", user_id: str = "", conversation_id: str = "") -> None:
    """Attach identifiers to every log line emitted by this execution."""
    if request_id:
        _request_id.set(request_id)
    if user_id:
        _user_id.set(user_id)
    if conversation_id:
        _conversation_id.set(conversation_id)


def current_request_id() -> str:
    return _request_id.get()


def current_user_id() -> str:
    return _user_id.get()


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        rid = _request_id.get()
        if rid:
            payload["request_id"] = rid
        uid = _user_id.get()
        if uid:
            payload["user_id"] = uid
        cid = _conversation_id.get()
        if cid:
            payload["conversation_id"] = cid

        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str, ensure_ascii=False)


_configured = False


def get_logger(name: str = "assistant") -> logging.Logger:
    global _configured
    logger = logging.getLogger(name)
    if not _configured:
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
        root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
        # boto3/botocore are extremely chatty at DEBUG and drown out our events.
        logging.getLogger("botocore").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        _configured = True
    return logger
