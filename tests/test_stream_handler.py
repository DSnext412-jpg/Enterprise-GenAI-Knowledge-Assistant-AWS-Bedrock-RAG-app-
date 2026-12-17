"""Tests for the WebSocket streaming handler.

No socket is opened: the ``@connections`` client and the pipeline are replaced
with fakes, so these run offline and assert the frame protocol the browser
relies on.
"""

from __future__ import annotations

import json

import pytest

from assistant_core.auth import Principal
from assistant_core.errors import AuthenticationError
from handlers import stream_handler


class FakeManagement:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    def post_to_connection(self, *, ConnectionId: str, Data: bytes) -> None:  # noqa: N803
        self.frames.append(json.loads(Data.decode("utf-8")))


class FakePipeline:
    def __init__(self, frames: list[dict]) -> None:
        self.frames = frames
        self.calls: list[tuple] = []

    def stream(self, request, principal):
        self.calls.append((request, principal))
        yield from self.frames


def _event(route: str = "$default", body: dict | None = None) -> dict:
    return {
        "requestContext": {
            "routeKey": route,
            "connectionId": "conn-1",
            "domainName": "abc123.execute-api.us-east-1.amazonaws.com",
            "stage": "dev",
        },
        "body": json.dumps(body) if body is not None else None,
    }


@pytest.fixture()
def management(monkeypatch):
    fake = FakeManagement()
    monkeypatch.setattr(stream_handler, "_management_client", lambda event: fake)
    return fake


@pytest.fixture()
def principal(monkeypatch):
    user = Principal(user_id="sub-1", username="alice", groups=("employee",))
    monkeypatch.setattr(stream_handler, "principal_from_token", lambda token, region: user)
    return user


def test_connect_and_disconnect_are_accepted(management):
    assert stream_handler.handler(_event("$connect"), None) == {"statusCode": 200}
    assert stream_handler.handler(_event("$disconnect"), None) == {"statusCode": 200}
    assert management.frames == []


def test_missing_token_sends_error_frame(management, monkeypatch):
    def reject(token, region):
        raise AuthenticationError("Invalid or expired token")

    monkeypatch.setattr(stream_handler, "principal_from_token", reject)
    stream_handler.handler(_event(body={"action": "query", "query": "hello"}), None)

    assert len(management.frames) == 1
    frame = management.frames[0]
    assert frame["event"] == "error"
    assert frame["data"]["error"] == "unauthenticated"


def test_invalid_json_is_reported(management):
    event = _event()
    event["body"] = "{not json"
    stream_handler.handler(event, None)

    assert management.frames[0]["event"] == "error"
    assert management.frames[0]["data"]["error"] == "invalid_request"


def test_valid_query_streams_frames_in_order(management, principal, monkeypatch):
    frames = [
        {"event": "start", "data": {"request_id": "r1", "conversation_id": "c1"}},
        {"event": "delta", "data": {"text": "Retained for 90 days [1]."}},
        {"event": "done", "data": {"answer": "Retained for 90 days [1].", "citations": []}},
    ]
    pipeline = FakePipeline(frames)
    monkeypatch.setattr(stream_handler, "_pipeline", pipeline)

    stream_handler.handler(
        _event(body={"action": "query", "token": "access-token", "query": "How long are logs kept?"}),
        None,
    )

    assert [frame["event"] for frame in management.frames] == ["start", "delta", "done"]
    request, user = pipeline.calls[0]
    assert request.query == "How long are logs kept?"
    assert user.user_id == "sub-1"


def test_output_is_not_duplicated_when_client_disconnects(management, principal, monkeypatch):
    frames = [{"event": "delta", "data": {"text": str(i)}} for i in range(5)]

    class Gone(FakeManagement):
        def post_to_connection(self, *, ConnectionId: str, Data: bytes) -> None:  # noqa: N803
            super().post_to_connection(ConnectionId=ConnectionId, Data=Data)
            if len(self.frames) == 2:
                raise _gone()

    from botocore.exceptions import ClientError

    def _gone() -> ClientError:
        return ClientError({"Error": {"Code": "GoneException", "Message": "gone"}}, "PostToConnection")

    fake = Gone()
    monkeypatch.setattr(stream_handler, "_management_client", lambda event: fake)
    monkeypatch.setattr(stream_handler, "_pipeline", FakePipeline(frames))

    stream_handler.handler(_event(body={"token": "t", "query": "q"}), None)

    # The handler must stop writing once the connection is gone.
    assert len(fake.frames) == 2
