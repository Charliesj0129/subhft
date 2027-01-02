"""Python facade over the compiled hot path: owns the arrays, rings and thread.

The control plane (risk publisher, order tracker, position store) talks to
the kernel only through the feedback ring and the ctl/rk arrays; the kernel
thread is their single reader. Construction refuses configurations whose
branches the kernel does not implement (fail closed).

Known, deliberate differences from the Python path:
- A rejected NEW releases R47's pending count at once, instead of through an
  asynchronous RiskFeedback round trip.
- Cancels leave the kernel as OP_CANCEL_SIDE ops; the consumer expands them
  into the strategy's live order ids.
- Kernel intent and command ids come from their own id space
  (intent_id_base / cmd_id_base), not from the Python counters.
- When the command ring has fewer than kernel.CMD_RESERVE free slots, R47 is
  not run for that update (counted in G_CMD_FULL); Python would run it and
  escalate StormGuard on the full queue.
- A book with more than five positive levels a side is dropped at ingest
  (IngestCounters.too_many_levels); TAIFEX publishes at most five.

Every producer into a ring holds that ring's lock: the rings are
single-producer, and broker callbacks arrive on several threads.
"""

from __future__ import annotations

import inspect
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np
from numba import njit

from hft_platform.hotpath import kernel as _k
from hft_platform.hotpath import r47
from hft_platform.hotpath._intrinsics import load_acquire, read_tsc, store_release
from hft_platform.hotpath.layout import CMD_TAKE_TSC, CMD_VIEW_WIDTH, CMD_WIDTH, DECISION_WIDTH, EVENT_WIDTH, FB_WIDTH
from hft_platform.hotpath.lob import new_books
from hft_platform.hotpath.r47 import (
    CF_CLS_ENABLED,
    CF_COOLDOWN_NS,
    CF_LOG_INTERVAL,
    CF_MAX_POS,
    CF_PRICE_SCALE,
    CF_QI_ENABLED,
    CF_QI_WIDEN_TICKS,
    CF_SPREAD_THR,
    CF_STALE_EVENT_NS,
    CF_STALE_MAX,
    CF_TTL_NS,
    CF_WIDTH,
    CFF_MFG_ALPHA,
    CFF_MFG_MIN_STD,
    CFF_MFG_Z,
    CFF_PE_HMAX,
    CFF_PE_WIDE_H,
    CFF_QI_THR,
    CFF_WIDTH,
    new_state,
)
from hft_platform.hotpath.ring import HEAD, TAIL, SpscRing
from hft_platform.hotpath.risk import (
    K_CLOCK_MODE,
    K_CMD_ID_BASE,
    K_INTENT_ID_BASE,
    K_NOW_MONO,
    K_NOW_WALL,
    K_STOP,
    new_control,
)

_PRICE_SCALE = r47.PRICE_SCALE
_LOG_INTERVAL = r47.LOG_INTERVAL
_PE_WIDE_H = 0.70


class UnsupportedConfigError(ValueError):
    pass


@njit(cache=True, nogil=True)
def _fb_push(fbr, fb_cur, mask, kind, sym, side, qty, remaining, flags, v0, v1, after_event=0):
    head = fb_cur[HEAD]
    if head - load_acquire(fb_cur, TAIL) > mask:
        return False
    row = fbr[head & mask]
    row[0] = kind
    row[1] = sym
    row[2] = side
    row[3] = qty
    row[4] = remaining
    row[5] = flags
    row[6] = v0
    row[7] = v1
    row[8] = after_event
    store_release(fb_cur, HEAD, head + 1)
    return True


@njit(cache=True, nogil=True)
def _cmd_release(cmd_cur, tail):
    store_release(cmd_cur, TAIL, tail)


@njit(cache=True, nogil=True)
def _cmd_head(cmd_cur):
    return load_acquire(cmd_cur, HEAD)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise UnsupportedConfigError(msg)


_REQUIRED = (
    "spread_threshold_pts",
    "quote_cooldown_ms",
    "stale_quote_max_ticks",
    "qi_skew_threshold",
    "qi_widen_ticks",
    "max_pos",
    "pe_danger_threshold",
    "pe_window",
    "queue_cancel_threshold",
    "mfg_skew_z_threshold",
    "mfg_ema_alpha",
    "toxicity_max",
)


