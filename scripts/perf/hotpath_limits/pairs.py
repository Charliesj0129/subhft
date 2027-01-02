"""Interleaved A/B runs of e2e.py (or stage_bench.py) on one pinned P core, with a bootstrap CI of B/A.

Each pair runs A then B, or B then A (alternating), in fresh processes, so
drift in clock speed and background load lands on both sides. Reports, per
metric, the median over pairs of B/A and a 95% bootstrap interval of that
median, and whether every run of a side produced the same digest.

Usage: python pairs.py --a <treeA> --b <treeB> --pairs 30 [--script e2e.py] [-- extra args]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
PY = sys.executable


def run(tree: str, script: str, extra: list[str]) -> dict:
    env = dict(os.environ, NUMBA_CACHE_DIR=str(Path(tree) / ".numba_cache"), PYTHONUTF8="1")
    out = subprocess.run(
        [PY, str(HERE / script), "--src", str(Path(tree) / "src"), *extra],
        capture_output=True,
        text=True,
        env=env,
        timeout=1800,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr[-3000:])
    return json.loads(out.stdout.strip().splitlines()[-1])


def flat(d: dict, prefix: str = "") -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in d.items():
        if isinstance(v, dict) and k not in ("env", "mem"):
            out.update(flat(v, f"{prefix}{k}."))
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and (prefix or k.endswith("tsc")):
            out[f"{prefix}{k}"] = float(v)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True)
    ap.add_argument("--b", required=True)
    ap.add_argument("--pairs", type=int, default=30)
    ap.add_argument("--script", default="e2e.py")
    ap.add_argument("--out", default=None)
    ap.add_argument("extra", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    extra = [x for x in args.extra if x != "--"]
    runs: list[tuple[dict, dict]] = []
    t0 = time.time()
    for i in range(args.pairs):
        if i % 2 == 0:
            a = run(args.a, args.script, extra)
            b = run(args.b, args.script, extra)
        else:
            b = run(args.b, args.script, extra)
            a = run(args.a, args.script, extra)
        runs.append((a, b))
        if args.out:
            Path(args.out + ".raw.jsonl").open("a", encoding="utf-8").write(json.dumps([a, b]) + "\n")
    rng = np.random.default_rng(0)
    fa = [flat(a) for a, _ in runs]
    fb = [flat(b) for _, b in runs]
    report = {}
    for key in fa[0]:
        if key not in fb[0] or "n" == key.split(".")[-1]:
            continue
        r = np.array([y[key] / x[key] for x, y in zip(fa, fb) if x.get(key) and key in y])
        if not len(r):
            continue
        boots = np.median(rng.choice(r, (5000, len(r))), axis=1)
        report[key] = {
            "a_median": float(np.median([x[key] for x in fa])),
            "b_median": float(np.median([y[key] for y in fb])),
            "ratio_b_over_a": float(np.median(r)),
            "ci95": [float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))],
        }
    da = {a["digest"] for a, _ in runs}
    db = {b["digest"] for _, b in runs}
    summary = {
        "a": args.a,
        "b": args.b,
        "pairs": args.pairs,
        "extra": extra,
        "digests_a": sorted(da),
        "digests_b": sorted(db),
        "identical_output": len(da) == 1 and da == db,
        "metrics": report,
        "env_first": runs[0][0].get("env"),
        "wall_s": round(time.time() - t0, 1),
    }
    text = json.dumps(summary, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
