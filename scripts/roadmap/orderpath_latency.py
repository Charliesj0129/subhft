"""Compiled order path: admission-window latency W1 and W2 (P1 measurement; nothing is wired).

Each NEW command carries three raw TSC stamps (hotpath/layout.py): CMD_T0_TSC is read at the top
of the per-intent loop in kernel.emit_intents, before risk; CMD_DONE_TSC is read just before the
row is published; CMD_TAKE_TSC is read by kernel.take_cmd when the consumer observes the published
row. Windows, converted with HotPathEngine.ns_per_tick:

  W1   CMD_DONE_TSC - CMD_T0_TSC      intent start -> command published
  W2   CMD_TAKE_TSC - CMD_T0_TSC      intent start -> consumer takes the slot
  ING  CMD_DONE_TSC - CMD_INGEST_TSC  event committed to the ring -> command published

Rig: the real HotPathEngine and compiled kernel on its own thread, a nogil producer that commits
synthetic two-sided books at a fixed gap (each alternate book moves both quotes, so R47 emits a
BUY and a SELL NEW per book), and a nogil consumer thread that spins on take_cmd. Only the
harness opens risk (K_TRADING_ENABLED and a valid rk row) and widens R47's max_pos and cooldown so
every book quotes; the kernel, risk check and command writer are untouched. No broker, network or
production host is contacted and HFT_ORDER_MODE is forced to disabled for this process.

Read the numbers with these limits in mind: WSL2 guest, no CPU isolation, no frequency pinning,
other tenants on the host; rdtsc is the non-serializing llvm.readcyclecounter, so a stamp can move
by a few tens of cycles around its neighbours, and TSCs are assumed synchronized across the
pinned cores; the consumer spins (no wake-up latency); the workload is NEW only, no cancels.

Usage:
  uv run python scripts/roadmap/orderpath_latency.py --runs 3 --warmup 100000 \
      --measured 1000000 --gap-us 100 --json orderpath_latency.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import numba
import numpy as np
from numba import njit

from hft_platform.hotpath import layout as L
from hft_platform.hotpath import r47 as K
from hft_platform.hotpath import risk as R
from hft_platform.hotpath._intrinsics import cpu_relax, load_acquire, rdtsc, read_tsc
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.kernel import take_cmd
from hft_platform.hotpath.layout import (
    CMD_DONE_TSC,
    CMD_INGEST_TSC,
    CMD_KIND,
    CMD_T0_TSC,
    CMD_TAKE_TSC,
    EV_EXCH_TS,
)
from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_commit
from hft_platform.order.command_consumer import AdapterOrderBuilder, CommandConsumer, take_checked

R47_PARAMS: dict[str, Any] = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 0,
    "stale_quote_max_ticks": 3,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 10**9,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}
ENV_CLEARED = (
    "HFT_STALE_EVENT_THRESHOLD_MS",
    "HFT_LOB_LOCAL_TS",
    "HFT_TRADE_CLASSIFICATION_ENABLED",
    "HFT_DEFAULT_INTENT_TTL_MS",
    "HFT_MD_SYNTHETIC_SIDE",
    "HFT_STATS_TUPLE",
    "HFT_LOB_STATS_MODE",
)
SYMBOL = "TMFL6"
PRICE_SCALE = 10_000
MIDS = (33_000, 33_002)
HALF_SPREAD_PTS = 3
LEVEL_QTY = 3
REC_COLUMNS = 5
PERCENTILES = (50.0, 99.0, 99.9, 99.99)
WINDOWS = ("W1", "W2", "ING")
COMMAND_WINDOWS = (*WINDOWS, "TD")
COMMAND_IDLE_SLEEP_NS = 100_000
COMMAND_SPIN_NS = 50_000
SPIN_BUDGET = 2_000_000_000
DEFAULT_CPUS = (2, 4, 6)
CAVEATS = (
    "WSL2 guest on a shared workstation: no CPU isolation, no frequency pinning, no host tuning.",
    "rdtsc is llvm.readcyclecounter (non-serializing); stamps can shift by tens of cycles.",
    "TSC is assumed invariant and synchronized across the pinned cores (cross-core deltas rely on it).",
    "The consumer spins on take_cmd, so W2 has no thread wake-up cost; it is a floor, not a forecast.",
    "Workload is NEW intents only (BUY and SELL per book), R47 cooldown 0 and max_pos 1e9 in the harness.",
    "Producer gap is a fixed interval, not a market arrival process; ING includes event-ring wait.",
)
COMMAND_CAVEATS = (
    "--consumer-impl command: the real CommandConsumer thread (order/command_consumer.py), not the pure spin.",
    "It spins 50 us after the last activity, then polls once per 100 us sleep: a command that arrives after a quiet "
    "gap longer than the spin window includes the sleep wake-up in W2 (gap-us above ~25 is the sleep regime).",
    "HALT and deadline are re-checked inside the compiled take; the builder makes a real OrderIntent and OrderCommand "
    "from the ints, the dispatcher is a no-op stamp: no broker, adapter or network is reached.",
    "TD = a Python read_tsc() inside the dispatcher minus CMD_TAKE_TSC: the checks plus the order build plus the "
    "dispatch call, GIL-bound; read_tsc() is a numba call, so TD includes about one dispatcher call of overhead.",
)


@njit(nogil=True)
def produce(slots, cursors, mask, tmpl, n_events, gap_tsc, ts0, spin_budget, out):
    """Commit n_events books at least gap_tsc apart; out[0] counts full-ring spins, out[1] events pushed."""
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
        src = tmpl[i & 1]
        for j in range(row.shape[0]):
            row[j] = src[j]
        row[EV_EXCH_TS] = ts0 + i
        ring_commit(slots, cursors, mask, head)
        out[1] += 1
        next_t = rdtsc() + gap_tsc
    return out[1]


@njit(nogil=True)
def consume(slots, cursors, mask, rec, stop, use_pause):
    """Spin on take_cmd and record kind, ingest, t0, t1, take per command; returns the count, -1 on a bad ring.

    use_pause issues a PAUSE between empty polls; 0 polls the ring in a pure busy loop.
    """
    out = np.zeros(slots.shape[1], dtype=np.int64)
    n = 0
    cap = rec.shape[0]
    while n < cap:
        idx = take_cmd(slots, cursors, mask, out)
        if idx == -2:
            return -1
        if idx < 0:
            if load_acquire(stop, 0) != 0:
                break
            if use_pause != 0:
                cpu_relax()
            continue
        rec[n, 0] = out[CMD_KIND]
        rec[n, 1] = out[CMD_INGEST_TSC]
        rec[n, 2] = out[CMD_T0_TSC]
        rec[n, 3] = out[CMD_DONE_TSC]
        rec[n, 4] = out[CMD_TAKE_TSC]
        n += 1
    return n


@dataclass(frozen=True)
class Cpus:
    kernel: int | None
    producer: int | None
    consumer: int | None

    def pinned(self) -> list[int]:
        return [c for c in (self.kernel, self.producer, self.consumer) if c is not None]


def prepare_environment() -> None:
    for name in ENV_CLEARED:
        os.environ.pop(name, None)
    os.environ["HFT_EVENT_MODE"] = "event"
    os.environ["HFT_ORDER_MODE"] = "disabled"


def open_risk(eng: HotPathEngine) -> None:
    """Permissive control state, in this harness only: trading on, one valid risk row, symbol 0 enabled."""
    eng.ctl[R.K_TRADING_ENABLED] = 1
    eng.ctl[R.K_MAX_LOTS] = 10**9
    eng.ctl[R.K_DL_OPEN_OK] = 1
    eng.ctl[R.K_DL_VALID_UNTIL] = 2**62
    eng.ctl[R.K_DL_BOUNDARY] = 2**62
    eng.ctl[R.K_PUBLISH_MAX_AGE] = 2**62
    eng.rk[0, R.RK_VALID] = 1
    eng.rk[0, R.RK_PRICE_CAP] = 10**15
    eng.rk[0, R.RK_MAX_NOTIONAL] = 10**17
    eng.rk[0, R.RK_PER_SYM_NOTIONAL] = 10**17
    eng.rk[0, R.RK_MULT] = 10
    if not eng.push_feedback(L.FBK_SYMBOL_ENABLE, 0, v0=1):
        raise RuntimeError("feedback ring refused the symbol enable")


def event_templates() -> np.ndarray:
    """Two alternating books, equal level quantities (no queue-imbalance widening), quotes 2 points apart."""
    tmpl = np.zeros((2, L.EVENT_WIDTH), dtype=np.int64)
    for i, mid in enumerate(MIDS):
        row = tmpl[i]
        row[L.EV_KIND] = L.KIND_BIDASK
        row[L.EV_SYM] = 0
        row[L.EV_N_BID] = L.MAX_LEVELS
        row[L.EV_N_ASK] = L.MAX_LEVELS
        for k in range(L.MAX_LEVELS):
            row[L.EV_BID_PX + k] = (mid - HALF_SPREAD_PTS - k) * PRICE_SCALE
            row[L.EV_BID_QTY + k] = LEVEL_QTY
            row[L.EV_ASK_PX + k] = (mid + HALF_SPREAD_PTS + 1 + k) * PRICE_SCALE
            row[L.EV_ASK_QTY + k] = LEVEL_QTY
    return tmpl


def sibling_cpus(cpu: int) -> set[int]:
    try:
        with open(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list", encoding="ascii") as f:
            text = f.read().strip()
    except OSError:
        return set()
    out: set[int] = set()
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    out.discard(cpu)
    return out


def plan_cpus(spec: str | None) -> tuple[Cpus, str]:
    allowed = set(os.sched_getaffinity(0))
    if spec == "none":
        return Cpus(None, None, None), "unpinned (requested)"
    wanted = tuple(int(x) for x in spec.split(",")) if spec else DEFAULT_CPUS
    if len(wanted) != 3 or len(set(wanted)) != 3:
        raise SystemExit("--cpus needs three distinct CPUs: kernel,producer,consumer")
    if not set(wanted) <= allowed:
        if spec:
            raise SystemExit(f"--cpus {spec} is not inside this process's affinity")
        return Cpus(None, None, None), "unpinned (default CPUs not available)"
    return Cpus(*wanted), f"kernel={wanted[0]} producer={wanted[1]} consumer={wanted[2]}"


def reserve_cpus(cpus: Cpus) -> list[int]:
    """Keep this (main, GIL-holding) thread off the pinned CPUs and their hyperthread siblings."""
    allowed = set(os.sched_getaffinity(0))
    keep_off = set(cpus.pinned())
    for cpu in cpus.pinned():
        keep_off |= sibling_cpus(cpu)
    rest = allowed - keep_off
    if rest and keep_off:
        os.sched_setaffinity(0, rest)
    return sorted(keep_off & allowed)


def run_pinned(cpu: int | None, fn: Callable[..., Any], args: tuple, sink: list) -> None:
    if cpu is not None:
        os.sched_setaffinity(0, {cpu})
    sink.append(fn(*args))


def warm_harness_kernels(tmpl: np.ndarray, command: bool = False) -> None:
    events = SpscRing(1 << 4, L.EVENT_WIDTH)
    cmds = SpscRing(1 << 4, L.CMD_WIDTH)
    out = np.zeros(2, dtype=np.int64)
    if command:
        ctl, _ = R.new_control(1)
        take_checked(cmds.slots, cmds.cursors, cmds.mask, np.zeros(L.CMD_WIDTH, dtype=np.int64), ctl, np.zeros(4), 0)
        read_tsc()
    produce(events.slots, events.cursors, events.mask, tmpl, 0, 0, 0, 1, out)
    consume(
        cmds.slots, cmds.cursors, cmds.mask, np.zeros((0, REC_COLUMNS), dtype=np.int64), np.ones(4, dtype=np.int64), 1
    )


def stats_ns(values: np.ndarray) -> dict[str, float]:
    p = np.percentile(values, PERCENTILES, method="higher")
    return {
        "n": int(values.size),
        "p50_ns": round(float(p[0]), 2),
        "p99_ns": round(float(p[1]), 2),
        "p99.9_ns": round(float(p[2]), 2),
        "p99.99_ns": round(float(p[3]), 2),
        "max_ns": round(float(values.max()), 2),
        "min_ns": round(float(values.min()), 2),
        "mean_ns": round(float(values.mean()), 2),
    }


def windows_ns(rec: np.ndarray, ns_per_tick: float, dispatch_tsc: np.ndarray | None = None) -> dict[str, np.ndarray]:
    t0, t1, take, ingest = rec[:, 2], rec[:, 3], rec[:, 4], rec[:, 1]
    out = {
        "W1": (t1 - t0).astype(np.float64) * ns_per_tick,
        "W2": (take - t0).astype(np.float64) * ns_per_tick,
        "ING": (t1 - ingest).astype(np.float64) * ns_per_tick,
    }
    if dispatch_tsc is not None:
        out["TD"] = (dispatch_tsc - take).astype(np.float64) * ns_per_tick
    return out


def wait_for(predicate: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


def build_command_consumer(
    eng: HotPathEngine,
    rec: np.ndarray,
    dispatch_tsc: np.ndarray,
    taken: list[int],
    aborted: list[Any],
    others: list[Any],
    cpu: int | None,
) -> CommandConsumer:
    """The real CommandConsumer on the engine's ring; records the same five columns as consume, plus the dispatch stamp."""
    stamp = [0]
    cap = rec.shape[0]

    def dispatch(cmd: Any) -> None:
        stamp[0] = int(read_tsc())

    def observe(row: np.ndarray, verdict: int) -> None:
        n = taken[0]
        if n < cap:
            rec[n, 0] = row[CMD_KIND]
            rec[n, 1] = row[CMD_INGEST_TSC]
            rec[n, 2] = row[CMD_T0_TSC]
            rec[n, 3] = row[CMD_DONE_TSC]
            rec[n, 4] = row[CMD_TAKE_TSC]
            dispatch_tsc[n] = stamp[0]
        taken[0] = n + 1

    return CommandConsumer.from_engine(
        eng,
        builder=AdapterOrderBuilder("R47", eng.symbols),
        dispatch=dispatch,
        on_abort=aborted.append,
        on_other=others.append,
        observer=observe,
        spin_ns=COMMAND_SPIN_NS,
        idle_sleep_ns=COMMAND_IDLE_SLEEP_NS,
        cpu=cpu,
    )


