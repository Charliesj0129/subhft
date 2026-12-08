"""Order-path latency with and without the pending-exposure ledger journal.

Measures intent to broker dispatch call: RiskEngine.evaluate and create_command,
then OrderAdapter.execute until the stub broker's place_order is entered (the
stamp is taken inside place_order, on the adapter's worker thread). Arms:

baseline        risk + adapter only
ledger          + PendingExposureLedger.admit and mark_sent, no journal
journal_fsync   + ledger, append admit and mark_sent, await mark_sent durable (fdatasync)
journal_write   same at write-only durability (no fdatasync)

Each sample also performs, outside the timed window, ledger.terminal (journaled
and awaited in the journal arms) and OrderAdapter.on_terminal_state so state
stays bounded. Driver mode runs every arm in a separate process, alternating
arm order each round. No broker, network or production host is contacted.

Usage:
  uv run python scripts/roadmap/ledger_journal_latency.py --rounds 3 --samples 10000 \
      --dir worktree=<path> --dir tmp=/tmp/ledger-journal-bench --json out.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import structlog

ARMS = ("baseline", "ledger", "journal_fsync", "journal_write")
PERCENTILES = (50.0, 99.0, 99.9)
WARMUP = 1000


def _quiet() -> None:
    logging.disable(logging.WARNING)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))


class _StubBroker:
    """Broker client double: place_order only stamps the time it was entered."""

    mode = "simulation"
    activate_ca = False

    def __init__(self) -> None:
        self.entered_ns = 0
        self.calls = 0

    def place_order(self, **kwargs: Any) -> dict[str, str]:
        self.entered_ns = time.perf_counter_ns()
        self.calls += 1
        return {"seq_no": f"S{self.calls}", "ord_no": f"O{self.calls}"}

    def cancel_order(self, **kwargs: Any) -> dict[str, str]:
        return {}

    def update_order(self, **kwargs: Any) -> dict[str, str]:
        return {}

    def get_exchange(self, symbol: str) -> str:
        return "TSE"


def _build(workdir: Path) -> tuple[Any, Any, _StubBroker]:
    from hft_platform.core.rate_limiter import PerSymbolRateLimiter
    from hft_platform.feed_adapter.normalizer import SymbolMetadata
    from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec
    from hft_platform.order.adapter import OrderAdapter
    from hft_platform.risk.engine import RiskEngine

    risk_cfg = workdir / "risk.yaml"
    risk_cfg.write_text(
        "global_defaults:\n  max_price_cap: 5000.0\n  price_band_ticks: 20\n  tick_size: 0.01\n"
        "  max_notional: 10000000\nrisk:\n  max_order_size: 1000\nstorm_guard:\n  warm_threshold: -200000\n"
        "  storm_threshold: -500000\n  halt_threshold: -1000000\nstrategies:\n  s1:\n    max_notional: 10000000\n"
        "    price_band_ticks: 20\n"
    )
    order_cfg = workdir / "order.yaml"
    order_cfg.write_text(
        "rate_limits:\n  shioaji_soft_cap: 100000000\n  shioaji_hard_cap: 100000000\n  window_seconds: 1\n"
        "circuit_breaker:\n  threshold: 1000000\n  timeout_seconds: 60\n"
    )
    symbols = workdir / "symbols.yaml"
    symbols.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    os.environ["HFT_ORDER_ID_MAP_PERSIST_PATH"] = str(workdir / "order_id_map.jsonl")
    engine = RiskEngine(str(risk_cfg), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    broker = _StubBroker()
    adapter = OrderAdapter(
        config_path=str(order_cfg),
        order_queue=asyncio.Queue(maxsize=128),
        broker_client=broker,
        broker_codec=ShioajiOrderCodec(),
    )
    adapter.metadata = SymbolMetadata(str(symbols))
    adapter.per_symbol_rate_limiter = PerSymbolRateLimiter(soft_limit=1 << 40, hard_limit=1 << 40, window_s=1)
    return engine, adapter, broker


def _intent(intent_id: int) -> Any:
    from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side

    return OrderIntent(
        intent_id=intent_id,
        strategy_id="s1",
        symbol="2330",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )


async def _run_arm(arm: str, samples: int, journal_dir: Path | None) -> dict[str, Any]:
    from hft_platform.risk.ledger_journal import DURABILITY_FSYNC, DURABILITY_WRITE, LedgerJournal
    from hft_platform.risk.pending_exposure import PendingExposureLedger

    workdir = Path(tempfile.mkdtemp(prefix="ledger-journal-bench-"))
    engine, adapter, broker = _build(workdir)
    ledger = PendingExposureLedger() if arm != "baseline" else None
    journal = None
    batch_io: list[int] = []
    batch_sizes: list[int] = []
    journal_path = None
    if arm.startswith("journal_"):
        assert journal_dir is not None
        journal_dir.mkdir(parents=True, exist_ok=True)
        journal_path = journal_dir / f"bench-{os.getpid()}-{arm}.journal"
        journal = LedgerJournal(
            journal_path,
            durability=DURABILITY_FSYNC if arm == "journal_fsync" else DURABILITY_WRITE,
            capacity=4096,
            on_batch=lambda count, io_ns: (batch_sizes.append(count), batch_io.append(io_ns)),
        )
        journal.start()
    if ledger is not None:
        for record in (ledger.set_strategy_position("s1", "2330", 0), ledger.set_position("acct", "s1", "2330", 0)):
            if journal is not None:
                journal.append(record)
    total = samples + WARMUP
    values = np.empty(total, dtype=np.int64)
    for i in range(total):
        values[i] = await _sample(i + 1, engine, adapter, broker, ledger, journal)
    refused = int((values < 0).sum())
    if journal is not None:
        journal.close()
        assert journal.failed is None
    if refused:
        raise RuntimeError(f"{refused} samples did not reach place_order")
    measured = values[WARMUP:]
    result: dict[str, Any] = {"arm": arm, "samples": int(measured.size), "ns": measured.tolist()}
    if journal is not None:
        result["batch_io_ns"] = batch_io
        result["batch_sizes"] = batch_sizes
        result["journal_path"] = str(journal_path)
        if journal_path is not None:
            journal_path.unlink()
    return result


async def _sample(intent_id: int, engine: Any, adapter: Any, broker: _StubBroker, ledger: Any, journal: Any) -> int:
    """One timed order: start before risk, end when place_order is entered; -1 if never entered."""
    scope = ("acct", "s1", "2330", "BUY")
    limit = 1 << 40
    intent = _intent(intent_id)
    broker.entered_ns = 0
    start = time.perf_counter_ns()
    decision = engine.evaluate(intent)
    if not decision.approved:
        raise RuntimeError(f"risk rejected the benchmark intent: {decision.reason_code}")
    cmd = engine.create_command(intent)
    key = None
    if ledger is not None:
        admission = ledger.admit(scope, 1, limit, limit)
        key = (*scope, admission["order_id"])
        sent = ledger.mark_sent(key)
        if journal is not None:
            journal.append(admission)
            await journal.wait_durable(journal.append(sent))
    ok = await adapter.execute(cmd)
    entered = broker.entered_ns
    elapsed = entered - start if ok and entered else -1
    if key is not None:
        closing = ledger.terminal(key, 0)
        if journal is not None and closing is not None:
            await journal.wait_durable(journal.append(closing))
    await adapter.on_terminal_state("s1", str(intent_id))
    return elapsed


def _stats(values: np.ndarray) -> dict[str, float]:
    p50, p99, p999 = np.percentile(values, PERCENTILES)
    return {"p50": float(p50), "p99": float(p99), "p99_9": float(p999), "mean": float(values.mean())}


def _child(args: argparse.Namespace) -> None:
    _quiet()
    journal_dir = Path(args.journal_dir) if args.journal_dir else None
    result = asyncio.run(_run_arm(args.arm, args.samples, journal_dir))
    Path(args.out).write_text(json.dumps(result))


def _driver(args: argparse.Namespace) -> None:
    dirs = dict(item.split("=", 1) for item in args.dir)
    plans: list[tuple[str, str | None]] = [("baseline", None), ("ledger", None)]
    for label in dirs:
        plans.append((f"journal_fsync@{label}", label))
        plans.append((f"journal_write@{label}", label))
    runs: dict[str, list[np.ndarray]] = {name: [] for name, _ in plans}
    io: dict[str, list[int]] = {}
    sizes: dict[str, list[int]] = {}
    with tempfile.TemporaryDirectory() as scratch:
        for round_index in range(args.rounds):
            order = plans if round_index % 2 == 0 else list(reversed(plans))
            for name, label in order:
                arm = name.split("@", 1)[0]
                out = Path(scratch) / f"{name}-{round_index}.json"
                command = [
                    sys.executable,
                    __file__,
                    "--child",
                    "--arm",
                    arm,
                    "--samples",
                    str(args.samples),
                    "--out",
                    str(out),
                ]
                if label is not None:
                    command += ["--journal-dir", dirs[label]]
                subprocess.run(command, check=True)
                result = json.loads(out.read_text())
                runs[name].append(np.asarray(result["ns"], dtype=np.int64))
                if "batch_io_ns" in result:
                    io.setdefault(name, []).extend(result["batch_io_ns"])
                    sizes.setdefault(name, []).extend(result["batch_sizes"])
                print(f"round={round_index} arm={name} " + json.dumps(_stats(runs[name][-1])), flush=True)
    report: dict[str, Any] = {"samples_per_run": args.samples, "rounds": args.rounds, "dirs": dirs, "arms": {}}
    base = _stats(np.concatenate(runs["baseline"]))
    for name, arrays in runs.items():
        pooled = _stats(np.concatenate(arrays))
        entry: dict[str, Any] = {
            "pooled": pooled,
            "per_run": [_stats(a) for a in arrays],
            "increase_pct_vs_baseline": {k: (pooled[k] / base[k] - 1.0) * 100.0 for k in pooled},
        }
        if name in io:
            entry["batch_io"] = _stats(np.asarray(io[name], dtype=np.int64))
            entry["batch_size_mean"] = float(np.mean(sizes[name]))
            entry["batches"] = len(io[name])
        report["arms"][name] = entry
    text = json.dumps(report, indent=2)
    if args.json:
        Path(args.json).write_text(text)
    print(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--arm", choices=ARMS)
    parser.add_argument("--samples", type=int, default=10_000)
    parser.add_argument("--out")
    parser.add_argument("--journal-dir")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--dir", action="append", default=[], help="label=directory for journal files")
    parser.add_argument("--json")
    args = parser.parse_args()
    if args.samples < 1 or args.rounds < 1:
        parser.error("--samples and --rounds must be positive")
    if args.child:
        _child(args)
    else:
        _driver(args)


if __name__ == "__main__":
    main()
