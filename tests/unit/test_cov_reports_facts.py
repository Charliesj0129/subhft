"""Coverage tests for fact extraction: out-of-session bars, zone merging, zero and infinite flow."""

from __future__ import annotations

from datetime import time

import pytest

from hft_platform.reports import facts
from hft_platform.reports.facts import (
    extract_chip_facts,
    extract_flow_facts,
    extract_time_segments,
)
from hft_platform.reports.models import Bar5m, FlowBar, LargeTrade, SessionData

PT = 10_000


def _flow(ts: str, up: int = 60, dn: int = 40, total: int | None = None, net: int = 0) -> FlowBar:
    return FlowBar(
        ts=ts,
        ticks=3,
        total_vol=up + dn if total is None else total,
        uptick_vol=up,
        downtick_vol=dn,
        flat_vol=0,
        ud_ratio=(up / dn) if dn else 1.0,
        net_flow=net,
    )


def _bar5(ts: str, high: int, low: int) -> Bar5m:
    return Bar5m(ts=ts, open=low, high=high, low=low, close=high, volume=10, ticks=2)


def _trade(ts: str, price: int, direction: str, volume: int = 10) -> LargeTrade:
    return LargeTrade(ts=ts, price=price, volume=volume, direction=direction)


def _session(
    *,
    session: str = "day",
    flow: list[FlowBar] | None = None,
    bars: list[Bar5m] | None = None,
    trades: list[LargeTrade] | None = None,
) -> SessionData:
    return SessionData(
        session=session,
        symbol="TXFD6",
        date="2026-03-27",
        open=200_000_000,
        high=201_000_000,
        low=199_000_000,
        close=200_500_000,
        volume=1_000,
        tick_count=500,
        bars_5m=bars or [],
        flow_5m=flow or [],
        large_trades=trades or [],
        spread_dist={},
        depth_imbalance=[],
    )


def test_segment_label_range_returns_range_for_known_name_and_blank_for_unknown() -> None:
    segments = [("opening", time(8, 45), time(9, 30)), ("closing", time(12, 0), time(13, 45))]

    assert facts._segment_label_range("opening", segments) == "08:45-09:30"
    assert facts._segment_label_range("closing", segments) == "12:00-13:45"
    assert facts._segment_label_range("midday", segments) == ""
    assert facts._segment_label_range("opening", []) == ""


def test_day_session_ignores_items_outside_every_segment() -> None:
    sd = _session(
        flow=[_flow("2026-03-27 09:00:00", up=60, dn=40), _flow("2026-03-27 14:30:00", up=150, dn=150)],
        bars=[
            _bar5("2026-03-27 09:00:00", 200_300_000, 199_900_000),
            _bar5("2026-03-27 14:30:00", 209_000_000, 190_000_000),
        ],
        trades=[_trade("2026-03-27 09:05:00", 200_000_000, "buy"), _trade("2026-03-27 14:30:00", 200_000_000, "sell")],
    )

    by_name = {seg.name: seg for seg in extract_time_segments(sd)}

    assert list(by_name) == ["pre_open", "opening", "midday", "closing"]
    opening = by_name["opening"]
    assert (opening.volume, opening.volume_pct) == (100, 100 / 400)
    assert (opening.large_buy_count, opening.large_sell_count) == (1, 0)
    assert (opening.high, opening.low) == (200_300_000, 199_900_000)
    assert opening.time_range == "08:45-09:30"
    for name in ("pre_open", "midday", "closing"):
        assert by_name[name].volume == 0
        assert by_name[name].large_buy_count == 0 and by_name[name].large_sell_count == 0
        assert (by_name[name].high, by_name[name].low) == (0, 0)


def test_night_session_buckets_wrap_and_drops_daytime_items() -> None:
    flow = [
        _flow("2026-03-27 15:10:00", up=60, dn=40),
        _flow("2026-03-27 20:00:00", up=40, dn=60),
        _flow("2026-03-28 03:30:00", up=90, dn=10),
        _flow("2026-03-28 12:00:00", up=500, dn=500),
    ]
    trades = [
        _trade("2026-03-27 15:10:00", 200_000_000, "buy"),
        _trade("2026-03-28 03:30:00", 200_000_000, "sell"),
        _trade("2026-03-28 12:00:00", 200_000_000, "sell"),
    ]
    bars = [
        _bar5("2026-03-27 20:00:00", 200_400_000, 199_800_000),
        _bar5("2026-03-28 12:00:00", 250_000_000, 150_000_000),
    ]

    by_name = {
        seg.name: seg for seg in extract_time_segments(_session(session="night", flow=flow, trades=trades, bars=bars))
    }

    assert list(by_name) == ["opening", "midday", "closing"]
    assert [by_name[n].volume for n in ("opening", "midday", "closing")] == [100, 100, 100]
    assert by_name["opening"].large_buy_count == 1
    assert by_name["closing"].large_sell_count == 1
    assert by_name["midday"].large_sell_count == 0
    assert (by_name["midday"].high, by_name["midday"].low) == (200_400_000, 199_800_000)
    assert by_name["closing"].dominant_side == "bull"
    assert by_name["midday"].dominant_side == "bear"
    assert by_name["opening"].time_range == "15:00-15:45"
    assert by_name["midday"].volume_pct == 100 / 1300


