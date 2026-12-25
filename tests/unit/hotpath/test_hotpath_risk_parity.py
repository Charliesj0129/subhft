"""Differential fuzz: the compiled hot-path risk decision against the real RiskEngine.

Reference: hft_platform.risk.engine.RiskEngine.evaluate + create_command, built from
config/env/prod/strategy_limits.yaml and config/base/strategy_limits.yaml (plus a tuned
variant that makes the per-symbol notional and multi-lot branches reachable), with the
production validator list, a real StormGuard and a fake position store.

Subject: hotpath.control.RiskPublisher publishes the validators' own derived values into
the ctl/rk arrays; hotpath.risk.risk_check_new (and kernel.emit_intents, which wraps it)
decides from those arrays alone.

Contract checked on every case (docs: risk_port_spec.md section 11):
  * kernel R_OK            -> Python approves and the validators/StormGuard state is unchanged
  * kernel reject < SLOW   -> Python rejects with the same reason text and does not mutate
  * Python mutates state   -> the kernel returned a SLOW code (>= SLOW_FIRST)
  * a reducing order that fails an opening check -> S_REDUCE_BYPASS (the kernel never bypasses on its own)
One injected clock feeds timebase.now_ns and time.monotonic_ns for both sides. Net positions reach the
kernel through the feedback ring (hp.drain), exactly as in production.
"""

from __future__ import annotations

import asyncio
import calendar
import copy
import dataclasses
import os
import time as real_time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.core.pricing import SymbolMetadataPriceScaleProvider
from hft_platform.execution.positions import Position
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.hotpath import control as control_mod
from hft_platform.hotpath import kernel as kernel_mod
from hft_platform.hotpath import risk as hr
from hft_platform.hotpath.close_limits import CloseLimits
from hft_platform.hotpath.control import NEVER, RiskPublisher, UnsupportedRiskConfigError
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.layout import (
    CMD_AUX0,
    CMD_AUX1,
    CMD_CREATED_NS,
    CMD_DEADLINE_MONO,
    CMD_DECISION_PRICE,
    CMD_KIND,
    CMD_QTY,
    CMD_REASON,
    CMD_SG_STATE,
    OP_NEW,
    OP_REJECT,
    OP_SLOW_INTENT,
)
from hft_platform.hotpath.r47 import CF_TTL_NS, G_CMD_ID, IB_KIND, IB_PRICE, IB_QTY, IB_SIDE, IBK_NEW
from hft_platform.hotpath.ring import TAIL
from hft_platform.recorder import audit as audit_mod
from hft_platform.risk import engine as risk_engine_mod
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.risk.validators import (
    DailyLossLimitValidator,
    ExpiringContractValidator,
    MaxNotionalValidator,
    PerSymbolNotionalValidator,
    PositionLimitValidator,
    PriceBandValidator,
)

pytestmark = pytest.mark.timeout(func_only=True)

ROOT = Path(__file__).resolve().parents[3]
SYMBOLS_FILE = ROOT / "config" / "symbols.yaml"

SID = "R47_MAKER_TMF"
OTHER_SID = "OTHER_STRATEGY"
SYMBOLS = ("TMFF6", "TMFI6", "TXFI6", "MXFI6")
MAX_AGE_NS = 50_000_000
R47_PARAMS = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 1000,
    "stale_quote_max_ticks": 3,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 1,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 2.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}
GENERIC_WALL = calendar.timegm((2026, 8, 5, 3, 0, 0)) * 1_000_000_000
MONO_BASE = 10**13
GRACE_NS = DailyLossLimitValidator._STALE_GRACE_NS
DAY_NS = 86_400 * 1_000_000_000
INT64_MAX = 2**63 - 1

FUZZ_EXAMPLES = 1500
EMIT_EXAMPLES = 400
STEADY_EXAMPLES = 400

BP_SILENCES = (
    None,
    1,
    499_999_999,
    500_000_000,
    500_000_001,
    999_999_999,
    1_000_000_000,
    1_000_000_001,
    10_000_000_000,
)
DELTAS = (0, 0, 0, 0, 1, 7_919, MAX_AGE_NS - 1, MAX_AGE_NS, MAX_AGE_NS + 1)

FUZZ_SETTINGS = dict(
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=list(HealthCheck),
)


def make_hot_path() -> HotPathEngine:
    """A real engine on the manual clock: the kernel arrays and the feedback ring are the production ones."""
    return HotPathEngine(
        list(SYMBOLS),
        [10_000] * len(SYMBOLS),
        R47_PARAMS,
        manual_clock=True,
        event_capacity=1 << 4,
        command_capacity=1 << 4,
        feedback_capacity=1 << 8,
    )


class _Clock:
    """The one injected clock: wall feeds timebase.now_ns, mono feeds time.monotonic_ns."""

    __slots__ = ("wall", "mono")

    def __init__(self) -> None:
        self.wall = GENERIC_WALL
        self.mono = MONO_BASE


