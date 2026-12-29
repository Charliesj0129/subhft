"""T3 tick-to-order inside the process: market event committed to the ring until the NEW command is out.

Extends orderpath_latency.py (the real HotPathEngine, its hot_loop thread, a nogil producer and a nogil consumer) with
a varied book stream, the whole ingest-to-taken window and the host-noise evidence needed to read the tail:

  ING     event committed to the event ring -> command row published (tick-to-order up to the command)
  T2O     event committed to the event ring -> consumer thread holds the command (adds the second hand-off)
  W1      intent start -> command published (risk check and command write)
  PICKUP  event committed to the event ring -> kernel thread starts on it (cross-core hand-off and polling)
  SERVICE kernel thread starts on the event -> done with it, the feature step after the command included

A run whose command count is not two per event is invalid: it is printed and recorded, and another run is made. The engine
quotes nothing while its wall clock is behind the last quote, so a backward clock step on the host causes it.

gap_probe runs an empty TSC loop on each of the three CPUs before every run. An event arrives at a time the kernel
thread does not choose, so the share of time a CPU is taken away is the share of events that find it gone: with a
lost share above 1 percent no code on that CPU can hold a P99 of 1 us.
"""

from __future__ import annotations

import argparse
import json
import sys
from types import SimpleNamespace
from typing import Any

import numpy as np
import orderpath_latency as O
import t3_md_common as C
from numba import njit

from hft_platform.hotpath import layout as L
from hft_platform.hotpath._intrinsics import cpu_relax, rdtsc
from hft_platform.hotpath.ring import ring_claim, ring_commit

BOOKS = 4096
ENGINES: list[O.HotPathEngine] = []


class RecordedEngine(O.HotPathEngine):
    """The engine run_once builds, kept so its own per-event latency arrays can be read afterwards."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        ENGINES[:] = [self]


def kernel_windows(events: int) -> dict[str, np.ndarray]:
    """PICKUP and SERVICE of the last events of the run, at most the length of the engine's recorder."""
    eng = ENGINES[0]
    n = min(events, len(eng.lat))
    at = np.arange(eng.total_events - n, eng.total_events) & (len(eng.lat) - 1)
    service = eng.svc[at] * eng.ns_per_tick
    return {"PICKUP": eng.lat[at] * eng.ns_per_tick - service, "SERVICE": service}


def book_templates(n: int = BOOKS) -> np.ndarray:
    """n books whose mid moves 2 to 5 points each time, so both R47 quotes move; levels 2 to 5 and depth vary."""
    rng = np.random.default_rng(C.STREAM_SEED)
    tmpl = np.zeros((n, L.EVENT_WIDTH), dtype=np.int64)
    step = rng.integers(2, 6, n) * np.where(np.arange(n) % 2 == 0, 1, -1)
    mids = O.MIDS[0] + np.cumsum(step)
    base = O.event_templates()[0]
    tmpl[:] = base
    shift = (mids - O.MIDS[0]) * O.PRICE_SCALE
    levels = rng.integers(2, L.MAX_LEVELS + 1, (n, 2))
    for side, (n_at, px, qty) in enumerate(
        ((L.EV_N_BID, L.EV_BID_PX, L.EV_BID_QTY), (L.EV_N_ASK, L.EV_ASK_PX, L.EV_ASK_QTY))
    ):
        tmpl[:, n_at] = levels[:, side]
        for k in range(L.MAX_LEVELS):
            present = k < levels[:, side]
            tmpl[:, px + k] = np.where(present, tmpl[:, px + k] + shift, 0)
            deep = rng.integers(1, 60, n) if k else O.LEVEL_QTY
            tmpl[:, qty + k] = np.where(present, deep, 0)
    return tmpl


@njit(nogil=True)
def produce_varied(slots, cursors, mask, tmpl, n_events, gap_tsc, ts0, spin_budget, out):
    """orderpath_latency.produce over every template row instead of two."""
    next_t = rdtsc()
    for i in range(n_events):
        while rdtsc() < next_t:
            cpu_relax()
        head = ring_claim(cursors, mask)
        while head < 0:
            out[0] += 1
            if out[0] > spin_budget:
                return -1
            cpu_relax()
            head = ring_claim(cursors, mask)
        row = slots[head & mask]
        src = tmpl[i % tmpl.shape[0]]
        for j in range(row.shape[0]):
            row[j] = src[j]
        row[L.EV_EXCH_TS] = ts0 + i
        ring_commit(slots, cursors, mask, head)
        out[1] += 1
        next_t = rdtsc() + gap_tsc
    return out[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=100_000)
    parser.add_argument("--measured", type=int, default=1_000_000, help="NEW commands measured per run")
    parser.add_argument("--gap-us", type=float, default=20.0)
    parser.add_argument("--consumer-spin", choices=("pause", "busy"), default="pause")
    parser.add_argument("--cpus", default=None, help="kernel,producer,consumer (default 2,4,6)")
    parser.add_argument("--json", default=None)
    args = parser.parse_args()
    if args.runs < 1 or args.measured < 1 or args.warmup < 0 or args.gap_us <= 0:
        parser.error("--runs, --measured and --gap-us must be positive and --warmup non-negative")
    O.prepare_environment()
    cpus, note = O.plan_cpus(args.cpus)
    O.reserve_cpus(cpus)
    tmpl = book_templates()
    O.produce = produce_varied
    O.HotPathEngine = RecordedEngine
    O.warm_harness_kernels(tmpl)
    rate = C.ns_per_tick()
    run_args = SimpleNamespace(
        warmup=args.warmup,
        measured=args.measured,
        gap_us=args.gap_us,
        consumer_impl="spin",
        consumer_spin=args.consumer_spin,
    )
    reports: list[dict[str, Any]] = []
    index = valid = 0
    while valid < args.runs and index < 2 * args.runs:
        index += 1
        noise = [C.gap_probe(c, rate, 2.0) for c in cpus.pinned()]
        try:
            result = O.run_once(run_args, cpus, tmpl, index)
        except RuntimeError as exc:
            print(f"\nrun {index} INVALID, not counted: {exc}", flush=True)
            reports.append({"run": index, "invalid": str(exc), "noise": noise})
            continue
        valid += 1
        w = result.pop("_samples")
        windows = {"ING": w["ING"], "T2O": w["ING"] - w["W1"] + w["W2"], "W1": w["W1"]}
        windows.update(kernel_windows(args.measured // 2))
        stats = {name: C.stats_ns(v, 1.0) for name, v in windows.items()}
        share = {name: round(100.0 * float((v > 1_000.0).mean()), 3) for name, v in windows.items()}
        uptime = C.environment()["uptime"]
        reports.append({**result, "stats": stats, "over_1us_pct": share, "noise": noise, "uptime": uptime})
        print(f"\nrun {index}, valid {valid}/{args.runs}  {uptime}\n" + C.table(list(stats.items())))
        print("share of samples over 1 us (pct):", share)
        for g in noise:
            print(f"empty loop on cpu {g['cpu']}: lost_pct {g['lost_pct']} gaps_per_s {g['gaps_per_s']}", flush=True)
    if args.json:
        report = {"environment": C.environment(), "pinning": note, "command": " ".join(sys.argv), "runs": reports}
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    return int(valid < args.runs)


if __name__ == "__main__":
    raise SystemExit(main())
