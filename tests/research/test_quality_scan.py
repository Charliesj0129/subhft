"""The one-scan audit answers every query as the audit's own SQL would, and reads each day once.

ClickHouse is replaced by two plain-Python evaluations of the same rows: one per original query, one of the
per-minute table. ``scripts/roadmap/t3_clickhouse_bench.py`` compares the real SQL of both on a server.
"""

from __future__ import annotations

import datetime as dt
import json
import random
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

import research.data_pipeline as pipeline
from research.data_pipeline import quality
from research.data_pipeline.quality_scan import GAP_BY_SERIES_QUERY, MINUTE_QUERY, SingleScanClient

SECOND = 1_000_000_000
TAIPEI = 8 * 3600
DAYS = ("2026-10-01", "2026-10-02", "2026-10-03")
START = int(dt.datetime(2026, 9, 30, 16, tzinfo=dt.UTC).timestamp()) * SECOND
POINT = 1_000_000
Raw = dict[str, Any]


def _row(rng: random.Random, ingest: int) -> Raw:
    kind = rng.choices(["BidAsk", "Tick", "Snapshot"], [70, 25, 5])[0]
    symbol = rng.choice(["TXFJ6", "TMFJ6", "MXFJ6", "EXFJ6", "2330", "TXO22000J6", "TXO23000V6", "TXO1ABCDJ6", "TXO2"])
    exch = ingest - rng.choice([0, 0, 3_000_000, 90 * SECOND, -2 * SECOND, 5 * 3600 * SECOND])
    if rng.random() < 0.02:
        exch = rng.choice([0, -5, 1])
    quoted = kind != "Tick" and rng.random() < 0.95
    depth = [rng.randrange(1, 6) if quoted else 0 for _ in range(4)]
    if rng.random() < 0.9:
        depth = [depth[0]] * 4
    return {
        "symbol": symbol,
        "type": kind,
        "exch_ts": exch,
        "ingest_ts": ingest,
        "seq_no": rng.randrange(3),
        "price_scaled": rng.choice([0, -1, 5]) * POINT,
        "volume": rng.randrange(3),
        "bids_price": [rng.choice([-1, 0, 1, 2, 3])] * depth[0],
        "asks_price": [rng.choice([0, 1, 2, 3])] * depth[1],
        "bids_vol": [1] * depth[2],
        "asks_vol": [1] * depth[3],
        "trade_direction": rng.choice([-1, 0, 1]),
        "strike_scaled": rng.choice([0, 0, 22_500 * 10_000]) if symbol.startswith("TXO") else 0,
    }


def _rows(seed: int, n: int = 6_000) -> list[Raw]:
    """Two populated ingest days and an empty one, with repeated rows and repeated deliveries of one content."""
    rng = random.Random(seed)
    out: list[Raw] = []
    for _ in range(n):
        if out and rng.random() < 0.2:
            copy = dict(rng.choice(out[-20:]))
            if rng.random() < 0.7:
                copy["ingest_ts"] += 1
            out.append(copy)
            continue
        out.append(_row(rng, START + rng.randrange(2 * 86_400) * SECOND + rng.randrange(3)))
    return out


