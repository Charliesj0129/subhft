"""Trend labels, z-score styles, sparkline rendering and WHY line of the detail panel."""

from __future__ import annotations

import pytest

pytest.importorskip("rich")

from hft_platform.monitor import _detail_panel as dp
from hft_platform.monitor._types import AlphaState, MonitorConfig, SymbolState, WatchlistSymbol

NOW_NS = 10_000_000_000


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    monkeypatch.setattr(dp.timebase, "now_ns", lambda: NOW_NS)


def _config() -> MonitorConfig:
    ws = WatchlistSymbol(code="TMFC6", name="TMF", product_type="future", alpha_ids=("queue_imbalance",))
    return MonitorConfig(symbols=(ws,))


def _alpha(alpha_id: str, signal: float, z_score: float = 0.0, history: tuple[float, ...] = ()) -> AlphaState:
    astate = AlphaState(alpha_id=alpha_id, signal=signal, z_score=z_score)
    for value in history:
        astate.signal_sparkline_append(value)
    return astate


def _symbol(*alphas: AlphaState, **fields) -> SymbolState:
    ss = SymbolState(
        symbol=WatchlistSymbol(code="TMFC6", name="TMF", product_type="future", alpha_ids=("queue_imbalance",)),
        tick_count=1234,
        last_price=210.0,
        spread_bps=0.0,
        last_update_ns=6_000_000_000,
    )
    ss.alpha_states = {a.alpha_id: a for a in alphas}
    for key, value in fields.items():
        setattr(ss, key, value)
    return ss


def _text(ss: SymbolState) -> str:
    return dp.build_detail_panel(ss, _config(), {}).renderable.plain


@pytest.mark.parametrize(
    ("history", "label"),
    [
        ((0.1, 0.2, 0.3, 0.4), "trend: rising"),
        ((0.9, 0.5, 0.2, 0.1), "trend: falling"),
        ((0.1, 0.4, 0.2, 0.3), "trend: flat"),
        ((0.9, 0.1, 0.2, 0.3, 0.4), "trend: rising"),
    ],
)
def test_trend_label_uses_last_four_sparkline_values(history, label):
    text = _text(_symbol(_alpha("queue_imbalance", 0.4, 1.0, history)))

    assert label in text


def test_trend_label_is_omitted_with_fewer_than_four_points():
    text = _text(_symbol(_alpha("queue_imbalance", 0.4, 1.0, (0.1, 0.2, 0.3))))

    assert "trend:" not in text


def test_alpha_line_without_history_shows_signal_and_z_only():
    text = _text(_symbol(_alpha("queue_imbalance", 0.25, -1.5)))

    assert "QUEU: +0.250 [z=1.5σ]" in text
    assert "trend:" not in text


def test_disabled_and_nan_alphas_render_placeholders():
    disabled = AlphaState(alpha_id="queue_imbalance", signal=1.0, disabled=True)
    unknown = AlphaState(alpha_id="sqrt_ofi")

    text = _text(_symbol(disabled, unknown))

    assert "QUEU: OFF" in text
    assert "sOFI: --" in text


def test_why_line_counts_bullish_and_bearish_alphas():
    bullish = _text(_symbol(_alpha("a1", 1.0), _alpha("a2", 2.0), _alpha("a3", 0.0), composite=1.0))
    bearish = _text(_symbol(_alpha("a1", -1.0), _alpha("a2", -2.0), _alpha("a3", 1.0), composite=-1.0))
    mixed = _text(_symbol(_alpha("a1", -1.0), _alpha("a2", 2.0), composite=0.0))

    assert "WHY: 2/3 bullish" in bullish
    assert "WHY: 2/3 bearish" in bearish
    assert "WHY: 1/2 mixed" in mixed


def test_why_line_counts_zero_signal_alphas_as_neither_side():
    text = _text(_symbol(_alpha("a1", 0.0), composite=0.0))

    assert "WHY: 0/1 mixed" in text


def test_why_line_names_strongest_alpha_when_composite_has_a_driver():
    text = _text(
        _symbol(
            _alpha("sqrt_ofi", 1.0, 3.2),
            _alpha("queue_imbalance", 1.0, -1.0),
            composite=1.0,
            spread_bps=12.4,
        )
    )

    assert "Dominant: sOFI+QUE" in text
    assert "WHY: 2/2 bullish | sOFI strongest 3.2σ | spread 12bps" in text


def test_why_line_skips_strongest_when_every_aligned_alpha_has_zero_z():
    text = _text(_symbol(_alpha("queue_imbalance", 1.0, 0.0), composite=1.0))

    assert "Dominant: QUE" in text
    assert "WHY: 1/1 bullish\n" in text
    assert "strongest" not in text


def test_why_line_is_empty_without_alphas_or_spread():
    text = _text(_symbol(composite=0.0))

    assert "WHY: \n" in text
    assert "Dominant" not in text


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({}, "✓ LIVE"),
        ({"is_stale": True}, "STALE"),
        ({"is_closed": True}, "CLOSED"),
        ({"is_stale": True, "is_closed": True}, "STALE"),
    ],
)
def test_panel_title_reports_status_ticks_and_age(fields, status):
    panel = dp.build_detail_panel(_symbol(**fields), _config(), {})

    assert panel.title == f" TMFC6 TMF  {status}  1,234 ticks  last 4.0s ago "


def test_panel_title_reports_zero_age_before_first_update():
    panel = dp.build_detail_panel(_symbol(last_update_ns=0), _config(), {})

    assert "last 0.0s ago" in panel.title


@pytest.mark.parametrize(
    ("z", "style"),
    [
        (3.0, dp._BRIGHT_GREEN),
        (2.0, dp._BRIGHT_GREEN),
        (1.5, dp._GREEN),
        (1.0, dp._GREEN),
        (0.5, dp._WHITE),
        (0.0, dp._DIM),
        (-0.5, dp._WHITE),
        (-1.0, dp._RED),
        (-1.9, dp._RED),
        (-2.0, dp._BRIGHT_RED),
        (-4.0, dp._BRIGHT_RED),
    ],
)
def test_style_for_z(z, style):
    assert dp._style_for_z(z) is style


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], ""),
        ([5.0], "▄"),
        ([2.0, 2.0, 2.0], "▄▄▄"),
        ([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0], "▁▂▃▄▅▆▇█"),
        ([1.0, 3.0], "▁█"),
        ([3.0, 1.0], "█▁"),
    ],
)
def test_mini_sparkline(values, expected):
    assert dp._mini_sparkline(values) == expected
