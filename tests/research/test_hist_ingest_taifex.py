from __future__ import annotations

import datetime as dt
from collections import defaultdict
from types import SimpleNamespace

import pytest

from research.data_pipeline.hist_ingest import fubon_plan, fubon_source, taifex_daily
from research.data_pipeline.hist_ingest.model import NO_PRICE, PRICE_SCALE, SourceError, weekdays
from research.data_pipeline.hist_ingest.ratelimit import RateLimiter
from research.data_pipeline.hist_ingest.store import HistStore

HEADER = (
    "交易日期,契約,到期月份(週別),履約價,買賣權,開盤價,最高價,最低價,收盤價,成交量,結算價,未沖銷契約數,"
    "最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,漲跌價,漲跌%,"
)
SAMPLE = "\r\n".join(
    [
        HEADER,
        "2025/08/06,TXO,202508  ,23000.0000,買權,120,131,118,125.5,4012,126,8821,125,126,900,40,,一般,3,2.4%,",
        "2025/08/06,TXO,202508F2,23050.0000,賣權,-,-,-,-,0,88,0,85,92,-,-,,盤後,-,-,",
        "2025/08/06,TEO,202508  ,1200.0000,買權,1,1,1,1,1,1,1,1,1,1,1,,一般,-,-,",
    ]
)


@pytest.fixture(autouse=True)
def isolate_writer_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_HIST_INGEST_LOCK_DIR", str(tmp_path / "locks"))


def big5_post(text):
    sent = []

    def post(url, form):
        sent.append((url, form))
        return text.encode("cp950")

    return post, sent


def test_daily_rows_keep_every_series_scale_prices_and_mark_missing_values():
    post, sent = big5_post(SAMPLE)
    text = taifex_daily.fetch_month("TXO", dt.date(2025, 8, 1), dt.date(2025, 8, 31), post=post)
    rows = taifex_daily.parse_rows(text, root="TXO", ingest_ts=7)
    assert sent[0][1]["queryStartDate"] == "2025/08/01" and sent[0][1]["queryEndDate"] == "2025/08/31"
    assert len(rows) == 2
    monthly, weekly = rows
    assert (monthly.contract_month, monthly.strike_points, monthly.call_put, monthly.session) == (
        "202508",
        23000,
        "C",
        "day",
    )
    assert monthly.close_scaled == 125_500_000 and monthly.volume == 4012 and monthly.open_interest == 8821
    assert monthly.settle_scaled == 126 * PRICE_SCALE and monthly.best_ask_scaled == 126 * PRICE_SCALE
    assert (weekly.contract_month, weekly.strike_points, weekly.call_put, weekly.session) == (
        "202508F2",
        23050,
        "P",
        "night",
    )
    assert weekly.open_scaled == weekly.close_scaled == NO_PRICE and weekly.volume == 0
    assert weekly.settle_scaled == 88 * PRICE_SCALE


@pytest.mark.parametrize("reply", ["<html>系統忙碌中</html>", "日期,契約\r\n2025/08/06,TXO"])
def test_a_reply_without_the_expected_header_stores_nothing_and_counts_a_failure(reply):
    client = FakeClient()
    post, _ = big5_post(reply)
    stats = taifex_daily.ingest_months(
        HistStore(client),
        roots=["TXO"],
        since=dt.date(2025, 8, 1),
        until=dt.date(2025, 8, 31),
        today=dt.date(2026, 12, 24),
        post=post,
        sleep=lambda s: None,
    )
    assert stats["failed"] == 1 and stats["rows"] == 0
    assert "hft.hist_opt_daily" not in client.tables


def test_an_unknown_session_label_is_refused_rather_than_guessed():
    text = HEADER + "\r\n2025/08/06,TXO,202508  ,23000.0000,買權,1,1,1,1,1,1,1,1,1,1,1,,夜盤,-,-,"
    with pytest.raises(SourceError):
        taifex_daily.parse_rows(text, root="TXO", ingest_ts=1)


