"""TAIFEX daily option market data (the exchange's free optDataDown download) into hft.hist_opt_daily.

One POST per calendar month (``down_type=1``, ``commodity_id`` the option root, ``queryStartDate``/``queryEndDate``
as yyyy/MM/dd) returns a Big5 CSV with one row per listed series, session and trading day: every series the
exchange had up, traded or not, with open, high, low, last, volume, settlement, open interest and the last best
bid and ask. Checked by hand 2026-12-24: one month answers in about 1.4 MB and history goes back to at least
2017-06; Friday weeklies appear as ``yyyyMMFn`` and Wednesday weeklies as ``yyyyMMWn``.

The header is checked column by column and anything else (an HTML error page, a changed layout) is a SourceError,
so nothing half-parsed is stored. A month already in the table is not downloaded again unless it ends within
``refresh_days`` of today, because the latest month is still growing. The exchange's terms restrict
redistribution of its data; this archive is for the owner's own research.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import time
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal, InvalidOperation

import structlog

from .model import NO_PRICE, OptDailyRow, SourceError, scale_price
from .store import HistStore

log = structlog.get_logger("hist_ingest.taifex")

SOURCE = "taifex"
URL = "https://www.taifex.com.tw/cht/3/optDataDown"
FIRST_MONTH = dt.date(2017, 6, 1)
REQUEST_PAUSE_S = 3.0
TIMEOUT_S = 120.0
HEADER = (
    "交易日期",
    "契約",
    "到期月份(週別)",
    "履約價",
    "買賣權",
    "開盤價",
    "最高價",
    "最低價",
    "收盤價",
    "成交量",
    "結算價",
    "未沖銷契約數",
    "最後最佳買價",
    "最後最佳賣價",
)
CALL_PUT = {"買權": "C", "賣權": "P"}
SESSION = {"一般": "day", "盤後": "night"}
_PRESENT_SQL = (
    "SELECT DISTINCT toStartOfMonth(report_day) FROM hft.hist_opt_daily "
    "WHERE source = {source:String} AND root = {root:String} AND report_day >= {start:Date} AND report_day <= {end:Date}"
)

Post = Callable[[str, dict[str, str]], bytes]


def http_post(url: str, form: dict[str, str]) -> bytes:
    data = urllib.parse.urlencode(form).encode("ascii")
    request = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:
        return bytes(resp.read())


def months(since: dt.date, until: dt.date) -> list[tuple[dt.date, dt.date]]:
    """(first day, last day) of every calendar month touching [since, until], clipped to it, oldest first."""
    spans = []
    start = since.replace(day=1)
    while start <= until:
        nxt = (start + dt.timedelta(days=32)).replace(day=1)
        spans.append((max(start, since), min(nxt - dt.timedelta(days=1), until)))
        start = nxt
    return spans


def fetch_month(root: str, start: dt.date, end: dt.date, *, post: Post = http_post) -> str:
    form = {
        "down_type": "1",
        "commodity_id": root,
        "commodity_id2": "",
        "queryStartDate": start.strftime("%Y/%m/%d"),
        "queryEndDate": end.strftime("%Y/%m/%d"),
    }
    try:
        raw = post(URL, form)
    except OSError as exc:
        raise SourceError(f"taifex download failed: {type(exc).__name__}") from exc
    try:
        return raw.decode("cp950")
    except UnicodeDecodeError as exc:
        raise SourceError("taifex reply is not Big5 text") from exc


def _price(text: str) -> int:
    text = text.strip()
    if text in {"", "-"}:
        return NO_PRICE
    try:
        Decimal(text)
    except InvalidOperation as exc:
        raise SourceError(f"unusable taifex price {text!r}") from exc
    return scale_price(text)


def _count(text: str) -> int:
    text = text.strip()
    if text in {"", "-"}:
        return 0
    try:
        return int(text)
    except ValueError as exc:
        raise SourceError(f"unusable taifex count {text!r}") from exc


def parse_rows(text: str, *, root: str, ingest_ts: int) -> list[OptDailyRow]:
    """Rows of ``root``; a missing or changed header, or an unknown call/put or session label, is a SourceError."""
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = next(reader, None)
    if header is None or tuple(h.strip() for h in header[: len(HEADER)]) != HEADER or len(header) < 18:
        raise SourceError("taifex reply does not have the expected header")
    rows = []
    for line in reader:
        if not line or not line[0].strip():
            continue
        if line[1].strip() != root:
            continue
        cp, session = CALL_PUT.get(line[4].strip()), SESSION.get(line[17].strip())
        if cp is None or session is None:
            raise SourceError(f"unknown taifex label {line[4].strip()!r} / {line[17].strip()!r}")
        try:
            day = dt.datetime.strptime(line[0].strip(), "%Y/%m/%d").date()
            strike = Decimal(line[3].strip())
        except (ValueError, InvalidOperation) as exc:
            raise SourceError("unusable taifex date or strike") from exc
        if strike != strike.to_integral_value():
            raise SourceError(f"non-integer strike {line[3].strip()!r}")
        rows.append(
            OptDailyRow(
                SOURCE,
                day,
                root,
                line[2].strip(),
                int(strike),
                cp,
                session,
                *(_price(line[i]) for i in (5, 6, 7, 8)),
                _count(line[9]),
                _price(line[10]),
                _count(line[11]),
                _price(line[12]),
                _price(line[13]),
                ingest_ts,
            )
        )
    return rows


def months_present(store: HistStore, root: str, since: dt.date, until: dt.date) -> set[dt.date]:
    params = {"source": SOURCE, "root": root, "start": since, "end": until}
    return {row[0] for row in store.client.query(_PRESENT_SQL, parameters=params).result_rows}


def pending_months(
    store: HistStore, root: str, since: dt.date, until: dt.date, *, today: dt.date, refresh_days: int, force: bool
) -> Iterator[tuple[dt.date, dt.date]]:
    present = set() if force else months_present(store, root, since, until)
    for start, end in months(since, until):
        if start.replace(day=1) not in present or (today - end).days <= refresh_days:
            yield start, end


def ingest_months(
    store: HistStore,
    *,
    roots: Sequence[str],
    since: dt.date,
    until: dt.date,
    today: dt.date,
    refresh_days: int = 40,
    force: bool = False,
    post: Post = http_post,
    sleep: Callable[[float], None] = time.sleep,
) -> Counter[str]:
    """Download and store each pending month; a failed month is logged and counted, the rest go on."""
    totals: Counter[str] = Counter()
    first = True
    for root in roots:
        todo = list(pending_months(store, root, since, until, today=today, refresh_days=refresh_days, force=force))
        for start, end in todo:
            if not first:
                sleep(REQUEST_PAUSE_S)
            first = False
            try:
                rows = parse_rows(fetch_month(root, start, end, post=post), root=root, ingest_ts=store.clock_ns())
            except SourceError as exc:
                log.error("taifex_month_failed", root=root, month=start.strftime("%Y-%m"), error=str(exc))
                totals["failed"] += 1
                continue
            totals["rows"] += store.insert(rows)
            totals["months"] += 1
            log.info("taifex_month_done", root=root, month=start.strftime("%Y-%m"), rows=len(rows))
    return totals
