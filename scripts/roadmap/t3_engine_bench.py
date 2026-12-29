#!/usr/bin/env python3
"""Throughput of the research engines, each under its own name.

    maker-day     MakerEngine end to end for one instrument-day from ClickHouse: read, dedup, fills, evidence
    maker-kernel  the compiled MakerEngine day (real fill, queue and latency rules) on events already in memory,
                  one strategy and then a parameter sweep; fills are compared with the Python loop first
    replay        replay_strategy: JSON fixture to typed events to a Python strategy, with the intent-log digest
    dedup         the governed tick dedup, columnar against the row version
    screening     AlphaSearchEngine.random_search: signal, Sharpe and pool correlation. No fills: a screening
                  number, not a backtest number

Run every measurement under the shared bench lock.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import resource
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
PLACE_NS = 36_000_000


def _report(**fields: Any) -> None:
    peak = max(resource.getrusage(who).ru_maxrss for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)) // 1024
    print(
        json.dumps({**fields, "peak_rss_mb": peak, "uptime_load": [round(x, 1) for x in os.getloadavg()]}), flush=True
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _strategy(spread: int = 2, max_pos: int = 1) -> Any:
    from research.alphas.c60_tmfd6_r47_minimal_inst_rt.impl import C60Params, TmfD6SoloMakerMinimal

    return TmfD6SoloMakerMinimal(C60Params(spread_threshold_pts=spread, max_pos=max_pos))


def maker_day(args: argparse.Namespace) -> None:
    from research.backtest import maker_engine
    from research.backtest.cost_models import load_cost_profile
    from research.backtest.fill_models import QueueDepletionFill

    os.environ["HFT_RESEARCH_MAKER_PATH"] = args.path
    latency = maker_engine.LatencyProfile(place_ns=PLACE_NS, cancel_ns=47_000_000, profile_id="bench")
    for run in range(args.runs):
        source = maker_engine.ClickHouseSource(host="127.0.0.1", port=args.port)
        engine = maker_engine.MakerEngine(
            QueueDepletionFill(0.5), load_cost_profile(args.instrument), ck_source=source, latency_profile=latency
        )
        start = time.perf_counter()
        result = engine.run(_strategy(), args.instrument, [args.day])
        wall = time.perf_counter() - start
        fields = {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in vars(result).items()}
        fields = {k: v for k, v in fields.items() if k not in ("run_id", "created_at")}
        read = source.reads[0]
        _report(
            step="maker-day", path=args.path, run=run + 1, instrument=args.instrument, day=args.day,
            rows_fetched=read["rows_fetched"], rows_kept=read["rows_out"], wall_s=round(wall, 2),
            m_rows_s=round(read["rows_fetched"] / wall / 1e6, 3), fills=result.maker_scorecard["total_fills"],
            result_digest=_digest([fields, source.reads]),
        )  # fmt: skip


def _day(path: Path) -> Any:
    """The governed columnar read of a captured parquet day, cut to the span of its own rows."""
    import pyarrow.parquet as pq

    from research.data_pipeline import columnar, reader

    columns = columnar.columns_from_arrow(pq.read_table(path, columns=list(reader.COLUMNS)))
    window = (int(columns.exch_ts[0]), int(columns.exch_ts[-1]) + 1)
    return columnar.govern(
        columns, symbol=path.name.split("_")[0], window=window, context=window, sessions=None,
        bidask_window_ns=reader.BIDASK_DEDUP_WINDOW_NS,
    )  # fmt: skip


def maker_kernel(args: argparse.Namespace) -> None:
    from research.backtest import compiled_maker, maker_engine
    from research.backtest.cost_models import load_cost_profile
    from research.backtest.fill_models import QueueDepletionFill

    events = compiled_maker.EventColumns.from_read(_day(args.parquet), 1_000_000)
    fill = QueueDepletionFill(0.5)
    latency = maker_engine.LatencyProfile(place_ns=PLACE_NS, cancel_ns=47_000_000, profile_id="bench")
    engine = maker_engine.MakerEngine(fill, load_cost_profile("TMFJ6"), latency_profile=latency, compiled=False)
    expected = engine._run_day(_strategy(), list(events))[:3]
    compiled = compiled_maker.run_day(_strategy(), events, fill, place_ns=PLACE_NS)
    if compiled is None or _digest(compiled) != _digest(expected):
        raise SystemExit("the compiled day differs from the Python loop")
    for run in range(args.runs):
        start = time.perf_counter()
        for _ in range(args.repeats):
            compiled_maker.run_day(_strategy(), events, fill, place_ns=PLACE_NS)
        wall = time.perf_counter() - start
        done = args.repeats * len(events)
        _report(
            step="maker-kernel", form="one strategy, 1 thread", run=run + 1, events=done, wall_s=round(wall, 3),
            m_events_s=round(done / wall / 1e6, 1), fills=len(compiled[0]), equals_python_loop=True,
        )  # fmt: skip
    digests = set()
    for run in range(args.runs):
        trials = [_strategy(1 + k % 5, 1 + k % 3) for k in range(args.trials)]
        start = time.perf_counter()
        results = compiled_maker.run_sweep(trials, events, fill, place_ns=PLACE_NS, threads=args.threads)
        wall = time.perf_counter() - start
        done = args.trials * len(events)
        digests.add(_digest(results[:15]))
        _report(
            step="maker-kernel", form=f"sweep of {args.trials} trials", threads=args.threads, run=run + 1, events=done,
            wall_s=round(wall, 3), m_events_s=round(done / wall / 1e6, 1), same_results_as_run_1=len(digests) == 1,
        )  # fmt: skip


class _QuoteStrategy:
    """One intent per change of mid: a light Python handler, so the harness is what is measured."""

    def __init__(self, rng: Any = None) -> None:
        self.count = 0
        self.last = 0

    def handle_event(self, ctx: Any, event: Any) -> list[Any]:
        from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
        from hft_platform.core import timebase

        stats = getattr(event, "stats", None)
        if stats is None or stats.best_bid + stats.best_ask == self.last:
            return []
        self.last = stats.best_bid + stats.best_ask
        self.count += 1
        return [
            OrderIntent(
                intent_id=self.count, strategy_id="bench", symbol=event.symbol, intent_type=IntentType.NEW,
                side=Side.BUY if stats.imbalance > 0 else Side.SELL, price=int(event.bids[0][0]), qty=1, tif=TIF.LIMIT,
                timestamp_ns=timebase.now_ns(), decision_price=self.last // 2,
            )
        ]  # fmt: skip


def _fixture(parquet: Path) -> Path:
    """A WAL-archive fixture of the captured day beside the parquet file, made once."""
    import pyarrow.parquet as pq

    path = parquet.with_suffix(".wal.tar.gz")
    if path.exists():
        return path
    symbol = parquet.name.split("_")[0]
    with tarfile.open(path, "w:gz", compresslevel=3) as tar:
        for index, batch in enumerate(pq.ParquetFile(parquet).iter_batches(200_000)):
            lines = [json.dumps({"__wal_table__": "hft.market_data"})]
            for row in batch.to_pylist():
                row["ingest_ts"] = row.pop("local_ts")
                lines.append(json.dumps({"symbol": symbol, **row}))
            data = "\n".join(lines).encode()
            member = tarfile.TarInfo(f"{index}.jsonl")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return path


def replay(args: argparse.Namespace) -> None:
    from hft_platform.replay.strategy_replay import ReplayConfig, replay_strategy

    path = _fixture(args.parquet)
    for run in range(args.runs):
        start = time.perf_counter()
        log = replay_strategy(ReplayConfig(fixture_path=str(path), strategy_factory=_QuoteStrategy))
        wall = time.perf_counter() - start
        _report(
            step="replay", run=run + 1, events=log.n_events_processed, wall_s=round(wall, 2),
            m_events_s=round(log.n_events_processed / wall / 1e6, 4), intents=log.n_intents(), intent_digest=log.hash()[:16],
        )  # fmt: skip


def dedup(args: argparse.Namespace) -> None:
    import pyarrow.parquet as pq

    from research.data_pipeline import columnar
    from research.data_pipeline import dedup as rows_dedup
    from research.data_pipeline.reader import COLUMNS

    table = pq.read_table(args.parquet, columns=list(COLUMNS))
    columns = columnar.columns_from_arrow(table)
    ticks = np.flatnonzero(columns.kind == columns.kind_code("Tick"))
    key = [column[ticks] for column in (columns.exch_ts, columns.price, columns.volume)]
    rows = [tuple(row[c] for c in COLUMNS) for row in table.take(ticks).to_pylist()]
    for run in range(args.runs):
        start = time.perf_counter()
        kept, _ = rows_dedup.dedup_tick_rows(rows)
        middle = time.perf_counter()
        keep, _ = columnar.tick_keep_mask(*key)
        end = time.perf_counter()
        _report(
            step="dedup", run=run + 1, rows=len(rows), kept=len(kept), same_rows=kept == [rows[i] for i in np.flatnonzero(keep)],
            rows_m_s=round(len(rows) / (middle - start) / 1e6, 2), columnar_m_s=round(len(rows) / (end - middle) / 1e6, 1),
        )  # fmt: skip


def screening(args: argparse.Namespace) -> None:
    from research.combinatorial.search_engine import AlphaSearchEngine

    rng = np.random.default_rng(5)

    def _walk() -> Any:
        return np.cumsum(rng.integers(-3, 4, args.rows)).astype(np.float64)

    features = {f"f{i}": _walk() if i % 2 else rng.normal(size=args.rows) for i in range(16)}
    returns = rng.normal(scale=1e-3, size=args.rows)
    pool = {f"p{i}": rng.normal(size=args.rows) for i in range(8)}

    def _engine(rows: int) -> AlphaSearchEngine:
        return AlphaSearchEngine(
            features={k: v[:rows] for k, v in features.items()}, returns=returns[:rows],
            pool_signals={k: v[:rows] for k, v in pool.items()}, random_seed=7, workers=args.workers,
        )  # fmt: skip

    _engine(2_000).random_search(n_trials=30)
    for run in range(args.runs):
        engine = _engine(args.rows)
        start = time.perf_counter()
        results = engine.random_search(n_trials=args.trials)
        wall = time.perf_counter() - start
        done = args.rows * args.trials
        _report(
            step="screening", run=run + 1, rows=args.rows, trials=args.trials, workers=args.workers, row_evals=done,
            wall_s=round(wall, 2), m_row_evals_s=round(done / wall / 1e6, 1),
            result_digest=_digest([[r.to_dict() for r in results], engine.trial_summary()]),
        )  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    steps = parser.add_subparsers(dest="step", required=True)
    day = steps.add_parser("maker-day")
    day.add_argument("--path", choices=("python", "columnar", "compiled"), required=True)
    day.add_argument("--port", type=int, default=18_123)
    day.add_argument("--instrument", default="TMFJ6")
    day.add_argument("--day", default="2026-09-30")
    day.set_defaults(run_step=maker_day)
    for name, step in (("maker-kernel", maker_kernel), ("replay", replay), ("dedup", dedup)):
        command = steps.add_parser(name)
        command.add_argument("--parquet", type=Path, required=True, help="SYMBOL_DATE.parquet of reader columns")
        command.set_defaults(run_step=step)
        if step is maker_kernel:
            command.add_argument("--repeats", type=int, default=20)
            command.add_argument("--trials", type=int, default=320)
            command.add_argument("--threads", type=int, default=16)
    search = steps.add_parser("screening")
    search.add_argument("--rows", type=int, default=750_000)
    search.add_argument("--trials", type=int, default=320)
    search.add_argument("--workers", type=int, default=1)
    search.set_defaults(run_step=screening)
    args = parser.parse_args()
    args.run_step(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
