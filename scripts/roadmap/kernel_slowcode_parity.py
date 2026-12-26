"""P5 acceptance: kernel risk_decide_new vs the real Python RiskEngine over random states.

Builds the same rig as tests/unit/hotpath/test_hotpath_slowcode_parity.py (real RiskEngine with a
pending provider, real StormGuard, RiskPublisher, compiled kernel arrays, one injected clock),
draws random states from the same dimensions as the unit fuzz (prices around every limit edge,
StormGuard state, back-pressure, daily-loss state incl. stale marks, soft/hard limits,
boundary crossings, expiry windows, net position, pending buys/sells), and compares the kernel
decision with RiskEngine.evaluate on every case.

Population: control-plane heartbeat fresh (delta <= max age). A stale control plane is an outage
of the kernel's inputs, not a Python decision state; it is sampled separately (--stale-cases) and
reported, never gated.

Gate (exit 1 on failure): false approvals == 0, reason mismatches == 0, daily-loss mutation
mismatches == 0, and false rejects / cases <= 1e-6 over at least --cases cases.

Usage:
  UV_OFFLINE=1 uv run --no-sync python -u scripts/roadmap/kernel_slowcode_parity.py --cases 10000000 --workers 2
"""

from __future__ import annotations

import argparse
import json
import logging
import multiprocessing as mp
import random
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _quiet() -> None:
    import structlog

    logging.disable(logging.CRITICAL)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))


def _build(config: str, tmp: Path):
    import pytest

    from tests.unit.hotpath import test_hotpath_risk_parity as base
    from tests.unit.hotpath import test_hotpath_slowcode_parity as p5

    patch = pytest.MonkeyPatch()
    base.hermetic_env(patch)
    tmp.mkdir(parents=True, exist_ok=True)
    rig = p5.SlowRig(config, base.config_for(config, tmp), patch)
    return base, p5, rig


def _draw(rnd: random.Random, base, rig, fresh: bool):
    thr = rig.thr
    total = rnd.choice(rig.totals)
    shape = rnd.choice(("open", "complete", "incomplete"))
    du = rnd.choice((0, 1_000_000, -1_000_000, 123))
    split = rnd.choice((0, 1, -1, 2_500_000))
    day_open = 0 if shape == "open" else rnd.choice((0, 500_000, 3_000_000))

    def flag(k: int) -> bool:
        return rnd.random() < k / 10

    dl = base.DLState(
        acc0=total - du - split,
        acc1=split,
        unreal=du + day_open,
        day_open=day_open,
        known=shape != "open",
        complete=shape == "complete",
        mark_pending=flag(1),
        stale=flag(4),
        last_total=rnd.choice(rig.totals),
        grace_g=rnd.choice((-2, -1, 0, 1, 2, base.GRACE_NS, -base.GRACE_NS)),
        halt=flag(1),
        soft_active=flag(3),
        cooldown_off=rnd.choice((-1, 0, 1, 60_000_000_000, -60_000_000_000)),
        boundary_kind=rnd.choice((0, 0, 0, 1, 2)),
    )
    deltas = base.DELTAS[:-1] if fresh else (base.MAX_AGE_NS + 1, 10 * base.MAX_AGE_NS)
    case = base.Case(
        sym=rnd.choice(base.SYMBOLS),
        side=rnd.choice((0, 1)),
        price=rnd.choice(rig.prices),
        qty=rnd.choice((1, 1, 2, 3)),
        net=rnd.randint(-3, 3),
        net_split=rnd.choice((0, 1, -1, 2)),
        sg_state=rnd.choice((0, 1, 2, 3)),
        hold=flag(2),
        bp_thr_us=rnd.choice((1_000_000, 1_000_000, 500_000, 0)),
        bp_silence=rnd.choice(base.BP_SILENCES),
        wall=rnd.choice(rig.walls),
        delta=rnd.choice(deltas),
        cold=False,
        dl=dl,
    )
    del thr
    return case, rnd.choice((0, 0, 0, 1, 2, 3)), rnd.choice((0, 0, 0, 1, 2, 3))


