"""Coverage tests for ReportSender transports, retry-after parsing and photo failure handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.reports import distributor
from hft_platform.reports.distributor import ReportSender


class _RecordingLog:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str):
        def _record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return _record


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> _RecordingLog:
    recorder = _RecordingLog()
    monkeypatch.setattr(distributor, "logger", recorder)
    return recorder


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    return recorded


class _FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def text(self) -> str:
        return self._body


class _FakeSession:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> _FakeResponse:
        self.posts.append((url, kwargs))
        return _FakeResponse(202, "accepted")


class _FakeForm:
    def __init__(self) -> None:
        self.fields: list[tuple[str, object, dict[str, object]]] = []

    def add_field(self, name: str, value: object, **kwargs: object) -> None:
        self.fields.append((name, value, kwargs))


def _fake_aiohttp() -> tuple[SimpleNamespace, list[_FakeSession]]:
    created: list[_FakeSession] = []

    def _factory() -> _FakeSession:
        session = _FakeSession()
        created.append(session)
        return session

    return SimpleNamespace(ClientSession=_factory, FormData=_FakeForm), created


def _fake_requests(calls: list[tuple[str, dict[str, object]]]) -> SimpleNamespace:
    def _post(url: str, **kwargs: object) -> SimpleNamespace:
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=201, text="made")

    return SimpleNamespace(post=_post)


@pytest.mark.asyncio
async def test_do_post_uses_requests_with_json_payload_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(distributor, "_requests", _fake_requests(calls))

    result = await ReportSender("tok")._do_post("https://x/y", {"a": 1})

    assert result == (201, "made")
    assert calls == [("https://x/y", {"json": {"a": 1}, "timeout": 30})]


@pytest.mark.asyncio
async def test_do_post_falls_back_to_aiohttp_and_reuses_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, created = _fake_aiohttp()
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", fake)
    sender = ReportSender("tok")

    first = await sender._do_post("https://x/1", {"a": 1})
    second = await sender._do_post("https://x/2", {"b": 2})

    assert first == (202, "accepted") and second == (202, "accepted")
    assert len(created) == 1
    assert created[0].posts == [("https://x/1", {"json": {"a": 1}}), ("https://x/2", {"json": {"b": 2}})]


@pytest.mark.asyncio
async def test_do_post_without_any_http_library_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", None)

    with pytest.raises(RuntimeError, match="Neither requests nor aiohttp"):
        await ReportSender("tok")._do_post("https://x", {})


@pytest.mark.asyncio
async def test_multipart_post_uses_requests_with_form_and_files(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(distributor, "_requests", _fake_requests(calls))
    files = {"photo": ("chart.png", b"png", "image/png")}

    result = await ReportSender("tok")._do_multipart_post("https://x/p", {"chat_id": "1"}, files)

    assert result == (201, "made")
    assert calls == [("https://x/p", {"data": {"chat_id": "1"}, "files": files, "timeout": 30})]


@pytest.mark.asyncio
async def test_multipart_post_via_aiohttp_builds_a_form_with_fields_and_file(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, created = _fake_aiohttp()
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", fake)
    sender = ReportSender("tok")

    result = await sender._do_multipart_post(
        "https://x/p",
        {"chat_id": "1", "caption": "cap", "n": 7},
        {"photo": ("chart.png", b"png", "image/png")},
    )

    assert result == (202, "accepted")
    url, kwargs = created[0].posts[0]
    assert url == "https://x/p"
    assert kwargs["data"].fields == [
        ("chat_id", "1", {}),
        ("caption", "cap", {}),
        ("n", "7", {}),
        ("photo", b"png", {"filename": "chart.png", "content_type": "image/png"}),
    ]


@pytest.mark.parametrize(
    ("data", "files", "expected_names"),
    [({"chat_id": "1"}, {}, ["chat_id"]), ({}, {"f": ("a.png", b"x", "image/png")}, ["f"]), ({}, {}, [])],
    ids=["fields-only", "file-only", "empty"],
)
@pytest.mark.asyncio
async def test_multipart_post_via_aiohttp_handles_missing_parts(
    monkeypatch: pytest.MonkeyPatch, data: dict[str, str], files: dict[str, tuple], expected_names: list[str]
) -> None:
    fake, created = _fake_aiohttp()
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", fake)

    await ReportSender("tok")._do_multipart_post("https://x/p", data, files)

    assert [name for name, _, _ in created[0].posts[0][1]["data"].fields] == expected_names


@pytest.mark.asyncio
async def test_multipart_post_reuses_an_existing_aiohttp_session(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, created = _fake_aiohttp()
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", fake)
    sender = ReportSender("tok")

    await sender._do_multipart_post("https://x/1", {}, {})
    await sender._do_multipart_post("https://x/2", {}, {})

    assert len(created) == 1
    assert [url for url, _ in created[0].posts] == ["https://x/1", "https://x/2"]


@pytest.mark.asyncio
async def test_multipart_post_without_any_http_library_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(distributor, "_requests", None)
    monkeypatch.setattr(distributor, "aiohttp", None)

    with pytest.raises(RuntimeError, match="Neither requests nor aiohttp"):
        await ReportSender("tok")._do_multipart_post("https://x", {}, {})


def _install(sender: ReportSender, kind: str, responses: list[object]) -> list[tuple[object, ...]]:
    calls: list[tuple[object, ...]] = []

    async def _fake(*args: object) -> tuple[int, str]:
        calls.append(args)
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    setattr(sender, "_do_post" if kind == "send" else "_do_multipart_post", _fake)
    return calls


async def _invoke(sender: ReportSender, kind: str) -> bool:
    if kind == "send":
        return await sender.send("chat", "hi")
    return await sender.send_photo("chat", b"png", caption="cap")


@pytest.mark.parametrize("kind", ["send", "photo"])
@pytest.mark.parametrize(
    ("body", "expected_sleep"),
    [
        ('{"parameters": {"retry_after": 7}}', 7.0),
        ("not json at all", 5.0),
        ('{"ok": false}', 5.0),
        ('["a", "list"]', 5.0),
        ({"parameters": {"retry_after": 2}}, 2.0),
    ],
    ids=["valid", "invalid-json", "missing-key", "non-object", "already-decoded"],
)
@pytest.mark.asyncio
async def test_rate_limit_sleeps_retry_after_or_the_default_then_retries(
    kind: str, body: object, expected_sleep: float, sleeps: list[float], log: _RecordingLog
) -> None:
    sender = ReportSender("tok")
    calls = _install(sender, kind, [(429, body), (200, "ok")])

    assert await _invoke(sender, kind) is True

    assert sleeps == [expected_sleep]
    assert len(calls) == 2
    assert [event for level, event, _ in log.events if level == "warning"] == [
        "report_sender.rate_limited" if kind == "send" else "report_sender.photo_rate_limited"
    ]


@pytest.mark.parametrize(
    ("kind", "event", "exhausted"),
    [
        ("send", "report_sender.exception", "report_sender.max_retries_exceeded"),
        ("photo", "report_sender.photo_exception", "report_sender.photo_max_retries_exceeded"),
    ],
)
@pytest.mark.asyncio
async def test_exception_message_with_bot_url_is_replaced_by_the_exception_type(
    kind: str, event: str, exhausted: str, sleeps: list[float], log: _RecordingLog
) -> None:
    secret_url = "https://api.telegram.org/bot123456:SECRETTOKEN/send failed"
    sender = ReportSender("tok")
    calls = _install(sender, kind, [ConnectionError(secret_url)] * 3)

    assert await _invoke(sender, kind) is False

    assert len(calls) == 3
    assert sleeps == [1, 2, 4]
    assert "SECRETTOKEN" not in repr(log.events)
    exception_events = [fields for level, name, fields in log.events if name == event]
    assert [f["exc"] for f in exception_events] == ["ConnectionError"] * 3
    assert [f["attempt"] for f in exception_events] == [0, 1, 2]
    assert [f["backoff"] for f in exception_events] == [1, 2, 4]
    assert log.events[-1] == ("error", exhausted, {"chat_id": "chat"})


@pytest.mark.parametrize("kind", ["send", "photo"])
@pytest.mark.asyncio
async def test_exception_message_without_bot_url_is_logged_verbatim_then_retry_succeeds(
    kind: str, sleeps: list[float], log: _RecordingLog
) -> None:
    sender = ReportSender("tok")
    _install(sender, kind, [OSError("connection reset"), (200, "ok")])

    assert await _invoke(sender, kind) is True

    assert sleeps == [1]
    assert [f["exc"] for level, name, f in log.events if name.endswith("exception")] == ["connection reset"]