def _day(ns: int) -> str:
    return (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=ns // SECOND + TAIPEI)).date().isoformat()


def _minute(ns: int) -> int:
    return (ns // SECOND + TAIPEI) % 86_400 // 60


def _in_session(r: Raw) -> bool:
    minute = _minute(r["exch_ts"])
    return r["exch_ts"] > 0 and (8 * 60 + 45 <= minute <= 13 * 60 + 45 or minute >= 15 * 60 or minute < 5 * 60)


def _group(rows: Iterable[Raw], key: Callable[[Raw], Any]) -> list[tuple[Any, list[Raw]]]:
    groups: dict[Any, list[Raw]] = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    return sorted(groups.items())


def _count(rows: list[Raw], test: Callable[[Raw], Any]) -> int:
    return sum(1 for r in rows if test(r))


def _crossed(r: Raw) -> bool:
    bids, asks = r["bids_price"], r["asks_price"]
    return bool(bids and asks and bids[0] > 0 and asks[0] > 0 and asks[0] < bids[0])


def _ragged(r: Raw) -> bool:
    return len(r["bids_price"]) != len(r["bids_vol"]) or len(r["asks_price"]) != len(r["asks_vol"])


def _content_key(r: Raw) -> str:
    return json.dumps({k: v for k, v in r.items() if k not in ("ingest_ts", "seq_no", "strike_scaled")})


def _row_key(r: Raw) -> tuple[Any, ...]:
    return r["symbol"], r["exch_ts"], r["ingest_ts"], r["seq_no"]


def _strike(r: Raw) -> int:
    listed = r["symbol"][3:8]
    return r["strike_scaled"] // 10_000 if r["strike_scaled"] > 0 else int(listed) if listed.isdigit() else 0


def _is(kind: str) -> Callable[[Raw], bool]:
    return lambda r: r["type"] == kind


def _day_stats(rows: list[Raw]) -> list[tuple[Any, ...]]:
    return [
        (
            day,
            len(g),
            len({r["symbol"] for r in g}),
            _count(g, lambda r: r["exch_ts"] > r["ingest_ts"] + SECOND),
            max(r["exch_ts"] - r["ingest_ts"] for r in g),
            _count(g, lambda r: not _in_session(r)),
            _count(g, lambda r: r["type"] == "Tick" and r["price_scaled"] <= 0),
            _count(g, lambda r: r["bids_price"] and r["bids_price"][0] < 0),
            _count(g, _crossed),
            _count(g, _ragged),
            _count(g, lambda r: r["type"] == "BidAsk" and not r["bids_price"] and not r["asks_price"]),
            len(g) - len({_row_key(r) for r in g}),
            min(r["exch_ts"] for r in g),
            max(r["exch_ts"] for r in g),
        )
        for day, g in _group(rows, lambda r: _day(r["ingest_ts"]))
    ]


def _months(rows: list[Raw]) -> list[tuple[Any, ...]]:
    kinds = [_is(kind) for kind in ("Tick", "BidAsk", "Snapshot")]
    return [
        (
            month,
            len(g),
            *(_count(g, k) for k in kinds),
            _count(g, lambda r: r["type"] == "Tick" and r["trade_direction"]),
        )
        for month, g in _group(rows, lambda r: int(_day(r["ingest_ts"])[:7].replace("-", "")))
    ]


def _content(rows: list[Raw]) -> list[tuple[Any, ...]]:
    kept = [r for r in rows if r["type"] in ("Tick", "BidAsk") and r["exch_ts"] > 0]
    groups = _group(kept, lambda r: (_day(r["ingest_ts"]), r["type"], _minute(r["exch_ts"]) // 60))
    return [(*key, len(g), len({_content_key(r) for r in g})) for key, g in groups]


def _clamp_group(symbol: str) -> str:
    if symbol.startswith("TXO"):
        return "TXO"
    return "FUT" if symbol[:3] in ("TXF", "MXF", "TMF", "EXF", "FXF") else "OTHER"


def _clamp(rows: list[Raw]) -> list[tuple[Any, ...]]:
    groups = _group(filter(_is("BidAsk"), rows), lambda r: (_day(r["ingest_ts"]), _clamp_group(r["symbol"])))
    return [(*key, len(g), _count(g, lambda r: r["ingest_ts"] == r["exch_ts"])) for key, g in groups]


def _dates(rows: list[Raw]) -> list[tuple[Any, ...]]:
    kept = [r for r in rows if r["exch_ts"] > 0 and _minute(r["exch_ts"]) >= 300]
    return [(day, len(g)) for day, g in _group(kept, lambda r: _day(r["exch_ts"]))]


def _chain(rows: list[Raw]) -> list[tuple[Any, ...]]:
    kept = [r for r in rows if r["type"] == "BidAsk" and r["symbol"].startswith("TXO") and len(r["symbol"]) == 10]
    groups = _group((r for r in kept if _strike(r) > 0), lambda r: (_day(r["ingest_ts"]), r["symbol"][8:10]))
    return [
        (*key, min(map(_strike, g)), max(map(_strike, g)), len({_strike(r) for r in g}), len(g)) for key, g in groups
    ]


def _minutes(rows: list[Raw]) -> list[Raw]:
    key = lambda r: (
        r["symbol"],
        r["type"],
        r["strike_scaled"],
        r["exch_ts"] // (60 * SECOND) if r["exch_ts"] > 0 else -1,
    )
    return [
        {
            **dict(zip(("symbol", "type", "strike_scaled", "minute"), group, strict=True)),
            "rows": len(g),
            "causality": _count(g, lambda r: r["exch_ts"] > r["ingest_ts"] + SECOND),
            "max_skew": max(r["exch_ts"] - r["ingest_ts"] for r in g),
            "nonpositive": _count(g, lambda r: r["price_scaled"] <= 0),
            "negative_bid": _count(g, lambda r: r["bids_price"] and r["bids_price"][0] < 0),
            "crossed": _count(g, _crossed),
            "ragged": _count(g, _ragged),
            "empty": _count(g, lambda r: not r["bids_price"] and not r["asks_price"]),
            "directed": _count(g, lambda r: r["trade_direction"]),
            "clamped": _count(g, lambda r: r["ingest_ts"] == r["exch_ts"]),
            "row_keys": len({_row_key(r) for r in g}),
            "content_keys": len({_content_key(r) for r in g}),
            "first_exch_ts": min(r["exch_ts"] for r in g),
            "last_exch_ts": max(r["exch_ts"] for r in g),
        }
        for group, g in _group(rows, key)
    ]


_ORIGINAL = {
    quality.DAY_STATS_QUERY: _day_stats,
    quality.MONTH_FIELD_QUERY: _months,
    quality.CONTENT_DUP_QUERY: _content,
    quality.CLAMP_QUERY: _clamp,
    quality.EXCH_DATE_QUERY: _dates,
    quality.CHAIN_QUERY: _chain,
}


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.result_rows = rows


class Server:
    """Answers both generations of the audit's queries from raw rows."""

    def __init__(self, rows: list[Raw], *, minute_error: Exception | None = None) -> None:
        self.rows = rows
        self.minute_error = minute_error
        self.sent: list[tuple[str, str]] = []
        self.settings: list[Any] = []

    def _range(self, parameters: dict[str, str]) -> list[Raw]:
        low, high = parameters["date_from"][:10], parameters["date_to_next"][:10]
        return [r for r in self.rows if low <= _day(r["ingest_ts"]) < high]

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        self.sent.append((sql, str(parameters and parameters.get("date_from"))[:10]))
        self.settings.append(settings)
        if "system.columns" in sql:
            return _Result([[1]])
        return _Result(_ORIGINAL[sql](self._range(parameters)) if sql in _ORIGINAL else [])

    def query_arrow(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        assert sql == MINUTE_QUERY
        self.sent.append((sql, parameters["date_from"][:10]))
        self.settings.append(settings)
        if self.minute_error is not None:
            raise self.minute_error
        table = _minutes(self._range(parameters))
        names = [*_minutes([_row(random.Random(0), START)])[0]]
        types = {"symbol": pa.string(), "type": pa.string()}
        return pa.table({k: pa.array([m[k] for m in table], type=types.get(k, pa.int64())) for k in names})


def _payload(client: Any) -> dict[str, Any]:
    report = quality.run_audit(client, date_from=DAYS[0], date_to=DAYS[-1], use_calendar=False)
    return {k: v for k, v in report.to_payload().items() if k not in ("generated_at", "report_sha256")}


@pytest.mark.parametrize("seed", range(3))
def test_one_scan_audit_report_equals_the_per_query_report(seed: int) -> None:
    rows = _rows(seed)
    expected = _payload(Server(rows))
    failing = {c["check_id"] for c in expected["checks"] if c["status"] == "fail"}
    assert {"ts_causality", "price_sanity", "book_crossed", "depth_shape", "duplicate_keys"} <= failing

    assert _payload(SingleScanClient(Server(rows))) == expected


@pytest.mark.parametrize("query", _ORIGINAL)
def test_each_rebuilt_answer_equals_the_original_query_row_by_row(query: str) -> None:
    rows = _rows(7)
    parameters = quality._range_parameters(DAYS[0], DAYS[-1])
    expected = Server(rows).query(query, parameters).result_rows
    got = SingleScanClient(Server(rows)).query(query, parameters).result_rows
    if query in (quality.MONTH_FIELD_QUERY, quality.EXCH_DATE_QUERY):
        totals: dict[Any, list[int]] = {}
        for key, *counts in got:
            totals[key] = [a + b for a, b in zip(totals.get(key, [0] * len(counts)), counts, strict=True)]
        got = [(key, *counts) for key, counts in sorted(totals.items())]
    assert expected and got == expected


def test_each_day_is_scanned_once_and_the_rebuilt_queries_are_not_sent() -> None:
    server = Server(_rows(1, 500))
    _payload(SingleScanClient(server))
    assert [day for sql, day in server.sent if sql == MINUTE_QUERY] == list(DAYS)
    assert not {sql for sql, _ in server.sent} & {*_ORIGINAL, quality.GAP_QUERY}
    assert GAP_BY_SERIES_QUERY in {sql for sql, _ in server.sent}


def test_a_day_over_the_memory_limit_is_answered_by_the_original_queries() -> None:
    rows = _rows(2, 1_500)
    server = Server(rows, minute_error=RuntimeError("Code: 241 MEMORY_LIMIT_EXCEEDED"))
    assert _payload(SingleScanClient(server)) == _payload(Server(rows))
    assert [day for sql, day in server.sent if sql == MINUTE_QUERY] == list(DAYS)


def test_any_other_scan_error_is_raised() -> None:
    with pytest.raises(RuntimeError, match="connection reset"):
        _payload(SingleScanClient(Server([], minute_error=RuntimeError("connection reset"))))


def test_limits_replace_the_audit_settings_only_when_given() -> None:
    default, raised = Server([]), Server([])
    _payload(SingleScanClient(default))
    _payload(SingleScanClient(raised, max_threads=16))
    assert {json.dumps(s, sort_keys=True) for s in default.settings if s} == {
        json.dumps(quality.QUERY_SETTINGS, sort_keys=True)
    }
    assert all(s["max_threads"] == 16 for s in raised.settings if s)
    assert quality.QUERY_SETTINGS["max_threads"] == 2


@pytest.mark.parametrize(("flags", "threads"), [([], None), (["--one-scan"], 2), (["--one-scan", "12"], 12)])
def test_the_command_reads_once_only_when_asked(
    flags: list[str], threads: int | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = Server(_rows(3, 300))
    monkeypatch.setattr(pipeline, "_get_client", lambda *a: server)
    argv = ["quality", "--date-from", DAYS[0], "--date-to", DAYS[-1], "--password", "", "--out-dir", str(tmp_path)]
    assert pipeline.main([*argv, "--no-calendar", *flags]) == 0
    scans = [settings for (sql, _), settings in zip(server.sent, server.settings, strict=True) if sql == MINUTE_QUERY]
    assert [s["max_threads"] for s in scans] == ([] if threads is None else [threads] * len(DAYS))
