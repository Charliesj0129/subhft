"""Residual coverage for hft_platform.backtest.ch_data_source."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from hft_platform.backtest.ch_data_source import (
    BUY_EVENT,
    DEPTH_CLEAR_EVENT,
    DEPTH_EVENT,
    EV_TYPE_MASK,
    EXCH_EVENT,
    LOCAL_EVENT,
    SELL_EVENT,
    TRADE_EVENT,
    ChDataSource,
    DataValidationError,
    _event_dtype,
    assemble_day_events,
    build_bidask_events,
    validate_events,
)

_SCALE = 1_000_000


def _day_frame(trade_direction: int = 1) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "exch_ts": [100, 200],
            "local_ts": [101, 201],
            "event_type": ["BidAsk", "Tick"],
            "price": [0, 17_000_500_000],
            "volume": [0, 2],
            "trade_direction": [0, trade_direction],
            "bid_prices": [[17_000_000_000], None],
            "bid_volumes": [[5], None],
            "ask_prices": [[17_001_000_000], None],
            "ask_volumes": [[3], None],
        }
    )


def _events(items):
    return np.array(items, dtype=_event_dtype())


def _patched_client(frames_by_date: dict[str, pd.DataFrame]):
    client = MagicMock()
    client.query_df.side_effect = lambda query, parameters: frames_by_date[parameters["date"]]
    return patch("clickhouse_connect.get_client", return_value=client), client


def test_load_day_queries_clickhouse_and_returns_descaled_events():
    getter, client = _patched_client({"2026-03-19": _day_frame()})

    with getter as get_client:
        source = ChDataSource(ch_host="ch.test", ch_port=18123, ch_user="reader", ch_password="pw", price_scale=_SCALE)
        events = source.load_day("TMFD6", "2026-03-19")

    get_client.assert_called_once_with(host="ch.test", port=18123, username="reader", password="pw")
    query = client.query_df.call_args.args[0]
    assert "FROM hft.market_data" in query
    assert client.query_df.call_args.kwargs["parameters"] == {"instrument": "TMFD6", "date": "2026-03-19"}
    assert events.dtype == _event_dtype()
    assert [int(e) & EV_TYPE_MASK for e in events["ev"]] == [DEPTH_CLEAR_EVENT, DEPTH_EVENT, DEPTH_EVENT, TRADE_EVENT]
    assert events["px"].tolist() == [0.0, 17000.0, 17001.0, 17000.5]
    assert events["qty"].tolist() == [0.0, 5.0, 3.0, 2.0]
    assert events["exch_ts"].tolist() == [100, 100, 100, 200]
    assert events["local_ts"].tolist() == [101, 101, 101, 201]
    assert int(events["ev"][1]) & BUY_EVENT
    assert int(events["ev"][2]) & SELL_EVENT
    assert int(events["ev"][3]) & BUY_EVENT


def test_load_day_rejects_a_day_that_fails_post_load_validation():
    frame = _day_frame().iloc[:1]
    getter, _client = _patched_client({"2026-03-19": frame})

    with getter, pytest.raises(DataValidationError, match="TMFD6: no trade events"):
        ChDataSource().load_day("TMFD6", "2026-03-19")


def test_load_days_loads_each_date_in_order():
    getter, client = _patched_client(
        {"2026-03-18": _day_frame(trade_direction=-1), "2026-03-19": _day_frame(trade_direction=1)}
    )

    with getter as get_client:
        days = ChDataSource(price_scale=_SCALE).load_days("TMFD6", ["2026-03-19", "2026-03-18"])

    assert get_client.call_count == 2
    assert [call.kwargs["parameters"]["date"] for call in client.query_df.call_args_list] == [
        "2026-03-19",
        "2026-03-18",
    ]
    assert len(days) == 2
    assert int(days[0]["ev"][-1]) & BUY_EVENT
    assert int(days[1]["ev"][-1]) & SELL_EVENT


def test_load_days_with_no_dates_makes_no_query():
    getter, client = _patched_client({})

    with getter as get_client:
        assert ChDataSource().load_days("TMFD6", []) == []

    get_client.assert_not_called()
    client.query_df.assert_not_called()


def test_build_bidask_events_skips_empty_and_unpriced_levels_on_both_sides():
    events = build_bidask_events(
        exch_ts=10,
        local_ts=11,
        bid_prices=[17_000_000_000, 16_999_000_000, 0],
        bid_volumes=[0, 4, 9],
        ask_prices=[17_001_000_000, 0, 17_002_000_000, 17_003_000_000],
        ask_volumes=[0, 5, 6, -1],
        price_scale=_SCALE,
    )

    depth = events[(events["ev"] & EV_TYPE_MASK) == DEPTH_EVENT]
    assert len(events) == 3
    assert int(events["ev"][0]) == DEPTH_CLEAR_EVENT | EXCH_EVENT | LOCAL_EVENT
    assert depth["px"].tolist() == [16999.0, 17002.0]
    assert depth["qty"].tolist() == [4.0, 6.0]
    assert int(depth["ev"][0]) & BUY_EVENT
    assert int(depth["ev"][1]) & SELL_EVENT


def test_ticks_without_any_side_information_are_dropped():
    frame = _day_frame().drop(columns=["trade_direction"])

    events = assemble_day_events(frame, price_scale=_SCALE)

    assert [int(e) & EV_TYPE_MASK for e in events["ev"]] == [DEPTH_CLEAR_EVENT, DEPTH_EVENT, DEPTH_EVENT]


def test_no_convertible_rows_gives_an_empty_event_array():
    frame = pd.DataFrame(
        {
            "exch_ts": [100, 200, 300],
            "local_ts": [101, 201, 301],
            "event_type": ["Tick", "Tick", "Snapshot"],
            "price": [17_000_000_000, 17_001_000_000, 0],
            "volume": [1, 2, 0],
            "trade_direction": [0, 0, 1],
        }
    )

    events = assemble_day_events(frame, price_scale=_SCALE)

    assert len(events) == 0
    assert events.dtype == _event_dtype()


def test_rows_of_unknown_event_type_are_ignored_between_valid_rows():
    frame = pd.DataFrame(
        {
            "exch_ts": [100, 150, 200],
            "local_ts": [101, 151, 201],
            "event_type": ["BidAsk", "Heartbeat", "Tick"],
            "price": [0, 0, 17_000_500_000],
            "volume": [0, 0, 1],
            "side": [None, None, "Sell"],
            "bid_prices": [[17_000_000_000], None, None],
            "bid_volumes": [[5], None, None],
            "ask_prices": [[17_001_000_000], None, None],
            "ask_volumes": [[3], None, None],
        }
    )

    events = assemble_day_events(frame, price_scale=_SCALE)

    assert events["exch_ts"].tolist() == [100, 100, 100, 200]
    assert int(events["ev"][-1]) & SELL_EVENT
    assert not int(events["ev"][-1]) & BUY_EVENT


def test_zero_quantity_depth_event_removes_the_level_from_the_book():
    events = _events(
        [
            (DEPTH_CLEAR_EVENT | EXCH_EVENT, 1, 1, 0.0, 0.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | BUY_EVENT, 2, 2, 17000.0, 5.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | BUY_EVENT, 2, 2, 17005.0, 5.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | BUY_EVENT, 2, 2, 17005.0, 0.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | SELL_EVENT, 2, 2, 17001.0, 3.0, 0, 0, 0.0),
            (TRADE_EVENT | EXCH_EVENT | BUY_EVENT, 3, 3, 17001.0, 1.0, 0, 0, 0.0),
        ]
    )

    assert validate_events(events, instrument="TMFD6") is None


def test_book_without_removal_would_be_inverted():
    events = _events(
        [
            (DEPTH_CLEAR_EVENT | EXCH_EVENT, 1, 1, 0.0, 0.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | BUY_EVENT, 2, 2, 17005.0, 5.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | SELL_EVENT, 2, 2, 17001.0, 3.0, 0, 0, 0.0),
            (TRADE_EVENT | EXCH_EVENT | BUY_EVENT, 3, 3, 17001.0, 1.0, 0, 0, 0.0),
        ]
    )

    with pytest.raises(DataValidationError, match="inverted book at row 1"):
        validate_events(events, instrument="TMFD6")


def test_unpriced_and_unsided_depth_events_do_not_enter_the_book():
    events = _events(
        [
            (DEPTH_CLEAR_EVENT | EXCH_EVENT, 1, 1, 0.0, 0.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | BUY_EVENT, 2, 2, 17000.0, 5.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT | SELL_EVENT, 2, 2, 0.0, 3.0, 0, 0, 0.0),
            (DEPTH_EVENT | EXCH_EVENT, 2, 2, 16000.0, 3.0, 0, 0, 0.0),
            (TRADE_EVENT | EXCH_EVENT | BUY_EVENT, 3, 3, 17000.0, 1.0, 0, 0, 0.0),
        ]
    )

    assert validate_events(events, instrument="TMFD6") is None