def run_once(args: argparse.Namespace, cpus: Cpus, tmpl: np.ndarray, run_index: int) -> dict[str, Any]:
    total = args.warmup + args.measured
    n_events = (total + 1) // 2
    eng = HotPathEngine(
        [SYMBOL],
        [PRICE_SCALE],
        R47_PARAMS,
        event_capacity=1 << 16,
        command_capacity=1 << 14,
        feedback_capacity=1 << 10,
    )
    open_risk(eng)
    eng.drain()
    initial_rate = eng.ns_per_tick
    rec = np.zeros((total, REC_COLUMNS), dtype=np.int64)
    stop = np.zeros(4, dtype=np.int64)
    prod_out = np.zeros(2, dtype=np.int64)
    gap_tsc = int(args.gap_us * 1000.0 / eng.ns_per_tick)
    cmds, events = eng.cmds, eng.events
    consumer_sink: list[Any] = []
    producer_sink: list[Any] = []
    commander: CommandConsumer | None = None
    dispatch_tsc = np.zeros(total, dtype=np.int64)
    taken_count = [0]
    aborted: list[Any] = []
    others: list[Any] = []
    if args.consumer_impl == "command":
        commander = build_command_consumer(eng, rec, dispatch_tsc, taken_count, aborted, others, cpus.consumer)
    consumer = threading.Thread(
        target=run_pinned,
        args=(
            cpus.consumer,
            consume,
            (cmds.slots, cmds.cursors, cmds.mask, rec, stop, int(args.consumer_spin == "pause")),
            consumer_sink,
        ),
        name="orderpath-consumer",
    )
    producer = threading.Thread(
        target=run_pinned,
        args=(
            cpus.producer,
            produce,
            (events.slots, events.cursors, events.mask, tmpl, n_events, gap_tsc, 1, SPIN_BUDGET, prod_out),
            producer_sink,
        ),
        name="orderpath-producer",
    )
    eng.start(cpu=cpus.kernel)
    if commander is not None:
        commander.start()
    else:
        consumer.start()
    time.sleep(0.05)
    started = time.monotonic()
    producer.start()
    while producer.is_alive():
        eng.reanchor_clock()
        producer.join(0.005)
    drained = wait_for(lambda: events.depth() == 0, 30.0)
    if commander is not None:
        wait_for(lambda: taken_count[0] >= total, 30.0)
        commander.stop(abort_pending=False)
    else:
        consumer.join(30.0)
        if consumer.is_alive():
            stop[0] = 1
            consumer.join(5.0)
    elapsed = time.monotonic() - started
    eng.reanchor_clock()
    eng.stop()
    g = eng.state["g"]
    taken = taken_count[0] if commander is not None else (int(consumer_sink[0]) if consumer_sink else -1)
    counters = {
        "events_pushed": int(prod_out[1]),
        "producer_full_ring_spins": int(prod_out[0]),
        "kernel_events": int(g[K.G_EVENTS]),
        "kernel_quotes": int(g[K.G_QUOTES]),
        "kernel_slow": int(g[K.G_SLOW]),
        "kernel_reject": int(g[K.G_REJECT]),
        "kernel_cmd_ring_full": int(g[K.G_CMD_FULL]),
        "commands_taken": taken,
        "event_ring_drained": bool(drained),
        "wall_s": round(elapsed, 2),
    }
    if commander is not None:
        counters["command_consumer"] = commander.stats()
    problems = []
    if commander is not None and (aborted or others or commander.died is not None):
        problems.append(
            f"command consumer aborted {len(aborted)}, routed {len(others)} others, died={commander.died!r}"
        )
    if prod_out[1] != n_events or not producer_sink or producer_sink[0] != n_events:
        problems.append("producer did not push every event")
    if taken != total:
        problems.append(f"consumer took {taken} commands, expected {total}")
    if counters["kernel_slow"] or counters["kernel_reject"] or counters["kernel_cmd_ring_full"]:
        problems.append("kernel diverted or refused intents")
    if taken == total and not (rec[:, 0] == L.OP_NEW).all():
        problems.append("a command that is not OP_NEW was taken")
    if problems:
        raise RuntimeError(f"run {run_index} invalid: {'; '.join(problems)}; counters={counters}")
    ns_per_tick = eng.ns_per_tick
    measured = rec[args.warmup :]
    w = windows_ns(measured, ns_per_tick, dispatch_tsc[args.warmup :] if commander is not None else None)
    return {
        "run": run_index,
        "ns_per_tick_initial": initial_rate,
        "ns_per_tick_final": ns_per_tick,
        "counters": counters,
        "order_violations": {
            "t1_before_t0": int((measured[:, 3] < measured[:, 2]).sum()),
            "take_before_t1": int((measured[:, 4] < measured[:, 3]).sum()),
            "t0_unstamped": int((measured[:, 2] <= 0).sum()),
        },
        "windows": {name: stats_ns(w[name]) for name in w},
        "_samples": w,
    }


