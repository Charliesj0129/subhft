"""Differential check: hotpath/ledger.py (numba arena) against risk/pending_exposure.py.

Each seeded sequence builds a fresh PendingExposureLedger and a fresh kernel
arena with the same random capacities (1..64), then drives both with the same
random operations: admissions (zero, negative and MAX_QTY quantities, negative
and MAX limits, reduce-only), mark_sent, ack, terminal with and without
cumulative, reject_unsent, deals (partial, duplicate, conflicting, after
terminal, beyond the order), apply begin/finish/fail with right and stale
incidents, orphans, position initialisation (duplicates, capacity, near-MAX
values) and malformed identities. After every operation the returned decision
(record / None / exact exception message) and the complete ledger state are
compared: seq, next_order_id, duplicate_count, incidents and their scopes,
global fault, deal slots, buckets, positions, pending applies, every order,
every deal, every orphan and the lowest reclaimable order id. Any mismatch
stops the run with the seed, step and both states.

The run is pure CPU on this machine; nothing is contacted.

Usage:
  uv run python scripts/roadmap/kernel_ledger_diff.py diff --sequences 1000000 --workers 4 --seed 1
  uv run python scripts/roadmap/kernel_ledger_diff.py bench --n 200000
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter
from multiprocessing import Pool
from typing import Any

import numpy as np

from hft_platform.hotpath import ledger as K
from hft_platform.risk.pending_exposure import ExposureError, PendingExposureLedger

MAX = K.MAX_QTY
ACCOUNT = "A"
STRATEGIES = ("s0", "s1")
SYMBOLS = ("X0", "X1", "X2")
SIDES = ("BUY", "SELL", "HOLD")
STATE_CODE = {text: code for code, text in K.STATE_TEXT.items()}
DEAL_STATE_CODE = {text: code for code, text in K.DEAL_STATE_TEXT.items()}
MESSAGE_CODE = {text: code for code, text in {**K.FAULT_TEXT, **K.REJECT_TEXT}.items()}
S_INDEX = {name: i for i, name in enumerate(STRATEGIES)}
Y_INDEX = {name: i for i, name in enumerate(SYMBOLS)}
D_INDEX = {name: i for i, name in enumerate(SIDES)}


class Mismatch(AssertionError):
    pass


def deal_name(n: int) -> str:
    return f"d{n}" if n > 0 else ""


def deal_number(name: str) -> int:
    return int(name[1:])


def key_of(op: tuple) -> tuple:
    return (ACCOUNT, STRATEGIES[op[1]], SYMBOLS[op[2]], SIDES[op[3]], op[4])


def py_apply(led: PendingExposureLedger, op: tuple) -> tuple[int, int]:
    """Run op on the Python ledger: (code, issued order id or 0)."""
    kind = op[0]
    try:
        if kind == "admit":
            record = led.admit(
                (ACCOUNT, STRATEGIES[op[1]], SYMBOLS[op[2]], SIDES[op[3]]), op[4], op[5], op[6], bool(op[7])
            )
            return K.L_OK, record["order_id"]
        if kind == "set_spos":
            result = led.set_strategy_position(STRATEGIES[op[1]], SYMBOLS[op[2]], op[3])
        elif kind == "set_pos":
            result = led.set_position(ACCOUNT, STRATEGIES[op[1]], SYMBOLS[op[2]], op[3])
        elif kind == "orphan":
            result = led.orphan(
                ACCOUNT if op[1] else None, SYMBOLS[op[2]] if op[2] >= 0 else None, deal_name(op[3]), op[4]
            )
        else:
            key = key_of(op)
            if kind == "mark_sent":
                result = led.mark_sent(key)
            elif kind == "reject_unsent":
                result = led.reject_unsent(key)
            elif kind == "ack":
                result = led.ack(key, None, op[6] if op[5] else None, None)
            elif kind == "terminal":
                result = led.terminal(key, op[6] if op[5] else None)
            elif kind == "observe_deal":
                result = led.observe_deal(key, deal_name(op[5]), op[6])
            elif kind == "begin_apply":
                result = led.begin_apply(key, deal_name(op[5]))
            elif kind == "finish_apply":
                result = led.finish_apply(key, deal_name(op[5]), op[6])
            elif kind == "fail_apply":
                result = led.fail_apply(key, deal_name(op[5]), op[6])
            else:
                raise ValueError(kind)
    except ExposureError as exc:
        code = MESSAGE_CODE[str(exc)]
        if (code >= K.L_FAULT_FIRST) != (exc.record is not None):
            raise Mismatch(f"record presence differs from category for {exc}") from exc
        return code, 0
    return (K.L_NOOP if result is None else K.L_OK), 0


KERNEL_FN = {
    "admit": "ledger_admit",
    "set_spos": "ledger_set_strategy_position",
    "set_pos": "ledger_set_position",
    "orphan": "ledger_orphan",
    "mark_sent": "ledger_mark_sent",
    "reject_unsent": "ledger_reject_unsent",
    "ack": "ledger_ack",
    "terminal": "ledger_terminal",
    "observe_deal": "ledger_observe_deal",
    "begin_apply": "ledger_begin_apply",
    "finish_apply": "ledger_finish_apply",
    "fail_apply": "ledger_fail_apply",
}


def kernel_apply(module: Any, lg: np.ndarray, op: tuple) -> tuple[int, int]:
    """Run op on a kernel ledger module (compiled or interpreted): (code, issued id or 0)."""
    code = int(getattr(module, KERNEL_FN[op[0]])(lg, *op[1:]))
    return code, (int(lg[K.H_LAST_ID]) if op[0] == "admit" and code == K.L_OK else 0)


def py_state(led: PendingExposureLedger) -> dict:
    symbol_counts = [0] * len(SYMBOLS)
    global_count = 0
    for (account, symbol), count in led._scope_counts.items():
        if symbol is None:
            if account is not None:
                raise Mismatch("account-only scope cannot be expressed by the kernel")
            global_count += count
        else:
            symbol_counts[Y_INDEX[symbol]] += count
    orders = {}
    for key, order in led.orders.items():
        orders[key[4]] = (
            S_INDEX[key[1]],
            Y_INDEX[key[2]],
            D_INDEX[key[3]],
            order.q,
            order.w,
            order.u,
            order.a,
            order.c,
            order.d,
            STATE_CODE[order.state],
            len(order.deals),
            order.unresolved_orphans,
        )
    first = led._eligible.first()
    return {
        "seq": led.seq,
        "next_order_id": led.next_order_id,
        "duplicate_count": led.duplicate_count,
        "global_fault": led._global_fault,
        "global_count": global_count,
        "incidents": len(led._incidents),
        "deal_slots": led._deal_slots,
        "symbol_counts": tuple(symbol_counts),
        "first_eligible": 0 if first is None else first,
        "buckets": {(S_INDEX[k[1]], Y_INDEX[k[2]], D_INDEX[k[3]]): v for k, v in led._buckets.items()},
        "positions": {(S_INDEX[k[1]], Y_INDEX[k[2]]): v for k, v in led._positions.items()},
        "strategy_positions": {(S_INDEX[k[0]], Y_INDEX[k[1]]): v for k, v in led._strategy_positions.items()},
        "pending_applies": {(S_INDEX[k[0]], Y_INDEX[k[1]]): v for k, v in led._pending_applies.items()},
        "orders": orders,
        "deals": {
            deal_number(i): (d.key[4], d.qty, DEAL_STATE_CODE[d.state], d.incident) for i, d in led.deals.items()
        },
        "orphans": {
            deal_number(i): (v[0], 1 if v[1] else 0, Y_INDEX[v[2]] if v[2] else -1, v[3])
            for i, v in led._orphans.items()
        },
    }


class Generator:
    """Random operations biased toward reachable, boundary and malformed cases."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.bad = rng.choice((0.0, 0.0, 0.01, 0.03, 0.1))
        self.deal_pool = rng.choice((4, 8, 16))

    def qty(self) -> int:
        r = self.rng.random()
        if r < self.bad:
            return self.rng.choice((0, -1, MAX, MAX - 1, MAX // 2 + 1))
        return self.rng.randint(1, 4)

    def limit(self) -> int:
        r = self.rng.random()
        if r < self.bad / 2:
            return -1
        if r < 0.15:
            return MAX
        return self.rng.choice((0, 1, 2, 3, 5, 8, 20))

    def position(self) -> int:
        r = self.rng.random()
        if r < 0.1 and self.bad:
            return self.rng.choice((MAX, -MAX, MAX - 1, -(MAX - 1), K.INT64_MIN))
        return self.rng.randint(-6, 6)

    def scope_ids(self) -> tuple[int, int]:
        return self.rng.randrange(len(STRATEGIES)), self.rng.randrange(len(SYMBOLS))

    def order_key(self, led: PendingExposureLedger, issued: list) -> tuple[int, int, int, int]:
        rng = self.rng
        r = rng.random()
        if issued and (r < 0.97 or not self.bad):
            oid, st, sy, side = (
                issued[-rng.randint(1, min(len(issued), 6))] if rng.random() < 0.8 else rng.choice(issued)
            )
        else:
            st, sy = self.scope_ids()
            side = rng.randrange(2)
            oid = rng.choice((led.next_order_id, led.next_order_id, led.next_order_id + 3, 0, -1))
        if rng.random() < self.bad:
            choice = rng.randrange(3)
            if choice == 0:
                side = 2
            elif choice == 1:
                side = 1 - side
            else:
                sy = (sy + 1) % len(SYMBOLS)
        return st, sy, side, oid

    def deal(self) -> int:
        if self.rng.random() < self.bad / 2:
            return 0
        return self.rng.randint(1, self.deal_pool)

    def op(self, led: PendingExposureLedger, issued: list) -> tuple:
        rng = self.rng
        r = rng.random()
        if not self.bad and not issued and r >= 0.27:
            r = 0.0
        if r < 0.24:
            st, sy = self.scope_ids()
            side = 2 if rng.random() < self.bad / 4 else rng.randrange(2)
            return ("admit", st, sy, side, self.qty(), self.limit(), self.limit(), int(rng.random() < 0.3))
        if r < 0.27:
            st, sy = self.scope_ids()
            return (rng.choice(("set_spos", "set_pos")), st, sy, self.position())
        if r < 0.30 and (self.bad or rng.random() < 0.1):
            sym = rng.randrange(-1, len(SYMBOLS))
            return ("orphan", int(rng.random() < 0.7), sym, self.deal(), self.qty())
        if r < 0.62:
            st, sy, side, oid = self.order_key(led, issued)
            order = led.orders.get((ACCOUNT, STRATEGIES[st], SYMBOLS[sy], SIDES[side], oid))
            kind = rng.choice(("mark_sent", "mark_sent", "ack", "terminal", "terminal", "reject_unsent"))
            if kind in ("mark_sent", "reject_unsent"):
                return (kind, st, sy, side, oid)
            has = int(rng.random() < 0.65)
            if order is not None and rng.random() > self.bad:
                cum = order.c + rng.randint(0, order.w)
            else:
                cum = rng.choice((0, 1, 2, 5, -1, MAX))
            return (kind, st, sy, side, oid, has, cum)
        if r < 0.82:
            st, sy, side, oid = self.order_key(led, issued)
            order = led.orders.get((ACCOUNT, STRATEGIES[st], SYMBOLS[sy], SIDES[side], oid))
            deal = self.deal()
            known = led.deals.get(deal_name(deal))
            if known is not None and rng.random() < 0.5:
                qty = known.qty
            elif order is not None and rng.random() > self.bad:
                rest = order.q - order.d
                qty = rng.randint(1, rest) if rest > 0 else 1
            else:
                qty = self.qty()
            return ("observe_deal", st, sy, side, oid, deal, qty)
        kind = rng.choice(("begin_apply", "begin_apply", "finish_apply", "finish_apply", "fail_apply"))
        names = list(led.deals)
        if names and rng.random() > self.bad:
            name = rng.choice(names)
            known = led.deals[name]
            st, sy, side, oid = S_INDEX[known.key[1]], Y_INDEX[known.key[2]], D_INDEX[known.key[3]], known.key[4]
            deal = deal_number(name)
            incident = known.incident if rng.random() < 0.9 else known.incident + 1
        else:
            st, sy, side, oid = self.order_key(led, issued)
            deal = self.deal()
            incident = rng.randint(0, led.seq + 2)
        if kind == "begin_apply":
            return (kind, st, sy, side, oid, deal)
        return (kind, st, sy, side, oid, deal, incident)


def pre_tags(led: PendingExposureLedger, op: tuple) -> tuple[bool, bool, bool]:
    """(order terminal, deal already recorded, position nonzero) before an op, for coverage counts."""
    if op[0] == "admit":
        p = led._positions.get((ACCOUNT, STRATEGIES[op[1]], SYMBOLS[op[2]]))
        return False, False, bool(p)
    if op[0] != "observe_deal" or op[3] > 1:
        return False, False, False
    order = led.orders.get(key_of(op))
    return order is not None and order.state == "terminal", deal_name(op[5]) in led.deals, False


def count_tags(led: PendingExposureLedger, op: tuple, code: int, pre: tuple, tags: Counter) -> None:
    """Count the scenarios the acceptance criteria name."""
    kind = op[0]
    tags[f"{kind}:{code}"] += 1
    if kind == "admit" and op[7]:
        if code == K.L_OK:
            tags["reduce_only_admitted"] += 1
        elif code == K.L_REJ_LIMIT and pre[2]:
            tags["reduce_only_refused_with_position"] += 1
    if code in (K.F_ORDER_CAPACITY, K.F_DEAL_CAPACITY, K.F_RECLAIM_BUDGET, K.F_INCIDENT_CAPACITY):
        tags["capacity_fault"] += 1
    if code in (K.F_ADMIT_OVERFLOW, K.F_INVALID_INT, K.F_AGG_OVERFLOW):
        tags["overflow_or_invalid_int"] += 1
    if code == K.L_REJ_FROZEN:
        tags["frozen_scope_refused"] += 1
    if kind == "observe_deal":
        if code == K.L_OK and pre[0]:
            tags["deal_after_terminal"] += 1
        if code == K.L_NOOP and pre[1]:
            tags["duplicate_deal"] += 1
        if code == K.L_OK:
            order = led.orders.get(key_of(op))
            if order is not None and order.d < order.q:
                tags["partial_fill"] += 1
    if kind == "finish_apply" and code == K.L_OK:
        tags["applied"] += 1
    if led._global_fault:
        tags["global_fault_state"] += 1


def check_step(led: PendingExposureLedger, lg: np.ndarray, module: Any, op: tuple, where: str) -> int:
    """Apply op to both ledgers; raise Mismatch on any decision or state difference; return the code."""
    py_code, py_id = py_apply(led, op)
    k_code, k_id = kernel_apply(module, lg, op)
    if py_code != k_code or py_id != k_id:
        raise Mismatch(f"{where} op {op}: python {py_code}/{py_id} kernel {k_code}/{k_id}")
    left, right = py_state(led), K.export_state(lg)
    if left != right:
        diff = {k: (left[k], right[k]) for k in left if left[k] != right[k]}
        raise Mismatch(f"{where} op {op} code {py_code}: state differs {diff}")
    return py_code


def run_ops(ops: list, module: Any = K, **caps: int) -> tuple[list, PendingExposureLedger, np.ndarray]:
    """Drive an explicit op list through both ledgers with parity checks; return codes and both ledgers."""
    led = PendingExposureLedger(alias_capacity=1, **caps)
    lg = K.new_ledger(len(STRATEGIES), len(SYMBOLS), **caps)
    codes = [check_step(led, lg, module, op, f"step {i}") for i, op in enumerate(ops)]
    return codes, led, lg


def run_sequence(seed: int, module: Any = K, tags: Counter | None = None, record: list | None = None) -> int:
    """Drive one seeded sequence through both ledgers; return its op count or raise Mismatch.

    record, when given, receives (capacities, ops) so a caller can replay the same ops elsewhere.
    """
    rng = random.Random(seed)
    tight = rng.random() < 0.25
    caps = {
        "order_capacity": rng.choice((1, 2, 3, 4, 8, 64)),
        "bucket_capacity": rng.choice((1, 2, 3, 4, 6)) if tight else rng.choice((6, 8, 12, 64)),
        "deal_capacity": rng.choice((1, 2, 3, 4, 8, 64)),
        "incident_capacity": rng.choice((1, 2, 3)) if tight else rng.choice((8, 64, 1024)),
    }
    led = PendingExposureLedger(alias_capacity=1, **caps)
    lg = K.new_ledger(len(STRATEGIES), len(SYMBOLS), **caps)
    gen = Generator(rng)
    issued: list = []
    ops = []
    for st in range(len(STRATEGIES)):
        for sy in range(len(SYMBOLS)):
            if rng.random() < 0.9:
                value = gen.position() if rng.random() < 0.5 else 0
                ops.append(("set_spos", st, sy, value))
                if rng.random() < 0.95:
                    ops.append(("set_pos", st, sy, value if rng.random() < 0.7 else gen.position()))
    total = rng.randint(4, 40) if rng.random() < 0.95 else rng.randint(100, 400)
    step = 0
    limit = len(ops) + total
    while step < limit:
        if step >= len(ops):
            ops.append(gen.op(led, issued))
        op = ops[step]
        pre = pre_tags(led, op) if tags is not None else None
        code = check_step(led, lg, module, op, f"seed {seed} step {step}")
        if tags is not None:
            count_tags(led, op, code, pre, tags)
        if op[0] == "admit" and code == K.L_OK:
            issued.append((int(lg[K.H_LAST_ID]), op[1], op[2], op[3]))
        step += 1
    if record is not None:
        record.append((caps, ops))
    return step


def _worker(task: tuple[int, int]) -> tuple[int, int, dict, str]:
    start, count = task
    tags: Counter = Counter()
    ops = 0
    for seed in range(start, start + count):
        try:
            ops += run_sequence(seed, K, tags)
        except Mismatch as exc:
            return count, ops, dict(tags), str(exc)
    return count, ops, dict(tags), ""


def diff_main(args: argparse.Namespace) -> int:
    chunk = max(1, min(5000, args.sequences // (args.workers * 8) or 1))
    tasks = []
    seed = args.seed
    remaining = args.sequences
    while remaining > 0:
        n = min(chunk, remaining)
        tasks.append((seed, n))
        seed += n
        remaining -= n
    started = time.perf_counter()
    tags: Counter = Counter()
    sequences = ops = 0
    failure = ""
    with Pool(args.workers) as pool:
        for count, n_ops, part, error in pool.imap_unordered(_worker, tasks):
            sequences += count
            ops += n_ops
            tags.update(part)
            if error:
                failure = error
                pool.terminate()
                break
    elapsed = time.perf_counter() - started
    report = {
        "sequences": sequences,
        "operations": ops,
        "seed_start": args.seed,
        "elapsed_s": round(elapsed, 1),
        "mismatch": failure or None,
        "scenarios": {
            k: tags[k]
            for k in (
                "reduce_only_admitted",
                "reduce_only_refused_with_position",
                "applied",
                "capacity_fault",
                "overflow_or_invalid_int",
                "frozen_scope_refused",
                "deal_after_terminal",
                "partial_fill",
                "duplicate_deal",
                "global_fault_state",
            )
        },
        "codes": dict(sorted((k, v) for k, v in tags.items() if ":" in k)),
    }
    print(json.dumps(report, indent=1))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(report, fh, indent=1)
    return 1 if failure else 0


def _bench_kernels():
    from numba import njit

    from hft_platform.hotpath._intrinsics import rdtsc

    @njit(nogil=True)
    def admit_send_loop(lg, n, ticks):
        """admit + mark_sent timed by TSC inside njit; the order is then closed untimed."""
        for i in range(n):
            t0 = rdtsc()
            code = K.ledger_admit(lg, 0, 0, i & 1, 1, 1_000_000, 1_000_000, 0)
            oid = lg[K.H_LAST_ID]
            code |= K.ledger_mark_sent(lg, 0, 0, i & 1, oid)
            t1 = rdtsc()
            ticks[i] = t1 - t0
            if code != 0:
                return i
            K.ledger_terminal(lg, 0, 0, i & 1, oid, 1, 0)
        return n

    @njit(nogil=True)
    def tsc():
        return rdtsc()

    return admit_send_loop, tsc


def _ledger_for_bench(capacity: int) -> np.ndarray:
    lg = K.new_ledger(1, 1, capacity, 16, capacity, 16)
    assert K.ledger_set_strategy_position(lg, 0, 0, 0) == K.L_OK
    assert K.ledger_set_position(lg, 0, 0, 0) == K.L_OK
    return lg


def _percentiles(ns: np.ndarray) -> dict:
    return {
        "p50_ns": float(np.percentile(ns, 50)),
        "p99_ns": float(np.percentile(ns, 99)),
        "p999_ns": float(np.percentile(ns, 99.9)),
        "max_ns": float(ns.max()),
    }


def bench_main(args: argparse.Namespace) -> int:
    loop, tsc = _bench_kernels()
    n = args.n
    tsc()
    t_ns0, c0 = time.perf_counter_ns(), tsc()
    time.sleep(0.2)
    t_ns1, c1 = time.perf_counter_ns(), tsc()
    ns_per_tick = (t_ns1 - t_ns0) / (c1 - c0)
    warm = _ledger_for_bench(args.capacity)
    loop(warm, 1000, np.zeros(1000, np.int64))
    lg = _ledger_for_bench(args.capacity)
    py = np.zeros(n, np.int64)
    admit, mark_sent, terminal = K.ledger_admit, K.ledger_mark_sent, K.ledger_terminal
    clock = time.perf_counter_ns
    for i in range(1000):
        admit(lg, 0, 0, i & 1, 1, 1_000_000, 1_000_000, 0)
        oid = int(lg[K.H_LAST_ID])
        mark_sent(lg, 0, 0, i & 1, oid)
        terminal(lg, 0, 0, i & 1, oid, 1, 0)
    for i in range(n):
        side = i & 1
        t0 = clock()
        code = admit(lg, 0, 0, side, 1, 1_000_000, 1_000_000, 0)
        oid = lg[K.H_LAST_ID]
        code |= mark_sent(lg, 0, 0, side, oid)
        py[i] = clock() - t0
        if code:
            raise SystemExit(f"python loop refused at {i}: {code}")
        terminal(lg, 0, 0, side, oid, 1, 0)
    lg = _ledger_for_bench(args.capacity)
    ticks = np.zeros(n, np.int64)
    done = loop(lg, n, ticks)
    if done != n:
        raise SystemExit(f"njit loop refused at {done}")
    timer_ns = np.zeros(10000, np.int64)
    for i in range(10000):
        t0 = clock()
        timer_ns[i] = clock() - t0
    report = {
        "n": n,
        "order_capacity": args.capacity,
        "note": "steady state: every admit past capacity reclaims one terminal order (cost 1)",
        "python_call_admit_plus_mark_sent": _percentiles(py),
        "python_timer_overhead": _percentiles(timer_ns),
        "njit_admit_plus_mark_sent": _percentiles(ticks * ns_per_tick),
        "ns_per_tick": ns_per_tick,
    }
    print(json.dumps(report, indent=1))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(report, fh, indent=1)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("diff")
    d.add_argument("--sequences", type=int, default=1_000_000)
    d.add_argument("--workers", type=int, default=4)
    d.add_argument("--seed", type=int, default=1)
    d.add_argument("--json")
    b = sub.add_parser("bench")
    b.add_argument("--n", type=int, default=200_000)
    b.add_argument("--capacity", type=int, default=1024)
    b.add_argument("--json")
    args = parser.parse_args(argv)
    return diff_main(args) if args.cmd == "diff" else bench_main(args)


if __name__ == "__main__":
    sys.exit(main())
