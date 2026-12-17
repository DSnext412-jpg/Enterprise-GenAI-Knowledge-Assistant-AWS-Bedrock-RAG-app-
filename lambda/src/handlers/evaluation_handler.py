"""Evaluation handler: LLM-as-judge over stored requests (admin only)."""

from __future__ import annotations

from assistant_core.api_http import error_response, is_preflight, json_response, parse_body, request_origin
from assistant_core.auth import extract_principal, require_admin
from assistant_core.config import get_settings
from assistant_core.errors import ValidationError
from assistant_core.evaluation import Evaluator
from assistant_core.log import bind_request, get_logger
from assistant_core.repository import EvaluationRepository

log = get_logger("handlers.evaluation")

_evaluator: Evaluator | None = None
_repo: EvaluationRepository | None = None


def _get() -> tuple[Evaluator, EvaluationRepository]:
    global _evaluator, _repo
    if _evaluator is None:
        settings = get_settings()
        _repo = EvaluationRepository(settings)
        _evaluator = Evaluator(settings, evaluations=_repo)
    assert _repo is not None
    return _evaluator, _repo


def handler(event: dict, context) -> dict:
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)

    try:
        principal = extract_principal(event)
        require_admin(principal)
        bind_request(user_id=principal.user_id)

        evaluator, repo = _get()
        body = parse_body(event)
        action = str(body.get("action") or ("single" if body.get("request_id") else "pending")).lower()

        if action == "single":
            request_id = str(body.get("request_id") or "").strip()
            if not request_id:
                raise ValidationError("'request_id' is required for action 'single'")
            result = evaluator.evaluate_request(request_id)
            return json_response(200, result, origin=origin)

        if action == "pending":
            limit = int(body.get("limit") or 5)
            summary = evaluator.evaluate_pending(limit=max(1, min(limit, 25)))
            return json_response(200, {"action": "pending", **summary}, origin=origin)

        if action == "summary":
            days = int(body.get("days") or 7)
            return json_response(200, repo.summary(days=max(1, min(days, 90))), origin=origin)

        raise ValidationError("action must be one of: single, pending, summary")

    except Exception as exc:  # noqa: BLE001
        return error_response(exc, origin=origin)