def _worker(args) -> dict:
    worker, cases, stale_cases, seed, config, tmp = args
    _quiet()
    base, p5, rig = _build(config, Path(tmp) / f"w{worker}")
    from hft_platform.hotpath import risk as hr

    rnd = random.Random(seed * 1_000_003 + worker)
    out = Counter()
    codes = Counter()
    examples: list[str] = []
    t0 = time.perf_counter()
    for i in range(cases + stale_cases):
        fresh = i < cases
        case, pb, ps = _draw(rnd, base, rig, fresh)
        r = p5.decide(rig, case, pb, ps)
        prefix = "" if fresh else "stale_"
        out[prefix + "cases"] += 1
        codes[r.code] += 1
        approved = bool(r.decision.approved)
        if r.code not in p5.FAIL_CLOSED and r.py_latch != r.kernel_latch:
            out[prefix + "latch_mismatch"] += 1
            if len(examples) < 5:
                examples.append(f"latch py={r.py_latch} k={r.kernel_latch} {case!r}")
        if r.requested:
            out[prefix + "dl_requests"] += 1
        if r.code == hr.R_OK:
            if not approved:
                out[prefix + "false_approve"] += 1
                if len(examples) < 5:
                    examples.append(f"false_approve {case!r} pb={pb} ps={ps} py={r.decision.reason_code!r}")
            continue
        if hr.SLOW_FIRST <= r.code <= hr.SLOW_LAST:
            out[prefix + "slow_code"] += 1
        if approved:
            out[prefix + "false_reject"] += 1
            if fresh and len(examples) < 5:
                examples.append(f"false_reject code={r.code} {case!r} pb={pb} ps={ps}")
            continue
        out[prefix + "true_reject"] += 1
        if r.code not in p5.FAIL_CLOSED:
            want = p5.expected_reason(r.code, case.sym, r.aux0, r.aux1)
            if r.decision.reason_code != want:
                out[prefix + "reason_mismatch"] += 1
                if len(examples) < 5:
                    examples.append(f"reason {r.decision.reason_code!r} != {want!r} {case!r}")
    out["seconds"] = round(time.perf_counter() - t0, 1)
    return {"counts": dict(out), "codes": {str(k): v for k, v in codes.items()}, "examples": examples}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", type=int, default=10_000_000)
    ap.add_argument("--stale-cases", type=int, default=10_000)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--seed", type=int, default=20261207)
    ap.add_argument("--config", default="prod", choices=("prod", "base", "prod_tuned"))
    ap.add_argument("--tmp", default=str(Path(tempfile.gettempdir()) / "kernel_slowcode_parity"))
    ns = ap.parse_args()
    per = [ns.cases // ns.workers + (1 if w < ns.cases % ns.workers else 0) for w in range(ns.workers)]
    stale = [ns.stale_cases // ns.workers for _ in range(ns.workers)]
    jobs = [(w, per[w], stale[w], ns.seed, ns.config, ns.tmp) for w in range(ns.workers)]
    t0 = time.perf_counter()
    if ns.workers == 1:
        results = [_worker(jobs[0])]
    else:
        with mp.get_context("spawn").Pool(ns.workers) as pool:
            results = pool.map(_worker, jobs)
    total: Counter = Counter()
    codes: Counter = Counter()
    examples: list[str] = []
    for res in results:
        total.update({k: v for k, v in res["counts"].items() if k != "seconds"})
        codes.update(res["codes"])
        examples += res["examples"]
    n = total["cases"]
    rate = total["false_reject"] / n if n else 1.0
    ok = (
        n >= ns.cases
        and total["false_approve"] == 0
        and total["reason_mismatch"] == 0
        and total["latch_mismatch"] == 0
        and total["slow_code"] == 0
        and rate <= 1e-6
    )
    report = {
        "config": ns.config,
        "seed": ns.seed,
        "cases": n,
        "false_reject": total["false_reject"],
        "false_reject_rate": rate,
        "false_approve": total["false_approve"],
        "reason_mismatch": total["reason_mismatch"],
        "latch_mismatch": total["latch_mismatch"],
        "slow_code": total["slow_code"],
        "true_reject": total["true_reject"],
        "dl_requests": total["dl_requests"],
        "stale": {k[len("stale_") :]: v for k, v in total.items() if k.startswith("stale_")},
        "codes": dict(sorted(codes.items(), key=lambda kv: int(kv[0]))),
        "worker_seconds": [r["counts"].get("seconds") for r in results],
        "wall_seconds": round(time.perf_counter() - t0, 1),
        "examples": examples[:10],
        "verdict": "PASS" if ok else "FAIL",
    }
    print(json.dumps(report, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
