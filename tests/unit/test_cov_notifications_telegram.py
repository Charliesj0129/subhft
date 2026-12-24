"""Coverage tests for notifications/telegram.py split, throttle and failure paths."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from hft_platform.notifications import telegram as tel_mod
from hft_platform.notifications.telegram import TelegramSender
from hft_platform.observability.metrics import MetricsRegistry


class RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    def __getattr__(self, level: str):
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record

    def names(self) -> list[str]:
        return [event for _, event, _ in self.events]


class SessionConstructionError(RuntimeError):
    pass


def _fake_aiohttp(session_factory):
    return SimpleNamespace(
        ClientSession=session_factory,
        ClientTimeout=lambda total: SimpleNamespace(total=total),
    )


def _sender(**overrides: object) -> TelegramSender:
    fields: dict[str, object] = {"bot_token": "test-token", "chat_id": "test-chat", "enabled": True}
    fields.update(overrides)
    return TelegramSender(**fields)


@pytest.fixture
def log(monkeypatch):
    recorder = RecordingLogger()
    monkeypatch.setattr(tel_mod, "logger", recorder)
    return recorder


def test_split_text_drops_trailing_newlines_left_after_the_last_cut():
    text = "a" * 4000 + "\n" * 200

    chunks = TelegramSender._split_text(text, 4096)

    assert chunks == ["a" * 4000 + "\n" * 95]


def test_split_text_without_newline_hard_splits_at_limit():
    chunks = TelegramSender._split_text("b" * 25, 10)

    assert chunks == ["b" * 10, "b" * 10, "b" * 5]


def test_split_text_prefers_last_newline_inside_limit():
    chunks = TelegramSender._split_text("aaa\nbbb\nccc", 8)

    assert chunks == ["aaa\nbbb", "ccc"]


@pytest.mark.asyncio
async def test_rate_limited_send_survives_metrics_registry_failure(monkeypatch, log):
    def broken_get():
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken_get))
    sender = _sender(rate_limit_seconds=1000.0)
    sender._last_send_ts = time.monotonic()

    sent = await sender.send("burst message")

    assert sent is False
    assert log.names() == ["telegram.rate_limited"]
    assert log.events[0][2]["critical"] is False
    assert sender._session is None


@pytest.mark.asyncio
async def test_session_construction_failure_returns_false_and_leaves_no_session(monkeypatch, log):
    constructed: list[int] = []

    def failing_session():
        constructed.append(1)
        raise SessionConstructionError("no connector")

    monkeypatch.setattr(tel_mod, "aiohttp", _fake_aiohttp(failing_session))
    sender = _sender()

    sent = await sender.send("hello")

    assert sent is False
    assert constructed == [1]
    assert sender._session is None
    assert log.names() == ["telegram.send_exception"]
    assert log.events[0][2]["exc_type"] == "SessionConstructionError"
    assert log.events[0][2]["exc"] == "no connector"


@pytest.mark.asyncio
async def test_critical_send_with_no_attempts_available_returns_false_without_posting(monkeypatch, log):
    constructed: list[int] = []

    def must_not_be_built():
        constructed.append(1)
        raise AssertionError("no HTTP attempt expected")

    monkeypatch.setattr(tel_mod, "aiohttp", _fake_aiohttp(must_not_be_built))
    monkeypatch.setattr(TelegramSender, "_MAX_CRITICAL_RETRIES", -1)
    sender = _sender()

    sent = await sender.send("page the operator", critical=True)

    assert sent is False
    assert constructed == []
    assert log.events == []
