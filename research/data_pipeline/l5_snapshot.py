"""Governed L1-L5 book-snapshot export for Gate A (microprice_momentum and similar).

Why this exists: the hftbacktest L2 export (``export_l2_ticks``) stores depth *events*,
not book snapshots, and has no ``microprice_x2`` / ``spread_scaled`` fields. Gate A needs
both: the manifest's ``data_fields`` must be dtype names in the .npz, and the format check
needs integer ``exch_ts``, ``local_ts`` and ``ev`` fields.

Output: one ``.npz`` per trading day under ``research/data/processed/l5_snapshot/<sym>/``,
key ``data``, structured dtype ``L5_DTYPE``, one row per kept BidAsk snapshot. Prices are
platform-scale ints (x10000; raw ClickHouse x1,000,000 divided by 100). The LOB-stat
formulas are the ones in ``src/hft_platform/monitor/_enrichment.py``:

    spread_scaled = ask_px[0] - bid_px[0]
    microprice_x2 = int((bid * ask_qty0 + ask * bid_qty0) / (bid_qty0 + ask_qty0) * 2)
                    (bid + ask when bid_qty0 + ask_qty0 == 0)

Filters, applied in this order, each counted in the sidecar ``.meta.json``:
  1. session rule (``filter_session_rows``: TAIFEX windows plus exchange calendar),
  2. exact duplicate BidAsk within ``DEDUP_WINDOW_NS`` of the previous kept book,
  3. one-sided books (no level-1 bid or ask),
  4. crossed books (``ask_px[0] <= bid_px[0]``).

Ticks are not exported here; trades come from ``export-l2-ticks``. Existing files are
never overwritten unless ``--overwrite`` is passed (processed artifacts are immutable).
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from research.data_pipeline import (
    CH_PRICE_SCALE,
    DEDUP_WINDOW_NS,
    SESSION_RULE_CALENDAR,
    SESSION_RULE_WINDOW_ONLY,
    _discover_symbol_dates,
    _dotenv_value,
    _fetch_day_rows,
    _fingerprint,
    _get_client,
    _session_dates,
    _write_meta,
    filter_session_rows,
    quality,
)

DEPTH = 5
PLATFORM_DIVISOR = 100  # raw x1,000,000 -> platform x10,000
BOOK_SNAPSHOT_EV = 1  # integer tag for a BidAsk snapshot row (Gate A requires an int ``ev``)
GENERATOR = "research.data_pipeline.l5_snapshot"
GENERATOR_VERSION = "l5_snapshot_v1"
DEFAULT_OUT_DIR = Path("research/data/processed/l5_snapshot")

L5_DTYPE = np.dtype(
    [
        ("ev", "<i8"),
        ("exch_ts", "<i8"),
        ("local_ts", "<i8"),
        ("n_bid", "<i8"),
        ("n_ask", "<i8"),
        ("bid_px", "<i8", (DEPTH,)),
        ("bid_qty", "<i8", (DEPTH,)),
        ("ask_px", "<i8", (DEPTH,)),
        ("ask_qty", "<i8", (DEPTH,)),
        ("spread_scaled", "<i8"),
        ("microprice_x2", "<i8"),
    ]
)


def _levels(prices: Sequence[Any], vols: Sequence[Any]) -> tuple[list[int], list[int]]:
    """Platform-scale prices and volumes, zero-padded to DEPTH levels, array order kept."""
    px = [int(v) // PLATFORM_DIVISOR for v in list(prices)[:DEPTH]]
    qty = [int(v) for v in list(vols)[:DEPTH]]
    px += [0] * (DEPTH - len(px))
    qty += [0] * (DEPTH - len(qty))
    return px, qty


def _ordering_violation(px: Sequence[int], descending: bool) -> bool:
    """True if the non-zero levels are not monotone in the expected direction."""
    live = [p for p in px if p > 0]
    pairs = zip(live, live[1:], strict=False)
    if descending:
        return any(b >= a for a, b in pairs)
    return any(b <= a for a, b in pairs)


def snapshot_rows(rows: Iterable[Sequence[Any]]) -> tuple[np.ndarray, dict[str, int]]:
    """Convert session-filtered ClickHouse rows into L5_DTYPE snapshots and counters."""
    stats = dict(
        rows_in=0,
        bidask_rows=0,
        dedup_removed=0,
        one_sided_dropped=0,
        crossed_dropped=0,
        ordering_violations=0,
        rows_kept=0,
    )
    out: list[tuple[Any, ...]] = []
    prev_key: tuple[tuple[int, ...], ...] | None = None
    prev_ts = 0
    for row in rows:
        stats["rows_in"] += 1
        row_type, exch_ts, local_ts, bids_price, asks_price, bids_vol, asks_vol = row[:7]
        if row_type != "BidAsk":
            continue
        stats["bidask_rows"] += 1
        ts = int(exch_ts)
        bp_raw = [int(v) for v in (bids_price or [])]
        ap_raw = [int(v) for v in (asks_price or [])]
        bv_raw = [int(v) for v in (bids_vol or [])]
        av_raw = [int(v) for v in (asks_vol or [])]
        key = (tuple(bp_raw), tuple(ap_raw), tuple(bv_raw), tuple(av_raw))
        if key == prev_key and (ts - prev_ts) < DEDUP_WINDOW_NS:
            stats["dedup_removed"] += 1
            continue
        prev_key, prev_ts = key, ts

        bid_px, bid_qty = _levels(bp_raw, bv_raw)
        ask_px, ask_qty = _levels(ap_raw, av_raw)
        if bid_px[0] <= 0 or ask_px[0] <= 0:
            stats["one_sided_dropped"] += 1
            continue
        if ask_px[0] <= bid_px[0]:
            stats["crossed_dropped"] += 1
            continue
        if _ordering_violation(bid_px, descending=True) or _ordering_violation(ask_px, descending=False):
            stats["ordering_violations"] += 1

        bid0, ask0 = bid_px[0], ask_px[0]
        bq0, aq0 = bid_qty[0], ask_qty[0]
        denom = bq0 + aq0
        if denom > 0:
            microprice_x2 = int((bid0 * aq0 + ask0 * bq0) / denom * 2)
        else:
            microprice_x2 = bid0 + ask0
        n_bid = sum(1 for p in bid_px if p > 0)
        n_ask = sum(1 for p in ask_px if p > 0)
        out.append(
            (
                BOOK_SNAPSHOT_EV,
                ts,
                int(local_ts),
                n_bid,
                n_ask,
                tuple(bid_px),
                tuple(bid_qty),
                tuple(ask_px),
                tuple(ask_qty),
                ask0 - bid0,
                microprice_x2,
            )
        )
    stats["rows_kept"] = len(out)
    return np.array(out, dtype=L5_DTYPE), stats


def _write_day(
    *,
    symbol: str,
    date: str,
    arr: np.ndarray,
    stats: dict[str, int],
    out_dir: Path,
    owner: str,
    overwrite: bool,
    quality_report: Any,
    session_filtered: int,
    session_rule: str,
) -> dict[str, Any]:
    sym_dir = out_dir / symbol.lower()
    path = sym_dir / f"{symbol}_{date}_l5_snapshot.npz"
    if path.exists() and not overwrite:
        return {"symbol": symbol, "date": date, "status": "skipped_exists", "path": str(path)}
    sym_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(str(path), data=arr)
    quality_stamp = quality.stamp_payload(quality_report, requested_from=date, requested_to=date)
    meta = {
        "created_at": datetime.now(UTC).isoformat(),
        "data_file": path.name,
        "data_fingerprint": _fingerprint(arr),
        "data_kind": "l5_book_snapshot",
        "data_ul": 5,
        "dataset_id": f"{symbol}_{date}_l5_snapshot",
        "date": date,
        "depth_levels": DEPTH,
        "dedup_removed": int(stats["dedup_removed"]),
        "bidask_rows": int(stats["bidask_rows"]),
        "one_sided_dropped": int(stats["one_sided_dropped"]),
        "crossed_dropped": int(stats["crossed_dropped"]),
        "ordering_violations": int(stats["ordering_violations"]),
        "session_filtered_rows": int(session_filtered),
        "session_rule": session_rule,
        "fields": list(arr.dtype.names or ()),
        "generator": GENERATOR,
        "generator_version": GENERATOR_VERSION,
        "microprice_formula": "src/hft_platform/monitor/_enrichment.py (LOBStatsEvent convention)",
        "owner": owner,
        "price_convention": "platform x10000 int = raw x1,000,000 // 100",
        "price_scale_applied": CH_PRICE_SCALE,
        "row_count": int(len(arr)),
        "rows": int(len(arr)),
        "schema_version": 1,
        "source": "hft.market_data",
        "source_type": "real",
        "split": "full",
        "symbols": [symbol],
        **quality_stamp,
    }
    _write_meta(path, meta)
    return {"symbol": symbol, "date": date, "status": "written", "path": str(path), "row_count": int(len(arr))}


def export_l5_snapshot(
    *,
    symbols: Sequence[str],
    date_from: str,
    date_to: str,
    host: str,
    port: int,
    user: str,
    password: str,
    out_dir: Path = DEFAULT_OUT_DIR,
    owner: str = "research",
    dry_run: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    client = _get_client(host, port, user, password)
    quality_report = quality.load_latest_report()
    sessions = _session_dates(date_from, date_to)
    session_rule = SESSION_RULE_CALENDAR if sessions is not None else SESSION_RULE_WINDOW_ONLY
    summary: dict[str, Any] = {
        "schema": "research.data_pipeline.l5_snapshot.v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "date_from": date_from,
        "date_to": date_to,
        "symbols": list(symbols),
        "out_dir": str(out_dir),
        "dry_run": dry_run,
        "session_rule": session_rule,
        "source_quality_verdict": (quality_report.verdict if quality_report is not None else "unstamped"),
        "outputs": [],
        "errors": [],
    }
    for symbol in symbols:
        for date, source_rows in _discover_symbol_dates(client, symbol, date_from, date_to):
            if dry_run:
                summary["outputs"].append(
                    {"symbol": symbol, "date": date, "status": "would_export", "source_rows": source_rows}
                )
                continue
            try:
                rows, session_filtered = filter_session_rows(_fetch_day_rows(client, symbol, date), sessions)
                if not rows:
                    summary["outputs"].append(
                        {
                            "symbol": symbol,
                            "date": date,
                            "status": "skipped_non_session",
                            "session_filtered_rows": session_filtered,
                        }
                    )
                    continue
                arr, stats = snapshot_rows(rows)
                if len(arr) == 0:
                    summary["outputs"].append(
                        {"symbol": symbol, "date": date, "status": "skipped_no_two_sided_book", **stats}
                    )
                    continue
                output = _write_day(
                    symbol=symbol,
                    date=date,
                    arr=arr,
                    stats=stats,
                    out_dir=out_dir,
                    owner=owner,
                    overwrite=overwrite,
                    quality_report=quality_report,
                    session_filtered=session_filtered,
                    session_rule=session_rule,
                )
                output["source_rows"] = source_rows
                output.update({k: v for k, v in stats.items()})
                summary["outputs"].append(output)
            except Exception as exc:  # noqa: BLE001 - collect per-day failures, keep the run going.
                summary["errors"].append({"symbol": symbol, "date": date, "error": str(exc)})
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research.data_pipeline.l5_snapshot")
    parser.add_argument("--symbols", required=True, help="Comma-separated symbols, e.g. TMFD6")
    parser.add_argument("--date-from", required=True)
    parser.add_argument("--date-to", required=True)
    parser.add_argument("--host", default=os.getenv("HFT_CLICKHOUSE_HOST", "localhost"))
    parser.add_argument("--port", type=int, default=int(os.getenv("HFT_CLICKHOUSE_PORT", "8123")))
    parser.add_argument("--user", default=os.getenv("HFT_CLICKHOUSE_USER", "default"))
    parser.add_argument("--password", default=None)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--owner", default="research")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    password = args.password if args.password is not None else _dotenv_value("CLICKHOUSE_PASSWORD")
    summary = export_l5_snapshot(
        symbols=[s.strip() for s in args.symbols.split(",") if s.strip()],
        date_from=args.date_from,
        date_to=args.date_to,
        host=args.host,
        port=args.port,
        user=args.user,
        password=password,
        out_dir=Path(args.out_dir),
        owner=args.owner,
        dry_run=bool(args.dry_run),
        overwrite=bool(args.overwrite),
    )
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
