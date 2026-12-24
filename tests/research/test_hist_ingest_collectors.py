"""Fubon series/option planning and the Shioaji market-closed tick plan, with fake SDKs and a fake ClickHouse."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from types import SimpleNamespace

import pytest

from research.data_pipeline.hist_ingest import __main__ as cli
from research.data_pipeline.hist_ingest import fubon_plan, fubon_source, shioaji_source
from research.data_pipeline.hist_ingest.fubon_source import FubonSeries
from research.data_pipeline.hist_ingest.model import (
    PRICE_SCALE,
    TAIPEI,
    fubon_last_available_day,
    futures_month_code,
    option_month_code,
)
from research.data_pipeline.hist_ingest.ratelimit import RateLimiter
from research.data_pipeline.hist_ingest.shioaji_budget import (
    Usage,
    UsageBudget,
    check_connections,
    closed_window_end,
    read_usage,
)
from research.data_pipeline.hist_ingest.store import HistStore

NS = 1_000_000_000
MB = 1024 * 1024
MON, TUE, WED, THU, FRI = (dt.date(2026, 12, d) for d in (14, 15, 16, 17, 18))


@pytest.fixture(autouse=True)
def isolate_writer_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_HIST_INGEST_LOCK_DIR", str(tmp_path / "locks"))


def taipei(day: dt.date, hh: int, mm: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=TAIPEI)


class FakeClient:
    """Keeps inserted rows and watermarks; answers the watermark, max(ingest_ts) and underlying-range queries."""

    def __init__(self, underlying=None):
        self.tables, self.marks, self.commands = {}, {}, []
        self.underlying = underlying

    def insert(self, table, data, column_names=None):
        self.tables.setdefault(table, []).extend(data)
        if table == "hft.hist_ingest_watermark":
            for row in data:
                self.marks[(row.source, row.product, row.kind, row.trading_day)] = row.status

    def command(self, sql, parameters=None, settings=None):
        self.commands.append(sql)

    def query(self, sql, parameters=None):
        p = parameters or {}
        if sql.startswith("SELECT max(ingest_ts)"):
            table = sql.split(" FROM ")[1].split()[0]
            seen = [r.ingest_ts for r in self.tables.get(table, []) if r.product == p.get("product")]
            return SimpleNamespace(result_rows=[(max(seen, default=0),)])
        if sql.startswith("SELECT min(low_scaled)"):
            return SimpleNamespace(result_rows=[self.underlying or (None, None)])
        keep = [(k[3], v) for k, v in self.marks.items() if k[:3] == (p["source"], p["product"], p["kind"])]
        return SimpleNamespace(result_rows=keep)

    def rows(self, table, product=None):
        return [r for r in self.tables.get(table, []) if product is None or r.product == product]


def fubon_candle(day, hhmm, close=17660.5, **over):
    c = {"date": f"{day}T{hhmm}:00.000+08:00", "open": 17660.0, "high": 17661.0, "low": 17659.5}
    return c | {"close": close, "volume": 5} | over


class FakeFubonRest:
    """``answer(params)`` decides each reply; every call's params are kept."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []
        self.historical = SimpleNamespace(candles=self.candles)

    def candles(self, **params):
        self.calls.append(params)
        reply = self.answer(params)
        if isinstance(reply, Exception):
            raise reply
        return reply


def fubon_src(answer, **kw):
    rest = FakeFubonRest(answer)
    return fubon_source.FubonSource(None, rest, limiter=RateLimiter(10**6, 1.0), sleep=lambda s: None, **kw), rest


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (taipei(FRI, 14, 10), THU),
        (taipei(FRI, 17, 59), THU),
        (taipei(FRI, 18, 0), FRI),
        (taipei(dt.date(2026, 12, 19), 10), FRI),
        (taipei(MON, 10), dt.date(2026, 12, 11)),
    ],
)
def test_fubon_today_counts_only_after_its_evening_publication(now, expected):
    assert fubon_last_available_day(now) == expected


def test_month_codes_follow_the_taifex_letters_for_futures_calls_and_puts():
    assert futures_month_code("TXF", "202612") == "TXFL6"
    assert futures_month_code("TXF", "1!") == ""
    assert option_month_code("TXO", "202612", 20000, call=True) == "TXO20000L6"
    assert option_month_code("TXO", "202601", 20000, call=False) == "TXO20000M6"
    assert option_month_code("TXO", "202612W1", 20000, call=True) == ""


