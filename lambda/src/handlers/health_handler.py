"""Unauthenticated liveness endpoint. Exposes no sensitive configuration."""

from __future__ import annotations

import time

from assistant_core import __version__
from assistant_core.api_http import is_preflight, json_response, request_origin
from assistant_core.config import get_settings


def handler(event: dict, context) -> dict:
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)
    settings = get_settings()
    return json_response(
        200,
        {
            "status": "ok",
            "version": __version__,
            "stage": settings.stage,
            "timestamp": int(time.time()),
            "vector_backend": settings.vector_backend,
            "guardrail_enabled": settings.guardrail_enabled,
        },
        origin=origin,
    )
