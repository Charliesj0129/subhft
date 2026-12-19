"""Coverage tests for the OpenRouter client error, retry and session paths."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from hft_platform.reports import llm_client
from hft_platform.reports.llm_client import OpenRouterClient


class _FakeResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self) -> object:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakeSession:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, *, json: object, headers: dict[str, str], timeout: object = None) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _ok(content: object) -> _FakeResponse:
    return _FakeResponse(200, {"choices": [{"message": {"content": content}}]})


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    return recorded


def _client(**kwargs: object) -> OpenRouterClient:
    return OpenRouterClient(model="m", api_key="k", **kwargs)


@pytest.mark.asyncio
async def test_retryable_status_exhausts_retries_and_raises(sleeps: list[float]) -> None:
    session = _FakeSession([_FakeResponse(503, {}), _FakeResponse(503, {})])

    with pytest.raises(RuntimeError, match="retryable status 503"):
        await _client(max_retries=1).complete_json_from_session(session, "p")

    assert len(session.calls) == 2
    assert sleeps == [1]


@pytest.mark.asyncio
async def test_retry_backoff_doubles_each_attempt(sleeps: list[float]) -> None:
    session = _FakeSession([_FakeResponse(500, {}), _FakeResponse(502, {}), _FakeResponse(504, {})])

    with pytest.raises(RuntimeError, match="retryable status 504"):
        await _client(max_retries=2).complete_json_from_session(session, "p")

    assert len(session.calls) == 3
    assert sleeps == [1, 2]


@pytest.mark.asyncio
async def test_invalid_json_body_on_success_status_raises_with_cause() -> None:
    session = _FakeSession([_FakeResponse(200, ValueError("boom"))])

    with pytest.raises(RuntimeError, match="body was not valid JSON") as excinfo:
        await _client().complete_json_from_session(session, "p")

    assert isinstance(excinfo.value.__cause__, ValueError)
    assert len(session.calls) == 1


@pytest.mark.parametrize(
    "transient",
    [asyncio.TimeoutError(), ConnectionError("reset"), OSError("io"), aiohttp.ClientError("client")],
    ids=["timeout", "connection", "os", "aiohttp"],
)
@pytest.mark.asyncio
async def test_transient_errors_exhaust_retries_into_runtime_error(transient: Exception, sleeps: list[float]) -> None:
    session = _FakeSession([transient, transient])

    with pytest.raises(RuntimeError, match="transport failed after retries") as excinfo:
        await _client(max_retries=1).complete_json_from_session(session, "p")

    assert excinfo.value.__cause__ is transient
    assert len(session.calls) == 2
    assert sleeps == [1]


@pytest.mark.asyncio
async def test_unexpected_exception_is_wrapped_without_retry(sleeps: list[float]) -> None:
    boom = ValueError("unexpected")
    session = _FakeSession([boom])

    with pytest.raises(RuntimeError, match="failed before receiving a response") as excinfo:
        await _client(max_retries=3).complete_json_from_session(session, "p")

    assert excinfo.value.__cause__ is boom
    assert len(session.calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_non_object_response_body_is_rejected() -> None:
    session = _FakeSession([_FakeResponse(200, ["not", "an", "object"])])

    with pytest.raises(RuntimeError, match="body must be an object"):
        await _client().complete_json_from_session(session, "p")


@pytest.mark.asyncio
async def test_negative_max_retries_never_calls_the_session() -> None:
    session = _FakeSession([])

    with pytest.raises(RuntimeError, match="exhausted retries"):
        await _client(max_retries=-1).complete_json_from_session(session, "p")

    assert session.calls == []


@pytest.mark.asyncio
async def test_non_string_message_content_is_rejected() -> None:
    session = _FakeSession([_ok({"already": "decoded"})])

    with pytest.raises(RuntimeError, match="content must be a JSON string"):
        await _client().complete_json_from_session(session, "p")


@pytest.mark.parametrize("content", ["[1, 2]", '"text"', "3"])
@pytest.mark.asyncio
async def test_non_object_json_content_is_rejected(content: str) -> None:
    session = _FakeSession([_ok(content)])

    with pytest.raises(RuntimeError, match="must decode to a JSON object"):
        await _client().complete_json_from_session(session, "p")


@pytest.mark.asyncio
async def test_complete_json_requires_aiohttp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_client, "aiohttp", None)

    with pytest.raises(RuntimeError, match="aiohttp is required"):
        await _client().complete_json("p")


@pytest.mark.asyncio
async def test_complete_json_opens_a_session_and_returns_decoded_object(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[_FakeSession] = []
    closed: list[bool] = []

    class _SessionContext:
        def __init__(self) -> None:
            self.session = _FakeSession([_ok('{"answer": "yes"}')])

        async def __aenter__(self) -> _FakeSession:
            opened.append(self.session)
            return self.session

        async def __aexit__(self, exc_type, exc, tb) -> None:
            closed.append(True)

    monkeypatch.setattr(llm_client.aiohttp, "ClientSession", _SessionContext)

    result = await _client().complete_json("hello")

    assert result == {"answer": "yes"}
    assert closed == [True]
    assert opened[0].calls[0]["json"]["messages"] == [{"role": "user", "content": "hello"}]
