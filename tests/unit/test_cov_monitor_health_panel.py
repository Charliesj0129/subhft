"""Metric parsing, Prometheus fetch, synchronous polling and panel rendering."""

from __future__ import annotations

import pytest

pytest.importorskip("rich")

from hft_platform.monitor import _health_panel as hp
from hft_platform.monitor._health_panel import HealthState, build_health_panel


@pytest.fixture(autouse=True)
def _fresh_poll_state(monkeypatch):
    monkeypatch.setattr(hp, "_poll_counter", 0)
    monkeypatch.setattr(hp, "_current_health", None)


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def read(self) -> bytes:
        return self._body.encode()


def _install_urlopen(monkeypatch, body: str) -> list[tuple[str, float]]:
    calls: list[tuple[str, float]] = []

    def fake_urlopen(url, timeout):
        calls.append((url, timeout))
        return _FakeResponse(body)

    monkeypatch.setattr(hp, "urlopen", fake_urlopen)
    return calls


_FULL_METRICS = "\n".join(
    [
        "# HELP stormguard_mode state",
        'stormguard_mode{strategy="system"} 2.0',
        "portfolio_total_pnl 150000.0",
        "portfolio_drawdown_pct -0.012",
        "wal_disk_available_mb 800.5",
        "reconciliation_discrepancy_count 3",
        "reconciliation_consecutive_failures 2",
        "circuit_breaker_state 1",
        "wal_disk_circuit_breaker_active 1",
        "reconciliation_last_success_ts 1700000000.5",
    ]
)


def test_get_cached_health_returns_last_polled_value(monkeypatch):
    assert hp.get_cached_health() is None
    marker = HealthState(pnl_total=1.0)
    monkeypatch.setattr(hp, "_current_health", marker)

    assert hp.get_cached_health() is marker


def test_poll_health_fetches_on_first_call_then_serves_cache_for_four_calls(monkeypatch):
    fetched: list[int] = []

    def fake_fetch(feed_total=0):
        fetched.append(feed_total)
        return HealthState(engine_reachable=True, pnl_total=float(len(fetched)))

    monkeypatch.setattr(hp, "_fetch_from_prometheus", fake_fetch)

    first = hp.poll_health(feed_live=3, feed_stale=1, feed_total=4)
    cached = [hp.poll_health(feed_live=9, feed_stale=9, feed_total=9) for _ in range(4)]
    sixth = hp.poll_health(feed_live=5, feed_stale=0, feed_total=5)

    assert first.pnl_total == 1.0
    assert (first.feed_live_count, first.feed_stale_count, first.feed_total_count) == (3, 1, 4)
    assert all(item is first for item in cached)
    assert (first.feed_live_count, first.feed_stale_count, first.feed_total_count) == (3, 1, 4)
    assert fetched == [4, 5]
    assert sixth is not first
    assert sixth.pnl_total == 2.0
    assert (sixth.feed_live_count, sixth.feed_stale_count, sixth.feed_total_count) == (5, 0, 5)
    assert hp.get_cached_health() is sixth


@pytest.mark.parametrize(
    ("lines", "name", "labels", "expected"),
    [
        (['sg{s="x"}'], "sg", 's="x"', None),
        (['sg{s="x"} '], "sg", 's="x"', None),
        (['sg{s="x"} nope', 'sg{s="x"} 4.5 1700'], "sg", 's="x"', 4.5),
        (["pnl "], "pnl", "", None),
        (["pnl bad", "pnl 7"], "pnl", "", 7.0),
        (["pnl_total 9", "pnl 8"], "pnl", "", 8.0),
        (['sg{s="y"} 1'], "sg", 's="x"', None),
    ],
)
def test_parse_metric_skips_unparseable_lines(lines, name, labels, expected):
    assert hp._parse_metric(lines, name, labels) == expected


