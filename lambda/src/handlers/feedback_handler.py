"""User feedback: collection endpoint (all users) and summary (admin)."""

from __future__ import annotations

from assistant_core.api_http import error_response, is_preflight, json_response, parse_body, query_param, request_origin
from assistant_core.auth import extract_principal, require_admin
from assistant_core.config import get_settings
from assistant_core.errors import ValidationError
from assistant_core.log import bind_request, get_logger
from assistant_core.metrics import emit_feedback_metrics
from assistant_core.repository import EvaluationRepository, FeedbackRepository

log = get_logger("handlers.feedback")

_feedback: FeedbackRepository | None = None
_evaluations: EvaluationRepository | None = None


def _repos() -> tuple[FeedbackRepository, EvaluationRepository]:
    global _feedback, _evaluations
    if _feedback is None:
        settings = get_settings()
        _feedback = FeedbackRepository(settings)
        _evaluations = EvaluationRepository(settings)
    assert _evaluations is not None
    return _feedback, _evaluations


def _route(event: dict) -> str:
    return str(event.get("resource") or event.get("rawPath") or event.get("path") or "")


def handler(event: dict, context) -> dict:
    origin = request_origin(event)
    if is_preflight(event):
        return json_response(204, "", origin=origin)

    try:
        principal = extract_principal(event)
        bind_request(user_id=principal.user_id)
        feedback, evaluations = _repos()

        if _route(event).endswith("/summary"):
            require_admin(principal)
            days = int(query_param(event, "days", "7") or 7)
            return json_response(200, feedback.summary(days=max(1, min(days, 90))), origin=origin)

        body = parse_body(event)
        request_id = str(body.get("request_id") or "").strip()
        conversation_id = str(body.get("conversation_id") or "").strip()
        if not request_id:
            raise ValidationError("'request_id' is required")

        rating_raw = body.get("rating")
        helpful = body.get("helpful")
        try:
            if rating_raw is not None:
                rating = int(rating_raw)
            elif helpful is not None:
                rating = 5 if bool(helpful) else 1
            else:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValidationError("Provide 'rating' (1-5) or 'helpful' (boolean)") from exc

        if not 1 <= rating <= 5:
            raise ValidationError("'rating' must be between 1 and 5")

        tags = body.get("tags") if isinstance(body.get("tags"), list) else []
        record = feedback.record(
            request_id=request_id,
            conversation_id=conversation_id,
            rating=rating,
            user_id=principal.user_id,
            comment=str(body.get("comment") or ""),
            tags=[str(t)[:40] for t in tags][:10],
            model_id=str(body.get("model_id") or ""),
        )

        # Best-effort link back to the stored evaluation row.
        try:
            row = evaluations.get(request_id)
            if row:
                evaluations.record({**row, "feedback_rating": rating})
        except Exception:  # noqa: BLE001
            log.info("feedback link skipped", extra={"event": "feedback.link_failed"})

        emit_feedback_metrics(rating=rating)
        log.info("feedback recorded", extra={"event": "feedback.recorded", "rating": rating, "request_id": request_id})
        return json_response(201, {"feedback_id": record["feedback_id"], "request_id": request_id, "rating": rating}, origin=origin)

    except Exception as exc:  # noqa: BLE001
        return error_response(exc, origin=origin)