def _cluster_trades(center: int, buys: int, sells: int, ts: str, volume: int = 20) -> list[LargeTrade]:
    trades = [_trade(ts, center + i * 10_000, "buy", volume=volume) for i in range(buys)]
    trades += [_trade(ts, center + (buys + i) * 10_000, "sell", volume=volume) for i in range(sells)]
    return trades


def test_chip_facts_merge_multiple_zones_of_the_same_side_and_skip_neutral_clusters() -> None:
    neutral = [
        _trade("2026-03-27 12:00:00", 202_000_000, "buy", volume=20),
        _trade("2026-03-27 12:05:00", 202_010_000, "sell", volume=20),
        _trade("2026-03-27 12:10:00", 202_020_000, "unknown", volume=20),
    ]
    trades = (
        _cluster_trades(200_000_000, 3, 0, "2026-03-27 09:10:00", volume=30)
        + _cluster_trades(201_000_000, 3, 0, "2026-03-27 10:20:00")
        + _cluster_trades(198_000_000, 0, 3, "2026-03-27 11:00:00")
        + _cluster_trades(199_000_000, 0, 3, "2026-03-27 11:30:00")
        + neutral
    )

    chips = extract_chip_facts(_session(trades=trades))

    assert [c.dominant_side for c in chips.clusters] == ["sell", "sell", "buy", "buy", "neutral"]
    neutral_cluster = chips.clusters[-1]
    assert neutral_cluster.price_range == (202_000_000, 202_020_000)
    assert neutral_cluster.trade_count == 3
    assert neutral_cluster.time_range == "12:00-12:10"
    assert chips.buy_zone == (200_000_000, 201_020_000)
    assert chips.sell_zone == (198_000_000, 199_020_000)
    assert chips.total_buy_volume == 170
    assert chips.total_sell_volume == 140
    assert chips.net_ratio == 170 / 310


def test_chip_facts_skip_a_cluster_center_with_no_nearby_trades(monkeypatch: pytest.MonkeyPatch) -> None:
    trades = _cluster_trades(200_000_000, 3, 0, "2026-03-27 09:10:00")
    monkeypatch.setattr(
        facts, "find_large_trade_clusters", lambda t, price_tolerance: [(150_000_000, 99), (200_000_000, 60)]
    )

    chips = extract_chip_facts(_session(trades=trades))

    assert [c.price_center for c in chips.clusters] == [200_000_000]
    assert chips.buy_zone == (200_000_000, 200_020_000)
    assert chips.sell_zone is None


def test_flow_facts_with_zero_volume_bars_report_no_spikes_and_flat_drift() -> None:
    bars = [_flow(f"2026-03-27 09:{i * 5:02d}:00", up=0, dn=0, total=0) for i in range(4)]

    flow = extract_flow_facts(_session(flow=bars))

    assert flow.volume_spikes == []
    assert flow.session_ud == 1.0
    assert flow.eod_ud == 1.0
    assert flow.eod_drift == 0.0


@pytest.mark.parametrize(
    ("specs", "session_inf", "eod_inf"),
    [
        ([(10, 0)] * 8, True, True),
        ([(10, 5)] * 2 + [(10, 0)] * 6, False, True),
        ([(10, 0)] * 2 + [(0, 0)] * 6, True, False),
    ],
    ids=["both-infinite", "only-eod-infinite", "only-session-infinite"],
)
def test_flow_facts_infinite_ud_ratio_zeroes_the_drift(
    specs: list[tuple[int, int]], session_inf: bool, eod_inf: bool
) -> None:
    bars = [_flow(f"2026-03-27 09:{i * 5:02d}:00", up=up, dn=dn) for i, (up, dn) in enumerate(specs)]

    flow = extract_flow_facts(_session(flow=bars))

    assert (flow.session_ud == float("inf")) is session_inf
    assert (flow.eod_ud == float("inf")) is eod_inf
    assert flow.eod_drift == 0.0
