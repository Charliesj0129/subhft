"""The credential scrubber's cheaper path must produce exactly the reference output.

``credential_scrubber`` runs on every structlog event and ``_scrub_value_str`` on every stdlib log record.
Its cost was dominated by a per-key scan over the sensitive-name set and by regexes run on text that cannot
match. The optimised version memoises the per-key verdict and skips a regex only when the text provably
cannot match it. These tests keep the ORIGINAL control flow as a reference oracle (built on the module's own
patterns, so a policy change moves both) and require identical output, byte for byte once rendered, on a
corpus of key and value shapes and on generated text.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import pytest
import structlog
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hft_platform.utils import logging as log_mod

_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk"
_TG = "123456789:AAFPabcdefghijklmnopqrstuvwxyz0123456789"
_NATIONAL_ID = "A123456789"


def _ref_scrub_value_str(v: str) -> str:
    if "eyJ" in v:
        v = log_mod._JWT_RE.sub(log_mod._JWT_MASK, v)
    if "earer" in v:
        v = log_mod._BEARER_RE.sub(r"\1***", v)
    if ":" in v:
        v = log_mod._TELEGRAM_BOT_TOKEN_RE.sub(log_mod._TELEGRAM_TOKEN_MASK, v)
    if ":" in v or "=" in v:
        v = log_mod._KV_SECRET_RE.sub(log_mod._mask_kv_value, v)
    return log_mod._NATIONAL_ID_RE.sub(log_mod._NATIONAL_ID_MASK, v)


def _ref_scrub_mapping(d: Any) -> Any:
    for key in list(d):
        if isinstance(key, str) and any(p in key.lower() for p in log_mod._SENSITIVE_PATTERNS):
            d[key] = log_mod._MASK
            continue
        v = d[key]
        if isinstance(v, str):
            d[key] = _ref_scrub_value_str(v)
        elif isinstance(v, BaseException):
            d[key] = _ref_scrub_value_str(repr(v))
        elif isinstance(v, dict):
            _ref_scrub_mapping(v)
        elif isinstance(v, list):
            d[key] = _ref_scrub_list(v)
    return d


def _ref_scrub_list(items: list[Any]) -> list[Any]:
    for i, elem in enumerate(items):
        if isinstance(elem, dict):
            _ref_scrub_mapping(elem)
        elif isinstance(elem, str):
            items[i] = _ref_scrub_value_str(elem)
        elif isinstance(elem, list):
            items[i] = _ref_scrub_list(elem)
    return items


_VALUE_CORPUS: list[str] = [
    "",
    " ",
    "Placing Order",
    "2330",
    "info",
    "2026-12-06T11:00:00.000000Z",
    "2026-12-06T11:00:00.123456+08:00",
    "order failed: timeout=3.0 attempts=2",
    "host=10.0.0.1:8080 status=ok",
    "max_tokens=5",
    "TokenExpiredError: session ended",
    "token=abc123",
    "token = abc123",
    "token: abc123",
    'token": "abc 123"',
    "TOKEN=abc123",
    "Token=abc123",
    "password=hunter2",
    "password: hunter2",
    "passwd=hunter2",
    "pwd=hunter2",
    'bad password="two words here"',
    "login failed password='single quoted'",
    '{"api_key": "k-1234", "other": 1}',
    "api-key=abc",
    "apikey: abc",
    "API_KEY=abc",
    "secret_key=abc",
    "private-key=abc",
    "secret=abc",
    "authorization: abc",
    "person_id=A123456789",
    "person-id: A123456789",
    "cookie=abc; theme=dark",
    "dsn=postgres://user:pw@host/db",
    "connect dsn: postgres://user:pw@host/db failed",
    "token=***TELEGRAM_TOKEN***",
    "token=***",
    "Bearer abcdef.ghijkl",
    "bearer xyz",
    "BEARER xyz",
    "Authorization: Bearer abc.def.ghi",
    "authorization: BEARER xyz",
    _JWT,
    f"error={_JWT}",
    f"token is {_JWT} ok",
    "eyJabc.def",
    _TG,
    f"token is {_TG} ok",
    f"https://api.telegram.org/bot{_TG}/getUpdates",
    f"HTTP Request: POST https://api.telegram.org/bot{_TG}/getUpdates 200",
    "12345678:" + "a" * 29,
    "12345678:" + "a" * 30,
    "1234567:" + "a" * 31,
    "123456789012:" + "a" * 30,
    "x" * 38 + ":",
    "1" * 8 + ":" + "b" * 30,
    _NATIONAL_ID,
    "a123456789",
    "A323456789",
    "A023456789",
    "A12345678",
    "A1234567890",
    "XA123456789",
    "A123456789X",
    "id A223456789 end",
    "client PYAPI/A123456789/1003 ok",
    "A1234567890A123456789",
    "ids: A123456789,B234567890;C123456789",
    "A1２３４５６７８９",
    "Ａ123456789",
    "TOKEN=abc",
    "ſecret=abc",
    "paſſword=abc",
    "TOKEN=abc",
    "toKen: abc",
    "İdsn=abc",
    "dſn=abc",
    "café token=abc",
    "下單失敗 password=abc",
    "下單失敗 A123456789",
    "line one\nline two token=abc\nline three",
    "tab\tseparated\tpassword=abc",
    "a" * 400,
    "x" * 100 + ":" + "y" * 100,
    "k=v;" * 60,
    "password=" + "p" * 300,
    "1" * 9,
    "1" * 10,
    "A" + "1" * 9,
    "A1" + "2" * 8,
]

_KEY_CORPUS: list[Any] = [
    "event",
    "timestamp",
    "level",
    "symbol",
    "price",
    "api_key",
    "API_KEY",
    "Telegram_Token",
    "bot_token",
    "ca_passwd",
    "Password",
    "x-secret",
    "SECRET_KEY",
    "credential",
    "credentials",
    "Authorization",
    "cert_path",
    "person_id",
    "PERSON_ID",
    "personid",
    "dsn",
    "DSN_URL",
    "private_key",
    "Cookie",
    "set-cookie",
    "pwd",
    "tokenizer",
    "max_tokens",
    "token_count",
    "",
    "kéy",
    "TKEN",
    1,
    2.5,
    None,
    (1, 2),
    b"password",
]

_PLAIN_VALUES: list[Any] = [None, True, 0, 7, -3, 12345678901, 2.5, b"password=abc", (1, "token=abc"), {1, 2}, object]


def _event_corpus() -> list[dict[Any, Any]]:
    events: list[dict[Any, Any]] = []
    for key in _KEY_CORPUS:
        for value in ("plain text", "token=abc", _JWT, _NATIONAL_ID, 5, None):
            events.append({"event": "x", key: value})
    for value in _VALUE_CORPUS:
        events.append({"event": value, "level": "info", "timestamp": "2026-12-06T11:00:00.000000Z"})
        events.append({"error": value, "symbol": "2330"})
        events.append({"nested": {"deep": {"msg": value, "password": value}}})
        events.append({"items": [value, [value, {"token": value, "msg": value}], {"msg": value}]})
    for value in _PLAIN_VALUES:
        events.append({"event": "plain", "value": value})
    events.append({"error": RuntimeError("login failed password=hunter2")})
    events.append({"error": ValueError(f"token {_TG}")})
    events.append({"error": KeyError("api_key")})
    events.append({"error": OSError(5, "boom token=abc")})
    events.append({"errors": [RuntimeError("password=abc"), "password=abc"]})
    events.append({"mixed": [1, "a", None, {"api_key": "k", "n": 1}, [["token=abc", 2]], 2.5]})
    events.append({1: "token=abc", (1, 2): {"password": "x", "n": "A123456789"}, None: [_JWT]})
    events.append({"a": {"b": {"c": {"d": {"e": {"token": "t", "msg": "password=abc"}}}}}})
    events.append({})
    events.append({"event": "x" * 5000 + " token=abc " + "y" * 5000})
    return events


def _render(event: Any) -> str:
    return structlog.processors.JSONRenderer(sort_keys=False, default=repr)(
        None, "info", {str(k): v for k, v in event.items()}
    )


@pytest.mark.parametrize("value", _VALUE_CORPUS)
def test_scrub_value_str_matches_the_reference_on_the_value_corpus(value):
    assert log_mod._scrub_value_str(value) == _ref_scrub_value_str(value)


def test_credential_scrubber_matches_the_reference_on_every_event_shape():
    corpus = _event_corpus()
    assert len(corpus) > 500

    for event in corpus:
        new = log_mod.credential_scrubber(None, "info", copy.deepcopy(event))
        ref = _ref_scrub_mapping(copy.deepcopy(event))

        assert repr(new) == repr(ref), event
        assert _render(new) == _render(ref), event


def test_credential_scrubber_output_is_stable_across_repeated_scrubs_of_the_same_keys():
    event = {"event": "login", "password": "p", "symbol": "2330", "msg": "token=abc " + _TG}
    first = log_mod.credential_scrubber(None, "info", copy.deepcopy(event))
    second = log_mod.credential_scrubber(None, "info", copy.deepcopy(event))
    third = log_mod.credential_scrubber(None, "info", copy.deepcopy(event))

    assert repr(first) == repr(second) == repr(third) == repr(_ref_scrub_mapping(copy.deepcopy(event)))
    assert first["password"] == log_mod._MASK


_FRAGMENTS = [
    "token",
    "TOKEN",
    "password",
    "passwd",
    "pwd",
    "secret",
    "api_key",
    "api-key",
    "apikey",
    "private_key",
    "authorization",
    "person_id",
    "cookie",
    "dsn",
    "Bearer ",
    "bearer ",
    "BEARER ",
    "eyJ",
    ".",
    "=",
    ":",
    ": ",
    " = ",
    '"',
    "'",
    ";",
    ",",
    ")",
    "}",
    "&",
    " ",
    "\n",
    "A123456789",
    "B223456789",
    "123456789:",
    "a" * 30,
    "0123456789",
    "AAFP",
    "***",
    "K",
    "ſ",
    "İ",
    "下單",
    "１",
    "x",
    "1",
    "2",
]

_texts = st.lists(st.one_of(st.sampled_from(_FRAGMENTS), st.text(max_size=6)), max_size=14).map("".join)


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(_texts)
def test_scrub_value_str_matches_the_reference_on_generated_text(text):
    assert log_mod._scrub_value_str(text) == _ref_scrub_value_str(text)


_keys = st.one_of(
    st.sampled_from([k for k in _KEY_CORPUS if isinstance(k, str)]),
    st.lists(st.sampled_from(_FRAGMENTS), max_size=3).map("".join),
    st.integers(),
)


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.dictionaries(_keys, st.one_of(_texts, st.integers(), st.none(), st.lists(_texts, max_size=3)), max_size=6))
def test_credential_scrubber_matches_the_reference_on_generated_events(event):
    new = log_mod.credential_scrubber(None, "info", copy.deepcopy(event))
    ref = _ref_scrub_mapping(copy.deepcopy(event))

    assert repr(new) == repr(ref)


@pytest.mark.parametrize(
    "secret_name",
    [
        "api_key",
        "api-key",
        "apikey",
        "secret_key",
        "secret-key",
        "private_key",
        "private-key",
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "authorization",
        "person_id",
        "person-id",
        "personid",
        "cookie",
        "dsn",
    ],
)
@pytest.mark.parametrize("style", ["lower", "upper", "title"])
def test_every_secret_name_in_the_kv_pattern_survives_the_screen(secret_name, style):
    name = {"lower": secret_name, "upper": secret_name.upper(), "title": secret_name.title()}[style]
    text = f"before {name}=hunter2 after"

    assert log_mod._KV_SECRET_RE.search(text) is not None
    assert log_mod._may_hold_kv_secret(text) is True
    assert log_mod._scrub_value_str(text) == _ref_scrub_value_str(text)
    assert "hunter2" not in log_mod._scrub_value_str(text)


def test_the_screen_stems_are_derived_from_the_kv_pattern_and_cover_each_alternative():
    alternatives = log_mod._SECRET_NAME.split("|")
    stems = log_mod._KV_NAME_STEMS

    assert len(stems) >= 8
    assert all(stem and stem == stem.lower() for stem in stems)
    for alternative in alternatives:
        assert any(alternative.lower().startswith(stem) for stem in stems), alternative


@pytest.mark.parametrize("text", ["TOKEN=abc", "ſecret=abc", "paſſword=abc", "dſn: abc"])
def test_non_ascii_secret_names_are_still_masked_because_the_screen_never_skips_them(text):
    scrubbed = log_mod._scrub_value_str(text)

    assert log_mod._may_hold_kv_secret(text) is True
    assert scrubbed == _ref_scrub_value_str(text)
    assert "abc" not in scrubbed


def test_a_plain_event_does_not_run_the_key_value_regex(monkeypatch):
    calls: list[str] = []

    class _Spy:
        def __init__(self, inner: re.Pattern[str]) -> None:
            self._inner = inner

        def sub(self, repl: Any, string: str) -> str:
            calls.append(string)
            return self._inner.sub(repl, string)

    monkeypatch.setattr(log_mod, "_KV_SECRET_RE", _Spy(log_mod._KV_SECRET_RE))
    event = {"event": "Placing Order", "symbol": "2330", "level": "info", "timestamp": "2026-12-06T11:00:00.000000Z"}

    out = log_mod.credential_scrubber(None, "info", dict(event))

    assert out == event
    assert calls == []


def test_a_value_that_can_hold_a_secret_still_reaches_the_key_value_regex(monkeypatch):
    calls: list[str] = []

    class _Spy:
        def __init__(self, inner: re.Pattern[str]) -> None:
            self._inner = inner

        def sub(self, repl: Any, string: str) -> str:
            calls.append(string)
            return self._inner.sub(repl, string)

    monkeypatch.setattr(log_mod, "_KV_SECRET_RE", _Spy(log_mod._KV_SECRET_RE))

    out = log_mod._scrub_value_str("retry token=abc")

    assert calls == ["retry token=abc"]
    assert out == "retry token=***REDACTED***"


def test_a_repeated_key_is_classified_once(monkeypatch):
    log_mod._KEY_VERDICTS.clear()
    classified: list[str] = []
    real = log_mod._classify_key

    def counting(key: str, verdicts: dict[str, bool]) -> bool:
        classified.append(key)
        return real(key, verdicts)

    monkeypatch.setattr(log_mod, "_classify_key", counting)

    for _ in range(5):
        log_mod.credential_scrubber(None, "info", {"event": "x", "symbol": "2330", "password": "p"})

    assert sorted(classified) == ["event", "password", "symbol"]


def test_the_key_verdict_memo_follows_a_replaced_sensitive_pattern_set(monkeypatch):
    assert log_mod.credential_scrubber(None, "info", {"widget": "w"}) == {"widget": "w"}

    monkeypatch.setattr(log_mod, "_SENSITIVE_PATTERNS", frozenset({"widget"}))

    assert log_mod.credential_scrubber(None, "info", {"widget": "w"}) == {"widget": log_mod._MASK}
    monkeypatch.undo()
    assert log_mod.credential_scrubber(None, "info", {"widget": "w"}) == {"widget": "w"}


def test_the_key_verdict_memo_is_bounded_and_still_correct_past_its_cap():
    log_mod._KEY_VERDICTS.clear()
    total = log_mod._KEY_VERDICT_CAP + 50
    event = {f"field_{i}": "v" for i in range(total)}
    event["x_password"] = "p"
    event["field_token_9"] = "t"

    out = log_mod.credential_scrubber(None, "info", event)

    assert len(log_mod._KEY_VERDICTS) <= log_mod._KEY_VERDICT_CAP
    assert out["x_password"] == log_mod._MASK
    assert out["field_token_9"] == log_mod._MASK
    assert out["field_0"] == "v"
    assert out[f"field_{total - 1}"] == "v"


def test_the_stdlib_record_path_scrubs_exactly_like_the_reference():
    for value in _VALUE_CORPUS:
        assert log_mod._scrub_value_str(value) == _ref_scrub_value_str(value)
    assert json.dumps(log_mod._scrub_value_str(f"x {_TG} y"), ensure_ascii=False) == json.dumps(
        _ref_scrub_value_str(f"x {_TG} y"), ensure_ascii=False
    )
