"""Crash and latency probe for the hot-path ledger journal (hotpath/journal.py).

crash: fork a writer that runs HotpathJournal with its drainer and appends a
deterministic stream of order-lifecycle records in compiled bursts, SIGKILL it
at a random time, then recover from the tmpfs ring and the disk segments and
check: every record whose commit was published (witness word, release-stored
after each commit) is recovered; the recovered records equal the generated
prefix; the order-state fold equals the writer's state at the last recovered
record; every --ledger-every trials, the PendingExposureLedger replay equals a
ledger driven directly by the generated operations. Every --os-crash-every
trials an OS crash is simulated: the ring file is deleted and the last segment
is truncated at a random byte at or after the last fdatasync'd record; recovery
must reach that record and report the gap to the writer's high-water mark.

bench: compiled append latency (TSC per call, drainer running) and drainer
fdatasync batch statistics.

    uv run python scripts/roadmap/journal_crash_probe.py crash --trials 10000
    uv run python scripts/roadmap/journal_crash_probe.py bench
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
import random
import shutil
import signal
import sys
import tempfile
import time

import numpy as np

from hft_platform.hotpath import journal as J
from hft_platform.hotpath._intrinsics import read_tsc

STRATEGIES = ("r47",)
SYMBOLS = ("TMFL6", "TXFL6")
ACCOUNT = "acct"


def make_stream(seed: int, n: int) -> tuple[np.ndarray, list[tuple]]:
    """Return rows (op, order_id, packed, qty, price, ts_ns) and the matching ledger calls."""
    rng = random.Random(seed)
    rows: list[tuple[int, int, int, int, int, int]] = []
    calls: list[tuple] = []
    for sym in range(len(SYMBOLS)):
        rows.append((J.OP_SEED_POSITION, 0, int(J.pack_scope(0, sym, 0)), 0, 0, len(rows)))
        calls.append(("seed", sym))
    open_orders: dict[int, list[int]] = {}
    next_id = 1
    while len(rows) < n:
        if len(open_orders) < 6 and (not open_orders or rng.random() < 0.3):
            sym = rng.randrange(len(SYMBOLS))
            side = rng.randrange(2)
            qty = rng.randint(1, 5)
            packed = int(J.pack_scope(0, sym, side))
            open_orders[next_id] = [qty, 0, 0]
            rows.append((J.OP_ADMIT, next_id, packed, qty, 10000 * rng.randint(20000, 21000), len(rows)))
            calls.append(("admit", next_id, sym, side, qty))
            next_id += 1
            continue
        oid = rng.choice(list(open_orders))
        qty, cum, stage = open_orders[oid]
        if stage == 0:
            if rng.random() < 0.1:
                rows.append((J.OP_REJECT_UNSENT, oid, 0, 0, 0, len(rows)))
                calls.append(("reject_unsent", oid))
                del open_orders[oid]
                continue
            rows.append((J.OP_MARK_SENT, oid, 0, 0, 0, len(rows)))
            calls.append(("mark_sent", oid))
            open_orders[oid][2] = 1
        elif stage == 1:
            rows.append((J.OP_ACK, oid, 0, J.NO_CUMULATIVE, 0, len(rows)))
            calls.append(("ack", oid, None))
            open_orders[oid][2] = 2
        elif cum < qty and rng.random() < 0.5:
            cum = rng.randint(cum + 1, qty)
            rows.append((J.OP_ACK, oid, 0, cum, 0, len(rows)))
            calls.append(("ack", oid, cum))
            open_orders[oid][1] = cum
        else:
            final = rng.randint(cum, qty)
            rows.append((J.OP_TERMINAL, oid, 0, final, 0, len(rows)))
            calls.append(("terminal", oid, final))
            del open_orders[oid]
    return np.array(rows[:n], dtype=np.int64), calls[:n]


def writer_ledger(calls: list[tuple]):
    """Drive PendingExposureLedger directly with the generated operations (the writer's state)."""
    from hft_platform.risk.pending_exposure import MAX_QTY, PendingExposureLedger

    ledger = PendingExposureLedger()
    keys = {}
    for call in calls:
        kind = call[0]
        if kind == "seed":
            ledger.set_strategy_position(STRATEGIES[0], SYMBOLS[call[1]], 0)
            ledger.set_position(ACCOUNT, STRATEGIES[0], SYMBOLS[call[1]], 0)
        elif kind == "admit":
            _, oid, sym, side, qty = call
            record = ledger.admit((ACCOUNT, STRATEGIES[0], SYMBOLS[sym], ("BUY", "SELL")[side]), qty, MAX_QTY, MAX_QTY)
            keys[oid] = (ACCOUNT, STRATEGIES[0], SYMBOLS[sym], ("BUY", "SELL")[side], record["order_id"])
        elif kind == "mark_sent":
            ledger.mark_sent(keys[call[1]])
        elif kind == "reject_unsent":
            ledger.reject_unsent(keys[call[1]])
        elif kind == "ack":
            ledger.ack(keys[call[1]], None, call[2], None)
        else:
            ledger.terminal(keys[call[1]], call[2])
    return ledger


def ledger_view(ledger) -> tuple:
    orders = sorted((key, order.q, order.w, order.c, order.state) for key, order in ledger.orders.items())
    sums = sorted(
        (sym, side, ledger.total_sums(STRATEGIES[0], sym, side)) for sym in SYMBOLS for side in ("BUY", "SELL")
    )
    return tuple(orders), tuple(sums)


def _child(ring: str, segdir: str, rows: np.ndarray, witness: np.ndarray, ready_w: int, capacity: int) -> None:
    code = 0
    try:
        journal = J.HotpathJournal(ring, segdir, capacity=capacity, segment_records=200, mlock_policy="warn")
        journal.start()
        os.write(ready_w, b"r")
        i = 0
        n = rows.shape[0]
        while i < n:
            i = J.journal_append_rows(journal.ctl, journal.recs, journal.mask, rows, i, witness)
            if i < n:
                time.sleep(0.00002)
        time.sleep(30)
    except BaseException:
        code = 3
    os._exit(code)


def _segment_files(segdir: str) -> list[str]:
    return sorted(os.path.join(segdir, name) for name in os.listdir(segdir) if name.endswith(".seg"))


def _simulate_os_crash(ring: str, segdir: str, rng: random.Random) -> int:
    """Delete the ring and truncate the last segment at or after the last synced record; return released."""
    released = int(np.fromfile(ring, dtype="<i8", count=J.HEADER_WORDS)[J.J_RELEASED])
    os.unlink(ring)
    files = _segment_files(segdir)
    if not files:
        return released
    last = files[-1]
    size = os.path.getsize(last)
    if size < J.REC_BYTES:
        return released
    first_seq = int(np.fromfile(last, dtype="<i8", count=J.REC_WORDS)[3])
    synced_records = max(0, released - first_seq + 1)
    floor = J.REC_BYTES * (1 + synced_records)
    if size > floor:
        os.truncate(last, rng.randint(floor, size))
    return released


def warm() -> None:
    """Compile every kernel in the parent so forked writers never compile."""
    ctl = np.zeros(J.HEADER_WORDS, dtype=np.int64)
    recs = np.zeros(4 * J.REC_WORDS, dtype=np.int64)
    ctl[J.J_NEXT] = 1
    witness = np.zeros(8, dtype=np.int64)
    J.journal_append(ctl, recs, 3, J.OP_ADMIT, 1, 0, 1, 1, 1)
    J.journal_append_rows(ctl, recs, 3, np.zeros((1, 6), dtype=np.int64), 0, witness)
    J.journal_bench(ctl, recs, 3, 1, np.zeros(1, dtype=np.int64))
    J.journal_full(ctl)


def _check_trial(
    args: argparse.Namespace,
    rows: np.ndarray,
    calls: list[tuple],
    ring: str,
    segdir: str,
    published: int,
    os_crash: bool,
    trial: int,
    rng: random.Random,
    stats: dict,
) -> None:
    stats["refused_total"] += int(np.fromfile(ring, dtype="<i8", count=J.HEADER_WORDS)[J.J_REFUSED])
    if os_crash:
        stats["os_crash_trials"] += 1
        released = _simulate_os_crash(ring, segdir, rng)
        rec = J.recover(None, segdir, epoch=1, expected_last_seq=published)
        if rec.last_seq < released:
            raise AssertionError(f"os crash lost synced record: {rec.last_seq} < {released}")
        if rec.gap != max(0, published - rec.last_seq):
            raise AssertionError(f"gap {rec.gap} != {published - rec.last_seq}")
        stats["gaps"].append(rec.gap)
    else:
        rec = J.recover(ring, segdir)
        if rec.last_seq < published:
            raise AssertionError(f"published record lost: {rec.last_seq} < {published}")
        if rec.gap != 0:
            raise AssertionError(f"unexpected gap {rec.gap}")
        stats["from_ring"] += int(rec.ring_last_seq > rec.disk_last_seq)
    stats["torn_tail"] += int(rec.torn_tail)
    n = rec.last_seq
    stats["max_recovered"] = max(stats["max_recovered"], n)
    stats["min_recovered"] = min(stats["min_recovered"], n)
    if n < 1:
        return
    if int(rec.records[0, 1]) != J.OP_EPOCH_START:
        raise AssertionError("first record is not EPOCH_START")
    body = rec.records[1:]
    expected = rows[: n - 1]
    if not np.array_equal(body[:, 1:7], expected):
        raise AssertionError("recovered records differ from the generated prefix")
    if not np.array_equal(body[:, 0], np.arange(2, n + 1)):
        raise AssertionError("recovered sequences not contiguous")
    if J.fold_state(body) != J.fold_state(_as_records(expected)):
        raise AssertionError("fold state differs")
    if args.ledger_every and trial % args.ledger_every == 0:
        replayed = J.replay_pending_ledger(rec, account=ACCOUNT, strategies=STRATEGIES, symbols=SYMBOLS)
        if ledger_view(replayed) != ledger_view(writer_ledger(calls[: n - 1])):
            raise AssertionError("ledger replay differs from the writer state")
        stats["ledger_checks"] += 1


def crash(args: argparse.Namespace) -> dict:
    warm()
    rows, calls = make_stream(args.seed, args.records)
    shm = tempfile.mkdtemp(prefix="jprobe-", dir="/dev/shm")
    disk = tempfile.mkdtemp(prefix="jprobe-", dir=args.disk_dir)
    witness_map = mmap.mmap(-1, 4096, flags=mmap.MAP_SHARED)
    witness = np.frombuffer(witness_map, dtype=np.int64)
    rng = random.Random(args.seed + 1)
    stats = {
        "trials": 0,
        "killed": 0,
        "child_exited_early": 0,
        "os_crash_trials": 0,
        "ledger_checks": 0,
        "torn_tail": 0,
        "from_ring": 0,
        "refused_total": 0,
        "max_recovered": 0,
        "min_recovered": 1 << 62,
        "gaps": [],
        "failures": [],
    }
    started = time.time()
    for trial in range(args.trials):
        ring = os.path.join(shm, "t.ring")
        segdir = os.path.join(disk, "seg")
        witness[0] = 0
        ready_r, ready_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(ready_r)
            _child(ring, segdir, rows, witness, ready_w, args.capacity)
        os.close(ready_w)
        os.read(ready_r, 1)
        os.close(ready_r)
        window = args.max_delay_ms if trial % 2 else args.max_delay_ms / 20.0
        time.sleep(rng.random() * window / 1000.0)
        os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
        stats["trials"] += 1
        if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL:
            stats["killed"] += 1
        else:
            stats["child_exited_early"] += 1
        published = int(witness[0])
        os_crash = bool(args.os_crash_every) and trial % args.os_crash_every == args.os_crash_every - 1
        try:
            _check_trial(args, rows, calls, ring, segdir, published, os_crash, trial, rng, stats)
        except Exception as exc:
            stats["failures"].append({"trial": trial, "error": f"{type(exc).__name__}: {exc}"})
            if len(stats["failures"]) >= args.max_failures:
                break
        finally:
            if os.path.exists(ring):
                os.unlink(ring)
            shutil.rmtree(segdir, ignore_errors=True)
    shutil.rmtree(shm, ignore_errors=True)
    shutil.rmtree(disk, ignore_errors=True)
    gaps = stats.pop("gaps")
    stats["gap_max"] = max(gaps) if gaps else 0
    stats["gap_mean"] = float(np.mean(gaps)) if gaps else 0.0
    stats["elapsed_s"] = round(time.time() - started, 1)
    return stats


def _as_records(rows: np.ndarray) -> np.ndarray:
    out = np.zeros((rows.shape[0], J.REC_WORDS), dtype=np.int64)
    out[:, 0] = np.arange(2, rows.shape[0] + 2)
    out[:, 1:7] = rows
    out[:, 7] = out[:, 0] ^ J.COMMIT_XOR
    return out


def _tsc_ns_per_tick() -> float:
    t0 = time.perf_counter_ns()
    c0 = read_tsc()
    time.sleep(0.2)
    c1 = read_tsc()
    t1 = time.perf_counter_ns()
    return (t1 - t0) / (c1 - c0)


def bench(args: argparse.Namespace) -> dict:
    shm = tempfile.mkdtemp(prefix="jbench-", dir="/dev/shm")
    disk = tempfile.mkdtemp(prefix="jbench-", dir=args.disk_dir)
    journal = J.HotpathJournal(
        os.path.join(shm, "b.ring"), os.path.join(disk, "seg"), capacity=1 << 16, mlock_policy="warn"
    )
    journal.start()
    chunk = 4096
    ticks = np.zeros(chunk, dtype=np.int64)
    J.journal_bench(journal.ctl, journal.recs, journal.mask, 16, ticks)
    samples: list[np.ndarray] = []
    for _ in range(args.chunks):
        while journal.last_seq - journal.released_seq > (1 << 15):
            time.sleep(0.0005)
        done = J.journal_bench(journal.ctl, journal.recs, journal.mask, chunk, ticks)
        samples.append(ticks[:done].copy())
        time.sleep(args.gap_ms / 1000.0)
    deadline = time.time() + 10
    while journal.released_seq < journal.last_seq and time.time() < deadline:
        time.sleep(0.001)
    sync = journal.sync_stats()
    refused = journal.refused
    mlocked = journal.mlocked
    journal.close()
    shutil.rmtree(shm, ignore_errors=True)
    shutil.rmtree(disk, ignore_errors=True)
    scale = _tsc_ns_per_tick()
    ns = np.concatenate(samples) * scale
    return {
        "appends": int(ns.size),
        "append_p50_ns": round(float(np.percentile(ns, 50)), 1),
        "append_p99_ns": round(float(np.percentile(ns, 99)), 1),
        "append_p999_ns": round(float(np.percentile(ns, 99.9)), 1),
        "append_max_ns": round(float(ns.max()), 1),
        "tsc_ns_per_tick": round(scale, 4),
        "refused": refused,
        "mlocked": mlocked,
        "fdatasync": {k: round(v, 1) for k, v in sync.items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crash")
    c.add_argument("--trials", type=int, default=10000)
    c.add_argument("--records", type=int, default=4000)
    c.add_argument("--capacity", type=int, default=256)
    c.add_argument("--max-delay-ms", type=float, default=40.0)
    c.add_argument("--os-crash-every", type=int, default=10)
    c.add_argument("--ledger-every", type=int, default=25)
    c.add_argument("--max-failures", type=int, default=20)
    c.add_argument("--seed", type=int, default=20261206)
    c.add_argument("--disk-dir", default=tempfile.gettempdir())
    b = sub.add_parser("bench")
    b.add_argument("--chunks", type=int, default=64)
    b.add_argument("--gap-ms", type=float, default=2.0)
    b.add_argument("--disk-dir", default=tempfile.gettempdir())
    for p in (c, b):
        p.add_argument("--out", help="write the JSON result here (stdout also carries the writers' logs)")
    args = parser.parse_args()
    result = crash(args) if args.cmd == "crash" else bench(args)
    text = json.dumps(result, indent=2, default=str) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    sys.stdout.write(text)
    return 1 if result.get("failures") else 0


if __name__ == "__main__":
    sys.exit(main())