def test_series_keys_keep_the_front_month_under_the_bare_product_and_are_unique_otherwise():
    assert FubonSeries("TXF").key == "TXF"
    assert FubonSeries("TXF", "2!").key == "TXF2!"
    option = FubonSeries("TXO", "202612", 20000, "PUT")
    assert option.key == "TXO202612P20000"
    assert option.params() == {"product": "TXO", "contractMonth": "202612", "strikePrice": 20000, "callPut": "PUT"}
    assert option.contract_code == "TXO20000X6"


class NotFoundError(Exception):
    status_code = 404


@pytest.mark.parametrize("reply", [{"statusCode": 404, "message": "Not Found"}, NotFoundError()])
def test_fubon_404_is_an_empty_window_not_a_failure(reply):
    src, _ = fubon_src(lambda p: reply)
    store = HistStore(FakeClient())
    stats = fubon_source.ingest_series(src, store, [(FubonSeries("TXO", "202612", 30000, "CALL"), THU, FRI)])
    assert set(store.client.marks.values()) == {"EMPTY"}
    assert stats["failed"] == 0


def test_null_price_candles_are_skipped_and_missing_extremes_come_from_open_and_close():
    resp = {
        "data": [
            fubon_candle(FRI, "09:00", close=None, open=None, high=None, low=None, volume=0),
            fubon_candle(FRI, "09:01", close=101, open=100, high=None, low=None),
        ]
    }
    _, rows = fubon_source.convert_candles(
        resp, product="TXO", ingest_ts=1, series=FubonSeries("TXO", "202612", 1, "CALL")
    )
    assert len(rows) == 1
    assert (rows[0].open_scaled, rows[0].high_scaled, rows[0].low_scaled, rows[0].close_scaled) == tuple(
        v * PRICE_SCALE for v in (100, 101, 100, 101)
    )
    assert (rows[0].product, rows[0].query_code, rows[0].contract_code) == ("TXO202612C1", "202612", "TXO1L6")


def test_front_month_rows_take_their_contract_code_from_the_candle_month():
    resp = {"data": [fubon_candle(FRI, "09:00", contractMonth="202612")]}
    code, rows = fubon_source.convert_candles(resp, product="TXF", ingest_ts=1)
    assert (code, rows[0].contract_code, rows[0].product) == ("TXFL6", "TXFL6", "TXF")


def test_spent_call_budget_leaves_the_window_pending_and_stops_the_run():
    src, rest = fubon_src(lambda p: {"data": [fubon_candle(FRI, "09:00")]}, max_calls=1)
    store = HistStore(FakeClient())
    jobs = [(FubonSeries("TXF"), THU, FRI), (FubonSeries("MXF"), THU, FRI)]
    stats = fubon_source.ingest_series(src, store, jobs)
    assert stats["budget_stop"] == 1
    assert len(rest.calls) == 1
    assert store.client.marks == {}
    assert store.client.rows("hft.hist_kbars") == []


def test_option_expiries_name_the_monthly_and_the_other_wednesdays_and_fridays():
    found = fubon_plan.option_expiries(
        dt.date(2026, 12, 1), dt.date(2026, 12, 31), ["monthly", "weekly_wed", "weekly_fri"]
    )
    december = {e.contract_month: e.expiry for e in found if e.contract_month.startswith("202612")}
    assert december["202612"] == dt.date(2026, 12, 16)
    assert december["202612W1"] == dt.date(2026, 12, 2)
    assert "202612W3" not in december
    assert december["202612W5"] == dt.date(2026, 12, 30)
    assert december["202612F1"] == dt.date(2026, 12, 4)
    assert [e.expiry for e in found] == sorted((e.expiry for e in found), reverse=True)


def test_strikes_cover_the_underlying_range_plus_margin_on_the_grid():
    assert fubon_plan.strikes_for(20030, 20170, step=100, margin=100) == [19900, 20000, 20100, 20200, 20300]
    assert fubon_plan.strikes_for(10, 5, step=100, margin=0) == []


def _plan(src, store, **over):
    opts = {
        "futures": [],
        "option_roots": ["TXO"],
        "underlying": "TXF",
        "option_kinds": ["monthly"],
        "option_since": dt.date(2026, 12, 1),
        "until": dt.date(2026, 12, 18),
        "strike_step": 100,
        "strike_margin": 0,
    }
    return fubon_plan.run_plan(src, store, **(opts | over))


def test_an_expired_absent_series_costs_one_probe_and_is_not_probed_again():
    src, rest = fubon_src(lambda p: {"statusCode": 404})
    store = HistStore(FakeClient(underlying=(20000 * PRICE_SCALE, 20100 * PRICE_SCALE)))
    stats = _plan(src, store)
    assert stats["expiries_absent"] >= 1
    assert all(c["timeframe"] == "D" for c in rest.calls)
    assert [c["contractMonth"] for c in rest.calls].count("202612") == 1
    _plan(src, store)
    assert [c["contractMonth"] for c in rest.calls].count("202612") == 1


