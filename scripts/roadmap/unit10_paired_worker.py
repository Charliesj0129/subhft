"""One benchmark process of the paired performance gate, pinned to one CPU.

It imports the code of one source tree and then answers one JSON request per
line: set up a benchmark, or time k operations of it. It never runs on its own;
unit10_paired_gate.py starts one for the baseline tree and one for the
candidate tree.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import sys
from pathlib import Path
from time import perf_counter_ns
from typing import Any


def timed_block(run: Any, k: int, slow: float) -> int:
    """Nanoseconds for k operations, made slower by the fraction slow.

    The slowdown is real work: round(k * slow) extra operations when that is a
    whole number, otherwise a busy wait of slow times the measured block.
    """
    extra = round(k * slow)
    if slow and extra >= 1 and abs(k * slow - extra) < 1e-6:
        return run(k + extra)
    elapsed = run(k)
    if not slow:
        return elapsed
    start = perf_counter_ns()
    while perf_counter_ns() - start < slow * elapsed:
        pass
    return elapsed + perf_counter_ns() - start


def load_tree(root: Path) -> None:
    sys.path[:0] = [str(root / "src"), str(root), str(root / "tests" / "benchmark")]
    import hft_platform

    loaded = [Path(entry).resolve() for entry in hft_platform.__path__]
    if not loaded or not loaded[0].is_relative_to(root):
        raise RuntimeError(f"hft_platform came from {loaded}, not from {root}")


def answer(cases: dict[str, Any], runs: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    name = request["case"]
    if request["do"] == "setup":
        runs[name] = cases[name]()
        runs[name](1)
        gc.collect()
        gc.freeze()
        return {}
    gc.collect()
    runs[name](max(1, request["k"] // 5))
    return {"ns": timed_block(runs[name], request["k"], request["slow"])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--cpu", type=int, required=True)
    args = parser.parse_args()
    os.sched_setaffinity(0, {args.cpu})
    reply = os.fdopen(os.dup(1), "w")
    silence = os.open(os.devnull, os.O_WRONLY)
    os.dup2(silence, 1)
    load_tree(args.root.resolve())
    from unit10_paired_cases import CASES

    runs: dict[str, Any] = {}
    for line in sys.stdin:
        try:
            response = answer(CASES, runs, json.loads(line))
        except Exception as exc:
            response = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(response), file=reply, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