def environment(cpus: Cpus, pin_note: str, reserved: list[int]) -> dict[str, Any]:
    model, flags = "", ""
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("model name") and not model:
                    model = line.split(":", 1)[1].strip()
                if line.startswith("flags") and not flags:
                    flags = line.split(":", 1)[1]
    except OSError:
        pass
    return {
        "python": platform.python_version(),
        "numba": numba.__version__,
        "numpy": np.__version__,
        "platform": platform.platform(),
        "wsl2": "microsoft" in platform.release().lower(),
        "cpu_model": model,
        "logical_cpus": os.cpu_count(),
        "constant_tsc": "constant_tsc" in flags,
        "nonstop_tsc": "nonstop_tsc" in flags,
        "pinning": pin_note,
        "cpus_kept_off_main_thread": reserved,
        "timer": "llvm.readcyclecounter (rdtsc, non-serializing)",
        "isolation": "none (no isolcpus, no governor or frequency control)",
    }


def pool(runs: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    return {name: stats_ns(np.concatenate([r["_samples"][name] for r in runs])) for name in runs[0]["_samples"]}


def markdown(report: dict[str, Any]) -> str:
    cfg = report["config"]
    lines = [
        f"consumer: {cfg['consumer_impl']}, spin: {cfg['consumer_spin']}; producer gap: {cfg['gap_us']} us; "
        f"warm-up {cfg['warmup_commands']} then {cfg['measured_commands']} measured NEW commands per run",
        "",
        "| Run | Window | n | P50 us | P99 us | P99.9 us | P99.99 us | max us |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]

    def row(label: str, name: str, s: dict[str, float]) -> str:
        cells = (s["p50_ns"], s["p99_ns"], s["p99.9_ns"], s["p99.99_ns"], s["max_ns"])
        return f"| {label} | {name} | {s['n']} | " + " | ".join(f"{c / 1000.0:.3f}" for c in cells) + " |"

    for run in report["runs"]:
        for name, stats in run["windows"].items():
            lines.append(row(str(run["run"]), name, stats))
    for name, stats in report["pooled"].items():
        lines.append(row("pooled", name, stats))
    lines.append("")
    lines.append("Limits: " + " ".join(report["caveats"]))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=100_000, help="NEW commands discarded per run")
    parser.add_argument("--measured", type=int, default=1_000_000, help="NEW commands measured per run")
    parser.add_argument("--gap-us", type=float, default=100.0, help="minimum gap between committed books")
    parser.add_argument(
        "--consumer-spin",
        choices=("pause", "busy"),
        default="pause",
        help="empty-poll loop of the consumer: with a PAUSE instruction (as the kernel idle loop) or pure busy",
    )
    parser.add_argument(
        "--consumer-impl",
        choices=("spin", "command"),
        default="spin",
        help="spin: the pure nogil take_cmd loop (default); command: the real order/command_consumer.py thread",
    )
    parser.add_argument("--cpus", default=None, help="kernel,producer,consumer logical CPUs, or 'none'")
    parser.add_argument("--json", default=None, help="write the JSON report here (default: print it to stdout)")
    args = parser.parse_args()
    if args.runs < 1 or args.warmup < 0 or args.measured < 1 or args.gap_us <= 0:
        parser.error("--runs and --measured must be positive, --warmup non-negative, --gap-us positive")
    prepare_environment()
    cpus, pin_note = plan_cpus(args.cpus)
    reserved = reserve_cpus(cpus)
    tmpl = event_templates()
    warm_harness_kernels(tmpl, args.consumer_impl == "command")
    runs = []
    for index in range(1, args.runs + 1):
        result = run_once(args, cpus, tmpl, index)
        runs.append(result)
        sys.stderr.write(f"run {index}/{args.runs} done: {result['counters']}\n")
    caveats = list(CAVEATS)
    if args.consumer_impl == "command":
        caveats = [c for c in caveats if "spins on take_cmd" not in c] + list(COMMAND_CAVEATS)
    report = {
        "schema": 1,
        "environment": environment(cpus, pin_note, reserved),
        "config": {
            "runs": args.runs,
            "warmup_commands": args.warmup,
            "measured_commands": args.measured,
            "gap_us": args.gap_us,
            "consumer_spin": args.consumer_spin,
            "consumer_impl": args.consumer_impl,
            "r47_params": R47_PARAMS,
            "command": " ".join(sys.argv),
        },
        "runs": [{k: v for k, v in r.items() if k != "_samples"} for r in runs],
        "pooled": pool(runs),
        "caveats": caveats,
    }
    print(markdown(report))
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
