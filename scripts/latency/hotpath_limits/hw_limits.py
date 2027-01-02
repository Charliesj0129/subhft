"""Measure the machine limits the hot path is compared against.

  tsc      TSC ticks per ns (against perf_counter_ns) and core cycles per TSC tick
           (a chain of dependent adds runs one add per core cycle)
  chase    load-to-use latency by working-set size: a random cyclic pointer chase,
           one pointer per 64-byte line, so every load depends on the previous one
  div      latency of a dependent 64-bit signed integer division
  pingpong one cache line handed back and forth between two pinned threads;
           half the round trip is the cost of one cross-core handoff

Usage: python hw_limits.py [tsc|chase|div|pingpong|all] > out.json
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import numpy as np
from numba import njit

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import winenv  # noqa: E402  (after the path insert: it is a sibling script, not a package)
from hft_platform.hotpath._intrinsics import cpu_relax, load_acquire, rdtsc, store_release  # noqa: E402  (src is put on the path above)


@njit(cache=True, nogil=True)
def _add_chain(n):
    x = 0
    t0 = rdtsc()
    for i in range(n):
        x = (x + i) ^ (x >> 7)
    t1 = rdtsc()
    return t1 - t0, x


@njit(cache=True, nogil=True)
def _chase(nxt, steps):
    p = 0
    t0 = rdtsc()
    for _ in range(steps):
        p = nxt[p]
    t1 = rdtsc()
    return t1 - t0, p


@njit(cache=True, nogil=True)
def _div_chain(n, d):
    x = 9_000_000_000_000_000_000
    t0 = rdtsc()
    for _ in range(n):
        x = x // d + 9_000_000_000_000_000_000
    t1 = rdtsc()
    return t1 - t0, x


@njit(cache=True, nogil=True)
def _ping(line, rounds):
    t0 = rdtsc()
    for i in range(rounds):
        while load_acquire(line, 0) != 2 * i:
            cpu_relax()
        store_release(line, 0, 2 * i + 1)
    return rdtsc() - t0


@njit(cache=True, nogil=True)
def _pong(line, rounds):
    for i in range(rounds):
        while load_acquire(line, 0) != 2 * i + 1:
            pass
        store_release(line, 0, 2 * i + 2)


@njit(cache=True, nogil=True)
def _ping_spin(line, rounds):
    t0 = rdtsc()
    for i in range(rounds):
        while load_acquire(line, 0) != 2 * i:
            pass
        store_release(line, 0, 2 * i + 1)
    return rdtsc() - t0


def tsc_rate() -> dict:
    c0 = int(rdtsc_py())
    t0 = time.perf_counter_ns()
    time.sleep(0.5)
    c1 = int(rdtsc_py())
    t1 = time.perf_counter_ns()
    tick_per_ns = (c1 - c0) / (t1 - t0)
    _add_chain(1000)
    n = 200_000_000
    best = min(int(_add_chain(n)[0]) for _ in range(5))
    return {
        "tsc_ghz": tick_per_ns,
        "add_chain_tsc_per_op": best / n,
        "note": "add_chain is xor+shift+add: 2 dependent ops per iteration (add, xor), so core cycles per op ~ tsc_per_op*core/tsc",
    }


@njit(cache=True)
def rdtsc_py():
    return rdtsc()


def chase(sizes_kib=(16, 32, 40, 64, 256, 512, 1024, 2048, 8192, 16384, 20480, 65536, 262144)) -> dict:
    rng = np.random.default_rng(1)
    out = {}
    for kib in sizes_kib:
        lines = kib * 1024 // 64
        order = rng.permutation(lines)
        nxt = np.zeros(lines * 8, dtype=np.int64)
        for a, b in zip(order, np.roll(order, -1)):
            nxt[a * 8] = b * 8
        steps = max(2_000_000, 4 * lines)
        _chase(nxt, lines)
        best = min(int(_chase(nxt, steps)[0]) for _ in range(5))
        out[f"{kib}KiB"] = best / steps
    return {"chase_tsc_per_load": out}


def div() -> dict:
    n = 20_000_000
    _div_chain(100, 3)
    best = min(int(_div_chain(n, 7)[0]) for _ in range(5))
    empty = min(int(_add_chain(n)[0]) for _ in range(3))
    return {"idiv64_chain_tsc_per_iter": best / n, "add_xor_chain_tsc_per_iter": empty / n}


def pingpong(pairs) -> dict:
    out = {}
    rounds = 200_000
    for name, (a, b) in pairs.items():
        res = []
        for ping in (_ping, _ping_spin):
            line = winenv_aligned()
            _pong(line, 0)
            ping(line, 0)
            got = {}

            def run_pong():
                winenv.pin_thread(b)
                _pong(line, rounds)

            def run_ping():
                winenv.pin_thread(a)
                got["t"] = int(ping(line, rounds))

            tb = threading.Thread(target=run_pong)
            ta = threading.Thread(target=run_ping)
            tb.start()
            ta.start()
            ta.join()
            tb.join()
            res.append(got["t"] / rounds / 2)
        out[name] = {"one_way_tsc_pause": res[0], "one_way_tsc_spin": res[1]}
    return {"pingpong": out}


def winenv_aligned() -> np.ndarray:
    raw = np.zeros(64, dtype=np.int64)
    skip = (-raw.ctypes.data % 64) // 8
    return raw[skip : skip + 8]


@njit(cache=True, nogil=True)
def _rdtsc_back_to_back(n):
    acc = 0
    t0 = rdtsc()
    for _ in range(n):
        acc += rdtsc() & 1
    return rdtsc() - t0, acc


@njit(cache=True, nogil=True)
def _fmod_chain(n, y):
    x = 12345.678
    acc = 0.0
    t0 = rdtsc()
    for i in range(n):
        r = np.fmod(x + acc, y)
        acc = r * 1e-9
    return rdtsc() - t0, acc


@njit(cache=True, nogil=True)
def _div_runtime_vs_const(n, d):
    x = 987_654_321_000
    t0 = rdtsc()
    for _ in range(n):
        x = (x // d) * d + 987_654_321_000
    t1 = rdtsc()
    y = 987_654_321_000
    for _ in range(n):
        y = (y // 10000) * 10000 + 987_654_321_000
    t2 = rdtsc()
    return t1 - t0, t2 - t1, x + y


def ops() -> dict:
    n = 10_000_000
    _rdtsc_back_to_back(10)
    _fmod_chain(10, 100.0)
    _div_runtime_vs_const(10, 10000)
    r = min(int(_rdtsc_back_to_back(n)[0]) for _ in range(3)) / n
    f = min(int(_fmod_chain(n, 100.0)[0]) for _ in range(3)) / n
    runs = [_div_runtime_vs_const(n, 10000) for _ in range(3)]
    return {
        "rdtsc_tsc_each": r,
        "fmod_chain_tsc_per_iter": f,
        "floordiv_by_runtime_10000_tsc": min(int(x[0]) for x in runs) / n,
        "floordiv_by_const_10000_tsc": min(int(x[1]) for x in runs) / n,
    }


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    env = winenv.setup()
    pc = winenv.p_cores()
    ec = winenv.e_cores()
    res: dict = {"env": env}
    if env["games"] and what in ("pingpong", "all"):
        res["pingpong"] = "skipped: a game is running (one core only)"
        what = "single" if what == "all" else "none"
    if what in ("tsc", "all", "single"):
        res.update(tsc_rate())
    if what in ("chase", "all", "single"):
        res.update(chase())
    if what in ("div", "all", "single"):
        res.update(div())
    if what in ("ops", "all", "single"):
        res.update(ops())
    if what in ("pingpong", "all"):
        import ctypes

        k32 = ctypes.WinDLL("kernel32")
        k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessAffinityMask(k32.GetCurrentProcess(), (1 << 20) - 1)
        res.update(
            pingpong(
                {
                    "P_to_P_other_core": (pc[2][0], pc[3][0]),
                    "P_to_HT_sibling": (pc[2][0], pc[2][1]),
                    "P_to_E": (pc[2][0], ec[0][0]),
                    "E_to_E_same_cluster": (ec[0][0], ec[1][0]),
                }
            )
        )
    res["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