class _TimeShim:
    """Stand-in for the time module inside risk.engine: monotonic_ns from the clock, the rest real."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock

    def monotonic_ns(self) -> int:
        return self._clock.mono

    def __getattr__(self, name: str):
        return getattr(real_time, name)


class _Store:
    """Fake position provider: the only surface RiskEngine reads is .positions."""

    def __init__(self) -> None:
        self.positions: dict[str, Position] = {}


class _EvaluatedRoom:
    """What RiskEngine.evaluate lets a close use: the strategy's net less its pending same-side lots.

    evaluate knows no account limit, so the parity cases publish the room at which the kernel must agree.
    """

    def __init__(self, rig) -> None:
        self.rig = rig

    def reduce_only(self) -> bool:
        return False

    def read(self, now_mono_ns: int, max_age_ns: int) -> CloseLimits:
        buys, sells = getattr(self.rig, "pending", (0, 0))
        rooms = {}
        for sym in SYMBOLS:
            net = self.rig.engine._current_strategy_symbol_net_position(sym, SID)
            rooms[sym] = min(2**62, max(0, net - sells)) if net > 0 else max(-(2**62), min(0, net + buys))
        return CloseLimits(now_mono_ns, int(self.rig.hp.ctl[hr.K_LAST_NEW_CMD]), rooms)


class _NullAudit:
    def log_risk_decision(self, _row) -> None:
        return None


@dataclasses.dataclass(frozen=True)
class DLState:
    """DailyLossLimitValidator state; total PnL = acc0 + acc1 + daily_unrealized()."""

    acc0: int = 0
    acc1: int = 0
    unreal: int = 0
    day_open: int = 0
    known: bool = False
    complete: bool = False
    mark_pending: bool = False
    stale: bool = False
    last_total: int = 0
    grace_g: int = GRACE_NS
    halt: bool = False
    soft_active: bool = False
    cooldown_off: int = 0
    boundary_kind: int = 0


@dataclasses.dataclass(frozen=True)
class Case:
    sym: str = "TMFI6"
    side: int = 0
    price: int = 10_000
    qty: int = 1
    net: int = 0
    net_split: int = 0
    sg_state: int = 0
    exempt: bool = False
    hold: bool = False
    bp_thr_us: int = 1_000_000
    bp_silence: int | None = None
    wall: int = GENERIC_WALL
    delta: int = 0
    cold: bool = True
    dl: DLState = DLState()


def dl_with_total(total: int, *, shape: str = "open", du: int = 0, split: int = 0, **kw) -> DLState:
    """DLState whose Python-side total PnL is exactly `total` in the chosen unrealized shape."""
    day_open = 0 if shape == "open" else 500_000
    return DLState(
        acc0=total - du - split,
        acc1=split,
        unreal=du + day_open,
        day_open=day_open,
        known=shape != "open",
        complete=shape == "complete",
        **kw,
    )


def boundary_of(wall: int) -> int:
    return ((wall - hr.RESET_OFFSET_NS) // DAY_NS) * DAY_NS + hr.RESET_OFFSET_NS


@dataclasses.dataclass
class Outcome:
    case: Case
    code: int
    aux0: int
    aux1: int
    decision: object
    before: dict
    after: dict
    row: object = None
    cmd: object = None
    cmd_seq_step: int = 0


FAIL_CLOSED_CODES = {hr.R_STALE_CONTROL, hr.R_UNRESOLVED, hr.R_OVERFLOW, hr.R_DL_UNCERTAIN}


def expected_reason(code: int, sym: str, aux0: int, aux1: int) -> str:
    if code == hr.R_PRICE_CAP:
        return f"PRICE_EXCEEDS_CAP({sym}): {aux0} > {aux1}"
    if code == hr.R_MAX_NOTIONAL:
        return f"MAX_NOTIONAL_EXCEEDED: {aux0} > {aux1}"
    if code == hr.R_PER_SYMBOL_NOTIONAL:
        return f"PER_SYMBOL_NOTIONAL_EXCEEDED: {aux0} > {aux1}"
    if code == hr.R_POSITION_LIMIT:
        return f"POSITION_LIMIT_EXCEEDED: abs({aux0}) > {aux1}"
    if code == hr.R_EXPIRY:
        return f"EXPIRY_CUTOFF: {sym} past its last-trading-day cutoff"
    return hr.REASON_TEXT[code]


STORM_GUARD_CODES = {hr.R_STORM_HALT, hr.R_STORM_BLOCKED, hr.R_BACKPRESSURE}


def python_reduces(case: Case) -> bool:
    """A positive quantity reduces the position without crossing zero."""
    if case.net == 0 or case.qty <= 0 or case.qty > abs(case.net):
        return False
    signed = case.qty if case.side == int(Side.BUY) else -case.qty
    return abs(case.net + signed) < abs(case.net)


def invalid_reducing_order_under_storm_guard(case: Case, code: int) -> bool:
    """The one place the kernel and Python word a rejection differently (both reject).

    Python lets a reducing order past StormGuard and the price/qty validator then refuses it; the kernel never
    offers its reduce-only hand-off to a non-positive price or qty, so StormGuard's own reason comes first.
    """
    return code in STORM_GUARD_CODES and python_reduces(case) and (case.price <= 0 or case.qty <= 0)


def _assert_parity(out: Outcome) -> None:
    """Section 11 contract for one case; raises AssertionError with the full case on a mismatch."""
    case, code = out.case, out.code
    ctx = f"case={case!r} code={code} aux=({out.aux0}, {out.aux1})"
    decision = out.decision
    mutated = out.before != out.after
    diff = {k: (out.before[k], out.after[k]) for k in out.before if out.before[k] != out.after[k]}
    slow = code >= hr.SLOW_FIRST
    if mutated:
        assert slow, f"Python mutated {diff} but kernel returned non-slow code. {ctx}"
    if code == hr.R_OK:
        assert decision.approved, f"kernel R_OK but Python rejected {decision.reason_code!r}. {ctx}"
        assert decision.reason_code == "OK", ctx
    elif not slow:
        assert not decision.approved, f"kernel rejected {hr.REASON_TEXT[code]} but Python approved. {ctx}"
        if invalid_reducing_order_under_storm_guard(case, code):
            python_code = hr.R_PRICE_ZERO if case.price <= 0 else hr.R_QTY_ZERO
            assert decision.reason_code == hr.REASON_TEXT[python_code], f"python={decision.reason_code!r}. {ctx}"
            if out.row is not None:
                assert (int(out.row[CMD_KIND]), int(out.row[CMD_REASON])) == (OP_REJECT, python_code), ctx
            return
        want = expected_reason(code, case.sym, out.aux0, out.aux1)
        assert decision.reason_code.startswith(hr.REASON_TEXT[code]), f"python={decision.reason_code!r}. {ctx}"
        assert decision.reason_code == want, f"python={decision.reason_code!r} kernel={want!r}. {ctx}"
    if out.row is not None:
        _assert_command_row(out, ctx)


def _assert_command_row(out: Outcome, ctx: str) -> None:
    row, code = out.row, out.code
    kind = int(row[CMD_KIND])
    assert int(row[CMD_QTY]) == out.case.qty, f"command qty {row[CMD_QTY]} != intent qty {out.case.qty}. {ctx}"
    if code == hr.R_OK:
        assert kind == OP_NEW, ctx
        cmd = out.cmd
        assert cmd is not None, ctx
        assert out.cmd_seq_step == 1, f"kernel advanced the command sequence by {out.cmd_seq_step}. {ctx}"
        assert int(cmd.cmd_id) == out.before["cmd_id"] + 1, ctx
        assert int(row[CMD_QTY]) == int(cmd.intent.qty), f"qty {row[CMD_QTY]} vs {cmd.intent.qty}. {ctx}"
        assert int(row[CMD_CREATED_NS]) == int(cmd.created_ns), f"created_ns {row[CMD_CREATED_NS]} vs {cmd.created_ns}"
        assert int(row[CMD_DEADLINE_MONO]) == int(cmd.deadline_ns), (
            f"deadline {row[CMD_DEADLINE_MONO]} vs {cmd.deadline_ns}"
        )
        assert int(row[CMD_SG_STATE]) == int(cmd.storm_guard_state), ctx
        assert int(row[CMD_DECISION_PRICE]) == int(cmd.decision_price), ctx
    elif code >= hr.SLOW_FIRST:
        assert kind != OP_SLOW_INTENT, f"emit_intents handed a NEW to the slow path (P5 decides it exactly). {ctx}"
        if kind == OP_NEW:
            assert out.decision.approved, f"kernel emitted OP_NEW for a slow-code case Python rejected. {ctx}"
            assert out.cmd is not None and out.cmd_seq_step == 1, ctx
            if out.before["sg_state"] == out.after["sg_state"]:
                assert int(row[CMD_SG_STATE]) == int(out.cmd.storm_guard_state), ctx
        else:
            assert kind == OP_REJECT, ctx
            reason = int(row[CMD_REASON])
            assert out.decision.approved is False or reason in FAIL_CLOSED_CODES, (
                f"kernel rejected {hr.REASON_TEXT[reason]} but Python approved. {ctx}"
            )
            assert out.cmd_seq_step == 0, ctx
    else:
        assert kind == OP_REJECT, ctx
        assert (int(row[CMD_REASON]), int(row[CMD_AUX0]), int(row[CMD_AUX1])) == (code, out.aux0, out.aux1), ctx


class Rig:
    """One real RiskEngine + RiskPublisher + ctl/rk arrays under a single injected clock."""

    def __init__(self, name: str, config_path: Path, mp: pytest.MonkeyPatch) -> None:
        self.name = name
        self.clock = _Clock()
        mp.setattr(timebase, "now_ns", lambda: self.clock.wall)
        mp.setattr(timebase, "monotonic_ns", lambda: self.clock.mono)
        mp.setattr(risk_engine_mod, "time", _TimeShim(self.clock))
        mp.setattr(control_mod, "time", _TimeShim(self.clock))
        mp.setattr(audit_mod, "get_audit_writer", lambda *a, **k: _NullAudit())
        self.sg = StormGuard()
        self.store = _Store()
        self.engine = make_engine(config_path, self.sg, self.store)
        self.hp = make_hot_path()
        self.hp.ctl[hr.K_TRADING_ENABLED] = 1
        self.pub = RiskPublisher(self.hp, self.engine, SID, max_age_ns=MAX_AGE_NS, close_limits=_EvaluatedRoom(self))
        v = self.pub.v
        self.pb, self.mn, self.ps = v[PriceBandValidator], v[MaxNotionalValidator], v[PerSymbolNotionalValidator]
        self.pl, self.dl, self.ex = v[PositionLimitValidator], v[DailyLossLimitValidator], v[ExpiringContractValidator]
        self.bp_start: int | None = None
        self.sg.set_broker_stall_provider(self._silence)
        self.cmds, self.books, self.r47, self.cf = self.hp.cmds, self.hp.books, self.hp.state, self.hp.cf
        self._prime()

    def _silence(self) -> int:
        return 0 if self.bp_start is None else max(0, self.clock.mono - self.bp_start)

    def _prime(self) -> None:
        """Let Python fill its own caches once, then read the edges from the validators, not the publisher."""
        for sym in SYMBOLS:
            self.reset_python_state(Case(sym=sym, cold=False))
            intent = self.intent(Case(sym=sym), self.clock.wall)
            decision = self.engine.evaluate(intent)
            assert decision.approved, f"priming intent for {sym} rejected: {decision.reason_code}"
        assert self.mn._contract_multiplier("TMFI6") == 10, "symbol metadata did not load: multiplier would be 1"
        thr = SimpleNamespace(
            soft=self.dl._soft_limit_threshold_scaled,
            recovery=self.dl._soft_recovery_threshold_scaled,
            hard=self.dl._hard_limit_threshold_scaled,
            cooldown=self.dl._soft_limit_cooldown_ns,
        )
        self.thr = thr
        t = {0, 1, -1, 12_345, -12_345}
        for edge in (thr.soft, thr.recovery, thr.hard):
            t.update({-(edge - 1), -edge, -(edge + 1)})
        t.add(-2 * thr.hard)
        self.totals = sorted(t)
        prices = {-1, 0, 1, 10_000, 5_000_001, INT64_MAX}
        self.windows: dict[str, tuple[int, int]] = {}
        for sym in SYMBOLS:
            cap = self.pb._max_price_scaled_cache[sym]
            mult = self.mn._contract_multiplier(sym)
            lim_max = self.mn._max_notional_scaled_cache[(SID, sym)]
            lim_sym = self.ps._per_symbol_notional_cache[(SID, sym)]
            prices.update({cap - 1, cap, cap + 1})
            for qty in (1, 2):
                for lim in (lim_max, lim_sym):
                    edge = lim // (mult * qty)
                    prices.update({edge - 1, edge, edge + 1})
            self.windows[sym] = self.ex._window_ns_cache[sym]
        self.prices = sorted(p for p in prices if p >= -1)
        bound = boundary_of(GENERIC_WALL) + DAY_NS
        walls = [GENERIC_WALL] * 6 + [bound - 1, bound, bound + 1]
        for start, end in self.windows.values():
            if start < NEVER:
                walls += [start - 1, start, start + 1, end - 1, end, end + 1]
        self.walls = walls

    def intent(self, case: Case, wall: int) -> OrderIntent:
        return OrderIntent(
            intent_id=1,
            strategy_id=SID,
            symbol=case.sym,
            intent_type=IntentType.NEW,
            side=Side(case.side),
            price=case.price,
            qty=case.qty,
            ttl_ns=int(self.cf[CF_TTL_NS]),
            timestamp_ns=wall,
        )

    def snapshot(self) -> dict:
        dl = self.dl
        return copy.deepcopy(
            {
                "halt_triggered": dl.halt_triggered,
                "halt_reason": dl._halt_reason,
                "halt_release_pending": dl._halt_release_pending,
                "soft_limit_active": dl.soft_limit_active,
                "cooldown_until": dl._soft_limit_cooldown_until_ns,
                "accumulated": dict(dl._accumulated_loss),
                "reset_boundary": dl._current_reset_boundary_ns,
                "unrealized": dl._unrealized_pnl,
                "unrealized_stale": dl._unrealized_stale,
                "last_consistent_total": dl._last_consistent_total_pnl,
                "last_consistent_ts": dl._last_consistent_ts_ns,
                "day_open": dl._unrealized_day_open,
                "day_open_known": dl._day_open_known,
                "unrealized_complete": dl._unrealized_complete,
                "mark_pending": dl._mark_pending,
                "sg_state": int(self.sg.state),
                "sg_daily_loss_hold": self.sg.daily_loss_hold,
                "sg_halt_exempt": self.sg._halt_exempt_strategies,
                "cmd_id": self.engine._monotonic_cmd_id,
            }
        )

    def reset_python_state(self, case: Case) -> None:
        """Start an independent armed risk case, including the HALT-disarmed kernel latch."""
        c, d = case, case.dl
        self.hp.ctl[hr.K_TRADING_ENABLED] = 1
        eval_wall = c.wall
        self.clock.wall, self.clock.mono = eval_wall, MONO_BASE + c.delta
        self.sg.state = StormGuardState(c.sg_state)
        self.sg._halt_exempt_strategies = frozenset({SID}) if c.exempt else frozenset()
        self.sg._daily_loss_hold = c.hold
        self.sg.thresholds.broker_backpressure_silence_us = c.bp_thr_us
        pub_silence = None if c.bp_silence is None else c.bp_silence - c.delta
        self.bp_start = None if pub_silence is None or pub_silence <= 0 else MONO_BASE - pub_silence
        positions = self.store.positions
        positions.clear()
        first = c.net - c.net_split
        positions[f"A1:{SID}:{c.sym}"] = Position("A1", SID, c.sym, net_qty=first)
        positions[f"A2:{SID}:{c.sym}"] = Position("A2", SID, c.sym, net_qty=c.net_split)
        positions[f"A1:{OTHER_SID}:{c.sym}"] = Position("A1", OTHER_SID, c.sym, net_qty=2)
        other_sym = next(s for s in SYMBOLS if s != c.sym)
        positions[f"A1:{SID}:{other_sym}"] = Position("A1", SID, other_sym, net_qty=-3)
        dl = self.dl
        dl._accumulated_loss.clear()
        dl._accumulated_loss[SID] = d.acc0
        dl._accumulated_loss[OTHER_SID] = d.acc1
        dl._unrealized_pnl = d.unreal
        dl._unrealized_day_open = d.day_open
        dl._day_open_known = d.known
        dl._unrealized_complete = d.complete
        dl._mark_pending = d.mark_pending
        dl._unrealized_stale = d.stale
        dl._last_consistent_total_pnl = d.last_total
        dl._last_consistent_ts_ns = eval_wall - GRACE_NS + d.grace_g
        dl._last_consistent_mono_ns = MONO_BASE - GRACE_NS + d.grace_g
        dl.halt_triggered = d.halt
        dl._halt_reason = "DAILY_LOSS_LIMIT" if d.halt else ""
        dl._halt_release_pending = False
        dl.soft_limit_active = d.soft_active
        dl._soft_limit_cooldown_until_ns = eval_wall + d.cooldown_off if d.soft_active else 0
        dl._current_reset_boundary_ns = boundary_of(eval_wall) + (0, -DAY_NS, DAY_NS)[d.boundary_kind]
        if c.cold:
            self.pb._max_price_scaled_cache.clear()
            self.mn._max_notional_scaled_cache.clear()
            self.ps._per_symbol_notional_cache.clear()
            self.pl._max_position_cache.clear()
            self.ex._window_ns_cache.clear()

    def publish(self, case: Case) -> None:
        """Publish exactly as the control thread would, delta ns before the decision."""
        self.clock.wall, self.clock.mono = case.wall - case.delta, MONO_BASE
        errors = self.pub.errors
        self.pub.publish()
        assert self.pub.errors == errors, f"publish cycle failed. case={case!r}"
        self.hp.drain(0)
        self.clock.wall, self.clock.mono = case.wall, MONO_BASE + case.delta

    def run(self, case: Case, via: str = "direct") -> Outcome:
        self.reset_python_state(case)
        before = self.snapshot()
        self.pub._p5_applied = int(self.hp.ctl[hr.K_P5_KS_SEQ])
        self.publish(case)
        sym_idx = self.hp.symbol_ids[case.sym]
        wall, mono = self.clock.wall, self.clock.mono
        ctl, rk = self.hp.ctl, self.hp.rk
        code, aux0, aux1 = (
            int(x) for x in hr.risk_check_new(ctl, rk, sym_idx, case.side, case.price, case.qty, wall, mono)
        )
        row = None
        seq_before = int(self.r47["g"][G_CMD_ID])
        if via == "emit":
            row = self.emit(sym_idx, case, wall, mono)
        decision = self.engine.evaluate(self.intent(case, wall))
        after = self.snapshot()
        cmd = None
        if row is not None and int(row[CMD_KIND]) == OP_NEW and decision.approved:
            cmd = self.engine.create_command(self.intent(case, wall))
        step = int(self.r47["g"][G_CMD_ID]) - seq_before
        out = Outcome(case, code, aux0, aux1, decision, before, after, row, cmd, step)
        if row is not None:
            row_code = hr.R_OK if int(row[CMD_KIND]) == OP_NEW else int(row[CMD_REASON])
            if invalid_reducing_order_under_storm_guard(case, code):
                want = hr.R_PRICE_ZERO if case.price <= 0 else hr.R_QTY_ZERO
                assert row_code == want, f"emit_intents code {row_code}: P5 words it as Python does. case={case!r}"
            elif code < hr.SLOW_FIRST:
                assert row_code == code, f"emit_intents code {row_code} != risk_check_new code {code}. case={case!r}"
        return out

    def emit(self, sym_idx: int, case: Case, wall: int, mono: int):
        ib = self.r47["ib"]
        ib[0, IB_KIND], ib[0, IB_SIDE], ib[0, IB_PRICE], ib[0, IB_QTY] = IBK_NEW, case.side, case.price, case.qty
        cur = self.cmds.cursors
        kernel_mod.emit_intents(
            1,
            ib,
            self.books,
            self.r47["st"],
            self.r47["g"],
            self.cf,
            self.hp.ctl,
            self.hp.rk,
            self.cmds.slots,
            cur,
            self.cmds.mask,
            sym_idx,
            wall,
            mono,
            0,
        )
        head, tail = self.cmds.head(), self.cmds.tail()
        assert head - tail == 1, f"emit_intents wrote {head - tail} records"
        row = self.cmds.slots[tail & self.cmds.mask].copy()
        cur[TAIL] = head
        return row

    def check(self, case: Case, via: str = "direct") -> Outcome:
        out = self.run(case, via)
        _assert_parity(out)
        return out


def make_engine(config_path: Path, sg: StormGuard, store: _Store) -> RiskEngine:
    provider = SymbolMetadataPriceScaleProvider(SymbolMetadata(str(SYMBOLS_FILE)))
    engine = RiskEngine(
        str(config_path),
        asyncio.Queue(),
        asyncio.Queue(),
        price_scale_provider=provider,
        storm_guard=sg,
        position_provider=store,
    )
    engine._trace_sampler = None
    return engine


def hermetic_env(mp: pytest.MonkeyPatch) -> None:
    for key in [k for k in os.environ if k.startswith(("HFT_RISK_", "HFT_STORMGUARD_"))]:
        mp.delenv(key)
    for key in (
        "HFT_LOB_STATS_MODE",
        "HFT_STATS_TUPLE",
        "HFT_MD_SYNTHETIC_SIDE",
        "HFT_ORDER_QUEUE_FULL_HALT_THRESHOLD",
        "HFT_TRADE_CLASSIFICATION_ENABLED",
        "SYMBOLS_CONFIG",
    ):
        mp.delenv(key, raising=False)
    mp.setenv("HFT_EVENT_MODE", "event")
    mp.setenv("HFT_DEFAULT_INTENT_TTL_MS", "5000")
    mp.setenv("HFT_STALE_EVENT_THRESHOLD_MS", "500")


@pytest.fixture(scope="module", autouse=True)
def _warm_kernels(compiled_kernels: None) -> None:
    """Load the kernels outside the per-test timeout; the session fixture builds them once for all workers."""
    with pytest.MonkeyPatch.context() as mp:
        hermetic_env(mp)
        make_hot_path()


def config_for(kind: str, tmp_dir: Path) -> Path:
    prod = ROOT / "config" / "env" / "prod" / "strategy_limits.yaml"
    if kind == "prod":
        return prod
    if kind == "base":
        return ROOT / "config" / "base" / "strategy_limits.yaml"
    cfg = yaml.safe_load(prod.read_text())
    cfg.setdefault("strategies", {})[SID] = {
        "max_position_lots": 2,
        "max_notional": 800_000,
        "symbol_limits": {"TMFI6": {"max_notional": 300_000}},
    }
    path = tmp_dir / "strategy_limits_tuned.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


@pytest.fixture(scope="module", params=("prod", "base", "prod_tuned"))
def rig(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        hermetic_env(mp)
        cfg = config_for(request.param, tmp_path_factory.mktemp("risk_cfg"))
        yield Rig(request.param, cfg, mp)


def _flag(true_in_ten: int):
    return st.sampled_from([False] * (10 - true_in_ten) + [True] * true_in_ten)


@st.composite
def _dl_states(draw, totals):
    total = draw(st.sampled_from(totals))
    shape = draw(st.sampled_from(("open", "complete", "incomplete")))
    du = draw(st.sampled_from((0, 1_000_000, -1_000_000, 123)))
    split = draw(st.sampled_from((0, 1, -1, 2_500_000)))
    day_open = 0 if shape == "open" else draw(st.sampled_from((0, 500_000, 3_000_000)))
    return DLState(
        acc0=total - du - split,
        acc1=split,
        unreal=du + day_open,
        day_open=day_open,
        known=shape != "open",
        complete=shape == "complete",
        mark_pending=draw(_flag(1)),
        stale=draw(_flag(4)),
        last_total=draw(st.sampled_from(totals)),
        grace_g=draw(st.sampled_from((-2, -1, 0, 1, 2, GRACE_NS, -GRACE_NS))),
        halt=draw(_flag(1)),
        soft_active=draw(_flag(3)),
        cooldown_off=draw(st.sampled_from((-1, 0, 1, 60_000_000_000, -60_000_000_000))),
        boundary_kind=draw(st.sampled_from((0, 0, 0, 1, 2))),
    )


def case_strategy(rig: Rig, *, qtys=(1, 2)):
    return st.builds(
        Case,
        sym=st.sampled_from(SYMBOLS),
        side=st.sampled_from((0, 1)),
        price=st.sampled_from(rig.prices),
        qty=st.sampled_from(qtys),
        net=st.integers(-3, 3),
        net_split=st.sampled_from((0, 1, -1, 2)),
        sg_state=st.sampled_from((0, 1, 2, 3)),
        exempt=_flag(1),
        hold=_flag(2),
        bp_thr_us=st.sampled_from((1_000_000, 1_000_000, 500_000, 0)),
        bp_silence=st.sampled_from(BP_SILENCES),
        wall=st.sampled_from(rig.walls),
        delta=st.sampled_from(DELTAS),
        cold=st.booleans(),
        dl=_dl_states(rig.totals),
    )


def steady_strategy(rig: Rig):
    """Healthy platform: NORMAL/WARM, no outstanding broker call, daily loss below every threshold."""
    healthy_totals = [t for t in rig.totals if t >= 0 or -t < min(rig.thr.soft, rig.thr.hard)]
    return st.builds(
        Case,
        sym=st.sampled_from(SYMBOLS),
        side=st.sampled_from((0, 1)),
        price=st.sampled_from(rig.prices),
        qty=st.sampled_from((1, 2)),
        net=st.integers(-3, 3),
        net_split=st.sampled_from((0, 1, -1, 2)),
        sg_state=st.sampled_from((0, 1)),
        exempt=_flag(1),
        hold=st.just(False),
        bp_silence=st.just(None),
        wall=st.just(GENERIC_WALL),
        delta=st.sampled_from(DELTAS[:-1]),
        cold=st.booleans(),
        dl=st.builds(
            lambda total, shape, stale, g, kind: dl_with_total(
                total, shape=shape, stale=stale, last_total=total, grace_g=g, boundary_kind=kind
            ),
            st.sampled_from(healthy_totals),
            st.sampled_from(("open", "complete", "incomplete")),
            _flag(3),
            st.sampled_from((0, 1, GRACE_NS)),
            st.sampled_from((0, 2)),
        ),
    )


def edge_cases(rig: Rig, *, qtys=(1, 2)) -> list[Case]:
    """Deterministic table: every comparator at -1/0/+1, one family at a time against a healthy base."""
    base = Case()
    cases: list[Case] = []
    add = cases.append
    for sym in SYMBOLS:
        for qty in qtys:
            for side in (0, 1):
                for price in rig.prices:
                    add(dataclasses.replace(base, sym=sym, qty=qty, side=side, price=price))
    for sg in (0, 1, 2, 3):
        for net in range(-3, 4):
            for side in (0, 1):
                for exempt in (False, True):
                    for silence in (None, 999_999_999, 1_000_000_000):
                        add(Case(sg_state=sg, net=net, side=side, exempt=exempt, bp_silence=silence))
    for thr_us in (0, 500_000):
        for silence in BP_SILENCES:
            for net in (-1, 0, 1):
                add(Case(bp_thr_us=thr_us, bp_silence=silence, net=net, side=0))
    for total in rig.totals:
        for shape in ("open", "complete", "incomplete"):
            for stale in (False, True):
                for soft in (False, True):
                    for halt in (False, True):
                        for last in (0, -rig.thr.soft, -rig.thr.hard):
                            dl = dl_with_total(
                                total, shape=shape, stale=stale, last_total=last, soft_active=soft, halt=halt, grace_g=1
                            )
                            add(Case(dl=dl))
        add(Case(dl=dl_with_total(total, mark_pending=True)))
        for sg in (0, 3):
            for net in (-1, 0, 1):
                add(Case(sg_state=sg, net=net, side=1, hold=True, dl=dl_with_total(total, halt=True)))
    for delta in (0, 1):
        for g in (-2, -1, 0, 1, 2):
            for last in (0, -rig.thr.soft, -rig.thr.hard):
                add(Case(delta=delta, dl=dl_with_total(-(rig.thr.hard - 1), stale=True, last_total=last, grace_g=g)))
        for off in (-1, 0, 1):
            for total in (-(rig.thr.recovery - 1), -rig.thr.recovery, -(rig.thr.recovery + 1)):
                for net in (-1, 0, 1):
                    add(Case(delta=delta, net=net, dl=dl_with_total(total, soft_active=True, cooldown_off=off)))
        bound = boundary_of(GENERIC_WALL) + DAY_NS
        for wall in (bound - 1, bound, bound + 1):
            for kind in (0, 1, 2):
                add(Case(wall=wall, delta=delta, dl=dl_with_total(0, boundary_kind=kind)))
    for sym, (start, end) in rig.windows.items():
        if start >= NEVER:
            continue
        for wall in (start - 1, start, start + 1, end - 1, end, end + 1):
            for net in (-1, 0, 1):
                for side in (0, 1):
                    for delta in (0, 1):
                        add(Case(sym=sym, wall=wall, net=net, side=side, delta=delta))
    for delta in DELTAS:
        for sg in (0, 3):
            add(Case(delta=delta, sg_state=sg))
    return cases


def _run_table(rig: Rig, cases: list[Case], via: str = "direct") -> Counter:
    tally: Counter = Counter()
    for case in cases:
        tally[rig.check(case, via).code] += 1
    return tally


def _slow_rate(tally: Counter) -> float:
    total = sum(tally.values())
    return sum(n for code, n in tally.items() if code >= hr.SLOW_FIRST) / total


REJECT_CODES_ALWAYS = {
    hr.R_STORM_HALT,
    hr.R_STORM_BLOCKED,
    hr.R_BACKPRESSURE,
    hr.R_PRICE_ZERO,
    hr.R_PRICE_CAP,
    hr.R_MAX_NOTIONAL,
    hr.R_POSITION_LIMIT,
    hr.R_EXPIRY,
}
SLOW_CODES_ALWAYS = {hr.S_EXEMPT, hr.S_DAILY_LOSS, hr.S_STALE_CONTROL, hr.S_REDUCE_BYPASS}


def test_kernel_matches_python_on_comparator_edge_table(rig):
    tally = _run_table(rig, edge_cases(rig))
    assert tally[hr.R_OK] > 0
    assert REJECT_CODES_ALWAYS <= set(tally), f"edge table never reached {REJECT_CODES_ALWAYS - set(tally)}"
    assert SLOW_CODES_ALWAYS <= set(tally), f"edge table never reached {SLOW_CODES_ALWAYS - set(tally)}"
    assert hr.S_UNRESOLVED not in tally and hr.S_OVERFLOW not in tally
    if rig.name == "prod_tuned":
        assert tally[hr.R_PER_SYMBOL_NOTIONAL] > 0
    print(
        f"EDGE[{rig.name}] n={sum(tally.values())} slow_rate={_slow_rate(tally):.4f} codes={dict(sorted(tally.items()))}"
    )


def test_kernel_matches_python_on_randomized_state_combinations(rig):
    tally: Counter = Counter()

    @settings(max_examples=FUZZ_EXAMPLES, **FUZZ_SETTINGS)
    @given(case=case_strategy(rig))
    def fuzz(case):
        tally[rig.check(case).code] += 1

    fuzz()
    assert sum(tally.values()) >= FUZZ_EXAMPLES // 2
    assert tally[hr.R_OK] > 0
    assert REJECT_CODES_ALWAYS - {hr.R_EXPIRY} <= set(tally), f"fuzz never reached {REJECT_CODES_ALWAYS - set(tally)}"
    print(
        f"FUZZ[{rig.name}] n={sum(tally.values())} slow_rate={_slow_rate(tally):.4f} codes={dict(sorted(tally.items()))}"
    )


def test_kernel_emit_intents_commands_match_python_decision_and_create_command(rig):
    cases = edge_cases(rig, qtys=(1,))
    tally = _run_table(rig, cases, via="emit")
    assert tally[hr.R_OK] > 0, "no approved command was compared against create_command"

    @settings(max_examples=EMIT_EXAMPLES, **FUZZ_SETTINGS)
    @given(case=case_strategy(rig, qtys=(1,)))
    def fuzz(case):
        tally[rig.check(case, via="emit").code] += 1

    fuzz()
    assert REJECT_CODES_ALWAYS - {hr.R_EXPIRY} <= set(tally)
    print(f"EMIT[{rig.name}] n={sum(tally.values())} slow_rate={_slow_rate(tally):.4f}")


def test_kernel_emit_intents_commands_match_python_for_multi_lot_quantities(rig):
    """The intent quantity reaches risk and the command row: multi-lot orders match RiskEngine and create_command."""
    cases = edge_cases(rig, qtys=(2, 3))
    tally = _run_table(rig, cases, via="emit")
    assert tally[hr.R_OK] > 0, "no approved multi-lot command was compared against create_command"
    assert tally[hr.R_MAX_NOTIONAL] + tally[hr.R_PER_SYMBOL_NOTIONAL] > 0, "notional was never priced per lot"

    @settings(max_examples=EMIT_EXAMPLES // 2, **FUZZ_SETTINGS)
    @given(case=case_strategy(rig, qtys=(2, 3, 5)))
    def fuzz(case):
        tally[rig.check(case, via="emit").code] += 1

    fuzz()
    assert REJECT_CODES_ALWAYS - {hr.R_EXPIRY} <= set(tally)


def test_kernel_only_hands_reducing_orders_to_python_while_platform_is_healthy(rig):
    """Healthy platform: every slow-path intent is a reducing order that needed the bypass, never an opening one."""
    tally: Counter = Counter()

    bypass_cases: list[Case] = []

    @settings(max_examples=STEADY_EXAMPLES, **FUZZ_SETTINGS)
    @given(case=steady_strategy(rig))
    def fuzz(case):
        code = rig.check(case).code
        tally[code] += 1
        if code == hr.S_REDUCE_BYPASS:
            bypass_cases.append(case)

    fuzz()
    slow = {code: n for code, n in tally.items() if code >= hr.SLOW_FIRST and code != hr.S_REDUCE_BYPASS}
    assert slow == {}, f"healthy-state intents fell to the Python RiskEngine: {slow}"
    assert tally[hr.R_OK] > 0
    assert tally[hr.S_REDUCE_BYPASS] > 0, "steady sweep never produced a reducing order that needs the hand-off"
    not_reducing = [c for c in bypass_cases if not python_reduces(c)]
    assert not_reducing == [], f"reduce-only hand-off for orders Python does not treat as reducing: {not_reducing[:3]}"
    print(f"STEADY[{rig.name}] n={sum(tally.values())} slow_rate={_slow_rate(tally):.4f}")


def test_kernel_takes_no_slow_path_for_r47_shaped_orders_while_platform_is_healthy(rig):
    """R47 quotes one lot at a time with max_pos 1: no opening or reducing order of that shape may leave the kernel."""
    tally: Counter = Counter()
    for sym in SYMBOLS:
        for net in (-1, 0, 1):
            for side in (0, 1):
                for price in (1, 10_000):
                    for sg_state in (0, 1):
                        for delta in (0, 1, MAX_AGE_NS):
                            case = Case(sym=sym, net=net, side=side, price=price, sg_state=sg_state, delta=delta)
                            tally[rig.check(case).code] += 1
    slow = {code: n for code, n in tally.items() if code >= hr.SLOW_FIRST}
    assert slow == {}, f"R47-shaped orders fell to the Python RiskEngine: {slow}"
    assert tally[hr.R_OK] > 0
    print(
        f"R47SHAPE[{rig.name}] n={sum(tally.values())} slow_rate={_slow_rate(tally):.4f} codes={dict(sorted(tally.items()))}"
    )


def test_kernel_matches_python_on_nonpositive_quantities(rig):
    tally: Counter = Counter()
    for qty in (0, -1):
        for sg in (0, 2, 3):
            for net in range(-3, 4):
                for side in (0, 1):
                    for price in (0, 10_000):
                        tally[rig.check(Case(qty=qty, sg_state=sg, net=net, side=side, price=price)).code] += 1
    assert tally[hr.R_QTY_ZERO] > 0
    assert tally[hr.R_PRICE_ZERO] > 0


def test_publisher_mirrors_validator_caches_that_differ_from_current_config(rig):
    """First-use caches are the truth Python decides from; the kernel must read them, not re-derive from YAML."""
    sym = "TMFI6"
    rig.reset_python_state(Case(sym=sym, cold=False))
    rig.pb._max_price_scaled_cache[sym] = 1_000_000
    rig.mn._max_notional_scaled_cache[(SID, sym)] = 7_000_000
    rig.ps._per_symbol_notional_cache[(SID, sym)] = 6_000_000
    rig.pl._max_position_cache[SID] = 3
    rig.ex._window_ns_cache[sym] = (GENERIC_WALL - 5, GENERIC_WALL + 5)
    tally: Counter = Counter()
    try:
        prices = (999_999, 1_000_000, 1_000_001, 300_000, 300_001, 600_000, 600_001, 700_000, 700_001)
        for price in prices:
            for qty in (1, 2):
                for net in range(-3, 4):
                    for side in (0, 1):
                        for wall in (GENERIC_WALL - 6, GENERIC_WALL - 5, GENERIC_WALL + 4, GENERIC_WALL + 5):
                            case = Case(sym=sym, price=price, qty=qty, net=net, side=side, wall=wall, cold=False)
                            tally[rig.check(case).code] += 1
    finally:
        rig.reset_python_state(Case())
    wanted = {hr.R_PRICE_CAP, hr.R_MAX_NOTIONAL, hr.R_PER_SYMBOL_NOTIONAL, hr.R_POSITION_LIMIT, hr.R_EXPIRY}
    assert wanted <= set(tally), f"forced caches never produced {wanted - set(tally)}"
    assert rig.hp.rk[rig.hp.symbol_ids[sym], hr.RK_PRICE_CAP] == 1_000_000


def test_stale_heartbeat_returns_stale_control_one_ns_past_max_age(rig):
    ctl, rk = rig.hp.ctl, rig.hp.rk
    for sg_state, healthy_code in ((0, hr.R_OK), (3, hr.R_STORM_HALT)):
        case = Case(sg_state=sg_state)
        rig.reset_python_state(case)
        rig.publish(case)
        beat = int(ctl[hr.K_PUBLISH_MONO])
        sym_idx = rig.hp.symbol_ids[case.sym]
        wall = rig.clock.wall

        def decide(mono_now, wall_now=wall):
            return hr.risk_check_new(ctl, rk, sym_idx, case.side, case.price, case.qty, wall_now, mono_now)[0]

        assert beat == MONO_BASE
        assert int(ctl[hr.K_PUBLISH_MAX_AGE]) == MAX_AGE_NS
        assert decide(beat + MAX_AGE_NS) == healthy_code
        assert decide(beat + MAX_AGE_NS + 1) == hr.S_STALE_CONTROL
        assert decide(beat + 10 * MAX_AGE_NS) == hr.S_STALE_CONTROL
        assert decide(beat + MAX_AGE_NS, wall + 3_600 * 1_000_000_000) != hr.S_STALE_CONTROL


def test_never_published_control_block_is_stale_for_every_intent():
    ctl, rk = hr.new_control(1)
    ctl[hr.K_TRADING_ENABLED] = 1
    ctl[hr.K_PUBLISH_MAX_AGE] = MAX_AGE_NS
    rk[0, hr.RK_VALID] = 1
    code = hr.risk_check_new(ctl, rk, 0, 0, 10_000, 1, GENERIC_WALL, MONO_BASE)[0]
    assert code == hr.S_STALE_CONTROL


def test_trading_disabled_returns_disabled_code_ahead_of_every_other_check(rig):
    ctl, rk = rig.hp.ctl, rig.hp.rk
    scenarios = {
        "healthy": Case(),
        "storm_halt": Case(sg_state=3),
        "latched_daily_loss": Case(dl=dl_with_total(-rig.thr.hard, halt=True)),
    }
    for name, case in scenarios.items():
        rig.reset_python_state(case)
        rig.publish(case)
        sym_idx = rig.hp.symbol_ids[case.sym]
        wall, fresh = rig.clock.wall, int(ctl[hr.K_PUBLISH_MONO])
        late = fresh + MAX_AGE_NS + 1
        enabled = hr.risk_check_new(ctl, rk, sym_idx, case.side, case.price, case.qty, wall, fresh)[0]
        ctl[hr.K_TRADING_ENABLED] = 0
        try:
            now_fresh = hr.risk_check_new(ctl, rk, sym_idx, case.side, case.price, case.qty, wall, fresh)[0]
            now_late = hr.risk_check_new(ctl, rk, sym_idx, case.side, case.price, case.qty, wall, late)[0]
            row = rig.emit(sym_idx, case, wall, fresh)
        finally:
            ctl[hr.K_TRADING_ENABLED] = 1
        assert enabled != hr.R_DISABLED, name
        assert now_fresh == hr.R_DISABLED, name
        assert now_late == hr.R_DISABLED, name
        assert (int(row[CMD_KIND]), int(row[CMD_REASON])) == (OP_REJECT, hr.R_DISABLED), name
    assert hr.REASON_TEXT[hr.R_DISABLED] == "HOTPATH_TRADING_DISABLED"


def test_kernel_returns_unresolved_code_for_symbol_row_that_was_never_published():
    ctl, rk = hr.new_control(2)
    ctl[hr.K_TRADING_ENABLED] = 1
    ctl[hr.K_PUBLISH_MAX_AGE] = MAX_AGE_NS
    ctl[hr.K_PUBLISH_MONO] = MONO_BASE
    assert hr.risk_check_new(ctl, rk, 1, 0, 10_000, 1, GENERIC_WALL, MONO_BASE)[0] == hr.S_UNRESOLVED
    rk[1, hr.RK_VALID] = 1
    assert hr.risk_check_new(ctl, rk, 1, 0, 10_000, 1, GENERIC_WALL, MONO_BASE)[0] != hr.S_UNRESOLVED


def test_latched_daily_loss_without_stormguard_halt_goes_to_python_which_escalates(rig):
    case = Case(sg_state=0, dl=dl_with_total(-rig.thr.hard, halt=True))
    out = rig.run(case)
    assert out.code == hr.S_DAILY_LOSS
    assert int(rig.hp.ctl[hr.K_DL_ESCALATE]) == 1
    assert (out.before["sg_state"], out.after["sg_state"]) == (int(StormGuardState.NORMAL), int(StormGuardState.HALT))
    assert out.after["sg_daily_loss_hold"] is True


def test_python_releases_stale_daily_loss_hold_on_evaluate_when_latch_is_clear(rig):
    out = rig.run(Case(hold=True, dl=dl_with_total(0)))
    assert out.decision.approved
    assert (out.before["sg_daily_loss_hold"], out.after["sg_daily_loss_hold"]) == (True, False)


@pytest.mark.parametrize("raw_loss,consistent_loss", [(True, False), (False, True), (False, False)])
def test_stale_loss_publisher_checks_both_possible_totals(rig, raw_loss, consistent_loss):
    raw = -rig.thr.hard if raw_loss else 0
    consistent = -rig.thr.hard if consistent_loss else 0
    rig.reset_python_state(Case(dl=dl_with_total(raw, stale=True, last_total=consistent)))
    open_ok, _, _, _ = control_mod.daily_loss_view(rig.dl, GENERIC_WALL)
    assert open_ok == (0 if raw_loss or consistent_loss else 1)


def test_kernel_defers_to_python_when_stormguard_hold_outlives_the_latch(rig):
    out = rig.run(Case(hold=True, dl=dl_with_total(0)))
    assert out.before["sg_daily_loss_hold"] != out.after["sg_daily_loss_hold"], "precondition: Python mutates the hold"
    assert out.code == hr.S_DAILY_LOSS, f"kernel returned {out.code} while Python flips sg.daily_loss_hold"
    assert int(rig.hp.ctl[hr.K_DL_ESCALATE]) == 1


def _fresh_publisher(rig: Rig, **kw) -> tuple[HotPathEngine, RiskPublisher]:
    """A second engine over the rig's RiskEngine, so a test never disturbs the rig's own ctl/rk/feedback state."""
    hp = make_hot_path()
    hp.ctl[hr.K_TRADING_ENABLED] = 1
    return hp, RiskPublisher(hp, rig.engine, SID, max_age_ns=MAX_AGE_NS, **kw)


def _kernel_code(hp: HotPathEngine, rig: Rig, case: Case) -> int:
    s = hp.symbol_ids[case.sym]
    return int(hr.risk_check_new(hp.ctl, hp.rk, s, case.side, case.price, case.qty, rig.clock.wall, rig.clock.mono)[0])


def test_reducing_order_that_only_a_bypass_approves_is_approved_by_emit_intents_in_kernel(rig):
    """risk_check_new still hands these to Python (S_REDUCE_BYPASS); emit_intents decides them exactly (P5)."""
    lots = int(rig.pl._max_position_cache[SID])
    expiry_sym, (expiry_start, _end) = next((s, w) for s, w in rig.windows.items() if w[0] < NEVER)
    scenarios = {
        "position_limit": Case(net=lots + 2, side=1),
        "storm_halt": Case(sg_state=3, net=1, side=1),
        "storm_blocked": Case(sg_state=2, net=-1, side=0),
        "backpressure": Case(net=1, side=1, bp_silence=2_000_000_000),
        "expiry_window": Case(sym=expiry_sym, wall=expiry_start, net=1, side=1),
    }
    for name, case in scenarios.items():
        assert python_reduces(case), name
        out = rig.check(case, via="emit")
        assert out.code == hr.S_REDUCE_BYPASS, f"{name}: kernel code {out.code}"
        assert out.decision.approved, f"{name}: Python rejected the reducing order: {out.decision.reason_code}"
        assert int(out.row[CMD_KIND]) == OP_NEW, f"{name}: emit_intents must approve the reducing order in the kernel"
        assert out.cmd_seq_step == 1, f"{name}: the approved reducing order did not take one command id"


def test_kernel_rejects_invalid_reducing_order_under_storm_guard_with_the_storm_reason(rig):
    """Bad prices reach the price validator; bad quantities fail at StormGuard."""
    invalid_price = {"price": 0, "net": 1, "side": 1}
    invalid_qty = {"qty": -1, "net": 1, "side": 0}
    for sg_state, storm_code in ((3, hr.R_STORM_HALT), (2, hr.R_STORM_BLOCKED)):
        for kw, python_code in ((invalid_price, hr.R_PRICE_ZERO), (invalid_qty, storm_code)):
            case = Case(sg_state=sg_state, **kw)
            assert python_reduces(case) is (kw is invalid_price)
            out = rig.check(case)
            assert out.code == storm_code
            assert not out.decision.approved
            assert out.decision.reason_code == hr.REASON_TEXT[python_code]


def test_publisher_default_back_pressure_source_is_the_stormguard_provider(rig):
    assert rig.pub.broker_silence_ns == rig.sg.broker_silence_ns


def test_publisher_rederives_the_limits_on_every_cycle(rig):
    hp, pub = _fresh_publisher(rig)
    sym = "TMFI6"
    s = hp.symbol_ids[sym]
    rig.reset_python_state(Case(sym=sym))
    try:
        pub.publish()
        first = int(hp.rk[s, hr.RK_PRICE_CAP])
        for cap in (first - 10_000, first + 20_000):
            rig.pb._max_price_scaled_cache[sym] = cap
            pub.publish()
            assert int(hp.rk[s, hr.RK_PRICE_CAP]) == cap
            assert int(hp.rk[s, hr.RK_VALID]) == 1
        rig.pl._max_position_cache[SID] = 7
        pub.publish()
        assert int(hp.ctl[hr.K_MAX_LOTS]) == 7
    finally:
        rig.reset_python_state(Case())
    assert pub.errors == 0


def test_publish_cycle_that_raises_counts_the_error_and_closes_the_daily_loss_gate(rig, monkeypatch):
    hp, pub = _fresh_publisher(rig)
    case = Case()
    rig.reset_python_state(case)
    pub.publish()
    assert pub.errors == 0
    assert _kernel_code(hp, rig, case) == hr.R_OK

    def boom(*_args, **_kwargs):
        raise RuntimeError("publish cycle failure")

    monkeypatch.setattr(pub, "publish_state", boom)
    pub.publish()
    assert pub.errors == 1
    assert int(hp.ctl[hr.K_DL_OPEN_OK]) == 0
    assert _kernel_code(hp, rig, case) == hr.S_DAILY_LOSS


def test_net_position_reaches_kernel_only_after_the_feedback_ring_is_drained(rig):
    hp, pub = _fresh_publisher(rig)
    s = hp.symbol_ids["TMFI6"]
    rig.reset_python_state(Case(net=-1))
    pub.publish()
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == -1
    rig.reset_python_state(Case(net=2))
    pub.publish()
    assert int(hp.rk[s, hr.RK_NET]) == -1, "publisher wrote RK_NET itself; the kernel thread must be its only writer"
    assert hp.feedback.depth() > 0
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 2
    assert hp.feedback.depth() == 0
    assert pub.errors == 0


def test_positions_from_fills_publisher_sends_one_snapshot_then_only_what_on_position_sends(rig):
    hp, pub = _fresh_publisher(rig, positions_from_fills=True)
    s = hp.symbol_ids["TMFI6"]
    rig.reset_python_state(Case(net=1))
    pub.publish()
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 1
    rig.reset_python_state(Case(net=3))
    pub.publish()
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 1, "the position store is polled again although fills own the position"
    pub.on_position(s, 3)
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 3
    pub.on_position(s, 3)
    assert hp.feedback.depth() == 0, "an unchanged position was pushed again"


def test_position_push_refused_by_a_full_feedback_ring_lands_on_the_next_publish_cycle(rig, monkeypatch):
    hp, pub = _fresh_publisher(rig, positions_from_fills=True)
    s = hp.symbol_ids["TMFI6"]
    rig.reset_python_state(Case(net=0))
    pub.publish()
    hp.drain(0)
    real_push = hp.push_feedback
    monkeypatch.setattr(hp, "push_feedback", lambda *a, **k: False)
    pub.on_position(s, 1)
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 0
    monkeypatch.setattr(hp, "push_feedback", real_push)
    pub.publish()
    hp.drain(0)
    assert int(hp.rk[s, hr.RK_NET]) == 1, "a refused fill-path push was never retried"


def test_on_pnl_publishes_a_crossed_loss_limit_without_waiting_for_the_next_cycle(rig):
    hp, pub = _fresh_publisher(rig)
    case = Case()
    rig.reset_python_state(case)
    pub.publish()
    assert _kernel_code(hp, rig, case) == hr.R_OK
    assert int(hp.ctl[hr.K_DL_OPEN_OK]) == 1
    try:
        rig.dl._accumulated_loss[SID] = -rig.thr.hard
        pub.on_pnl()
        assert int(hp.ctl[hr.K_DL_OPEN_OK]) == 0
        assert _kernel_code(hp, rig, case) == hr.S_DAILY_LOSS
    finally:
        rig.reset_python_state(Case())
    assert pub.errors == 0


def _publisher_for(engine: RiskEngine) -> RiskPublisher:
    ctl, rk = hr.new_control(len(SYMBOLS))
    hp = SimpleNamespace(ctl=ctl, rk=rk, symbol_ids={s: i for i, s in enumerate(SYMBOLS)})
    return RiskPublisher(hp, engine, SID)


@pytest.fixture
def prod_engine(monkeypatch):
    hermetic_env(monkeypatch)
    return make_engine(config_for("prod", ROOT), StormGuard(), _Store())


def test_publisher_accepts_the_production_validator_list(prod_engine):
    publisher = _publisher_for(prod_engine)
    assert isinstance(publisher, RiskPublisher)
    assert set(publisher.v) == {
        PriceBandValidator,
        MaxNotionalValidator,
        PerSymbolNotionalValidator,
        PositionLimitValidator,
        DailyLossLimitValidator,
        ExpiringContractValidator,
    }


def test_publisher_refuses_engine_built_with_fast_gate_enabled(monkeypatch):
    hermetic_env(monkeypatch)
    monkeypatch.setenv("HFT_RISK_FAST_GATE", "1")
    engine = make_engine(config_for("prod", ROOT), StormGuard(), _Store())
    assert engine._fast_gate is not None, "precondition: HFT_RISK_FAST_GATE=1 must build a FastGate"
    with pytest.raises(UnsupportedRiskConfigError, match="FastGate"):
        _publisher_for(engine)


def test_publisher_refuses_engine_with_greeks_validator(prod_engine):
    prod_engine._greeks_validator = object()
    with pytest.raises(UnsupportedRiskConfigError, match="greeks"):
        _publisher_for(prod_engine)


def test_publisher_refuses_price_band_validator_with_lob_band(prod_engine):
    prod_engine.validators[0].lob = object()
    with pytest.raises(UnsupportedRiskConfigError, match="LOB band"):
        _publisher_for(prod_engine)


def test_publisher_refuses_stormguard_without_a_broker_silence_source(prod_engine):
    prod_engine.storm_guard = SimpleNamespace()
    with pytest.raises(UnsupportedRiskConfigError, match="broker silence"):
        _publisher_for(prod_engine)


def test_publisher_trigger_halt_reaches_kernel_before_the_next_publish_cycle(prod_engine):
    publisher = _publisher_for(prod_engine)
    ctl = publisher.hp.ctl
    assert int(ctl[hr.K_SG_STATE]) == hr.SG_NORMAL
    prod_engine.storm_guard.trigger_halt("test")
    assert int(ctl[hr.K_SG_STATE]) == hr.SG_HALT


def test_publisher_refuses_stormguard_without_a_state_sink(prod_engine):
    guard = prod_engine.storm_guard
    prod_engine.storm_guard = SimpleNamespace(broker_silence_ns=guard.broker_silence_ns)
    with pytest.raises(UnsupportedRiskConfigError, match="state sink"):
        _publisher_for(prod_engine)


def test_publisher_refuses_validator_list_that_differs_from_production(prod_engine):
    prod_engine.validators = prod_engine.validators[:-1]
    with pytest.raises(UnsupportedRiskConfigError, match="validator list differs"):
        _publisher_for(prod_engine)
