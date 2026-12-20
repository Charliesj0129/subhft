"""Order-window report from a WindowRecorder dump (hotpath/window_recorder.py); reads a file, contacts nothing.

For every NEW the consumer cleared and handed to the dispatcher (verdict V_GO, every stamp non-zero):

  WINDOW = (T_SDK - T_CB) - (T_GIL - T_VERDICT) - (T_R47_1 - T_R47_0)

the broker callback to the SDK call, minus the GIL wait in the consumer and minus the R47 decision itself.
RAW is T_SDK - T_CB. Per-stage windows, in path order:

  cb_ingest      T_INGEST - T_CB         callback to event-ring commit
  ingest_r47     T_R47_0 - T_INGEST      event ring wait and LOB update
  r47            T_R47_1 - T_R47_0       R47 decision
  r47_intent     T_T0 - T_R47_1          R47 return to the intent loop
  intent_publish T_DONE - T_T0           risk and command write (W1)
  publish_take   T_TAKE - T_DONE         command ring wait
  take_verdict   T_VERDICT - T_TAKE      HALT and deadline checks
  verdict_gil    T_GIL - T_VERDICT       GIL reacquire in the consumer
  gil_sdk        T_SDK - T_GIL           order build up to the SDK call

Stamps are raw TSC; ns per tick comes from the dump unless --ns-per-tick is given. TSCs are assumed invariant
and synchronized across cores. A NEW with any stage unstamped (0) is counted, not measured.

Usage:
  uv run python scripts/roadmap/theshow_window.py window_dump.npz [--ns-per-tick 0.333] [--list 20] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import numpy as np

from hft_platform.hotpath import window_recorder as WR
from hft_platform.hotpath.layout import OP_NEW

V_GO = 0
PERCENTILES = (50.0, 99.0, 99.9)
STAGES = (
    ("cb_ingest", WR.WR_CB, WR.WR_INGEST),
    ("ingest_r47", WR.WR_INGEST, WR.WR_R47_T0),
    ("r47", WR.WR_R47_T0, WR.WR_R47_T1),
    ("r47_intent", WR.WR_R47_T1, WR.WR_T0),
    ("intent_publish", WR.WR_T0, WR.WR_DONE),
    ("publish_take", WR.WR_DONE, WR.WR_TAKE),
    ("take_verdict", WR.WR_TAKE, WR.WR_VERDICT_TSC),
    ("verdict_gil", WR.WR_VERDICT_TSC, WR.WR_GIL),
    ("gil_sdk", WR.WR_GIL, WR.WR_SDK),
)
STAMPS = (
    WR.WR_CB,
    WR.WR_INGEST,
    WR.WR_R47_T0,
    WR.WR_R47_T1,
    WR.WR_T0,
    WR.WR_DONE,
    WR.WR_TAKE,
    WR.WR_VERDICT_TSC,
    WR.WR_GIL,
    WR.WR_SDK,
)


def select_new(stamps: np.ndarray) -> tuple[np.ndarray, dict[str, int]]:
    """NEW rows the consumer cleared (V_GO) with every stamp set; counts of the rows left out."""
    new = stamps[stamps[:, WR.WR_KIND] == OP_NEW]
    go = new[new[:, WR.WR_VERDICT] == V_GO]
    complete = (go[:, list(STAMPS)] > 0).all(axis=1)
    counts = {
        "rows": int(stamps.shape[0]),
        "new": int(new.shape[0]),
        "new_not_go": int(new.shape[0] - go.shape[0]),
        "new_unstamped": int((~complete).sum()),
        "measured": int(complete.sum()),
    }
    return go[complete], counts


def window_ticks(rows: np.ndarray) -> dict[str, np.ndarray]:
    """Per-NEW windows in TSC ticks: WINDOW, RAW and every stage."""
    raw = rows[:, WR.WR_SDK] - rows[:, WR.WR_CB]
    gil = rows[:, WR.WR_GIL] - rows[:, WR.WR_VERDICT_TSC]
    r47 = rows[:, WR.WR_R47_T1] - rows[:, WR.WR_R47_T0]
    out = {"window": raw - gil - r47, "raw": raw}
    for name, lo, hi in STAGES:
        out[name] = rows[:, hi] - rows[:, lo]
    return out


def stats_ns(ticks: np.ndarray, ns_per_tick: float) -> dict[str, float]:
    if ticks.size == 0:
        return {"n": 0}
    ns = ticks.astype(np.float64) * ns_per_tick
    p = np.percentile(ns, PERCENTILES, method="higher")
    return {
        "n": int(ns.size),
        "p50_ns": round(float(p[0]), 1),
        "p99_ns": round(float(p[1]), 1),
        "p99.9_ns": round(float(p[2]), 1),
        "max_ns": round(float(ns.max()), 1),
    }


def report(stamps: np.ndarray, ns_per_tick: float) -> dict[str, Any]:
    rows, counts = select_new(stamps)
    windows = window_ticks(rows)
    return {
        "ns_per_tick": ns_per_tick,
        "counts": counts,
        "out_of_order": int((np.diff(rows[:, list(STAMPS)], axis=1) < 0).any(axis=1).sum()) if rows.size else 0,
        "windows": {name: stats_ns(values, ns_per_tick) for name, values in windows.items()},
    }


def table(rep: dict[str, Any]) -> str:
    lines = [
        f"ns/tick {rep['ns_per_tick']:.6f}; counts {rep['counts']}; out-of-order rows {rep['out_of_order']}",
        "",
        "| window | n | P50 us | P99 us | P99.9 us | max us |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, s in rep["windows"].items():
        if not s.get("n"):
            lines.append(f"| {name} | 0 | - | - | - | - |")
            continue
        cells = (s["p50_ns"], s["p99_ns"], s["p99.9_ns"], s["max_ns"])
        lines.append(f"| {name} | {s['n']} | " + " | ".join(f"{c / 1000.0:.3f}" for c in cells) + " |")
    return "\n".join(lines)


def listing(stamps: np.ndarray, ns_per_tick: float, last: int) -> str:
    rows, _ = select_new(stamps)
    rows = rows[-last:] if last > 0 else rows[:0]
    windows = window_ticks(rows)
    lines = ["cmd_id window_us raw_us"]
    for i in range(rows.shape[0]):
        lines.append(
            f"{int(rows[i, WR.WR_CMD_ID])} {windows['window'][i] * ns_per_tick / 1000.0:.3f} "
            f"{windows['raw'][i] * ns_per_tick / 1000.0:.3f}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dump", help="an .npz file written by WindowRecorder.dump")
    parser.add_argument("--ns-per-tick", type=float, default=None, help="override the dump's TSC rate")
    parser.add_argument("--list", type=int, default=0, help="also print the per-NEW window of the last N orders")
    parser.add_argument("--json", action="store_true", help="print the report as JSON instead of a table")
    args = parser.parse_args(argv)
    stamps, rate, meta = WR.load_dump(args.dump)
    ns_per_tick = rate if args.ns_per_tick is None else args.ns_per_tick
    if ns_per_tick <= 0:
        parser.error("the dump has no TSC rate; pass --ns-per-tick")
    rep = report(stamps, ns_per_tick)
    rep["dump"] = meta
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(table(rep))
        if meta["recorded"] > meta["capacity"]:
            sys.stderr.write(f"ring wrapped: {meta['recorded']} recorded, last {meta['capacity']} kept\n")
    if args.list > 0:
        print(listing(stamps, ns_per_tick, args.list))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