@pytest.mark.parametrize(
    ("lines", "labels", "expected"),
    [
        (["orders_total 12", "orders 5"], "", 12.0),
        (["orders 5"], "", 5.0),
        (["other 1"], "", 0.0),
        (['orders_total{k="a"} 6', 'orders{k="a"} 1'], 'k="a"', 6.0),
        (['orders{k="a"} 1'], 'k="a"', 1.0),
        (['orders{k="b"} 1'], 'k="a"', 0.0),
    ],
)
def test_parse_counter_total_prefers_total_suffix_and_defaults_to_zero(lines, labels, expected):
    assert hp._parse_counter_total(lines, "orders", labels) == expected


def test_fetch_parses_every_metric_into_health_state(monkeypatch):
    calls = _install_urlopen(monkeypatch, _FULL_METRICS)

    state = hp._fetch_from_prometheus(host="metrics.invalid", port=1234, feed_total=6)

    assert calls == [("http://metrics.invalid:1234/metrics", 2.0)]
    assert state.engine_reachable is True
    assert state.last_fetch_ts > 0.0
    assert state.stormguard_state == 2
    assert state.pnl_total == 150000.0
    assert state.drawdown_pct == -0.012
    assert state.wal_disk_available_mb == 800.5
    assert state.recon_discrepancy_count == 3
    assert state.recon_consecutive_failures == 2
    assert state.circuit_breaker_state == 1
    assert state.wal_circuit_breaker == 1
    assert state.recon_last_success_ts == 1700000000.5
    assert state.feed_total_count == 6


def test_fetch_keeps_defaults_for_metrics_the_engine_does_not_export(monkeypatch):
    _install_urlopen(monkeypatch, "unrelated_metric 1\n")

    state = hp._fetch_from_prometheus(host="metrics.invalid", port=1)

    assert state.engine_reachable is True
    assert state.stormguard_state == -1
    assert state.pnl_total == 0.0
    assert state.wal_disk_available_mb == -1.0
    assert state.recon_last_success_ts == 0.0
    assert state.circuit_breaker_state == 0


def test_fetch_resolves_host_and_port_from_environment(monkeypatch):
    calls = _install_urlopen(monkeypatch, "")
    monkeypatch.setenv("HFT_HEALTH_HOST", "engine.invalid")
    monkeypatch.setenv("HFT_HEALTH_PORT", "9191")

    hp._fetch_from_prometheus()

    assert calls == [("http://engine.invalid:9191/metrics", 2.0)]


def test_fetch_defaults_to_localhost_9090(monkeypatch):
    calls = _install_urlopen(monkeypatch, "")
    monkeypatch.delenv("HFT_HEALTH_HOST", raising=False)
    monkeypatch.delenv("HFT_HEALTH_PORT", raising=False)

    hp._fetch_from_prometheus()

    assert calls == [("http://localhost:9090/metrics", 2.0)]


def _text(health: HealthState) -> str:
    return build_health_panel(health).renderable.plain


def _style_of(health: HealthState, fragment: str):
    text = build_health_panel(health).renderable
    for span in text.spans:
        if text.plain[span.start : span.end] == fragment:
            return span.style
    raise AssertionError(f"no styled fragment {fragment!r} in {text.plain!r}")


def _reachable(**fields) -> HealthState:
    return HealthState(engine_reachable=True, stormguard_state=0, **fields)


def test_unreachable_engine_panel_is_red_with_hint():
    panel = build_health_panel(HealthState())

    assert panel.border_style is hp._BRIGHT_RED
    assert "Engine: UNREACHABLE" in panel.renderable.plain
    assert "check HFT engine on port 9090" in panel.renderable.plain
    assert panel.height == 8


@pytest.mark.parametrize(
    ("state", "label", "border"),
    [
        (0, "[NORMAL]", hp._OK_BORDER),
        (1, "[WARM]", hp._WARN_BORDER),
        (2, "[STORM]", hp._STORM_BORDER),
        (3, "[HALT]", hp._HALT_BORDER),
        (-1, "[??]", hp._OK_BORDER),
        (9, "[??]", hp._OK_BORDER),
    ],
)
def test_stormguard_label_and_border(state, label, border):
    health = HealthState(engine_reachable=True, stormguard_state=state)

    panel = build_health_panel(health)

    assert f"StormGuard: {label}" in panel.renderable.plain
    assert panel.border_style is border
    assert ("HALTED!" in panel.renderable.plain) is (state == 3)


