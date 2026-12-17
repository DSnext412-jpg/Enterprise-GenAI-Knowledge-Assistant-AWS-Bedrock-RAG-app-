#!/usr/bin/env python
"""End-to-end smoke test against a deployed stack.

Checks, in order:

1. ``GET /health`` (unauthenticated) returns 200.
2. Cognito sign-in with ``--username``/``--password`` yields an ID token.
3. ``POST /query`` returns a grounded answer with citations and usage.
4. ``POST /feedback`` accepts a rating for that request.

    python scripts/smoke_test.py \
        --api-url https://abc123.execute-api.us-east-1.amazonaws.com/dev/ \
        --user-pool-client-id 1abc... \
        --username admin@example.com --password '...'

Uses only the standard library plus boto3 for Cognito (which is already needed
by the rest of the project).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def http_json(url: str, *, method: str = "GET", body: dict | None = None, token: str = "") -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8") or "{}"
            return response.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw[:500]}
        return exc.code, payload


def sign_in(client_id: str, username: str, password: str, region: str) -> str:
    import boto3

    client = boto3.client("cognito-idp", region_name=region)
    response = client.initiate_auth(
        ClientId=client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )
    result = response.get("AuthenticationResult") or {}
    token = result.get("IdToken") or ""
    if not token:
        challenge = response.get("ChallengeName")
        raise RuntimeError(
            f"Sign-in requires an additional step ({challenge}). "
            "Set a permanent password in the Cognito console and retry."
        )
    return token


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-url", default=os.getenv("API_URL", ""))
    parser.add_argument("--user-pool-client-id", default=os.getenv("USER_POOL_CLIENT_ID", ""))
    parser.add_argument("--username", default=os.getenv("ASSISTANT_USERNAME", ""))
    parser.add_argument("--password", default=os.getenv("ASSISTANT_PASSWORD", ""))
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or "us-east-1")
    parser.add_argument("--query", default="How long are customer logs retained?")
    parser.add_argument("--token", default="", help="skip sign-in and use this ID token")
    args = parser.parse_args()

    if not args.api_url:
        print("--api-url is required (see the ApiUrl stack output)", file=sys.stderr)
        return 2
    base = args.api_url if args.api_url.endswith("/") else args.api_url + "/"

    failures = 0

    status, health = http_json(base + "health")
    print(f"[1/4] health -> {status}")
    if status != 200 or health.get("status") not in {"ok", "degraded"}:
        print(f"      unexpected body: {health}")
        failures += 1

    token = args.token
    if not token:
        if not (args.user_pool_client_id and args.username and args.password):
            print("      no credentials supplied; stopping after the health check")
            return 0 if failures == 0 else 1
        try:
            token = sign_in(args.user_pool_client_id, args.username, args.password, args.region)
            print("[2/4] sign-in -> ok")
        except Exception as exc:  # noqa: BLE001
            print(f"[2/4] sign-in -> FAILED: {exc}", file=sys.stderr)
            return 1
    else:
        print("[2/4] sign-in -> skipped (token supplied)")

    status, answer = http_json(base + "query", method="POST", body={"query": args.query}, token=token)
    print(f"[3/4] query -> {status}")
    if status != 200:
        print(f"      {answer}")
        return 1
    citations = answer.get("citations") or []
    usage = answer.get("usage") or {}
    print(f"      model={answer.get('model')} tier={answer.get('tier')} citations={len(citations)} "
          f"tokens={usage.get('total_tokens')} cost=${answer.get('cost_usd')} latency={answer.get('latency_ms')}ms")
    if not answer.get("answer"):
        print("      FAILED: empty answer")
        failures += 1
    if not answer.get("blocked") and not citations:
        print("      WARNING: answer has no citations (is the corpus indexed?)")

    request_id = answer.get("request_id", "")
    conversation_id = answer.get("conversation_id", "")
    if request_id:
        status, feedback = http_json(
            base + "feedback",
            method="POST",
            body={
                "request_id": request_id,
                "conversation_id": conversation_id,
                "rating": 5,
                "comment": "smoke test",
                "tags": ["smoke_test"],
            },
            token=token,
        )
        print(f"[4/4] feedback -> {status}")
        if status != 200:
            print(f"      {feedback}")
            failures += 1

    print("\nSmoke test passed." if failures == 0 else f"\nSmoke test finished with {failures} failure(s).")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