def test_present_option_series_fetches_call_and_put_of_each_strike_in_both_sessions():
    src, rest = fubon_src(lambda p: {"data": [fubon_candle(FRI, "09:00", close=150)]})
    store = HistStore(FakeClient(underlying=(20000 * PRICE_SCALE, 20100 * PRICE_SCALE)))
    _plan(src, store, option_since=dt.date(2026, 12, 18))
    minute = [c for c in rest.calls if c["timeframe"] == "1" and c["contractMonth"] == "202612"]
    assert {(c["strikePrice"], c["callPut"], c["session"]) for c in minute} == {
        (k, side, session) for k in (20000, 20100) for side in ("CALL", "PUT") for session in ("regular", "afterhours")
    }
    assert {r.product for r in store.client.rows("hft.hist_kbars")} >= {"TXO202612C20000", "TXO202612P20100"}


def test_expiry_without_underlying_bars_is_skipped_without_broker_calls():
    src, rest = fubon_src(lambda p: pytest.fail("called the broker"))
    stats = _plan(src, HistStore(FakeClient(underlying=None)))
    assert rest.calls == []
    assert stats["expiries"] == 0


def test_usage_budget_keeps_a_share_of_the_real_limit_and_learns_each_calls_cost():
    budget = UsageBudget(reserve_bytes=100 * MB, reserve_fraction=0.3, safety=1.5, start_cost={"futures_day": 40 * MB})
    assert budget.reserve(Usage(400 * MB, 500 * MB, 2)) == 150 * MB
    assert budget.reserve(Usage(400 * MB, None, 2)) == 100 * MB
    assert budget.allows("futures_day", Usage(210 * MB, 500 * MB, 2))
    assert not budget.allows("futures_day", Usage(209 * MB, 500 * MB, 2))
    budget.record("futures_day", Usage(400 * MB, 500 * MB, 2), Usage(300 * MB, 500 * MB, 2))
    assert budget.expected_cost("futures_day") == 100 * MB
    assert not budget.allows("futures_day", Usage(290 * MB, 500 * MB, 2))


def test_usage_reply_reads_limit_and_connections():
    raw = SimpleNamespace(connections=3, bytes=1, limit_bytes=500 * MB, remaining_bytes=499 * MB)
    assert read_usage(raw) == Usage(499 * MB, 500 * MB, 3)
    assert check_connections(read_usage(raw), 4) is None
    assert "5 connections" in check_connections(Usage(1, 1, 5), 4)
    assert check_connections(Usage(1, 1, None), 4)


@pytest.mark.parametrize(
    ("now", "end"),
    [
        (taipei(MON, 5, 20), taipei(MON, 7, 50)),
        (taipei(MON, 5, 0), None),
        (taipei(MON, 7, 50), None),
        (taipei(MON, 10), None),
        (taipei(MON, 14), taipei(MON, 14, 50)),
        (taipei(MON, 15, 30), None),
        (taipei(dt.date(2026, 12, 19), 4), None),
        (taipei(dt.date(2026, 12, 19), 6), taipei(dt.date(2026, 12, 21), 7, 50)),
        (taipei(dt.date(2026, 12, 20), 23), taipei(dt.date(2026, 12, 21), 7, 50)),
    ],
)
def test_closed_window_covers_only_hours_with_no_session_open(now, end):
    assert closed_window_end(now) == end


def option(code, strike, right, delivery="2026/12/30"):
    return SimpleNamespace(code=code, strike_price=strike, option_right=right, delivery_date=delivery)


def test_option_selection_takes_the_nearest_strikes_of_the_nearest_expiries():
    listed = [option(f"TXO{k}{s}6", k, s, d) for k in range(19500, 20600, 100) for s in "LX" for d in ("2026/12/16",)]
    listed += [option(f"TXO{k}A7", k, "A", "2027/01/20") for k in (19900, 20000, 20100)]
    listed += [option("TXO20000K6", 20000, "K", "2026/11/18")]
    chosen = shioaji_source.select_option_contracts(
        listed, atm=20030, today=dt.date(2026, 12, 14), expiries=1, strikes_each_side=1
    )
    assert {c.strike_price for c in chosen} == {19900, 20000, 20100}
    assert len(chosen) == 6
    assert chosen[0].strike_price == 20000


