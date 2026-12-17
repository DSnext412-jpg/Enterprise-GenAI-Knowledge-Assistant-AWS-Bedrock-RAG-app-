"""Domain errors.

Handlers translate these into HTTP responses; nothing below the handler layer
needs to know about status codes.
"""

from __future__ import annotations


class AssistantError(Exception):
    """Base class for every recoverable error in the assistant."""

    status_code = 500
    code = "internal_error"
    retryable = False

    def __init__(self, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        payload = {"error": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(AssistantError):
    status_code = 400
    code = "invalid_request"


class AuthenticationError(AssistantError):
    status_code = 401
    code = "unauthenticated"


class AuthorizationError(AssistantError):
    status_code = 403
    code = "forbidden"


class NotFoundError(AssistantError):
    status_code = 404
    code = "not_found"


class UnsupportedDocumentError(AssistantError):
    status_code = 415
    code = "unsupported_document"


class GuardrailBlocked(AssistantError):
    """Raised when input or output screening refuses the content."""

    status_code = 200  # A refusal is a successful, well-formed response.
    code = "blocked_by_guardrail"


class RetrievalError(AssistantError):
    status_code = 503
    code = "retrieval_unavailable"
    retryable = True


class ModelInvocationError(AssistantError):
    status_code = 502
    code = "model_invocation_failed"
    retryable = True


class RateLimitedError(AssistantError):
    status_code = 429
    code = "rate_limited"
    retryable = True
