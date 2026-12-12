"""Local synthetic SDK callback -> event-ring COMMIT probe; never connects to a broker."""

from __future__ import annotations

import argparse
import cProfile
import json
import platform
import threading
from decimal import Decimal
from types import SimpleNamespace

import numpy as np

from hft_platform.feed_adapter.shioaji.tick_dispatcher import TickDispatcher
from hft_platform.hotpath.assembly import HotpathAssembly, HotpathConfig, r47_registry_params
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker, latch_ingress_fault
from hft_platform.hotpath.layout import EV_CB_TSC, EV_INGEST_TSC
from hft_platform.hotpath.ring import ring_release


def measure(samples: int, warmup: int, profile_path: str | None = None) -> dict:
    engine = HotPathEngine(["TMFL6"], [10000], r47_registry_params(), manual_clock=False)
    packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    latch_ingress_fault(engine.ctl.copy())
    assembly = HotpathAssembly.__new__(HotpathAssembly)
    assembly.config = HotpathConfig(mode="shadow", drive="thread")
    assembly.stack = SimpleNamespace(packer=packer, engine=engine)
    assembly._ingress_lock = threading.Lock()
    assembly._stop = threading.Event()
    assembly.ingress_errors = 0
    from hft_platform.hotpath.ingest import extract_quote_payload, quote_symbol

    assembly._extract_payload = extract_quote_payload
    assembly._quote_symbol = quote_symbol
    dispatcher = TickDispatcher(lambda *a, **kw: None, None, quote_dispatch_async=False)
    dispatcher.set_hotpath_ingress(assembly.ingest_callback)
    payloads = {"tick": SimpleNamespace(code="TMFL6", ts=0, close=Decimal("23000.15"), volume=2)}
    for depth in (0, 1, 5):
        payloads[f"bidask_l{depth}"] = SimpleNamespace(
            code="TMFL6",
            ts=0,
            bid_price=[Decimal(23000 - level) for level in range(depth)],
            bid_volume=[2] * depth,
            ask_price=[Decimal(23001 + level) for level in range(depth)],
            ask_volume=[3] * depth,
        )
    profiler = cProfile.Profile() if profile_path else None
    results = {}
    for name, payload in payloads.items():
        ticks = np.empty(samples, dtype=np.int64)
        before = packer.counters.pushed
        for index in range(warmup + samples):
            if profiler is not None and index == warmup:
                profiler.enable()
            head = engine.events.head()
            dispatcher.enqueue_tick("FUT", payload)
            if engine.events.head() != head + 1:
                raise RuntimeError(f"callback did not publish: {name}")
            row = engine.events.slots[head & engine.events.mask]
            if index >= warmup:
                ticks[index - warmup] = int(row[EV_INGEST_TSC]) - int(row[EV_CB_TSC])
            ring_release(engine.events.cursors, head + 1)
        if profiler is not None:
            profiler.disable()
        micros = ticks * engine.ns_per_tick / 1000
        p50, p99, p999, maximum = [float(x) for x in np.percentile(micros, [50, 99, 99.9, 100], method="higher")]
        results[name] = {
            "samples": samples,
            "pushed": packer.counters.pushed - before,
            "p50_us": p50,
            "p99_us": p99,
            "p999_us": p999,
            "max_us": maximum,
            "negative_deltas": int(np.sum(ticks < 0)),
            "target_p50_us": 3.5,
            "target_met": p50 <= 3.5,
        }
    if profiler is not None:
        profiler.dump_stats(profile_path)
    if packer.counters.ring_full or assembly.ingress_errors or dispatcher.hotpath_errors:
        raise RuntimeError("probe observed ingress errors")
    return {
        "method": "TickDispatcher.enqueue_tick -> HotpathAssembly.ingest_callback -> QuotePacker -> ring_commit",
        "window": "EV_INGEST_TSC - EV_CB_TSC",
        "synthetic_local_no_sdk": True,
        "profiled": profiler is not None,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "ns_per_tick": engine.ns_per_tick,
        "warmup_per_case": warmup,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=50000)
    parser.add_argument("--warmup", type=int, default=5000)
    parser.add_argument("--json", required=True)
    parser.add_argument("--profile", help="cProfile output; instrumented latency is not a headline measurement")
    args = parser.parse_args()
    if args.samples <= 0 or args.warmup < 0:
        parser.error("samples must be positive and warmup non-negative")
    result = measure(args.samples, args.warmup, args.profile)
    with open(args.json, "w", encoding="utf-8") as file:
        json.dump(result, file, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
