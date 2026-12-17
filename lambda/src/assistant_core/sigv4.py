"""Minimal SigV4-signed HTTP client.

The alternative was bundling ``opensearch-py`` + ``requests-aws4auth`` into the
deployment package, which pulls in ``requests``, ``urllib3`` and ``certifi``
and roughly triples cold-start time. Lambda already provides ``urllib3`` and
``botocore``, and botocore can sign any request, so we sign and send directly.

Works for both Amazon OpenSearch Service (service name ``es``) and OpenSearch
Serverless (``aoss``).
"""

from __future__ import annotations

import json
from typing import Any

import urllib3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.session import Session

from .errors import RetrievalError
from .log import get_logger

log = get_logger("assistant.sigv4")


class SignedHttpClient:
    """Tiny JSON-over-HTTP client that signs every request with SigV4."""

    def __init__(
        self,
        service: str,
        region: str,
        *,
        timeout_seconds: float = 15.0,
        connect_timeout_seconds: float = 5.0,
    ) -> None:
        self._service = service
        self._region = region
        self._timeout = urllib3.Timeout(connect=connect_timeout_seconds, read=timeout_seconds)
        self._http = urllib3.PoolManager(
            timeout=self._timeout,
            retries=False,
            maxsize=10,
            block=False,
        )
        self._session = Session()

    # ------------------------------------------------------------------
    def _sign(self, method: str, url: str, body: bytes | None, headers: dict[str, str]) -> Any:
        credentials = self._session.get_credentials()
        if credentials is None:
            raise RetrievalError("No AWS credentials available to sign the request")
        request = AWSRequest(method=method, url=url, data=body, headers=headers)
        SigV4Auth(credentials.get_frozen_credentials(), self._service, self._region).add_auth(request)
        return request.prepare()

    def request(
        self,
        method: str,
        url: str,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        ok_statuses: tuple[int, ...] = (200, 201),
    ) -> dict[str, Any]:
        payload: bytes | None = None
        request_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                payload = bytes(body)
            elif isinstance(body, str):
                payload = body.encode("utf-8")
            else:
                payload = json.dumps(body).encode("utf-8")
                request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)

        prepared = self._sign(method, url, payload, request_headers)

        try:
            response = self._http.request(
                method,
                prepared.url,
                body=prepared.body,
                headers=dict(prepared.headers),
                timeout=urllib3.Timeout(connect=5.0, read=timeout) if timeout else self._timeout,
                retries=False,
            )
        except Exception as exc:  # urllib3 raises a wide range of transport errors
            raise RetrievalError(f"Vector store unreachable: {exc}") from exc

        text = response.data.decode("utf-8", "replace") if response.data else ""

        if response.status not in ok_statuses:
            raise RetrievalError(
                f"Vector store returned HTTP {response.status}",
                details={"body": text[:500]},
            )

        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    # ------------------------------------------------------------------
    def get(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self.request("GET", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> bool:
        """Return True when the resource exists (200), False on 404."""
        try:
            self.request("HEAD", url, ok_statuses=(200,), **kwargs)
            return True
        except RetrievalError as exc:
            if "HTTP 404" in str(exc):
                return False
            raise

    def post(self, url: str, body: Any = None, **kwargs: Any) -> dict[str, Any]:
        return self.request("POST", url, body, **kwargs)

    def put(self, url: str, body: Any = None, **kwargs: Any) -> dict[str, Any]:
        return self.request("PUT", url, body, **kwargs)

    def delete(self, url: str, body: Any = None, **kwargs: Any) -> dict[str, Any]:
        return self.request("DELETE", url, body, ok_statuses=(200, 202, 404), **kwargs)