def test_pnl_and_drawdown_are_scaled_and_formatted():
    health = _reachable(pnl_total=12_500_000.0, drawdown_pct=-0.0123)

    text = _text(health)

    assert "PnL: +1,250 NTD" in text
    assert "DD: -1.2%" in text


@pytest.mark.parametrize(
    ("pnl_total", "style"),
    [(0.0, hp._GREEN), (40_000.0, hp._GREEN), (-40_000.0, hp._RED)],
)
def test_pnl_style_follows_sign(pnl_total, style):
    health = _reachable(pnl_total=pnl_total)
    fragment = f"  PnL: {pnl_total / 10000.0:+,.0f} NTD"

    assert _style_of(health, fragment) is style


@pytest.mark.parametrize(
    ("drawdown_pct", "style"),
    [(0.0, hp._GREEN), (-0.004, hp._GREEN), (-0.007, hp._YELLOW), (-0.02, hp._RED)],
)
def test_drawdown_style_thresholds(drawdown_pct, style):
    health = _reachable(drawdown_pct=drawdown_pct)
    fragment = f"  DD: {drawdown_pct * 100.0:+.1f}%"

    assert _style_of(health, fragment) is style


def test_position_exposure_and_feed_lines():
    health = _reachable(
        position_count=2,
        exposure_notional=3_450_000.0,
        feed_live_count=3,
        feed_total_count=4,
        feed_stale_count=1,
        feed_reconnects=7,
    )

    text = _text(health)

    assert "Pos: 2  Exp: 345 NTD" in text
    assert "Feed: 3/4  Stale: 1  Recon: 7" in text
    assert _style_of(health, " Feed: 3/4  Stale: 1  Recon: 7\n") is hp._YELLOW


def test_feed_line_is_green_without_stale_symbols():
    health = _reachable(feed_live_count=4, feed_total_count=4)

    assert _style_of(health, " Feed: 4/4  Stale: 0  Recon: 0\n") is hp._GREEN


@pytest.mark.parametrize(
    ("breaker", "orders", "state", "style"),
    [(0, "OK", "CLOSED", hp._GREEN), (1, "BLOCKED", "OPEN", hp._BRIGHT_RED), (2, "BLOCKED", "OPEN", hp._BRIGHT_RED)],
)
def test_order_gate_follows_circuit_breaker(breaker, orders, state, style):
    health = _reachable(circuit_breaker_state=breaker, order_rejects=5)
    fragment = f" Orders: {orders}  Rej: 5  CB: {state}\n"

    assert fragment in _text(health)
    assert _style_of(health, fragment) is style


@pytest.mark.parametrize(
    ("fields", "label", "style"),
    [
        ({"recon_consecutive_failures": 3, "recon_discrepancy_count": 9}, "FAIL(3)", hp._RED),
        ({"recon_discrepancy_count": 2}, "DRIFT 2", hp._YELLOW),
        ({}, "SYNCED", hp._GREEN),
    ],
)
def test_recon_status_priority(fields, label, style):
    health = _reachable(**fields)

    assert f" Recon: {label}\n" in _text(health)
    assert _style_of(health, f" Recon: {label}\n") is style


@pytest.mark.parametrize(
    ("disk_mb", "style"),
    [(1234.0, hp._GREEN), (500.0, hp._RED), (0.0, hp._RED)],
)
def test_disk_line_shows_available_space(disk_mb, style):
    health = _reachable(wal_disk_available_mb=disk_mb)
    fragment = f" Disk: {disk_mb:,.0f}MB"

    assert fragment in _text(health)
    assert _style_of(health, fragment) is style


def test_disk_line_is_omitted_when_unknown():
    assert "Disk:" not in _text(_reachable(wal_disk_available_mb=-1.0))


@pytest.mark.parametrize(("flag", "label", "style"), [(0, "OK", hp._GREEN), (1, "BLOCKED", hp._BRIGHT_RED)])
def test_wal_gate_follows_circuit_breaker_flag(flag, label, style):
    health = _reachable(wal_circuit_breaker=flag)

    assert _style_of(health, f"  WAL: {label}\n") is style