class FakeShioaji:
    """usage() steps down by ``cost`` per tick call from ``remaining``; ticks() returns one tick per call."""

    def __init__(self, remaining=1000 * MB, limit=2048 * MB, cost=10 * MB, connections=2, reference=20030.0):
        self.left, self.limit, self.cost, self.connections = remaining, limit, cost, connections
        self.requested, self.closed = [], False
        fut = SimpleNamespace(target_code="TXFL6", reference=reference)
        options = [option(f"TXO{k}{s}6", k, s) for k in (19900, 20000, 20100) for s in "LX"]
        self.Contracts = SimpleNamespace(
            Futures={f"{p}R1": fut for p in ("TXF", "MXF", "TMF")}, Options={"TXO": options}
        )

    def usage(self):
        return SimpleNamespace(connections=self.connections, limit_bytes=self.limit, remaining_bytes=self.left)

    def ticks(self, contract, date, query_type=None):
        self.requested.append((getattr(contract, "code", None) or "R1", dt.date.fromisoformat(date)))
        self.left -= self.cost
        day = dt.date.fromisoformat(date)
        ts = int(dt.datetime.combine(day, dt.time(9), tzinfo=dt.UTC).timestamp()) * NS
        return SimpleNamespace(ts=[ts], close=[1.0], volume=[1], bid_price=[1.0], ask_price=[1.5], tick_type=[1])

    def logout(self):
        self.closed = True


def option_run(api, **over):
    src = shioaji_source.ShioajiSource(api, limiter=RateLimiter(10**6, 1.0))
    store = HistStore(FakeClient())
    opts = {
        "roots": ["TXO"],
        "underlying": "TXF",
        "until": FRI,
        "lookback_days": 2,
        "expiries": 1,
        "strikes_each_side": 0,
        "max_calls": 100,
        "budget": UsageBudget(reserve_bytes=100 * MB),
    }
    return shioaji_source.ingest_option_ticks(src, store, **(opts | over)), store


def test_option_ticks_run_newest_day_first_and_skip_days_already_done():
    api = FakeShioaji()
    stats, store = option_run(api)
    assert api.requested == [("TXO20000L6", FRI), ("TXO20000X6", FRI), ("TXO20000L6", THU), ("TXO20000X6", THU)]
    assert stats["done"] == 4
    stats2 = shioaji_source.ingest_option_ticks(
        shioaji_source.ShioajiSource(api, limiter=RateLimiter(10**6, 1.0)),
        store,
        roots=["TXO"],
        underlying="TXF",
        until=FRI,
        lookback_days=2,
        expiries=1,
        strikes_each_side=0,
        max_calls=100,
        budget=UsageBudget(reserve_bytes=100 * MB),
    )
    assert stats2["calls"] == 0


def test_learned_cost_stops_before_the_call_that_would_cross_the_reserve():
    api = FakeShioaji(remaining=125 * MB, cost=10 * MB)
    stats, store = option_run(api, budget=UsageBudget(reserve_bytes=100 * MB, safety=1.5))
    assert stats["calls"] == 2
    assert stats["PENDING_QUOTA"] == 1
    assert api.left == 105 * MB
    assert "PENDING_QUOTA" in store.client.marks.values()


def test_closing_window_stops_before_any_call():
    api = FakeShioaji()
    stats, _ = option_run(api, closed=lambda: False)
    assert (api.requested, stats["window_closed"]) == ([], 1)


def test_options_are_skipped_without_a_reference_price():
    api = FakeShioaji(reference=None)
    stats, _ = option_run(api)
    assert (api.requested, stats["option_skipped"]) == ([], 1)


def _cli(monkeypatch, api, now, argv=()):
    client = FakeClient()
    monkeypatch.setattr(cli.HistStore, "from_env", lambda dry_run=False: HistStore(client, dry_run=dry_run))
    src = shioaji_source.ShioajiSource(api, limiter=RateLimiter(10**6, 1.0))
    monkeypatch.setattr(cli.shioaji_source.ShioajiSource, "connect", lambda: src)
    monkeypatch.setattr(cli, "_now", lambda: now)
    code = cli.main(["ticks-plan", "--env-file", "/nonexistent", *argv], now=now)
    return code, client


def test_ticks_plan_refuses_while_the_market_is_open_before_connecting(monkeypatch):
    monkeypatch.setattr(cli.HistStore, "from_env", lambda dry_run=False: pytest.fail("connected to ClickHouse"))
    monkeypatch.setattr(cli.shioaji_source.ShioajiSource, "connect", lambda: pytest.fail("logged in"))
    assert cli.main(["ticks-plan", "--env-file", "/nonexistent"], now=taipei(FRI, 21)) == cli.EXIT_CLOSED_WINDOW


