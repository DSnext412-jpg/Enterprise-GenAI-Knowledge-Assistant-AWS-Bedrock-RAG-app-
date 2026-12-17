"""Caller identity and authorisation.

Two entry points exist:

* API Gateway REST routes use a Cognito user-pool authorizer, so the claims are
  already on the event and no network call is needed.
* The streaming Lambda Function URL is invoked with ``AuthType: NONE`` (Function
  URLs cannot attach a Cognito authorizer). The handler therefore validates the
  bearer token itself with ``cognito-idp:GetUser``, then reads group membership
  from the claims of the token that Cognito just confirmed was valid.

That avoids bundling a JWT/RSA verification library, which would be the only
reason this deployment package needed native dependencies.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field

import boto3

from .api_http import header
from .errors import AuthenticationError, AuthorizationError
from .log import get_logger

log = get_logger("assistant.auth")

_TOKEN_CACHE: dict[str, tuple["Principal", float]] = {}
_TOKEN_CACHE_TTL_SECONDS = 300
_TOKEN_CACHE_MAX = 200


@dataclass(frozen=True)
class Principal:
    user_id: str
    username: str
    groups: tuple[str, ...] = ()
    email: str = ""
    source: str = "cognito"

    @property
    def is_admin(self) -> bool:
        return "admin" in self.groups

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "groups": list(self.groups),
            "is_admin": self.is_admin,
        }


def _decode_claims(token: str) -> dict:
    """Decode (never verify) the JWT payload.

    Safe here because the token's validity is established by GetUser first; we
    only read claims from the token we just had validated.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:  # noqa: BLE001 - malformed token means no claims
        return {}


def _groups_from_claim(value: object) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(str(v) for v in value)
    if isinstance(value, str):
        cleaned = value.strip().strip("[]")
        return tuple(part.strip().strip('"') for part in cleaned.split(",") if part.strip())
    return ()


def _principal_from_claims(claims: dict, *, source: str) -> Principal:
    user_id = claims.get("sub") or claims.get("cognito:username") or claims.get("username") or ""
    if not user_id:
        raise AuthenticationError("Token is missing a subject claim")
    return Principal(
        user_id=str(user_id),
        username=str(claims.get("cognito:username") or claims.get("username") or user_id),
        groups=_groups_from_claim(claims.get("cognito:groups")),
        email=str(claims.get("email") or ""),
        source=source,
    )


def _verify_with_cognito(access_token: str, region: str) -> Principal:
    cached = _TOKEN_CACHE.get(access_token)
    now = time.time()
    if cached and cached[1] > now:
        return cached[0]

    client = boto3.client("cognito-idp", region_name=region)
    try:
        response = client.get_user(AccessToken=access_token)
    except Exception as exc:  # noqa: BLE001 - mapped to 401 below
        raise AuthenticationError("Your session is invalid or has expired") from exc

    attributes = {a["Name"]: a["Value"] for a in response.get("UserAttributes", [])}
    claims = _decode_claims(access_token)
    if not claims:
        claims = {"sub": response.get("Username", ""), "cognito:username": response.get("Username", "")}
    claims.setdefault("email", attributes.get("email", ""))

    principal = _principal_from_claims(claims, source="cognito-getuser")

    if len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX:
        _TOKEN_CACHE.clear()
    _TOKEN_CACHE[access_token] = (principal, now + _TOKEN_CACHE_TTL_SECONDS)
    return principal


def principal_from_token(token: str, region: str = "") -> Principal:
    """Validate a Cognito access token and return its principal.

    Used by the WebSocket streaming handler, which cannot rely on an API
    Gateway authorizer. ``_verify_with_cognito`` calls ``GetUser`` so the token
    must be valid for this user pool.
    """
    cleaned = token.strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    if not cleaned:
        raise AuthenticationError("Missing bearer token")
    return _verify_with_cognito(cleaned, region or _region())


def extract_principal(event: dict, *, region: str = "", allow_anonymous: bool = False) -> Principal:
    """Resolve the caller from any supported event shape."""
    request_context = event.get("requestContext") or {}
    authorizer = request_context.get("authorizer") or {}

    # REST API + Cognito user pool authorizer
    claims = authorizer.get("claims")
    if isinstance(claims, dict) and claims:
        return _principal_from_claims(claims, source="api-gateway")

    # HTTP API + JWT authorizer
    jwt_claims = (authorizer.get("jwt") or {}).get("claims")
    if isinstance(jwt_claims, dict) and jwt_claims:
        return _principal_from_claims(jwt_claims, source="http-api-jwt")

    # Bearer token supplied directly (streaming Function URL, local testing)
    authorization = header(event, "authorization")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return _verify_with_cognito(token, region or _region())

    if allow_anonymous:
        return Principal(user_id="anonymous", username="anonymous", groups=(), source="anonymous")

    raise AuthenticationError("Missing or unsupported authorization")


def _region() -> str:
    from .config import get_settings

    return get_settings().region


def require_admin(principal: Principal) -> None:
    if not principal.is_admin:
        raise AuthorizationError("This action requires membership of the 'admin' group")


def require_group(principal: Principal, group: str) -> None:
    if group not in principal.groups and not principal.is_admin:
        raise AuthorizationError(f"This action requires membership of the '{group}' group")