def _int_param(params: Mapping[str, Any], key: str, default: int) -> int:
    v = params.get(key, default)
    _require(isinstance(v, int) and not isinstance(v, bool), f"{key} must be an int for the compiled path, got {v!r}")
    return int(v)


def _python_defaults() -> dict[str, Any]:
    from hft_platform.strategies.r47_maker import R47MakerStrategy

    sig = inspect.signature(R47MakerStrategy.__init__)
    return {k: p.default for k, p in sig.parameters.items() if p.default is not inspect.Parameter.empty}


def r47_config(params: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    defaults = _python_defaults()
    missing = [k for k in _REQUIRED if k not in params and k not in defaults]
    _require(not missing, f"R47 params without a Python default: {missing}")
    params = {**{k: defaults[k] for k in _REQUIRED if k in defaults}, **params}
    _require(
        os.getenv("HFT_LOB_LOCAL_TS", "0").lower() in {"0", "false", "no", "off"},
        "HFT_LOB_LOCAL_TS stale-stats filtering is not implemented",
    )
    for key in ("tick_size_ratio_pct", "inventory_skew_divisor", "stop_loss_scaled"):
        _require(key not in params, f"{key} is not honoured by R47; refuse rather than diverge")
    _require(str(params.get("trade_symbol", "") or "") == "", "trade_symbol remapping is not implemented")
    _require(float(params.get("queue_cancel_threshold", 1.0)) >= 1.0, "queue suppression (D2) is not implemented")
    _require(float(params.get("pe_danger_threshold", 0.0)) <= 0.0, "PE regime gate is not implemented")
    _require(int(params.get("toxicity_max", 9999)) >= 1000, "toxicity gate below the feature range is not implemented")
    _require(int(params.get("pe_window", 100)) == 100, "pe_window other than 100 is not implemented")
    for env, bad in (
        ("HFT_EVENT_MODE", {"tuple", "raw"}),
        ("HFT_LOB_STATS_MODE", {"tuple", "raw", "none", "off", "disabled"}),
    ):
        _require(os.getenv(env, "event").lower() not in bad, f"{env} tuple/none mode changes R47 routing")
    _require(os.getenv("HFT_STATS_TUPLE", "0") != "1", "HFT_STATS_TUPLE changes R47 routing")
    _require(
        os.getenv("HFT_MD_SYNTHETIC_SIDE", "0").lower() in {"0", "false", "no", "off"},
        "synthetic book sides are not implemented",
    )
    cf = np.zeros(CF_WIDTH, dtype=np.int64)
    cff = np.zeros(CFF_WIDTH, dtype=np.float64)
    cf[CF_SPREAD_THR] = _int_param(params, "spread_threshold_pts", 5) * _PRICE_SCALE
    cf[CF_STALE_MAX] = _int_param(params, "stale_quote_max_ticks", 3) * _PRICE_SCALE
    cf[CF_COOLDOWN_NS] = _int_param(params, "quote_cooldown_ms", 1000) * 1_000_000
    cf[CF_QI_WIDEN_TICKS] = _int_param(params, "qi_widen_ticks", 1)
    cf[CF_MAX_POS] = _int_param(params, "max_pos", 100)
    cf[CF_STALE_EVENT_NS] = int(float(os.getenv("HFT_STALE_EVENT_THRESHOLD_MS", "500")) * 1_000_000)
    cf[CF_PRICE_SCALE] = _PRICE_SCALE
    qi_thr = float(params.get("qi_skew_threshold", 0.10))
    cf[CF_QI_ENABLED] = 1 if qi_thr < 1.0 else 0
    cf[CF_CLS_ENABLED] = (
        1 if os.getenv("HFT_TRADE_CLASSIFICATION_ENABLED", "1").lower() not in {"0", "false", "no", "off"} else 0
    )
    cf[CF_LOG_INTERVAL] = _LOG_INTERVAL
    cf[CF_TTL_NS] = int(os.getenv("HFT_DEFAULT_INTENT_TTL_MS", "5000")) * 1_000_000
    cff[CFF_QI_THR] = qi_thr
    cff[CFF_MFG_Z] = float(params.get("mfg_skew_z_threshold", 2.0))
    cff[CFF_MFG_ALPHA] = float(params.get("mfg_ema_alpha", 0.01))
    cff[CFF_PE_HMAX] = math.log2(math.factorial(4))
    cff[CFF_PE_WIDE_H] = _PE_WIDE_H
    cff[CFF_MFG_MIN_STD] = 1e-6
    return cf, cff


@dataclass(slots=True)
class CommandView:
    kind: int
    sym: int
    side: int
    price: int
    qty: int
    intent_id: int
    cmd_id: int
    created_ns: int
    deadline_mono_ns: int
    storm_guard_state: int
    decision_price: int
    ingest_tsc: int
    reason: int
    aux0: int
    aux1: int
    done_tsc: int
    t0_tsc: int
    take_tsc: int


class HotPathEngine:
    def __init__(
        self,
        symbols: Sequence[str],
        scales: Sequence[int],
        r47_params: Mapping[str, Any],
        *,
        event_capacity: int = 1 << 16,
        command_capacity: int = 1 << 14,
        feedback_capacity: int = 1 << 14,
        manual_clock: bool = False,
        intent_id_base: int = 1 << 48,
        cmd_id_base: int = 1 << 48,
    ) -> None:
        self.symbols = list(symbols)
        self.symbol_ids = {s: i for i, s in enumerate(self.symbols)}
        self.scales = [int(x) for x in scales]
        n = len(self.symbols)
        self.events = SpscRing(event_capacity, EVENT_WIDTH)
        self.cmds = SpscRing(command_capacity, CMD_WIDTH)
        self.feedback = SpscRing(feedback_capacity, FB_WIDTH)
        self.books, self.imb = new_books(n)
        self.state = new_state(n)
        self.cf, self.cff = r47_config(r47_params)
        self.ctl, self.rk = new_control(n)
        self.ctl[K_INTENT_ID_BASE] = intent_id_base
        self.ctl[K_CMD_ID_BASE] = cmd_id_base
        self.clk = np.zeros(4, dtype=np.float64)
        self.lat = np.zeros(1 << 20, dtype=np.int64)
        self.svc = np.zeros(1 << 20, dtype=np.int64)
        self.ns_per_tick = 0.0
        self._cal_tsc = 0
        self._cal_mono = 0
        if manual_clock:
            self.ctl[K_CLOCK_MODE] = 1
        else:
            self.calibrate_clock()
        self._thread: threading.Thread | None = None
        self.decisions: SpscRing | None = None
        self.total_events = 0
        self._precompile()

    def _precompile(self) -> None:
        self.drain(0)
        stop = int(self.ctl[K_STOP])
        self.ctl[K_STOP] = 1
        _k.hot_loop(*self._args(), self.lat, self.svc, -1, *self._decision_args())
        self.ctl[K_STOP] = stop

    @staticmethod
    def _paired_read() -> tuple[int, int, int]:
        best: tuple[int, int, int, int] | None = None
        for _ in range(5):
            t0 = read_tsc()
            wall = time.time_ns()
            mono = time.monotonic_ns()
            t1 = read_tsc()
            if best is None or t1 - t0 < best[0]:
                best = (t1 - t0, (t0 + t1) // 2, wall, mono)
        assert best is not None
        return best[1], best[2], best[3]

    def calibrate_clock(self, sample_s: float = 0.2) -> float:
        read_tsc()
        tsc0, _, mono0 = self._paired_read()
        time.sleep(sample_s)
        tsc1, wall1, mono1 = self._paired_read()
        self._cal_tsc = tsc0
        self._cal_mono = mono0
        self.ns_per_tick = (mono1 - mono0) / (tsc1 - tsc0)
        _k.clock_reanchor(self.ctl, self.clk, tsc1, wall1, mono1, self.ns_per_tick)
        return self.ns_per_tick

    def reanchor_clock(self) -> None:
        """Re-pin the kernel clock to time.time_ns/monotonic_ns (call every few ms).

        Between anchors the kernel extrapolates with the TSC rate, which is
        re-estimated over the whole run, so the error is bounded by the rate
        error times one anchor period instead of growing for the whole session.
        """
        if self.ctl[K_CLOCK_MODE] != 0:
            return
        tsc, wall, mono = self._paired_read()
        if mono - self._cal_mono > 1_000_000_000:
            self.ns_per_tick = (mono - self._cal_mono) / (tsc - self._cal_tsc)
        _k.clock_reanchor(self.ctl, self.clk, tsc, wall, mono, self.ns_per_tick)

    def use_manual_clock(self, wall_ns: int, mono_ns: int) -> None:
        """Stop reading the TSC clock; the caller sets the time with set_clock before each drain."""
        self.ctl[K_CLOCK_MODE] = 1
        self.set_clock(wall_ns, mono_ns)

    def set_clock(self, wall_ns: int, mono_ns: int) -> None:
        self.ctl[K_NOW_WALL] = wall_ns
        self.ctl[K_NOW_MONO] = mono_ns

    def push_feedback(
        self,
        kind: int,
        sym: int,
        side: int = 0,
        qty: int = 0,
        remaining: int = 0,
        flags: int = 0,
        v0: int = 0,
        v1: int = 0,
        after_event: int = 0,
    ) -> bool:
        fb = self.feedback
        with fb.producer_lock:
            return bool(
                _fb_push(fb.slots, fb.cursors, fb.mask, kind, sym, side, qty, remaining, flags, v0, v1, after_event)
            )

    def _args(self) -> tuple:
        st = self.state
        return (
            self.events.slots,
            self.events.cursors,
            self.events.mask,
            self.feedback.slots,
            self.feedback.cursors,
            self.feedback.mask,
            self.books,
            self.imb,
            st["st"],
            st["fl"],
            st["pe_q"],
            st["pe_dq"],
            st["pe_cnt"],
            st["pe_tab"],
            st["g"],
            self.cf,
            self.cff,
            self.ctl,
            self.rk,
            st["ib"],
            self.cmds.slots,
            self.cmds.cursors,
            self.cmds.mask,
            self.clk,
        )

    def drain(self, max_events: int = 1 << 30, max_feedback: int = 1 << 30) -> int:
        n = int(_k.drain(*self._args(), max_events, max_feedback, *self._decision_args()))
        self.total_events += n
        return n

    def enable_decisions(self, capacity: int = 1 << 14) -> None:
        if self._thread is not None:
            raise RuntimeError("enable decisions before starting kernel")
        self.decisions = SpscRing(capacity, DECISION_WIDTH)
        self._precompile()

    def _decision_args(self) -> tuple[Any, Any, int]:
        ring = self.decisions
        return (None, None, -1) if ring is None else (ring.slots, ring.cursors, ring.mask)

    def take_decisions(self) -> list[list[int]]:
        ring = self.decisions
        if ring is None:
            return []
        with ring.consumer_lock:
            tail = int(ring.cursors[TAIL])
            head = int(_cmd_head(ring.cursors))
            rows = [ring.slots[i & ring.mask].tolist() for i in range(tail, head)]
            _cmd_release(ring.cursors, head)
            return rows

    def take_commands(self) -> list[CommandView]:
        """Copy out every published command and release the slots at once.

        At-most-once: a command is handed out exactly one time even if the
        caller fails half way through the list, so a dispatcher error can
        never resend an order. The flip side: commands after a failure are
        lost, including cancels whose TRK flag the kernel already cleared, so
        the consumer must reconcile live orders after a dispatch error.

        Every view of one call shares one take_tsc, read once the head has been
        observed; t0_tsc and done_tsc are the kernel's stamps (t0_tsc is 0 for a
        row not written by an intent loop).
        """
        with self.cmds.consumer_lock:
            cur = self.cmds.cursors
            tail = int(cur[TAIL])
            head = int(_cmd_head(cur))
            if tail == head:
                return []
            take = int(read_tsc())
            slots = self.cmds.slots
            mask = self.cmds.mask
            out: list[CommandView] = []
            for i in range(tail, head):
                fields = slots[i & mask][:CMD_VIEW_WIDTH].tolist()
                fields[CMD_TAKE_TSC] = take
                out.append(CommandView(*fields))
            _cmd_release(cur, head)
        return out

    def start(self, cpu: int | None = None, record_latency: bool = True) -> None:
        if self._thread is not None:
            raise RuntimeError("hot path thread already running")
        self.ctl[K_STOP] = 0
        lat_mask = (len(self.lat) - 1) if record_latency else -1

        def run() -> None:
            if cpu is not None:
                os.sched_setaffinity(0, {cpu})
            self.total_events += int(_k.hot_loop(*self._args(), self.lat, self.svc, lat_mask, *self._decision_args()))

        self._thread = threading.Thread(target=run, name="hotpath-kernel", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        thread = self._thread
        if thread is None:
            return
        self.ctl[K_STOP] = 1
        thread.join(timeout_s)
        if thread.is_alive():
            raise RuntimeError("hot path thread did not stop")
        self._thread = None