def test_ticks_plan_refuses_and_logs_out_when_the_account_has_too_many_connections(monkeypatch):
    api = FakeShioaji(connections=5)
    code, client = _cli(monkeypatch, api, taipei(dt.date(2026, 12, 19), 6))
    assert code == cli.EXIT_CONNECTIONS
    assert (api.requested, api.closed, client.tables) == ([], True, {})


def test_ticks_plan_collects_options_first_then_the_futures_backlog_in_one_session(monkeypatch):
    api = FakeShioaji()
    argv = ["--futures", "TXF:2026-12-17", "--option-strikes", "0", "--option-expiries", "1"]
    argv += ["--option-lookback-days", "1", "--futures-day-cost-mb", "1", "--option-day-cost-mb", "1"]
    code, client = _cli(monkeypatch, api, taipei(dt.date(2026, 12, 19), 6), argv)
    assert code == 0
    assert api.requested == [("TXO20000L6", FRI), ("TXO20000X6", FRI), ("R1", FRI), ("R1", THU)]
    assert api.closed


def test_ticks_plan_stops_at_the_reserve_and_keeps_the_rest_pending(monkeypatch):
    api = FakeShioaji(remaining=600 * MB, limit=2048 * MB, cost=10 * MB)
    argv = ["--futures", "TXF:2026-12-14", "--option-roots", "", "--futures-day-cost-mb", "1"]
    code, client = _cli(monkeypatch, api, taipei(MON, 14), argv)
    assert code == 0
    assert api.requested == []
    assert set(client.marks.values()) == {"PENDING_QUOTA"}


def test_fubon_kbars_at_1410_stops_at_the_previous_trading_day(monkeypatch):
    seen = Counter()
    monkeypatch.setattr(cli.HistStore, "from_env", lambda dry_run=False: HistStore(FakeClient()))
    monkeypatch.setattr(cli.fubon_source.FubonSource, "connect", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(cli, "_ingest", lambda args, src, store: seen.update({str(args.until): 1}) or {})
    assert cli.main(["kbars", "--env-file", "/nonexistent"], now=taipei(FRI, 14, 10)) == 0
    assert seen == {str(THU): 1}


def test_first_write_of_a_slice_skips_the_synchronous_delete_and_a_refetch_still_deletes():
    src, _ = fubon_src(lambda p: {"data": [fubon_candle(FRI, "09:00")]})
    store = HistStore(FakeClient())
    job = [(FubonSeries("TXO", "202612", 20000, "CALL"), THU, FRI)]
    fubon_source.ingest_series(src, store, job)
    assert store.client.commands == []
    assert len(store.client.rows("hft.hist_kbars")) == 2
    fubon_source.ingest_series(src, store, job, force=True)
    assert len(store.client.commands) == 1
    assert store.client.commands[0].startswith("ALTER TABLE hft.hist_kbars DELETE")


def test_a_candles_call_that_hangs_ends_the_run_with_the_window_left_pending():
    import threading

    release = threading.Event()

    def hang(params):
        release.wait(5)
        return {"data": [fubon_candle(FRI, "09:00")]}

    src, rest = fubon_src(hang, call_timeout_s=0.05)
    store = HistStore(FakeClient())
    jobs = [(FubonSeries("TXF"), THU, FRI), (FubonSeries("MXF"), THU, FRI)]
    try:
        stats = fubon_source.ingest_series(src, store, jobs)
    finally:
        release.set()
    assert stats["budget_stop"] == 1
    assert len(rest.calls) == 1
    assert store.client.marks == {}


def test_an_sdk_error_still_passes_through_the_timed_call():
    src, _ = fubon_src(lambda p: RuntimeError("boom"))
    with pytest.raises(fubon_source.SourceError, match="RuntimeError"):
        src.candles("TXF", "regular", THU, FRI)


def test_an_unexpired_series_that_answers_404_is_probed_again_on_the_next_run():
    src, rest = fubon_src(lambda p: {"statusCode": 404})
    store = HistStore(FakeClient(underlying=(20000 * PRICE_SCALE, 20100 * PRICE_SCALE)))
    opts = {"option_kinds": ["weekly_wed"], "option_since": dt.date(2026, 12, 21), "until": dt.date(2026, 12, 21)}
    _plan(src, store, **opts)
    first = [c["contractMonth"] for c in rest.calls]
    assert "202612W4" in first
    assert ("fubon", "TXO202612W4:probe", "kbars", dt.date(2026, 12, 23)) not in store.client.marks
    _plan(src, store, **opts)
    assert [c["contractMonth"] for c in rest.calls].count("202612W4") == 2