def test_months_already_stored_are_skipped_except_the_recent_ones_still_growing():
    client = FakeClient()
    client.present = {dt.date(2026, 10, 1), dt.date(2026, 11, 1), dt.date(2026, 12, 1)}
    todo = list(
        taifex_daily.pending_months(
            HistStore(client),
            "TXO",
            dt.date(2026, 9, 15),
            dt.date(2026, 12, 24),
            today=dt.date(2026, 12, 24),
            refresh_days=40,
            force=False,
        )
    )
    assert todo == [
        (dt.date(2026, 9, 15), dt.date(2026, 9, 30)),
        (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
        (dt.date(2026, 12, 1), dt.date(2026, 12, 24)),
    ]


class FakeClient:
    """Answers the listed-series, coverage, month-present, watermark and max(ingest_ts) queries."""

    def __init__(self, listed=()):
        self.tables, self.marks, self.commands = defaultdict(list), {}, []
        self.listed, self.present = list(listed), set()

    def insert(self, table, data, column_names=None):
        self.tables[table].extend(data)
        if table == "hft.hist_ingest_watermark":
            for row in data:
                self.marks[(row.source, row.product, row.kind, row.trading_day)] = row.status

    def command(self, sql, parameters=None, settings=None):
        self.commands.append(sql)

    def query(self, sql, parameters=None):
        p = parameters or {}
        if sql.startswith("SELECT max(ingest_ts)"):
            return SimpleNamespace(result_rows=[(0,)])
        if sql.startswith("SELECT DISTINCT toStartOfMonth"):
            return SimpleNamespace(result_rows=[(m,) for m in self.present])
        if sql.startswith("SELECT contract_month"):
            return SimpleNamespace(result_rows=list(self.listed))
        if sql.startswith("SELECT product, min(trading_day)"):
            spans = defaultdict(list)
            for (source, product, kind, day), status in self.marks.items():
                if source == p["source"] and kind == "kbars" and product.startswith(p["root"]):
                    spans[product].append((day, status))
            rows = [
                (k, min(d for d, _ in v), max(d for d, _ in v), sum(s in ("DONE", "EMPTY") for _, s in v), len(v))
                for k, v in spans.items()
            ]
            return SimpleNamespace(result_rows=rows)
        keep = [(k[3], v) for k, v in self.marks.items() if k[:3] == (p["source"], p["product"], p["kind"])]
        return SimpleNamespace(result_rows=keep)


AUG = dt.date(2025, 8, 4)
LISTED = [
    ("202508F2", 23050, "P", dt.date(2025, 8, 4), dt.date(2025, 8, 8)),
    ("202508", 23000, "C", dt.date(2025, 5, 22), dt.date(2025, 8, 20)),
    ("202509", 26000, "C", dt.date(2025, 6, 2), dt.date(2025, 8, 14)),
]


def test_listed_jobs_cover_friday_weeklies_50_point_and_far_strikes_over_their_traded_life():
    jobs = fubon_plan.listed_jobs(
        HistStore(FakeClient(LISTED)), root="TXO", since=dt.date(2017, 6, 1), until=dt.date(2026, 12, 23)
    )
    assert [(s.key, start, end) for s, start, end in jobs] == [
        ("TXO202508C23000", dt.date(2025, 5, 22), dt.date(2025, 8, 23)),
        ("TXO202509C26000", dt.date(2025, 6, 2), dt.date(2025, 8, 17)),
        ("TXO202508F2P23050", dt.date(2025, 8, 4), dt.date(2025, 8, 11)),
    ]
    assert jobs[2][0].params() == {
        "product": "TXO",
        "contractMonth": "202508F2",
        "strikePrice": 23050,
        "callPut": "PUT",
    }


def test_listed_jobs_skip_a_series_already_covered_without_a_gap_and_keep_one_with_a_gap():
    client = FakeClient(LISTED)
    for day in weekdays(dt.date(2025, 5, 22), dt.date(2025, 8, 29)):
        client.marks[("fubon", "TXO202508C23000", "kbars", day)] = "DONE"
    for day in weekdays(dt.date(2025, 6, 2), dt.date(2025, 8, 20)):
        client.marks[("fubon", "TXO202509C26000", "kbars", day)] = "FAILED" if day == AUG else "DONE"
    jobs = fubon_plan.listed_jobs(HistStore(client), root="TXO", since=dt.date(2017, 6, 1), until=dt.date(2026, 12, 23))
    assert [s.key for s, _, _ in jobs] == ["TXO202509C26000", "TXO202508F2P23050"]


def test_listed_jobs_honour_the_month_filter_and_clip_to_the_run_range():
    jobs = fubon_plan.listed_jobs(
        HistStore(FakeClient(LISTED)),
        root="TXO",
        since=dt.date(2025, 7, 1),
        until=dt.date(2025, 8, 19),
        months=["202508"],
    )
    assert [(s.key, start, end) for s, start, end in jobs] == [
        ("TXO202508C23000", dt.date(2025, 7, 1), dt.date(2025, 8, 19))
    ]
    assert fubon_plan.listed_calls(jobs) == 2


def fubon_src(answer):
    calls = []

    def candles(**params):
        calls.append(params)
        return answer(params)

    rest = SimpleNamespace(historical=SimpleNamespace(candles=candles))
    src = fubon_source.FubonSource(None, rest, limiter=RateLimiter(10**6, 1.0), sleep=lambda s: None)
    return src, calls


def candle(day, hhmm, close):
    stamp = f"{day}T{hhmm}:00.000+08:00"
    return {"date": stamp, "open": close, "high": close, "low": close, "close": close, "volume": 2}


def _listed_run(src, store):
    return fubon_plan.run_plan(
        src,
        store,
        futures=[],
        option_roots=["TXO"],
        underlying="TXF",
        option_kinds=["monthly"],
        option_since=dt.date(2017, 6, 1),
        until=dt.date(2026, 12, 23),
        strike_step=100,
        strike_margin=0,
        option_source="listed",
    )


def test_a_listed_run_fetches_both_sessions_of_each_traded_series_without_probes_and_resumes_cleanly():
    src, calls = fubon_src(lambda p: {"data": [candle(dt.date(2025, 8, 6), "09:00", 12.5)]})
    store = HistStore(FakeClient(LISTED[:1]))
    stats = _listed_run(src, store)
    assert stats["listed_jobs"] == 1
    assert all(c["timeframe"] == "1" for c in calls)
    assert {(c["contractMonth"], c["strikePrice"], c["callPut"], c["session"]) for c in calls} == {
        ("202508F2", 23050, "PUT", "regular"),
        ("202508F2", 23050, "PUT", "afterhours"),
    }
    bars = store.client.tables["hft.hist_kbars"]
    assert {b.product for b in bars} == {"TXO202508F2P23050"} and bars[0].close_scaled == 12_500_000
    before = len(calls)
    again = _listed_run(src, store)
    assert again["listed_jobs"] == 0 and len(calls) == before


def test_an_unknown_option_source_is_refused():
    src, _ = fubon_src(lambda p: pytest.fail("called the broker"))
    with pytest.raises(ValueError):
        fubon_plan.run_plan(
            src,
            HistStore(FakeClient()),
            futures=[],
            option_roots=["TXO"],
            underlying="TXF",
            option_kinds=["monthly"],
            option_since=dt.date(2017, 6, 1),
            until=dt.date(2026, 12, 23),
            strike_step=100,
            strike_margin=0,
            option_source="guess",
        )


def test_a_series_covered_up_to_the_friday_before_a_weekend_end_is_left_out():
    client = FakeClient([("202508W1", 23100, "C", dt.date(2025, 7, 28), dt.date(2025, 8, 6))])
    for day in weekdays(dt.date(2025, 7, 28), dt.date(2025, 8, 8)):
        client.marks[("fubon", "TXO202508W1C23100", "kbars", day)] = "DONE"
    jobs = fubon_plan.listed_jobs(HistStore(client), root="TXO", since=dt.date(2017, 6, 1), until=dt.date(2026, 12, 23))
    assert jobs == []
