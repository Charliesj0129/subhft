"""Residual coverage for hft_platform.backtest._elapse_loop."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.backtest._elapse_loop import run_elapse
from hft_platform.events import LOBStatsEvent


class _SlotEvent:
    __slots__ = ()


def _adapter(elapse_results: list[int]) -> MagicMock:
    adapter = MagicMock()
    adapter.elapse_ns = 10_000_000
    adapter.price_scale = 10_000
    adapter.dispatch_feature_events = False
    depth = MagicMock()
    depth.best_bid = 1.0
    depth.best_ask = 1.01
    adapter.hbt.elapse.side_effect = elapse_results
    adapter.hbt.depth.return_value = depth
    adapter.hbt.current_timestamp = 5_000_000_000
    adapter.hbt.close.return_value = "closed"
    return adapter


@pytest.mark.parametrize(
    "unattachable_event",
    [_SlotEvent(), int],
    ids=["slots_without_field_raises_attribute_error", "type_object_raises_type_error"],
)
def test_event_that_cannot_carry_trades_still_reaches_strategy(unattachable_event):
    adapter = _adapter([0, 1])
    adapter.hbt.last_trades.return_value = [("trade", 1)]

    with (
        patch("hft_platform.backtest._elapse_loop.build_lob_event", return_value=(unattachable_event, None)),
        patch("hft_platform.backtest._elapse_loop.process_fills") as fills,
        patch("hft_platform.backtest._elapse_loop.dispatch_strategy") as dispatch,
    ):
        result = run_elapse(adapter)

    assert result == "closed"
    dispatch.assert_called_once_with(adapter, unattachable_event, None)
    fills.assert_called_once_with(adapter, 5_000_000_000, 10_000, 10_100)
    adapter.hbt.clear_last_trades.assert_called_once_with(0)
    assert not hasattr(unattachable_event, "last_trades")


def test_trades_are_attached_to_real_lob_event_and_position_change_is_recorded():
    adapter = SimpleNamespace(
        elapse_ns=10_000_000,
        price_scale=10_000,
        symbol="TMFD6",
        feature_mode="stats_only",
        _lob_engine=None,
        _feature_engine=None,
        dispatch_feature_events=False,
        _risk_evaluator=None,
        _prev_position=0,
        _total_buy_fills=0,
        _total_sell_fills=0,
        positions={"TMFD6": 0},
        ctx=object(),
    )
    depth = SimpleNamespace(best_bid=1.0, best_ask=1.01, best_bid_qty=3, best_ask_qty=1)
    hbt = MagicMock()
    hbt.elapse.side_effect = [0, 1]
    hbt.depth.return_value = depth
    hbt.current_timestamp = 7_000
    hbt.last_trades.return_value = [("buy", 1.0, 2)]
    hbt.close.return_value = "closed"
    adapter.hbt = hbt
    adapter._reset_equity_buffers = MagicMock()
    adapter._maybe_record_equity_point = MagicMock()
    adapter._sync_positions = lambda: adapter.positions.__setitem__("TMFD6", 2)
    recorded = []
    adapter._record_fill = lambda *args: recorded.append(args)
    seen = []
    adapter.strategy = SimpleNamespace(
        handle_event=lambda ctx, event: seen.append(event) or [],
    )

    result = run_elapse(adapter)

    assert result == "closed"
    assert len(seen) == 1
    event = seen[0]
    assert isinstance(event, LOBStatsEvent)
    assert event.last_trades == [("buy", 1.0, 2)]
    assert (event.best_bid, event.best_ask, event.bid_depth, event.ask_depth) == (10_000, 10_100, 3, 1)
    assert recorded == [(7_000, 2, 2, 20_100)]
    assert adapter._total_buy_fills == 2
    assert adapter._total_sell_fills == 0
    adapter._maybe_record_equity_point.assert_called_once_with(7_000, 10_000, 10_100)
