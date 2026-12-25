"""Control plane for the compiled hot path: publish risk state the kernel reads.

Every constant comes from the live RiskEngine's own validator instances
(their caches first, their resolvers on a miss), never from YAML, so the
kernel sees exactly what Python would have cached. Writes are ordered so a
reader that sees a torn update can only fail closed: the
daily-loss "open" flag is cleared first and set last, and the publish
heartbeat is written after everything else. A stale heartbeat rejects every
NEW in the kernel (risk.R_STALE_CONTROL, counted in K_P5_STALE_REJECTS and
logged by the next cycle as hotpath_stale_control_rejects).

Packet P5: each cycle first applies the daily-loss mutations the kernel
requested (apply_kernel_requests: the hard latch, soft trigger or soft
recovery DailyLossLimitValidator.check would have made on that intent),
then publishes the full daily-loss block (publish_daily_loss_block) the
kernel's risk_decide_new ports DailyLossLimitValidator.check over, including
the total the next trading day starts from.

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

Each rk row is rewritten through risk.rk_write_row, a seqlock the kernel
reads with acquire loads, so the kernel never decides on a half-written row.
StormGuard transitions reach ctl[K_SG_STATE] synchronously: the publisher
installs a StormGuard state sink (store_sg_state) that _transition calls
under StormGuard's lock, and the per-cycle mirror store is taken under the
same lock, so a stale cycle can never overwrite a newer HALT.

A halt-exemption revocation reaches ctl[K_HALT_EXEMPT] the same way: the
publisher installs StormGuard's halt-exempt sink, which clears the word
before revoke_halt_exemption returns, and the per-cycle mirror of the word
runs under StormGuard's lock too, so a cycle that read the exemption set
before a revoke can never write the stale 1 back. A sink that raises sets
ctl[K_EXEMPT_SYNC_FAULT] through the failure sink and risk_decide_new rejects
NEW (R_EXEMPT_SYNC) until the next cycle has rewritten K_HALT_EXEMPT from the
exemption set under that lock and cleared the fault.

A position conflict (StormGuard.position_conflict: only cancels may leave) reaches
ctl[K_POSITION_CONFLICT] the same way, set and cleared under StormGuard's lock before
the call that changed it returns. A sink that raises sets the same fault word to
SYNC_FAULT_CONFLICT, which rejects NEW with R_CONFLICT_SYNC until the next cycle.

While HALT or platform reduce-only holds, each cycle publishes how much the strategy
may still close (close_limits.CloseLimitFeed): RK_CLOSE_ROOM per symbol, then
K_CLOSE_ACK. Without a feed, without an answer younger than max_age_ns, or outside a
hold the room is 0, and the kernel refuses every close that a hold limits.
K_REDUCE_ONLY itself is per cycle, so the kernel can learn of reduce-only one cycle
late; OrderAdapter refuses such an order.

The RiskEngine config-reload state reaches ctl[K_CONFIG_STATE] the same way:
the publisher installs RiskEngine's config state sink, which sets the word
under the engine's config lock the moment a reload begins (RiskEngine then
rejects every intent but CANCEL / FORCE_FLAT), and risk_decide_new rejects NEW
(R_CONFIG_RELOAD) while it is set. The word is cleared only by a publish
cycle that began after the reload finished and completed every limit
publication from the reloaded validators, under the same lock and only if no
further reload began meanwhile; a cycle that raises leaves it set.

K_TRADING_ENABLED is set only by arm_trading, which arms when the caller
asserts every precondition explicitly, and the sticky kernel fault (see
kernel.emit_intents) is cleared only by reset_fault.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import structlog
from numba import njit

from hft_platform.core import timebase
from hft_platform.hotpath._intrinsics import load_acquire, store_release
from hft_platform.hotpath.close_limits import CloseLimitFeed
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.kernel import acknowledge_fault
from hft_platform.hotpath.layout import FBK_NET_POS
from hft_platform.hotpath.r47 import G_FAULT
from hft_platform.hotpath.risk import (
    DAY_NS,
    DL_CLAMP,
    DL_MODE_EXACT,
    DL_MODE_LEGACY,
    DLF_HALT,
    DLF_HAS_POSITION,
    DLF_MARK_PENDING,
    DLF_SOFT,
    DLF_STALE,
    K_BP_START_MONO,
    K_BP_THR_US,
    K_CLOSE_ACK,
    K_CONFIG_STATE,
    K_DL_BOUNDARY,
    K_DL_ESCALATE,
    K_DL_OPEN_OK,
    K_DL_VALID_UNTIL,
    K_EXEMPT_SYNC_FAULT,
    K_EXPIRY_ENABLED,
    K_HALT_EXEMPT,
    K_INGRESS_FAULT,
    K_JOURNAL_FULL,
    K_MAX_LOTS,
    K_P5_EXEMPT_BYPASS,
    K_P5_OVERFLOW_REJECTS,
    K_P5_STALE_REJECTS,
    K_P5_UNCERTAIN_REJECTS,
    K_POSITION_CONFLICT,
    K_PUBLISH_MAX_AGE,
    K_PUBLISH_MONO,
    K_REDUCE_ONLY,
    K_SG_STATE,
    K_TRADING_ENABLED,
    RESET_OFFSET_NS,
    RK_CLOSE_ROOM,
    RK_EXP_END,
    RK_EXP_START,
    RK_MAX_NOTIONAL,
    RK_MULT,
    RK_PER_SYM_NOTIONAL,
    RK_PRICE_CAP,
    RK_VALID,
    RK_VER,
    SYNC_FAULT_CONFLICT,
    SYNC_FAULT_EXEMPT,
    p5_dl_fail_closed,
    p5_dl_write,
    p5_read_request,
    rk_write_row,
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


@njit(cache=True, nogil=True)
def store_sg_state(ctl, state):
    """Mirror one StormGuard state into ctl[K_SG_STATE] with a release store."""
    store_release(ctl, K_SG_STATE, state)


@njit(cache=True, nogil=True)
def _store_word(ctl, k, value):
    store_release(ctl, k, value)


@njit(cache=True, nogil=True)
def _load_word(arr, k):
    return load_acquire(arr, k)


def arm_trading(ctl: Any, *, reconciled: bool, ledger_enforce: bool, fresh_publish: bool) -> bool:
    """Set K_TRADING_ENABLED only when every precondition is asserted as the literal True.

    reconciled: positions and live orders were reconciled with the broker;
    ledger_enforce: the ledger journal runs in enforce mode; fresh_publish:
    RiskPublisher completed a cycle within its max age. Anything else, a
    truthy non-bool included, refuses: the word is stored as 0 (disarmed)
    and False is returned.
    """
    if (
        reconciled is True
        and ledger_enforce is True
        and fresh_publish is True
        and _load_word(ctl, K_JOURNAL_FULL) == 0
        and _load_word(ctl, K_INGRESS_FAULT) == 0
    ):
        _store_word(ctl, K_TRADING_ENABLED, 1)
        return True
    _store_word(ctl, K_TRADING_ENABLED, 0)
    logger.warning(
        "hotpath_arm_refused",
        reconciled=reconciled is True,
        ledger_enforce=ledger_enforce is True,
        fresh_publish=fresh_publish is True,
    )
    return False


def disarm_trading(ctl: Any) -> None:
    _store_word(ctl, K_TRADING_ENABLED, 0)


def fault_count(g: Any) -> int:
    return int(_load_word(g, G_FAULT))


def reset_fault(ctl: Any, g: Any) -> int:
    """Acknowledge every kernel fault latched so far, re-enabling NEW; returns the count acknowledged.

    Call only after the consumer reconciled live orders, since a fault means
    a command or an intent row was lost.
    """
    seen = int(acknowledge_fault(ctl, g))
    logger.warning("hotpath_fault_reset", faults=seen)
    return seen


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
        shadow: bool = False,
        close_limits: CloseLimitFeed | None = None,
    ) -> None:
        self.hp = hp
        self.close_limits = close_limits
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
        self.shadow = shadow
        set_state_sink = getattr(risk_engine.storm_guard, "set_state_sink", None)
        if set_state_sink is None:
            raise UnsupportedRiskConfigError("StormGuard has no state sink: HALT would reach the kernel a cycle late")
        set_exempt_sink = getattr(risk_engine.storm_guard, "set_halt_exempt_sink", None)
        if set_exempt_sink is None:
            raise UnsupportedRiskConfigError(
                "StormGuard has no halt-exempt sink: a revoked exemption would reach the kernel a cycle late"
            )
        if getattr(risk_engine.storm_guard, "add_position_conflict_sink", None) is None:
            raise UnsupportedRiskConfigError(
                "StormGuard has no position-conflict sink: a conflict would reach the kernel a cycle late"
            )
        set_config_sink = getattr(risk_engine, "set_config_state_sink", None)
        if set_config_sink is None:
            raise UnsupportedRiskConfigError("RiskEngine has no config state sink: a failed reload would be invisible")
        self.errors = 0
        self._net_sent: dict[int, int] = {}
        self._net_want: dict[int, int] = {}
        self._pos_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._unsubscribe: tuple[Callable[[], None], ...] = (
            risk_engine.storm_guard.add_state_sink(self._on_state),
            risk_engine.storm_guard.add_halt_exempt_sink(self._on_exempt_revoked, self._on_exempt_sink_failed),
            risk_engine.storm_guard.add_position_conflict_sink(self._on_conflict, self._on_conflict_sink_failed),
            risk_engine.add_config_state_sink(self._on_config_state),
        )
        self._p5_applied = 0
        self._p5_seen = {K_P5_STALE_REJECTS: 0, K_P5_EXEMPT_BYPASS: 0}

    def _on_state(self, state: int) -> None:
        store_sg_state(self.hp.ctl, int(state))
        if int(state) == SG_HALT:
            disarm_trading(self.hp.ctl)

    def _on_exempt_revoked(self, strategy_id: str) -> None:
        if strategy_id == self.strategy_id:
            _store_word(self.hp.ctl, K_HALT_EXEMPT, 0)

    def _on_exempt_sink_failed(self, strategy_id: str) -> None:
        _store_word(self.hp.ctl, K_EXEMPT_SYNC_FAULT, SYNC_FAULT_EXEMPT)

    def _on_conflict(self, conflict: bool) -> None:
        _store_word(self.hp.ctl, K_POSITION_CONFLICT, 0 if conflict is False else 1)

    def _on_conflict_sink_failed(self, conflict: bool) -> None:
        _store_word(self.hp.ctl, K_EXEMPT_SYNC_FAULT, SYNC_FAULT_CONFLICT)

    def _on_config_state(self, inconsistent: bool) -> None:
        if inconsistent:
            _store_word(self.hp.ctl, K_CONFIG_STATE, 1)

    def _config_epoch(self) -> int | None:
        """The reload generation this cycle publishes from, or None while the engine's config is not usable."""
        risk = self.risk
        with risk._config_state_lock:
            if risk._config_reload_failed:
                _store_word(self.hp.ctl, K_CONFIG_STATE, 1)
                return None
            return int(risk._config_generation)

    def _settle_config(self, epoch: int | None) -> None:
        """Clear K_CONFIG_STATE once every limit came from the config of generation epoch and it is still current."""
        if epoch is None:
            return
        risk = self.risk
        with risk._config_state_lock:
            if not risk._config_reload_failed and int(risk._config_generation) == epoch:
                _store_word(self.hp.ctl, K_CONFIG_STATE, 0)

    def _mirror_guard_words(self, sg: Any) -> None:
        ctl = self.hp.ctl
        _store_word(ctl, K_POSITION_CONFLICT, 0 if sg.position_conflict is False else 1)
        _store_word(ctl, K_HALT_EXEMPT, 1 if self.strategy_id in sg._halt_exempt_strategies else 0)
        _store_word(ctl, K_EXEMPT_SYNC_FAULT, 0)

    def _publish_close_limits(self, now_mono: int) -> None:
        feed = self.close_limits
        if feed is None:
            return
        ctl = self.hp.ctl
        reduce_only = feed.reduce_only()
        _store_word(ctl, K_REDUCE_ONLY, 1 if reduce_only else 0)
        held = reduce_only or not 0 <= int(ctl[K_SG_STATE]) < SG_HALT
        answer = feed.read(now_mono, self.max_age_ns) if held else None
        for sym, s in self.hp.symbol_ids.items():
            _store_word(self.hp.rk[s], RK_CLOSE_ROOM, 0 if answer is None else answer.rooms.get(sym, 0))
        if answer is not None:
            _store_word(ctl, K_CLOSE_ACK, answer.ack)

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
                cap = int(pb._resolve_cap_raw(sym) * (int(pb.price_codec.scale_factor(sym)) or 1))
            mx = mn._max_notional_scaled_cache.get((sid, sym))
            if mx is None:
                strat_cfg = mn.strat_configs.get(sid, {})
                mx = int(
                    strat_cfg.get("max_notional", mn._default_max_notional_raw)
                    * (int(mn.price_codec.scale_factor(sym)) or 1)
                )
            px = ps._per_symbol_notional_cache.get((sid, sym))
            if px is None:
                strat_cfg = ps.strat_configs.get(sid, {})
                raw = (
                    strat_cfg.get("symbol_limits", {})
                    .get(sym, {})
                    .get("max_notional", ps._default_per_symbol_max_notional_raw)
                )
                px = int(int(raw) * (int(ps.price_codec.scale_factor(sym)) or 1))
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
            if rk[s, RK_VALID] == 1 and rk[s, RK_VER] & 1 == 0 and all(rk[s, k] == v for k, v in row):
                continue
            rk_write_row(rk, s, *(v for _, v in row))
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
        lock = getattr(sg, "_state_lock", None)
        if lock is None:
            store_sg_state(ctl, int(sg.state))
            self._mirror_guard_words(sg)
        else:
            with lock:
                store_sg_state(ctl, int(sg.state))
                self._mirror_guard_words(sg)
        self._publish_close_limits(now_mono)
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

    def publish_slowcode_state(self, now_ns: int) -> None:
        """Read production state; kernel requests never change Python validator state."""
        if not self.shadow:
            self.apply_kernel_requests()
        self.publish_daily_loss_block(now_ns)
        if not self.shadow:
            self.export_kernel_counters()

    def apply_kernel_requests(self) -> bool:
        """Enforce adopts the ported validator transition; shadow observes only."""
        if self.shadow:
            return False
        ok, seq, flags, until, day = p5_read_request(self.hp.ctl)
        if not ok or int(seq) == self._p5_applied:
            return False
        dl = self.v[DailyLossLimitValidator]
        dl.roll_daily_boundary()
        latched = False
        if int(flags) & DLF_HALT and not dl.halt_triggered:
            dl.halt_triggered = True
            dl._halt_reason = "DAILY_LOSS_LIMIT"
            if int(day) < int(dl._current_reset_boundary_ns):
                dl._halt_release_pending = True
            latched = True
        if int(day) >= int(dl._current_reset_boundary_ns):
            soft = bool(int(flags) & DLF_SOFT)
            dl.soft_limit_active = soft
            dl._soft_limit_cooldown_until_ns = int(until) if soft else 0
        self._p5_applied = int(seq)
        if latched:
            self.risk._check_daily_loss_halt()
        logger.info("hotpath_daily_loss_request_applied", seq=int(seq), flags=int(flags), halt_latched=latched)
        return True

    def publish_daily_loss_block(self, now_ns: int) -> None:
        """Publish the daily-loss block risk_decide_new decides from (seqlock, one njit call)."""
        dl = self.v[DailyLossLimitValidator]

        def clamp(v: int) -> int:
            return max(-DL_CLAMP, min(DL_CLAMP, int(v)))

        flags = (
            (DLF_MARK_PENDING if dl._mark_pending else 0)
            | (DLF_HALT if dl.halt_triggered else 0)
            | (DLF_STALE if dl._unrealized_stale else 0)
            | (DLF_SOFT if dl.soft_limit_active else 0)
            | (DLF_HAS_POSITION if dl._position_provider is not None else 0)
        )
        total = sum(dl._accumulated_loss.values()) + dl.daily_unrealized()
        p5_dl_write(
            self.hp.ctl,
            DL_MODE_EXACT if dl._intraday_pnl_enabled else DL_MODE_LEGACY,
            flags,
            clamp(total),
            clamp(dl._last_consistent_total_pnl),
            clamp(dl._last_consistent_ts_ns),
            clamp(dl._last_consistent_mono_ns),
            clamp(dl._STALE_GRACE_NS),
            clamp(dl._soft_limit_cooldown_until_ns),
            clamp(dl._hard_limit_threshold_scaled),
            clamp(dl._soft_limit_threshold_scaled),
            clamp(dl._soft_recovery_threshold_scaled),
            clamp(dl._soft_limit_cooldown_ns),
            clamp(dl._current_reset_boundary_ns),
            clamp(min(int(dl._unrealized_pnl), 0)),
            self._p5_applied,
        )

    def kernel_counters(self) -> dict[str, int]:
        """The kernel's P5 counters (each written only by the kernel thread)."""
        ctl = self.hp.ctl
        return {
            "stale_control_rejects": int(ctl[K_P5_STALE_REJECTS]),
            "halt_exempt_bypass": int(ctl[K_P5_EXEMPT_BYPASS]),
            "daily_loss_uncertain_rejects": int(ctl[K_P5_UNCERTAIN_REJECTS]),
            "overflow_rejects": int(ctl[K_P5_OVERFLOW_REJECTS]),
        }

    def export_kernel_counters(self) -> None:
        """Alert on new stale-control rejects; mirror halt-exempt bypasses into StormGuard's counter."""
        ctl = self.hp.ctl
        stale = int(ctl[K_P5_STALE_REJECTS])
        delta = stale - self._p5_seen[K_P5_STALE_REJECTS]
        if delta > 0:
            logger.error("hotpath_stale_control_rejects", count=delta, total=stale)
        self._p5_seen[K_P5_STALE_REJECTS] = stale
        bypass = int(ctl[K_P5_EXEMPT_BYPASS])
        delta = bypass - self._p5_seen[K_P5_EXEMPT_BYPASS]
        if delta > 0:
            logger.warning("stormguard_halt_exempt_bypass", strategy_id=self.strategy_id, count=delta, source="hotpath")
            metric = getattr(
                getattr(self.risk.storm_guard, "metrics", None), "stormguard_halt_exempt_bypass_total", None
            )
            if metric is not None:
                metric.inc(delta)
        self._p5_seen[K_P5_EXEMPT_BYPASS] = bypass

    def on_pnl(self) -> None:
        """Publish at once; call right after RiskEngine.record_pnl / update_unrealized."""
        self.publish()

    def publish(self) -> None:
        with self._lock:
            try:
                epoch = self._config_epoch()
                self.hp.reanchor_clock()
                now_ns = timebase.now_ns()
                self.publish_constants(now_ns)
                self.publish_slowcode_state(now_ns)
                self.publish_state(now_ns, time.monotonic_ns())
                self._settle_config(epoch)
            except Exception:
                self.errors += 1
                self.hp.ctl[K_DL_OPEN_OK] = 0
                p5_dl_fail_closed(self.hp.ctl)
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
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = ()
