"""Coverage tests for notifications/webhook.py non-2xx handling."""

from __future__ import annotations

import aiohttp
import pytest

from hft_platform.notifications import webhook as webhook_mod
from hft_platform.notifications.webhook import WebhookSender

URL = "https://hooks.example.com/services/" + "x" * 80


class RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    def __getattr__(self, level: str):
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class FakeSession:
    def __init__(self, status: int, posts: list[tuple[str, dict]]) -> None:
        self._status = status
        self._posts = posts

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self._posts.append((url, kwargs))
        return FakeResponse(self._status)


class Wire:
    def __init__(self) -> None:
        self.status = 200
        self.posts: list[tuple[str, dict]] = []


@pytest.fixture
def wire(monkeypatch):
    harness = Wire()
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: FakeSession(harness.status, harness.posts))
    return harness


@pytest.fixture
def log(monkeypatch):
    recorder = RecordingLogger()
    monkeypatch.setattr(webhook_mod, "logger", recorder)
    return recorder


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [199, 300, 404, 500, 503])
async def test_non_2xx_response_returns_false_and_logs_warning_with_status(wire, log, status):
    wire.status = status

    ok = await WebhookSender(URL).send("alert text")

    assert ok is False
    assert [(lvl, ev) for lvl, ev, _ in log.events] == [("warning", "webhook.non_2xx")]
    fields = log.events[0][2]
    assert fields["status"] == status
    assert fields["url"] == URL[:50]
    assert len(fields["url"]) == 50
    assert wire.posts[0][0] == URL
    assert wire.posts[0][1]["json"] == {"content": "alert text"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 204, 299])
async def test_2xx_response_returns_true_without_warning(wire, log, status):
    wire.status = status

    ok = await WebhookSender(URL).send("alert text")

    assert ok is True
    assert [(lvl, ev) for lvl, ev, _ in log.events] == [("debug", "webhook.sent")]


@pytest.mark.asyncio
async def test_empty_url_returns_false_without_posting(wire, log):
    ok = await WebhookSender("").send("alert text")

    assert ok is False
    assert wire.posts == []
    assert log.events == []
