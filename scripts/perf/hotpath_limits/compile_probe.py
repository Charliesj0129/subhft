"""Where the first compile of the hot path spends its time and memory.

Compiles one kernel entry point from an empty cache and reports: wall time,
the part spent inside LLVM (numba's "numba:llvm_lock" events), the numba
front end (the rest), the optimized LLVM IR and machine code size, and the
process peak memory. Run one entry point per process, so each number is its own.

Usage: python compile_probe.py --src <tree>/src --entry drain_timed|drain|hot_loop|emit|r47_stats|risk|all
       (set NUMBA_CACHE_DIR to an empty folder, or pass --no-cache)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--entry", default="drain_timed")
    ap.add_argument("--cpu", type=int, default=None)
    args = ap.parse_args()
    sys.path.insert(0, str(HERE))
    import winenv

    env = winenv.setup(args.cpu)
    sys.path.insert(0, args.src)
    from numba.core import event

    import contextlib

    stack = contextlib.ExitStack()
    rec = stack.enter_context(event.install_recorder("numba:llvm_lock"))
    rec_c = stack.enter_context(event.install_recorder("numba:compile"))
    from numba.core import inline_closurecall as icc

    inlined: dict[str, list] = {}
    depth = [0]
    orig = icc.InlineWorker.inline_function

    def timed(self, caller_ir, block, i, function, arg_typs=None):
        name = getattr(function, "__name__", str(function))
        t = time.perf_counter()
        depth[0] += 1
        try:
            return orig(self, caller_ir, block, i, function, arg_typs)
        finally:
            depth[0] -= 1
            rec_ = inlined.setdefault(name, [0, 0.0, 0.0])
            rec_[0] += 1
            rec_[1] += time.perf_counter() - t
            if depth[0] == 0:
                rec_[2] += time.perf_counter() - t

    icc.InlineWorker.inline_function = timed
    t_imp = time.perf_counter()
    from e2e import make_engine
    import hft_platform.hotpath.engine as E
    from hft_platform.hotpath import kernel as K

    imp_s = time.perf_counter() - t_imp
    # build the engine without its own precompile, so the probe chooses what compiles
    E.HotPathEngine._precompile = lambda self: None
    eng, _ = make_engine(4, "prod")
    a = eng._args()
    lat = np.zeros(1 << 10, dtype=np.int64)
    t0 = time.perf_counter()
    entry = args.entry
    if entry == "drain_timed":
        K.drain_timed(*a, 0, lat, lat, -1, 0)
        fn = K.drain_timed
    elif entry == "drain":
        K.drain(*a, 0, 1 << 30, None, None, -1)
        fn = K.drain
    elif entry == "hot_loop":
        eng.ctl[K.K_STOP] = 1
        K.hot_loop(*a, lat, lat, -1)
        fn = K.hot_loop
    else:
        raise SystemExit(f"unknown entry {entry}")
    wall = time.perf_counter() - t0
    stack.close()
    llvm_s = 0.0
    # pair start/end events of the llvm lock
    starts: dict = {}
    for ts, ev in rec.buffer:
        if ev.is_start:
            starts.setdefault(ev.kind, []).append(ts)
        else:
            llvm_s += ts - starts[ev.kind].pop()
    sizes = {}
    for sig in fn.signatures:
        ir = fn.inspect_llvm(sig)
        asm = fn.inspect_asm(sig)
        sizes[str(len(sizes))] = {"llvm_ir_lines": ir.count("\n"), "asm_lines": asm.count("\n")}
    compiles = [ev.data.get("dispatcher").py_func.__name__ for ts, ev in rec_c.buffer if ev.is_start and ev.data.get("dispatcher") is not None]
    print(
        json.dumps(
            {
                "entry": entry,
                "import_s": round(imp_s, 2),
                "compile_wall_s": round(wall, 2),
                "in_llvm_s": round(llvm_s, 2),
                "frontend_s": round(wall - llvm_s, 2),
                "signatures": len(fn.signatures),
                "sizes": sizes,
                "dispatchers_compiled": compiles,
                "inlined_count_inclusive_s_toplevel_s": {k: [v[0], round(v[1], 2), round(v[2], 2)] for k, v in sorted(inlined.items(), key=lambda kv: -kv[1][1])},
                "mem": winenv.peak_mib(),
                "env": env,
            }
        )
    )


if __name__ == "__main__":
    main()
