"""Control plane for the compiled hot path: publish risk state the kernel reads.

Every constant comes from the live RiskEngine's own validator instances
(their caches first, their resolvers on a miss), never from YAML, so the
kernel sees exactly what Python would have cached. Writes are ordered so a
reader that sees a torn update can only fall to the slow path: the
daily-loss "open" flag is cleared first and set last, and the publish
heartbeat is written after everything else. A stale heartbeat sends every
NEW intent to the Python RiskEngine (risk.S_STALE_CONTROL).

Each cycle (default 10 ms) also re-derives the per-symbol limits, so a
config reload reaches the kernel within one cycle, and re-anchors the kernel
clock. Net positions reach the kernel only through the feedback ring, so the
kernel thread is their single writer, and from one source only: either this
publisher polls the position store every cycle (default; up to one cycle
behind a fill), or, with positions_from_fills=True, it sends the first
snapshot and the fill path calls on_position() after each PositionDelta. Call
on_pnl() right after RiskEngine.record_pnl so a crossed loss limit is
seen before the next cycle. A cycle that raises is logged and counted, and
clears the daily-loss open flag (fail closed).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import structlog

from hft_platform.core import timebase
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.layout import FBK_NET_POS
from hft_platform.hotpath.risk import (
    DAY_NS,
    K_BP_START_MONO,
    K_BP_THR_US,
    K_DL_BOUNDARY,
    K_DL_ESCALATE,
    K_DL_OPEN_OK,
    K_DL_VALID_UNTIL,
    K_EXPIRY_ENABLED,
    K_HALT_EXEMPT,
    K_MAX_LOTS,
    K_PUBLISH_MAX_AGE,
    K_PUBLISH_MONO,
    K_SG_STATE,
    RESET_OFFSET_NS,
    RK_EXP_END,
    RK_EXP_START,
    RK_MAX_NOTIONAL,
    RK_MULT,
    RK_PER_SYM_NOTIONAL,
    RK_PRICE_CAP,
    RK_VALID,
)
from hft_platform.risk.expiry import expiry_window_ns
from hft_platform.risk.validators import (
    DailyLossLimitValidator,
    ExpiringContractValidator,
    MaxNotionalValidator,
    PerSymbolNotionalValidator,
    PositionLimitValidator,
    PriceBandValidator,
)

_EXPECTED = (
    PriceBandValidator,
    MaxNotionalValidator,
    PerSymbolNotionalValidator,
    PositionLimitValidator,
    DailyLossLimitValidator,
    ExpiringContractValidator,
)
NEVER = 2**62
SG_HALT = 3
logger = structlog.get_logger(__name__)


class UnsupportedRiskConfigError(ValueError):
    pass


def _validators(risk_engine: Any) -> dict[type, Any]:
    found = {type(v): v for v in risk_engine.validators}
    if tuple(type(v) for v in risk_engine.validators) != _EXPECTED:
        names = [type(v).__name__ for v in risk_engine.validators]
        raise UnsupportedRiskConfigError(f"validator list differs from the ported production list: {names}")
    if getattr(risk_engine, "_fast_gate", None) is not None or getattr(risk_engine, "_greeks_validator", None):
        raise UnsupportedRiskConfigError("FastGate / greeks validators are not ported")
    if getattr(found[PriceBandValidator], "lob", None) is not None:
        raise UnsupportedRiskConfigError("PriceBand LOB band is not ported")
    return found


def daily_loss_view(dl: DailyLossLimitValidator, now_ns: int) -> tuple[int, int, int, int]:
    boundary = int(dl._current_reset_boundary_ns)
    next_boundary = ((now_ns - RESET_OFFSET_NS) // DAY_NS) * DAY_NS + RESET_OFFSET_NS + DAY_NS
    if not dl._intraday_pnl_enabled or dl._mark_pending or dl.halt_triggered or dl.soft_limit_active:
        return 0, 0, boundary, next_boundary
    total = sum(dl._accumulated_loss.values()) + dl.daily_unrealized()
    valid_until = next_boundary
    if dl._unrealized_stale:
        grace_end = int(dl._last_consistent_ts_ns) + int(dl._STALE_GRACE_NS)
        if now_ns <= grace_end:
            total = min(total, int(dl._last_consistent_total_pnl))
            valid_until = min(valid_until, grace_end + 1)
    if total >= 0:
        return 1, valid_until, boundary, next_boundary
    loss = -total
    if loss >= dl._hard_limit_threshold_scaled or loss >= dl._soft_limit_threshold_scaled:
        return 0, 0, boundary, next_boundary
    return 1, valid_until, boundary, next_boundary


class RiskPublisher:
    def __init__(
        self,
        hp: HotPathEngine,
        risk_engine: Any,
        strategy_id: str,
        *,
        broker_silence_ns: Callable[[], int] | None = None,
        max_age_ns: int = 50_000_000,
        positions_from_fills: bool = False,
    ) -> None:
        self.hp = hp
        self.risk = risk_engine
        self.strategy_id = strategy_id
        self.v = _validators(risk_engine)
        if broker_silence_ns is None:
            broker_silence_ns = getattr(risk_engine.storm_guard, "broker_silence_ns", None)
        if broker_silence_ns is None:
            raise UnsupportedRiskConfigError("no broker silence source: the back-pressure gate would be dead")
        self.broker_silence_ns = broker_silence_ns
        self.max_age_ns = max_age_ns
        self.positions_from_fills = positions_from_fills
        self.errors = 0
        self._net_sent: dict[int, int] = {}
        self._net_want: dict[int, int] = {}
        self._pos_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def publish_constants(self, now_ns: int) -> None:
        pb = self.v[PriceBandValidator]
        mn = self.v[MaxNotionalValidator]
        ps = self.v[PerSymbolNotionalValidator]
        ex = self.v[ExpiringContractValidator]
        sid = self.strategy_id
        rk = self.hp.rk
        for sym, s in self.hp.symbol_ids.items():
            cap = pb._max_price_scaled_cache.get(sym)
            if cap is None:
                cap = int(pb._resolve_cap_raw(sym) * pb._scale_factor(sym))
            mx = mn._max_notional_scaled_cache.get((sid, sym))
            if mx is None:
                strat_cfg = mn.strat_configs.get(sid, {})
                mx = int(strat_cfg.get("max_notional", mn._default_max_notional_raw) * mn._scale_factor(sym))
            px = ps._per_symbol_notional_cache.get((sid, sym))
            if px is None:
                strat_cfg = ps.strat_configs.get(sid, {})
                raw = (
                    strat_cfg.get("symbol_limits", {})
                    .get(sym, {})
                    .get("max_notional", ps._default_per_symbol_max_notional_raw)
                )
                px = int(int(raw) * ps._scale_factor(sym))
            window = ex._window_ns_cache.get(sym)
            if window is None:
                window = expiry_window_ns(sym, now_ns, ex.cutoff_minute)
            row = (
                (RK_PRICE_CAP, int(cap)),
                (RK_MAX_NOTIONAL, int(mx)),
                (RK_PER_SYM_NOTIONAL, int(px)),
                (RK_MULT, int(mn._contract_multiplier(sym))),
                (RK_EXP_START, min(int(window[0]), NEVER)),
                (RK_EXP_END, min(int(window[1]), NEVER)),
            )
            if rk[s, RK_VALID] == 1 and all(rk[s, k] == v for k, v in row):
                continue
            rk[s, RK_VALID] = 0
            for k, v in row:
                rk[s, k] = v
            rk[s, RK_VALID] = 1
        pl = self.v[PositionLimitValidator]
        strat_cfg = pl.strat_configs.get(sid, {})
        max_lots = pl._max_position_cache.get(sid)
        if max_lots is None:
            max_lots = int(
                strat_cfg.get("max_position_lots", strat_cfg.get("max_position", pl._default_max_position_lots))
            )
        ctl = self.hp.ctl
        ctl[K_MAX_LOTS] = max_lots
        ctl[K_EXPIRY_ENABLED] = 1 if ex.enabled else 0
        ctl[K_PUBLISH_MAX_AGE] = self.max_age_ns

    def publish_state(self, now_ns: int, now_mono: int) -> None:
        ctl = self.hp.ctl
        sg = self.risk.storm_guard
        dl = self.v[DailyLossLimitValidator]
        pl = self.v[PositionLimitValidator]
        open_ok, valid_until, boundary, _ = daily_loss_view(dl, now_ns)
        if open_ok == 0:
            ctl[K_DL_OPEN_OK] = 0
        ctl[K_SG_STATE] = int(sg.state)
        ctl[K_HALT_EXEMPT] = 1 if self.strategy_id in sg._halt_exempt_strategies else 0
        ctl[K_BP_THR_US] = int(sg.thresholds.broker_backpressure_silence_us)
        silence = int(self.broker_silence_ns()) if self.broker_silence_ns is not None else 0
        ctl[K_BP_START_MONO] = now_mono - silence if silence > 0 else 0
        halt = bool(dl.halt_triggered)
        escalate = halt != bool(sg._daily_loss_hold) or (halt and int(sg.state) != SG_HALT)
        ctl[K_DL_ESCALATE] = 1 if escalate else 0
        with self._pos_lock:
            for sym, s in self.hp.symbol_ids.items():
                if not self.positions_from_fills or s not in self._net_want:
                    self._net_want[s] = int(pl._current_position(sym, self.strategy_id))
            self._flush_positions()
        ctl[K_DL_BOUNDARY] = boundary
        ctl[K_DL_VALID_UNTIL] = valid_until
        ctl[K_DL_OPEN_OK] = open_ok
        ctl[K_PUBLISH_MONO] = now_mono

    def on_position(self, s: int, net: int) -> None:
        """Send a symbol's net position to the kernel (applied on the kernel thread).

        The wanted value is remembered first; a push that fails because the
        feedback ring is full is retried on every publish cycle until it lands.
        """
        with self._pos_lock:
            self._net_want[s] = net
            self._flush_positions()

    def _flush_positions(self) -> None:
        for s, net in self._net_want.items():
            if self._net_sent.get(s) != net and self.hp.push_feedback(FBK_NET_POS, s, v0=net):
                self._net_sent[s] = net

    def on_pnl(self) -> None:
        """Publish at once; call right after RiskEngine.record_pnl / update_unrealized."""
        self.publish()

    def publish(self) -> None:
        with self._lock:
            try:
                self.hp.reanchor_clock()
                now_ns = timebase.now_ns()
                self.publish_constants(now_ns)
                self.publish_state(now_ns, time.monotonic_ns())
            except Exception:
                self.errors += 1
                self.hp.ctl[K_DL_OPEN_OK] = 0
                logger.exception("hotpath_risk_publish_failed", errors=self.errors)

    def start(self, period_s: float = 0.01) -> None:
        self.publish()

        def run() -> None:
            while not self._stop.wait(period_s):
                self.publish()

        self._thread = threading.Thread(target=run, name="hotpath-risk-publisher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None
