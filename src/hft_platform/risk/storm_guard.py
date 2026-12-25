import asyncio
import logging
import operator
import os
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

from structlog import get_logger

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.risk.drift_burst_detector import DriftBurstDetector
from hft_platform.risk.halt_causes import HaltCauses

logger = get_logger("risk.storm_guard")

__all__ = ["StormGuard", "StormGuardState", "RiskThresholds", "halt_reason_label"]

# Distinct ``stormguard_halt_reason`` labels a process may create. trigger_halt
# reasons come from ~20 call sites; anything past the cap is "other".
_HALT_REASON_LABEL_CAP = 32
_HALT_REASON_LABEL_MAX_LEN = 48
_halt_reason_labels_seen: set[str] = set()
_SINK_ERRORS = (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError)


def _call_conflict_sink(sink: Callable[[bool], None], conflict: bool, event: str) -> bool:
    try:
        sink(conflict)
    except _SINK_ERRORS as exc:
        logger.error(event, conflict=conflict, error=repr(exc))
        return False
    return True


def halt_reason_label(reason: str) -> str:
    """Bounded metric label for a trigger_halt reason.

    The text before the first ':' names the cause ("KILL_SWITCH_FILE",
    "raw_queue_sustained_drops"); what follows is per-incident detail (counts,
    file contents) that would make every HALT a new series.
    """
    label = str(reason).split(":", 1)[0].strip()[:_HALT_REASON_LABEL_MAX_LEN] or "unspecified"
    if label in _halt_reason_labels_seen:
        return label
    if len(_halt_reason_labels_seen) >= _HALT_REASON_LABEL_CAP:
        return "other"
    _halt_reason_labels_seen.add(label)
    return label


@dataclass(slots=True)
class RiskThresholds:
    # No PnL input. StormGuard grades platform health -- loop lag, order RTT,
    # feed gap, component failure, book toxicity -- and nothing else. Money is
    # judged in one place, ``DailyLossLimitValidator``, as the trading day's net
    # change. The drawdown ladder that used to sit here (-50/-100/-200 bps of a
    # 200,000 NTD reference, i.e. 1,000/2,000/4,000 NTD given back from the
    # day's realised peak) was a second definition of the same loss: it put
    # R47 in STORM on 2026-10-22 16:03Z while the day was 1,270 NTD up, and
    # its HALT rung sat below the 15,000 NTD daily limit the operator set.

    # Event-loop congestion. The supervisor is the only producer. It used to
    # pass ``lag_s * 1e6`` -- its own tick period minus the sleep, which is loop
    # congestion PLUS the supervisor's own work. Measured on THESHOW over 22 h
    # on 2026-08-22, the supervisor's body was **89.3%** of that composite
    # (``supervisor_tick_duration_ms`` mean 4.93 ms vs
    # ``event_loop_probe_lag_ms`` mean 0.59 ms), so the breaker was armed on a
    # number that mostly measured the supervisor timing itself. It now reads the
    # idle probe, which reports only time the loop was unavailable to any
    # callback. Reference distribution for that signal: 99.895% of samples
    # <= 10 ms, exactly one sample in (500, 1000] ms, nothing above 1 s.
    latency_warm_us: int = 5_000
    latency_storm_us: int = 20_000

    # Order round-trip to the broker — a different quantity two orders of
    # magnitude larger. This used to say THESHOW had no order-RTT samples at
    # all; that was wrong. ``OrderAdapter`` has always timed the broker SDK call
    # itself and published it as ``pipeline_latency_ns{stage="api_place_order"}``
    # -- measured 2026-08-22 over 22 h, unsampled: n=7, mean 34.1 ms, 6 samples
    # in (10, 50] ms and 1 in (50, 100] ms, consistent with the Gate-C profile's
    # ``submit_ack_latency_ms=36.0``. What was missing was the wiring, not the
    # measurement; ``StormGuard.observe_order_rtt_us`` now receives it.
    #
    # ARMED 2026-08-24. The n=7 production sample above is not a distribution,
    # so the thresholds come from the one direct probe of this exact quantity:
    # ``r47_maker_shioaji_p95_v2026-04-24_measured`` in
    # ``config/research/latency_profiles.yaml`` — n=300, live TAIFEX night
    # session, TMFE6, zero errors. Its ``place_order`` wall-time decomposition
    # is the same clock this breaker reads (``pipeline_latency_ns``
    # ``{stage="api_place_order"}``): P50=27.4, P95=92.7, P99=185.4 ms, with a
    # bootstrap 95% CI on P95 of [77.6, 110.2] ms. The 2026-08-22 production
    # samples (mean 34.1 ms, 6 of 7 in (10, 50] ms) sit inside that.
    #
    # Two facts set the gap between the pair. First, ``update()`` consumes
    # ``_drain_order_rtt_peak_us`` — the PEAK since the last tick, not a
    # quantile — so one slow order decides the state, and a percentile-tight
    # threshold would trip constantly. Second, the two states cost very
    # different things: WARM blocks nothing (``_validate_locked`` gates only
    # HALT and STORM), while STORM is reduce-only for NEW/AMEND, i.e. it stops
    # the maker quoting.
    #
    # Because the input is a peak, neither threshold may sit at a percentile of
    # the sample distribution. P99=185.4 ms with a handful of orders per window
    # puts a 200 ms line inside the healthy peak, and a breaker that sits in
    # WARM all session is the RC-4 failure again: indistinguishable from one
    # with nothing to do.
    #
    # WARM = 500 ms: 2.7x the live P99, and above the P95 of the *whole*
    # quote-activation path (394.5 ms). One place_order call alone taking
    # longer than a normal end-to-end quote activation is abnormal by any
    # reading of the probe. STORM = 1000 ms: 5.4x P99, just under the worst
    # quote-activation sample recorded (1156.8 ms). A single place_order call
    # taking a full second is not a slow broker, it is one that is not
    # answering — and only then is it worth stopping the maker quoting.
    #
    # Override per host with ``HFT_STORMGUARD_ORDER_RTT_WARM_US`` /
    # ``..._STORM_US``; 0 disarms either side independently.
    # 2026-10-03: widened 500/1000 ms -> 1500/2500 ms by the operator. The
    # 500/1000 ms pair was sized off the April P99 (185 ms); live tail p99 over
    # traffic windows is now 1.7-2.3 s, so the breaker escalated ~100x/day on
    # a broker that was merely slow, and R47 sat reduce-only. The paragraph
    # above explains the original sizing and is kept for history.
    #
    # 2026-11-02: STORM side DISARMED by default (0). Its readings are capped
    # at ``HFT_API_TIMEOUT_S`` (3 s), so it can only tell "slower than 2.5 s"
    # from "not slower", and it then holds 300 s after the stall is over: on
    # the 11-02 day session the broker answered 116 of 120 timed-out orders
    # (late, 5-30 s) and this rule kept R47 reduce-only for 19.6% of the
    # session. ``broker_backpressure_silence_us`` below replaces it: it blocks
    # new risk exactly while a call is waiting and releases on the answer. The
    # count/window/dwell rule is kept and can be re-armed by setting
    # ``order_rtt_storm_us`` (YAML ``global_defaults`` or env). WARM stays: it
    # blocks nothing and keeps the slow-answer signal visible.
    order_rtt_warm_us: int = 1_500_000  # 1500 ms
    order_rtt_storm_us: int = 0  # disarmed; see above
    # 2026-10-24: STORM needs ``order_rtt_storm_count`` orders at or above
    # ``order_rtt_storm_us`` within ``order_rtt_storm_window_s``, and holds
    # until ``order_rtt_storm_dwell_s`` pass with none. Widening the threshold
    # on 10-03 did not stop the flapping: of the 496 STORM entries from 10-04
    # to 10-23 (audit.guardrail_log), 335 read 3000-3100 ms, which is
    # ``HFT_API_TIMEOUT_S=3.0`` -- one broker call that timed out, entering
    # STORM for ~85 s and leaving it until the next one. No threshold can
    # filter a timeout, so one sample no longer decides; a single slow order
    # still reaches WARM, which blocks nothing.
    order_rtt_storm_count: int = 3
    order_rtt_storm_window_s: float = 60.0
    order_rtt_storm_dwell_s: float = 300.0

    feed_gap_storm_s: float = 1.0  # precision-time (triggers STORM, not HALT)

    # Broker back-pressure (2026-11-02). ``OrderAdapter`` tracks its own
    # outstanding broker calls (``order/broker_stall.py``); "silence" is how
    # long the oldest call sent after the last answer has been waiting. The
    # broker serialises our calls, so while one waits every new order joins
    # its queue. While silence >= ``broker_backpressure_silence_us``, a NEW or
    # AMEND that does not reduce a position is refused with
    # ``BROKER_BACKPRESSURE`` -- at RiskEngine and again just before dispatch.
    # This is NOT a StormGuard state: no transition, no cooldown, released on
    # the first answer. A replay of THESHOW's logged NEW spans put it at
    # 0.3-2.0% of a session against 1.7-19.6% for the order-RTT STORM rule.
    # 0 disarms it.
    broker_backpressure_silence_us: int = 1_000_000  # 1 s
    # A silence this long is not a slow broker but one that is not answering:
    # enter STORM through the normal state machine (cooldown, de-escalation).
    # 0 disarms it.
    broker_stall_storm_us: int = 10_000_000  # 10 s


# Keys ``StormGuard.reload_thresholds`` reads from the risk config
# (``strategy_limits.yaml`` ``global_defaults``, or a ``risk`` section).
_INT_US_KEYS: tuple[str, ...] = (
    "latency_warm_us",
    "latency_storm_us",
    "order_rtt_warm_us",
    "order_rtt_storm_us",
    "broker_backpressure_silence_us",
    "broker_stall_storm_us",
)
STORMGUARD_CONFIG_KEYS: frozenset[str] = frozenset(
    _INT_US_KEYS + ("order_rtt_storm_count", "order_rtt_storm_window_s", "order_rtt_storm_dwell_s", "feed_gap_storm_s")
)


class StormGuard:
    """
    Central Risk Governance State Machine.
    Monitors System Health and Enforces Defcon Levels.
    """

    __slots__ = (
        "state",
        "_state_sink",
        "_state_subscribers",
        "_exempt_subscribers",
        "_conflict_subscribers",
        "thresholds",
        "metrics",
        "last_state_change",
        "_de_escalate_count",
        "_storm_entry_ts",
        "_storm_cooldown_s",
        "_halt_cooldown_s",
        "_halt_entry_ts",
        # P4 (2026-04-28): WARM de-escalation cooldown. Previously the
        # ``cooldown_ok`` branch in ``update()`` fell through to ``True`` for
        # WARM, so WARM->NORMAL was gated only by ``_de_escalate_threshold``
        # consecutive clears (~5s at 1Hz update cadence). Production logs on
        # 2026-04-28 showed three EXFE6 NORMAL<->WARM flap cycles with WARM
        # durations of ~5s, despite the de-escalation log line claiming
        # ``cooldown_s=30.0``. This pair of slots adds explicit WARM cooldown.
        "_warm_entry_ts",
        "_warm_cooldown_s",
        # P4 (2026-04-28): toxicity hysteresis band. ``update_with_lob`` enters
        # WARM at toxicity>``_warm_toxicity_entry`` (default 0.5) but, while
        # already in WARM, re-arms ``_warm_entry_ts`` while toxicity stays
        # above ``_warm_toxicity_exit`` (default 0.4). Combined with
        # ``_warm_cooldown_s`` this prevents borderline-toxicity oscillation.
        "_warm_toxicity_entry",
        "_warm_toxicity_exit",
        "_de_escalate_threshold",
        "_on_halt_callback",
        "_drift_burst_detector",
        "_state_lock",
        "_session_active",
        "_halt_exempt_strategies",
        "_halt_exempt_sink",
        "_halt_exempt_failure_sink",
        "_position_provider",
        "_target_state_reason",
        "_feature_failure_active",
        "_feature_failure_storm_ts",
        "_norm_failure_active",
        "_norm_failure_storm_ts",
        "_feed_gap_deescalation_ts",
        "_feed_gap_reescalation_cooldown_s",
        "_latency_deescalation_ts",
        "_latency_reescalation_cooldown_s",
        "_warm_deescalation_ts",
        "_warm_reescalation_cooldown_s",
        "_reconciliation_hold",
        # Blocks HALT de-escalation while the daily loss limit is latched.
        # ``update()`` derives its target state from latency/feed-gap health
        # only, so "we stopped for the day" is a reason it cannot see.
        "_daily_loss_hold",
        # Blocks HALT de-escalation while the emergency kill-switch latch is
        # the reason for the halt. Same shape, same reason as the two above:
        # ``update()`` sees latency/feed-gap health, and "an operator or a
        # startup safety gate refused this process" is not among them.
        "_kill_switch_hold",
        # Blocks HALT de-escalation while any durable manual latch
        # (``risk/manual_latches.py``) is present on disk. Same shape again;
        # the difference from the holds above is who may clear it: only the
        # operator, by removing the latch file. A restart cannot.
        "_manual_latch_hold",
        "_boot_recovery_hold",
        "_position_conflict_sources",
        "_halt_causes",
        # P0-I4: engine loop reference bound via ``bind_loop()`` by HFTSystem.run().
        # Used by ``_fire_halt_callback`` to dispatch coroutine halt callbacks from
        # non-asyncio threads (e.g. bootstrap lease-refresh daemon).
        "_loop",
        # P1 fix: list of transition side-effect records produced inside the
        # state lock and flushed via ``_emit_pending_transition`` afterwards
        # so Prometheus metric / audit locks never nest with ``_state_lock``.
        "_pending_transition_emit",
        "_trace_sampler",
        "_transition_seq",
        "_transition_emit_lock",
        # H1: dispatch tickets recorded across ``begin_dispatch`` /
        # ``end_dispatch``. ``trigger_halt`` flips ``halted`` on every
        # outstanding ticket atomically under ``_state_lock`` so an
        # in-flight broker call can detect a transition that happened
        # mid-await and emit a defensive cancel.
        "_inflight_dispatch_tickets",
        "_next_ticket_id",
        # Largest broker order round-trip seen since the last ``update()``.
        # Written by the order path, drained by ``update()`` -- see
        # ``observe_order_rtt_us`` for why it is not evaluated where it is
        # measured.
        "_order_rtt_peak_us",
        # ``time.monotonic()`` of the last ``order_rtt_storm_count`` orders at
        # or above the STORM threshold (a deque bounded at that count), whether
        # one arrived since the last ``update()``, and whether the order-RTT
        # STORM they started is on.
        "_order_rtt_slow_ts",
        "_order_rtt_slow_fresh",
        "_order_rtt_storm_on",
        # Why the current HALT was entered. ``update()`` can no longer compute
        # HALT, so ``_target_state_reason`` never names one; this does.
        "_halt_reason",
        # ``stormguard_halt_reason`` label currently set to 1, so leaving HALT
        # can clear exactly that one. Touched only by _emit_pending_transition,
        # under _halt_label_lock: trigger_halt runs on any thread, and two
        # interleaved HALT emits could each leave their label at 1.
        "_halt_reason_label",
        "_halt_label_lock",
        # ``() -> int`` nanoseconds the broker order path has been silent
        # (``OrderAdapter.broker_silence_ns``); None until the adapter is wired.
        "_broker_stall_provider",
    )

    def __init__(
        self,
        thresholds: RiskThresholds | None = None,
        on_halt_callback: Callable[[], Any] | None = None,
        drift_burst_detector: DriftBurstDetector | None = None,
        halt_exempt_strategies: frozenset[str] | None = None,
        position_provider: Callable[[str, str], int] | None = None,
    ):
        self.state = StormGuardState.NORMAL
        from hft_platform.diagnostics.trace import get_trace_sampler

        self._trace_sampler = get_trace_sampler()
        self._transition_seq = 0
        self._state_sink: Callable[[int], None] | None = None
        self._state_subscribers: tuple[Callable[[int], None], ...] = ()
        self._exempt_subscribers: tuple[tuple[Any, Any], ...] = ()
        self._conflict_subscribers: tuple[tuple[Callable[[bool], None], Callable[[bool], None]], ...] = ()
        self.thresholds = thresholds or RiskThresholds()
        # Before _apply_env_overrides: it publishes the latency inputs' armed
        # state, which needs the registry, and resizes the slow-order window.
        self.metrics = MetricsRegistry.get()
        self._order_rtt_slow_ts: deque[float] = deque(maxlen=1)  # precision-time
        self._order_rtt_slow_fresh: bool = False
        self._order_rtt_storm_on: bool = False
        self._broker_stall_provider: Callable[[], int] | None = None
        self._apply_env_overrides()
        self.last_state_change = time.monotonic()
        self._de_escalate_count: int = 0
        self._storm_entry_ts: float = 0.0  # precision-time
        self._storm_cooldown_s: float = float(os.getenv("HFT_STORMGUARD_STORM_COOLDOWN_S", "30"))  # precision-time
        self._halt_cooldown_s: float = float(os.getenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "60"))  # precision-time
        self._halt_entry_ts: float = 0.0  # precision-time
        # P4 (2026-04-28): WARM cooldown — see __slots__ comment for context.
        # Default 30s mirrors the storm cooldown so the misleading legacy log
        # message ("cooldown_s=30.0") becomes truthful for WARM by default.
        self._warm_entry_ts: float = 0.0  # precision-time
        self._warm_cooldown_s: float = float(os.getenv("HFT_STORMGUARD_WARM_COOLDOWN_S", "30"))  # precision-time
        # P4 (2026-04-28): toxicity hysteresis band — entry strictly above
        # ``_warm_toxicity_entry`` (default 0.5), exit only when toxicity
        # falls strictly below ``_warm_toxicity_exit`` (default 0.4) AND the
        # WARM cooldown elapses. Both knobs are floats: toxicity is a
        # research metric, not money/quantity (see "alpha float exception"
        # in 25-architecture-governance.md §11), so float is acceptable here.
        self._warm_toxicity_entry: float = float(os.getenv("HFT_STORMGUARD_WARM_TOXICITY_ENTRY", "0.5"))
        self._warm_toxicity_exit: float = float(os.getenv("HFT_STORMGUARD_WARM_TOXICITY_EXIT", "0.4"))
        self._de_escalate_threshold: int = int(os.getenv("HFT_STORMGUARD_DE_ESCALATE_N", "5"))
        self._on_halt_callback = on_halt_callback
        self._drift_burst_detector = drift_burst_detector
        self._state_lock = threading.Lock()
        self._session_active: bool = True  # default: active (safe)
        # Per-strategy HALT exemption: named strategies may bypass HALT/STORM blocking.
        # All other risk checks (position limits, exposure, etc.) still apply.
        env_exempt = os.getenv("HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES", "")
        env_set = frozenset(s.strip() for s in env_exempt.split(",") if s.strip()) if env_exempt else frozenset()
        self._halt_exempt_strategies: frozenset[str] = halt_exempt_strategies or env_set
        self._halt_exempt_sink: Callable[[str], None] | None = None
        self._halt_exempt_failure_sink: Callable[[str], None] | None = None
        # Bug 21 (2026-04-17): allow reducing orders through HALT/STORM even when
        # strategy is not on exempt list. Prevents deadlock where strategy stuck
        # with open position can't cover because StormGuard is blocking.
        self._position_provider: Callable[[str, str], int] | None = position_provider
        self._feature_failure_active: bool = False
        self._feature_failure_storm_ts: float = 0.0
        self._norm_failure_active: bool = False
        self._norm_failure_storm_ts: float = 0.0
        self._feed_gap_deescalation_ts: float = 0.0  # noqa: monotonic timestamp
        self._feed_gap_reescalation_cooldown_s: float = float(  # noqa: duration
            os.getenv("HFT_STORMGUARD_FEED_GAP_REESCALATION_COOLDOWN_S", "120")
        )
        self._latency_deescalation_ts: float = 0.0
        self._latency_reescalation_cooldown_s: float = float(
            os.getenv("HFT_STORMGUARD_LATENCY_REESCALATION_COOLDOWN_S", "120")
        )
        # WARM re-escalation cooldown: suppresses repeated DriftBurst WARM
        # escalations immediately after WARM→NORMAL de-escalation. Prevents
        # 58/58 flip-flop observed when drift-burst toxicity oscillates near 0.5.
        self._warm_deescalation_ts: float = 0.0
        self._warm_reescalation_cooldown_s: float = float(
            os.getenv("HFT_STORMGUARD_WARM_REESCALATION_COOLDOWN_S", "300")
        )
        # Reconciliation hold: when True, HALT de-escalation is blocked until
        # ReconciliationService confirms drift is resolved.
        self._reconciliation_hold: bool = False
        self._daily_loss_hold: bool = False
        self._kill_switch_hold: bool = False
        self._manual_latch_hold: bool = False
        self._boot_recovery_hold: bool = False
        self._position_conflict_sources: frozenset[str] = frozenset()
        self._halt_causes: HaltCauses | None = None
        # P0-I4: engine loop reference; bound by HFTSystem.run() via ``bind_loop``.
        # When ``None``, ``_fire_halt_callback`` falls back to a best-effort
        # ``asyncio.get_running_loop()`` lookup (safe on the loop thread itself).
        self._loop: asyncio.AbstractEventLoop | None = None
        # P1 fix: transition side-effect queue flushed outside _state_lock.
        self._pending_transition_emit: list[dict[str, Any]] = []
        self._transition_emit_lock = threading.Lock()
        # H1: in-flight dispatch tickets (ticket_id -> {halted: bool}).
        # Populated by ``begin_dispatch`` and drained by ``end_dispatch``.
        # ``trigger_halt`` marks every outstanding ticket as ``halted=True``
        # under ``_state_lock`` so callers can issue a defensive cancel.
        self._inflight_dispatch_tickets: dict[int, dict[str, Any]] = {}
        self._next_ticket_id: int = 0
        self._order_rtt_peak_us: int = 0
        self._halt_reason: str = ""
        self._halt_reason_label: str = ""
        self._halt_label_lock = threading.Lock()
        #: Reason string for the state ``_evaluate_target_state`` last computed,
        #: refreshed every ``update()`` rather than only on a transition. The
        #: transition log records why STORM was *entered*; a gate needs to know
        #: what is holding it *now*, which can be a different input entirely.
        self._target_state_reason: str = ""

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind the engine event loop for cross-thread halt-callback dispatch.

        MUST be called once from the engine loop (HFTSystem.run()) before any
        non-asyncio thread can trigger HALT via ``trigger_halt`` or similar.
        Without this, a coroutine halt-callback fired from a daemon thread
        cannot be scheduled and is silently closed — Telegram / audit alerts
        for session-lease loss (bootstrap lease-refresh thread) are dropped.

        Idempotent and safe to call multiple times; the last binding wins.
        """
        self._loop = loop

    def get_loop(self) -> asyncio.AbstractEventLoop | None:
        """Return the bound engine event loop, or ``None`` if not yet bound.

        H2 (2026-04-25): exposed publicly so bootstrap-built notification
        callbacks can lazy-resolve the engine loop reference without poking
        ``_loop`` directly. Bootstrap creates the callback during ``build()``
        when ``HFTSystem.run()`` has not yet bound the loop; the closure must
        re-read ``get_loop()`` on every fire so the first HALT does not
        observe a stale ``None``.
        """
        return self._loop

    @staticmethod
    def config_section(config: dict) -> dict:
        """The mapping ``reload_thresholds`` reads its keys from."""
        section = config.get("risk", config.get("global_defaults", {})) if isinstance(config, dict) else {}
        return section if isinstance(section, dict) else {}

    @classmethod
    def config_has_thresholds(cls, config: dict) -> bool:
        """True iff ``config`` sets any key ``reload_thresholds`` applies."""
        section = cls.config_section(config)
        return any(key in section for key in STORMGUARD_CONFIG_KEYS)

    def reload_thresholds(self, config: dict) -> None:
        """Update thresholds from new config; env overrides are re-applied on top.

        Every key is parsed before any is applied, so one bad value leaves all
        thresholds (and the env overrides on them) as they were.
        """
        risk_cfg = self.config_section(config)
        parsed: dict[str, int | float] = {}
        for key in _INT_US_KEYS:
            if key in risk_cfg:
                parsed[key] = int(risk_cfg[key])
        if "order_rtt_storm_count" in risk_cfg:
            parsed["order_rtt_storm_count"] = max(1, int(risk_cfg["order_rtt_storm_count"]))
        for key in ("order_rtt_storm_window_s", "order_rtt_storm_dwell_s", "feed_gap_storm_s"):
            if key in risk_cfg:
                parsed[key] = float(risk_cfg[key])
        with self._state_lock:
            for key, value in parsed.items():
                setattr(self.thresholds, key, value)
            self._apply_env_overrides()
        logger.info("StormGuard thresholds reloaded")

    def _apply_env_overrides(self) -> None:
        # Canonical env var (preferred)
        feed_gap_storm = os.getenv("HFT_STORMGUARD_FEED_GAP_STORM_S")
        # Deprecated alias (kept for backward compatibility)
        feed_gap_halt = os.getenv("HFT_STORMGUARD_FEED_GAP_HALT_S")

        if feed_gap_halt and not feed_gap_storm:
            logger.warning(
                "HFT_STORMGUARD_FEED_GAP_HALT_S is deprecated, use HFT_STORMGUARD_FEED_GAP_STORM_S",
                deprecated_var="HFT_STORMGUARD_FEED_GAP_HALT_S",
                value=feed_gap_halt,
            )
            feed_gap_storm = feed_gap_halt

        if feed_gap_storm:
            try:
                self.thresholds.feed_gap_storm_s = float(feed_gap_storm)  # precision-time
            except ValueError:
                logger.warning(
                    "Invalid feed gap storm threshold",
                    var="HFT_STORMGUARD_FEED_GAP_STORM_S",
                    value=feed_gap_storm,
                )

        latency_storm = os.getenv("HFT_STORMGUARD_LATENCY_STORM_US")
        if latency_storm:
            try:
                self.thresholds.latency_storm_us = int(latency_storm)
            except ValueError:
                logger.warning("Invalid HFT_STORMGUARD_LATENCY_STORM_US", value=latency_storm)

        latency_warm = os.getenv("HFT_STORMGUARD_LATENCY_WARM_US")
        if latency_warm:
            try:
                self.thresholds.latency_warm_us = int(latency_warm)
            except ValueError:
                logger.warning("Invalid HFT_STORMGUARD_LATENCY_WARM_US", value=latency_warm)

        for var, attr in (
            ("HFT_STORMGUARD_ORDER_RTT_WARM_US", "order_rtt_warm_us"),
            ("HFT_STORMGUARD_ORDER_RTT_STORM_US", "order_rtt_storm_us"),
            ("HFT_STORMGUARD_BROKER_BACKPRESSURE_SILENCE_US", "broker_backpressure_silence_us"),
            ("HFT_STORMGUARD_BROKER_STALL_STORM_US", "broker_stall_storm_us"),
        ):
            raw = os.getenv(var)
            if not raw:
                continue
            try:
                setattr(self.thresholds, attr, int(raw))
            except ValueError:
                # Keep the measured default rather than guessing a threshold
                # for a risk breaker out of an unparseable value. This used to
                # say "stays unarmed", which was true only while the default
                # was 0; now that the default is armed from the n=300 probe,
                # honouring an unparseable override would *disarm* a live
                # breaker — the opposite of failing closed.
                logger.warning(
                    "Invalid order-RTT threshold; keeping the built-in default",
                    var=var,
                    value=raw,
                    default_us=getattr(self.thresholds, attr),
                )

        for var, attr, cast in (
            ("HFT_STORMGUARD_ORDER_RTT_STORM_COUNT", "order_rtt_storm_count", int),
            ("HFT_STORMGUARD_ORDER_RTT_STORM_WINDOW_S", "order_rtt_storm_window_s", float),
            ("HFT_STORMGUARD_ORDER_RTT_STORM_DWELL_S", "order_rtt_storm_dwell_s", float),
        ):
            raw = os.getenv(var)
            if not raw:
                continue
            try:
                value = cast(raw)
            except ValueError:
                value = None
            # A count must be >= 1; a window or dwell of 0 is meaningful
            # (dwell 0 ends the STORM on the first quiet tick).
            if value is None or value < (1 if attr == "order_rtt_storm_count" else 0):
                logger.warning(
                    "Invalid order-RTT STORM setting; keeping the built-in default",
                    var=var,
                    value=raw,
                    default=getattr(self.thresholds, attr),
                )
                continue
            setattr(self.thresholds, attr, value)
        count = max(1, int(self.thresholds.order_rtt_storm_count))
        if self._order_rtt_slow_ts.maxlen != count:
            self._order_rtt_slow_ts = deque(self._order_rtt_slow_ts, maxlen=count)

        self._report_latency_input_health()

    # ------------------------------------------------------------------
    # Latency input health (2026-08-13)
    # ------------------------------------------------------------------
    #
    # THESHOW ran the loop-lag input at 5 s WARM / 10 s STORM against a
    # distribution with p99.9 ~9 ms: ~1000x of headroom, so that branch of the
    # breaker had never fired and never could in practice — and nothing said so.
    # Same failure family as the zero-sample metrics: a breaker that cannot fire
    # reads exactly like a breaker with nothing to do.

    def _order_rtt_armed(self) -> bool:
        return self.thresholds.order_rtt_warm_us > 0 or self.thresholds.order_rtt_storm_us > 0

    def _report_latency_input_health(self) -> None:
        """Log both latency inputs and flag a provably unreachable threshold.

        "Unreachable" is claimed only where it is provable: ``LoopStallWatchdog``
        force-exits the process at ``HFT_LOOP_STALL_KILL_S`` (default 60 s), so a
        loop-lag threshold beyond that is killed before it can fire. Thresholds
        merely far above the observed distribution are left to
        ``stormguard_latency_input_max_us`` rather than judged here.
        """
        try:
            stall_kill_seconds = float(os.getenv("HFT_LOOP_STALL_KILL_S", "60"))
        except ValueError:
            stall_kill_seconds = 60.0
        t = self.thresholds
        logger.info(
            "stormguard_latency_inputs",
            loop_lag_warm_us=t.latency_warm_us,
            loop_lag_storm_us=t.latency_storm_us,
            order_rtt_warm_us=t.order_rtt_warm_us,
            order_rtt_storm_us=t.order_rtt_storm_us,
            order_rtt_storm_count=t.order_rtt_storm_count,
            order_rtt_storm_window_s=t.order_rtt_storm_window_s,
            order_rtt_storm_dwell_s=t.order_rtt_storm_dwell_s,
            order_rtt_armed=self._order_rtt_armed(),
            broker_backpressure_silence_us=t.broker_backpressure_silence_us,
            broker_stall_storm_us=t.broker_stall_storm_us,
        )
        if stall_kill_seconds > 0:
            kill_us = int(stall_kill_seconds * 1_000_000)
            for name, value in (("warm", t.latency_warm_us), ("storm", t.latency_storm_us)):
                if value >= kill_us:
                    logger.warning(
                        "stormguard_latency_threshold_unreachable",
                        level=name,
                        threshold_us=value,
                        stall_kill_us=kill_us,
                        detail="loop-lag threshold is at or beyond the stall watchdog's force-exit deadline",
                    )
        self.publish_latency_input_health()

    def publish_latency_input_health(self) -> None:
        """Publish armed/unarmed per latency input, explicitly for both."""
        try:
            gauge = self.metrics.stormguard_latency_input_armed
            gauge.labels(input="loop_lag").set(
                1 if (self.thresholds.latency_warm_us > 0 or self.thresholds.latency_storm_us > 0) else 0
            )
            gauge.labels(input="order_rtt").set(1 if self._order_rtt_armed() else 0)
            # Touch both max series so "no samples yet" (0) stays distinguishable
            # from "series absent" — the distinction whose loss is what let three
            # zero-sample metrics read as healthy for two days.
            max_gauge = self.metrics.stormguard_latency_input_max_us
            for name in ("loop_lag", "order_rtt"):
                max_gauge.labels(input=name).inc(0)
        except Exception:  # noqa: BLE001 - observability must never break the breaker
            pass

    def observe_order_rtt_us(self, rtt_us: int) -> None:
        """Record one broker order round-trip for the next ``update()`` to read.

        Called from the order path, because that is where the measurement
        already exists: ``OrderAdapter`` times the broker SDK call and reports
        it as ``pipeline_latency_ns{stage="api_place_order"}``. Before this the
        ``order_rtt`` breaker input had no producer at all and sat at a
        structural zero, which reads exactly like a healthy input.

        It deliberately does **not** evaluate state. An escalation raised out of
        band is one ``update()`` cannot see, and an escalation ``update()``
        cannot see is not a latch -- that is precisely how a StormGuard HALT
        became 101 oscillations on 2026-08-21. The peak is drained by
        ``update()``, which stays the single evaluator.

        A plain int max: written from the event loop (the order path awaits the
        broker call on it) and drained there too, so no lock is needed, and an
        int assignment is atomic under the GIL regardless.
        """
        if rtt_us <= 0:
            return
        if rtt_us > self._order_rtt_peak_us:
            self._order_rtt_peak_us = rtt_us
        storm_us = self.thresholds.order_rtt_storm_us
        if storm_us > 0 and rtt_us >= storm_us:
            self._order_rtt_slow_ts.append(time.monotonic())
            self._order_rtt_slow_fresh = True

    def _order_rtt_storm_active(self) -> bool:
        """Whether the order-RTT STORM holds now. Called once per ``update()``.

        Starts on the tick whose slow orders bring the last
        ``order_rtt_storm_count`` of them within ``order_rtt_storm_window_s``;
        ends on the first tick with none new once ``order_rtt_storm_dwell_s``
        has passed since the last. With a count of 1 and a dwell of 0 this is
        the old single-sample rule.
        """
        fresh = self._order_rtt_slow_fresh
        self._order_rtt_slow_fresh = False
        slow = self._order_rtt_slow_ts
        t = self.thresholds
        if t.order_rtt_storm_us <= 0 or not slow:
            self._order_rtt_storm_on = False
            return False
        if not self._order_rtt_storm_on:
            if fresh and len(slow) == slow.maxlen and slow[-1] - slow[0] <= t.order_rtt_storm_window_s:
                self._order_rtt_storm_on = True
        elif not fresh and time.monotonic() - slow[-1] >= t.order_rtt_storm_dwell_s:
            self._order_rtt_storm_on = False
        return self._order_rtt_storm_on

    def _drain_order_rtt_peak_us(self) -> int:
        """Return the peak RTT since the last drain and reset it.

        Draining rather than decaying means one slow round-trip is seen by
        exactly one ``update()``: it cannot hold the breaker up across ticks
        after the broker has recovered.
        """
        peak = self._order_rtt_peak_us
        if peak:
            self._order_rtt_peak_us = 0
        return peak

    def _observe_latency_input(self, input_name: str, value_us: int) -> None:
        """Track the largest value an input has produced this process.

        Without it there is no way to see that a threshold sits 1000x above its
        own input — and no data to calibrate the order-RTT thresholds from.
        """
        if value_us <= 0:
            return
        try:
            gauge = self.metrics.stormguard_latency_input_max_us.labels(input=input_name)
            if value_us > gauge._value.get():
                gauge.set(value_us)
        except Exception:  # noqa: BLE001 - observability must never break the breaker
            pass

    def _evaluate_target_state(
        self,
        latency_us: int,
        feed_gap_s: float,  # precision-time (not a price; seconds, float acceptable)
        order_rtt_us: int = 0,
        order_rtt_storm: bool = False,
        broker_silence_us: int = 0,
    ) -> tuple[StormGuardState, str]:
        """Determine target state from health inputs. Priority: STORM > WARM > NORMAL.

        Never HALT: no health input is evidence that the book must stop, only
        that new risk should wait. HALT comes from ``trigger_halt`` (daily loss,
        kill switch, reconciliation, session lease), each with its own hold.

        ``latency_us`` is event-loop lag; ``order_rtt_us`` is broker round-trip.
        They are two quantities two orders of magnitude apart and each has its
        own threshold pair — one number cannot serve both.

        ``order_rtt_storm`` is the count-and-dwell decision
        (``_order_rtt_storm_active``); ``order_rtt_us`` alone reaches WARM.
        """
        t = self.thresholds
        if latency_us >= t.latency_storm_us:
            return StormGuardState.STORM, f"Latency {latency_us}us"
        if t.broker_stall_storm_us > 0 and broker_silence_us >= t.broker_stall_storm_us:
            return StormGuardState.STORM, f"Broker silent {broker_silence_us}us"
        if order_rtt_storm:
            return StormGuardState.STORM, (
                f"Order RTT {t.order_rtt_storm_count} orders >= {t.order_rtt_storm_us}us"
                f" within {t.order_rtt_storm_window_s:g}s, held {t.order_rtt_storm_dwell_s:g}s after the last"
            )
        if feed_gap_s >= t.feed_gap_storm_s and self._session_active:
            return StormGuardState.STORM, f"Feed Gap {feed_gap_s:.3f}s"
        # Component failure holds STORM regardless of the latency WARM thresholds.
        # Must be checked before WARM returns so that STORM persists even when
        # latency is in the WARM range (not STORM range).
        norm_fail = self._norm_failure_active
        feat_fail = self._feature_failure_active
        if norm_fail or feat_fail:
            if norm_fail and feat_fail:
                return StormGuardState.STORM, "Component failure active (norm+feature)"
            if norm_fail:
                return StormGuardState.STORM, "Normalizer failure active"
            return StormGuardState.STORM, "FeatureEngine failure active"
        if latency_us >= t.latency_warm_us:
            return StormGuardState.WARM, "Latency Warning"
        if t.order_rtt_warm_us > 0 and order_rtt_us >= t.order_rtt_warm_us:
            return StormGuardState.WARM, f"Order RTT Warning {order_rtt_us}us"
        return StormGuardState.NORMAL, ""

    def update(
        self,
        *,
        latency_us: int = 0,
        feed_gap_s: float = 0.0,  # precision-ok
        order_rtt_us: int = 0,
    ) -> StormGuardState:
        """
        Evaluate inputs and transition state.

        Args:
            latency_us: Event-loop lag in microseconds (platform health).
            feed_gap_s: Feed gap in seconds.
            order_rtt_us: Broker order round-trip in microseconds (trading-path
                health). Unarmed by default — see ``RiskThresholds``. Callers
                may leave this at 0: the peak recorded by
                ``observe_order_rtt_us`` since the last call is drained here and
                used when it is larger.
        """
        # An explicit round trip is one more observation, counted toward the
        # slow-order window like any other.
        if order_rtt_us > 0:
            self.observe_order_rtt_us(order_rtt_us)
        # Drain unconditionally: leaving a peak behind would let it surface at
        # an unrelated later tick.
        peak_rtt_us = self._drain_order_rtt_peak_us()
        if peak_rtt_us > order_rtt_us:
            order_rtt_us = peak_rtt_us
        self._observe_latency_input("loop_lag", latency_us)
        self._observe_latency_input("order_rtt", order_rtt_us)
        broker_silence_us = self.broker_silence_ns() // 1000
        self._publish_broker_silence(broker_silence_us)
        new_state, reason = self._evaluate_target_state(
            latency_us, feed_gap_s, order_rtt_us, self._order_rtt_storm_active(), broker_silence_us
        )
        self._target_state_reason = reason

        # Transition Logic (with hysteresis protection for de-escalation)
        fire_callback = False
        current_state: StormGuardState = self.state
        with self._state_lock:
            now = time.monotonic()
            if new_state > self.state:
                # Re-escalation suppression: after de-escalating from STORM,
                # suppress re-triggers for a cooldown period to prevent flapping
                # (observed: 75 transitions/6hr in production for feed gap).
                _suppress = False
                if (
                    reason.startswith("Feed Gap")
                    and self._feed_gap_deescalation_ts > 0
                    and (now - self._feed_gap_deescalation_ts) < self._feed_gap_reescalation_cooldown_s
                ):
                    _suppress = True
                elif (
                    reason.startswith("Latency")
                    and self._latency_deescalation_ts > 0
                    and (now - self._latency_deescalation_ts) < self._latency_reescalation_cooldown_s
                ):
                    _suppress = True
                if _suppress:
                    pass  # suppress — stay at current state
                else:
                    # Escalation: always instant (safety-first)
                    self._de_escalate_count = 0
                    # P4 (2026-04-28): record WARM entry timestamp on the
                    # NORMAL->WARM (or any-lower->WARM) boundary so de-escalation
                    # can enforce ``_warm_cooldown_s``. Previously this slot
                    # did not exist and WARM->NORMAL fired after only the
                    # ``_de_escalate_threshold`` clears (~5s at 1Hz cadence).
                    if new_state >= StormGuardState.WARM and self.state < StormGuardState.WARM:
                        self._warm_entry_ts = now
                    if new_state >= StormGuardState.STORM and self.state < StormGuardState.STORM:
                        self._storm_entry_ts = now
                    if new_state == StormGuardState.HALT:
                        self._halt_entry_ts = now
                    _, fire_callback = self._transition(new_state, reason)
            elif new_state < self.state:
                # Reconciliation hold: block de-escalation from HALT while
                # position drift is unresolved (prevents auto-recovery that
                # leaves the system trading with stale positions).
                if self.state == StormGuardState.HALT and self._reconciliation_hold:
                    self._de_escalate_count = 0
                    logger.warning(
                        "stormguard_deescalation_blocked_reconciliation_hold",
                        current_state=self.state.name,
                        target_state=new_state.name,
                    )
                    current_state = self.state
                    return current_state
                # Daily-loss hold: the same shape as the reconciliation hold,
                # for the same reason. ``_evaluate_target_state`` sees only
                # latency/feed-gap health, so once the daily loss limit
                # latches, a market-clean tick computes NORMAL and de-escalates
                # -- and ``RiskEngine._check_daily_loss_halt`` immediately
                # re-halts from the still-latched validator flag. Observed in
                # production 2026-08-21: 26 escalations / 25 de-escalations in
                # 27 minutes, ~65 s per cycle, which is a square wave rather
                # than a latch. The hold is set and cleared by the risk engine
                # from ``DailyLossLimitValidator.halt_triggered``, so it clears
                # at the 05:00 reset or an operator force-reset -- never from a
                # quiet market.
                if self.state == StormGuardState.HALT and self._daily_loss_hold:
                    self._de_escalate_count = 0
                    logger.warning(
                        "stormguard_deescalation_blocked_daily_loss_hold",
                        current_state=self.state.name,
                        target_state=new_state.name,
                    )
                    current_state = self.state
                    return current_state
                # Kill-switch hold: third instance of the same shape. Without
                # it ``trigger_halt("KILL_SWITCH_FILE: ...")`` is not a latch --
                # a quiet market computes NORMAL, the cooldown elapses, HALT
                # de-escalates, and the next supervise tick re-reads the file
                # and re-halts. That square wave leaves a dispatch window open
                # once per cycle while the operator believes the engine is
                # stopped, which is the same failure the daily-loss hold above
                # was added for on 2026-08-21.
                if self.state == StormGuardState.HALT and self._kill_switch_hold:
                    self._de_escalate_count = 0
                    logger.warning(
                        "stormguard_deescalation_blocked_kill_switch_hold",
                        current_state=self.state.name,
                        target_state=new_state.name,
                    )
                    current_state = self.state
                    return current_state
                # Manual-latch hold: a durable latch (daily loss,
                # reconciliation mismatch) is on disk. Only the operator
                # removes it, so only the operator ends this HALT.
                if self.state == StormGuardState.HALT and self._manual_latch_hold:
                    self._de_escalate_count = 0
                    logger.warning(
                        "stormguard_deescalation_blocked_manual_latch_hold",
                        current_state=self.state.name,
                        target_state=new_state.name,
                    )
                    current_state = self.state
                    return current_state
                if self.state == StormGuardState.HALT and self._halt_causes is not None and self._halt_causes.is_open():
                    self._de_escalate_count = 0
                    logger.debug("stormguard_deescalation_blocked_open_cause", target_state=new_state.name)
                    current_state = self.state
                    return current_state
                if self.state == StormGuardState.HALT and self._boot_recovery_hold:
                    self._de_escalate_count = 0
                    logger.debug(
                        "stormguard_deescalation_blocked_boot_recovery_hold",
                        current_state=self.state.name,
                        target_state=new_state.name,
                    )
                    current_state = self.state
                    return current_state
                # De-escalation from any elevated state requires cooldown + N consecutive clears.
                # P4 (2026-04-28): WARM now has its own cooldown gate. Previously the
                # WARM branch fell through to ``cooldown_ok = True`` so de-escalation was
                # gated only by ``_de_escalate_threshold`` consecutive clears (~5s at 1Hz),
                # while the legacy log line printed ``cooldown_s=30.0`` — misleading
                # operators into believing 30s cooldown was enforced when it was not.
                if self.state == StormGuardState.HALT:
                    cooldown_s_for_log = self._halt_cooldown_s
                    cooldown_ok = (now - self._halt_entry_ts) >= self._halt_cooldown_s
                elif self.state >= StormGuardState.STORM:
                    cooldown_s_for_log = self._storm_cooldown_s
                    cooldown_ok = (now - self._storm_entry_ts) >= self._storm_cooldown_s
                else:
                    cooldown_s_for_log = self._warm_cooldown_s
                    # If ``_warm_entry_ts`` is 0.0 (never set, e.g. legacy state
                    # restored before P4), treat as immediate cooldown elapsed
                    # to preserve original behaviour rather than locking WARM
                    # forever; new WARM entries always set the timestamp so
                    # this only matters during the upgrade window.
                    cooldown_ok = self._warm_entry_ts == 0.0 or (now - self._warm_entry_ts) >= self._warm_cooldown_s

                if cooldown_ok:
                    self._de_escalate_count += 1
                    if self._de_escalate_count >= self._de_escalate_threshold:
                        old_for_log = self.state
                        self._de_escalate_count = 0
                        # Record de-escalation from STORM for re-escalation cooldown
                        if old_for_log >= StormGuardState.STORM:
                            self._feed_gap_deescalation_ts = now
                            self._latency_deescalation_ts = now
                        # Record WARM→lower de-escalation for drift-burst re-escalation cooldown
                        if old_for_log == StormGuardState.WARM and new_state < StormGuardState.WARM:
                            self._warm_deescalation_ts = now
                        # Reset entry timestamps so the next escalation gets a fresh cooldown.
                        self._storm_entry_ts = 0.0
                        # P4: also reset WARM entry timestamp; mirrors the
                        # storm reset and prevents stale comparisons when
                        # state subsequently re-enters WARM.
                        self._warm_entry_ts = 0.0
                        _, fire_callback = self._transition(new_state, "Recovery")
                        logger.info(
                            "StormGuard de-escalated after hysteresis",
                            from_state=old_for_log.name,
                            to_state=new_state.name,
                            cooldown_s=cooldown_s_for_log,
                            threshold=self._de_escalate_threshold,
                        )
                else:
                    self._de_escalate_count = 0
            else:
                if new_state >= StormGuardState.STORM:
                    self._de_escalate_count = 0

            current_state = self.state

        if fire_callback:
            self._fire_halt_callback()

        self._emit_pending_transition()

        return current_state

    def update_with_lob(
        self,
        mid_price_x2: int,
        spread_scaled: int = 0,
        imbalance: float = 0.0,
        ts: int = 0,
        symbol: str = "",
    ) -> StormGuardState:
        """Evaluate LOB-derived drift-burst toxicity and escalate state if needed.

        This method is additive-only: it can escalate the StormGuard state but
        never de-escalate it. If no DriftBurstDetector is configured, this is
        a no-op that returns the current state.

        Args:
            mid_price_x2: best_bid + best_ask (scaled int x10000).
            spread_scaled: best_ask - best_bid (scaled int x10000).
            imbalance: LOB imbalance ratio [-1, 1].
            ts: Timestamp in nanoseconds.
            symbol: Instrument driving this LOB update. Passed into the
                detector, which holds one instrument's return window — a
                changed symbol resets it rather than mixing price series.

        Returns:
            Current StormGuardState after potential escalation.
        """
        # Crossed book (spread < 0) or empty book (mid_price_x2 <= 0) indicates
        # data corruption or exchange anomaly. Escalate to STORM immediately.
        if spread_scaled < 0:
            with self._state_lock:
                if self.state < StormGuardState.STORM:
                    # Stamp the cooldown, as every OTHER storm-entry site in
                    # this file does. ``_transition`` only sets ``state`` and
                    # ``last_state_change``; it does not maintain the
                    # hysteresis fields. Without these two lines
                    # ``_storm_entry_ts`` stayed at its 0.0 initial value (or
                    # the 0.0 the de-escalation path resets it to), so
                    # ``cooldown_ok = (now - 0.0) >= 30`` was trivially true on
                    # the next tick and STORM could clear after ~5 clean
                    # observations instead of ~35 s. A book that oscillates in
                    # and out of crossed is exactly what the cooldown exists to
                    # ride out.
                    self._storm_entry_ts = time.monotonic()
                    self._de_escalate_count = 0
                    self._transition(
                        StormGuardState.STORM,
                        f"Crossed book: spread_scaled={spread_scaled}",
                    )
            # P1 fix: flush metrics + audit outside _state_lock (crossed-book path).
            self._emit_pending_transition()
            return self.state
        if mid_price_x2 <= 0:
            # Empty/invalid book — skip DriftBurst to avoid feeding invalid data
            return self.state

        detector = self._drift_burst_detector
        if detector is None:
            return self.state

        result = detector.evaluate(mid_price_x2, spread_scaled, imbalance, ts, symbol)

        # Publish the breaker's *input*, not just its output. Without this the
        # only evidence a drift burst ever happened was an INFO log, so nobody
        # could see how close toxicity runs to the WARM entry threshold — and
        # since toxicity is a sigmoid of the t-statistic that equals exactly
        # 0.5 at the burst threshold, "WARM at 0.501" is indistinguishable from
        # a mis-set threshold without the series. Called from the periodic
        # monitor loop, not per tick.
        try:
            _sym = symbol or "unknown"
            self.metrics.stormguard_toxicity_score.labels(symbol=self.metrics.cap_symbol(_sym)).set(
                result.toxicity_score
            )
            if result.burst_detected:
                _tox_type = getattr(result.burst_event, "toxicity_type", "") or "unknown"
                self.metrics.drift_burst_detected_total.labels(
                    symbol=self.metrics.cap_symbol(_sym), toxicity_type=_tox_type
                ).inc()
        except Exception:  # noqa: BLE001 - metrics must never break the breaker
            pass

        # Determine escalation target from toxicity signal.
        # Only escalate, never de-escalate (additive safety).
        # P4 (2026-04-28): WARM entry uses ``_warm_toxicity_entry`` (default
        # 0.5); when already in WARM the hold band runs from
        # ``_warm_toxicity_exit`` (default 0.4) up to the entry threshold.
        # Toxicity scores in the hold band do not initiate a new WARM but
        # also do not let an existing WARM die — they re-arm
        # ``_warm_entry_ts`` so update()'s de-escalation cannot fire while
        # toxicity remains elevated. Production 2026-04-28 flap saw scores
        # of 0.503/0.509/0.514 hovering just above 0.5 — the band rules out
        # the oscillation.
        #
        # Capped at WARM (CAUTION), 2026-10-23. Toxicity is a research signal
        # about the book, not evidence about the platform or the account; it
        # used to reach STORM above 0.8 and HALT above 0.9 on its own, which let
        # a market statistic stop the maker. WARM blocks nothing in
        # ``_validate_locked``: it is visible on the mode gauge and the audit
        # log, and strategies may read it.
        target: StormGuardState | None
        reason = ""
        if result.toxicity_score > self._warm_toxicity_entry:
            target = StormGuardState.WARM
            reason = f"DriftBurst WARM: toxicity={result.toxicity_score:.3f}"
        elif self.state == StormGuardState.WARM and result.toxicity_score > self._warm_toxicity_exit:
            # Hold-band: not high enough to (re-)enter WARM but high enough
            # to keep an existing WARM alive. ``target = None`` skips the
            # escalation branches and lands in the hold-band re-arm below.
            target = None
        else:
            return self.state

        # Only escalate — never de-escalate from drift burst
        fire_callback = False
        with self._state_lock:
            now = time.monotonic()
            if target is None:
                # P4: hysteresis hold-band re-arm. Re-set ``_warm_entry_ts``
                # so update()'s de-escalation does not fire WARM->NORMAL
                # while toxicity is still above the exit threshold. This
                # only applies while currently in WARM (guarded by the
                # outer elif above).
                if self.state == StormGuardState.WARM:
                    self._warm_entry_ts = now

                return self.state
            # WARM re-escalation cooldown: suppress if we recently de-escalated
            # from WARM. Prevents 58/58 flip-flop when toxicity oscillates near
            # the 0.5 boundary.
            if (
                target == StormGuardState.WARM
                and self.state < StormGuardState.WARM
                and self._warm_deescalation_ts > 0
                and (now - self._warm_deescalation_ts) < self._warm_reescalation_cooldown_s
            ):
                return self.state
            if target > self.state:
                self._de_escalate_count = 0
                # P4 (2026-04-28): mirror update()'s WARM-entry timestamp so
                # WARM cooldown is enforced regardless of which entry path
                # (latency/feed-gap via update() vs. drift-burst
                # toxicity via update_with_lob()) raised the alarm.
                self._warm_entry_ts = now
                _, fire_callback = self._transition(target, reason)
                logger.info(
                    "StormGuard drift_burst escalation",
                    symbol=symbol,
                    new_state=target.name,
                    toxicity_score=f"{result.toxicity_score:.3f}",
                    burst_detected=result.burst_detected,
                )
            elif target == StormGuardState.WARM and self.state == StormGuardState.WARM:
                # P4: already in WARM and toxicity still above ENTRY
                # threshold — pin ``_warm_entry_ts`` so de-escalation does
                # not fire while the alarm itself is still active.
                self._warm_entry_ts = now

            current_state = self.state

        if fire_callback:
            self._fire_halt_callback()

        self._emit_pending_transition()

        return current_state

    def _transition(self, new_state: StormGuardState, reason: str) -> tuple[StormGuardState, bool]:
        """Transition state machine. Returns (old_state, should_fire_halt_callback).

        IMPORTANT (lock ordering):
        * Called by methods that hold ``_state_lock``.
        * This function MUST NOT call into Prometheus metric internals or the
          audit singleton while the lock is held — those acquire their own
          locks (prometheus_client MutexValue, audit asyncio.Queue) and the
          reverse ordering (scraper thread reads the same metric collector)
          creates a cross-thread deadlock risk.
        * Side-effects (metric emission + audit row) are recorded on the
          instance in ``_pending_transition_emit`` and flushed by
          ``_emit_pending_transition`` AFTER the caller releases
          ``_state_lock``. Callers MUST invoke
          ``_emit_pending_transition()`` immediately after exiting the
          ``with self._state_lock:`` block (P1 fix).
        """
        old_state = self.state
        old_name = old_state.name if isinstance(old_state, StormGuardState) else "INVALID"
        old_state_int = int(old_state) if isinstance(old_state, StormGuardState) else -1
        self.state = new_state
        self.last_state_change = time.monotonic()
        for subscriber in self._state_subscribers:
            try:
                subscriber(int(new_state))
            except Exception:
                logger.exception("stormguard_state_subscriber_failed")
        sink = self._state_sink
        if sink is not None:
            sink(int(new_state))

        # P1 fix: record intent to emit metrics/audit OUTSIDE the lock.
        self._transition_seq += 1
        transition_ts_ns = timebase.now_ns()
        self._pending_transition_emit.append(
            {
                "old_state_int": old_state_int,
                "new_state_int": int(new_state),
                "old_name": old_name,
                "new_name": new_state.name,
                "transition_ts_ns": transition_ts_ns,
                "trace_id": f"stormguard:{transition_ts_ns}:{self._transition_seq}",
                "reason": reason,
            }
        )

        # Signal caller to fire callback OUTSIDE the lock
        # Only fire on *entry* to HALT, not re-entry (prevents infinite recursion)
        should_fire = (
            new_state == StormGuardState.HALT
            and old_state != StormGuardState.HALT
            and self._on_halt_callback is not None
        )
        return old_state, should_fire

    def add_state_sink(self, sink: Callable[[int], None]) -> Callable[[], None]:
        with self._state_lock:
            self._state_subscribers += (sink,)
            sink(int(self.state))

        def remove() -> None:
            with self._state_lock:
                self._state_subscribers = tuple(s for s in self._state_subscribers if s is not sink)

        return remove

    def set_state_sink(self, sink: Callable[[int], None] | None) -> None:
        """Mirror every state transition into an external control word, synchronously.

        The sink is called with the new state under ``_state_lock`` from
        ``_transition`` (so a HALT reaches it before ``trigger_halt`` returns),
        and once here with the current state. It must not block or take
        locks: the compiled hot path installs a single release store.
        """
        with self._state_lock:
            self._state_sink = sink
            if sink is not None:
                sink(int(self.state))

    def _emit_pending_transition(self) -> None:
        """Flush queued transition side-effects (metrics + audit) outside _state_lock.

        P1 fix: avoids nested-lock ordering (_state_lock → prometheus metric lock)
        that could deadlock against the Prometheus scraper thread.

        Called by every path that invokes ``_transition`` after releasing the
        state lock. Safe to call when no pending entries exist (no-op).
        """

        if not self._transition_emit_lock.acquire(blocking=False):
            return
        owns_emit_lock = True
        try:
            while True:
                with self._state_lock:
                    if not self._pending_transition_emit:
                        self._transition_emit_lock.release()
                        owns_emit_lock = False
                        return
                    pending = self._pending_transition_emit
                    self._pending_transition_emit = []
                self._emit_transition_batch(pending)
        finally:
            if owns_emit_lock:
                self._transition_emit_lock.release()

    def _emit_transition_batch(self, pending: list[dict[str, Any]]) -> None:
        """Publish one ordered batch without holding the state lock."""
        for entry in pending:
            new_state_int = entry["new_state_int"]
            old_state_int = entry["old_state_int"]
            if StormGuardState.HALT in (new_state_int, old_state_int):
                try:
                    self._trace_sampler.emit_always(stage="halt_change", trace_id=entry["trace_id"], payload=entry)
                except Exception as exc:
                    logger.warning("stormguard_trace_emit_failed", stage="halt_change", error_type=type(exc).__name__)
            direction = "escalation" if new_state_int > old_state_int else "de_escalation"

            try:
                logger.warning(
                    "StormGuard Transition", old=entry["old_name"], new=entry["new_name"], reason=entry["reason"]
                )
            except Exception:
                logging.getLogger(__name__).exception("StormGuard transition logging failed")

            # Update Metric — log at WARNING if metrics fail during a state
            # transition so operators know observability is degraded (INFRA-011).
            try:
                self.metrics.stormguard_mode.labels(strategy="system").set(new_state_int)
            except Exception as exc:
                logger.warning("stormguard_metric_update_failed", metric="mode", error=str(exc))

            if StormGuardState.HALT in (new_state_int, old_state_int):
                try:
                    gauge = self.metrics.stormguard_halt_reason
                    with self._halt_label_lock:
                        if self._halt_reason_label:
                            gauge.labels(reason=self._halt_reason_label).set(0)
                            self._halt_reason_label = ""
                        if new_state_int == StormGuardState.HALT:
                            self._halt_reason_label = halt_reason_label(entry["reason"])
                            gauge.labels(reason=self._halt_reason_label).set(1)
                except Exception as exc:
                    logger.warning("stormguard_metric_update_failed", metric="halt_reason", error=str(exc))

            try:
                self.metrics.stormguard_transitions_total.labels(direction=direction).inc()
            except Exception as exc:
                logger.warning("stormguard_metric_update_failed", metric="transitions", error=str(exc))

            # Same event, labelled by target state. The direction-only counter
            # cannot distinguish three WARM excursions from three HALTs, which
            # is the difference between a normal volatile session and a day the
            # platform stopped trading. Added alongside rather than as a label
            # on the existing counter so current dashboards keep working.
            if direction == "escalation":
                try:
                    self.metrics.stormguard_escalations_total.labels(to_state=StormGuardState(new_state_int).name).inc()
                except Exception as exc:
                    logger.warning("stormguard_metric_update_failed", metric="escalations", error=str(exc))

            # Audit guardrail transition (may block on asyncio.Queue.put_nowait;
            # still safer outside the state lock).
            try:
                from hft_platform.recorder.audit import get_audit_writer

                audit = get_audit_writer()
                audit.log_guardrail_transition(
                    {
                        "old_state": entry["old_name"],
                        "new_state": entry["new_name"],
                        "reason": entry["reason"],
                    }
                )
            except Exception as exc:
                logger.warning("audit_guardrail_transition_failed", error=str(exc))

    def _fire_halt_callback(self) -> None:
        """Invoke the on_halt_callback. Must be called OUTSIDE _state_lock.

        P0-I4: when a coroutine halt-callback is triggered from a non-asyncio
        thread (e.g. bootstrap lease-refresh daemon), ``asyncio.get_running_loop()``
        raises RuntimeError. Use the engine loop reference bound via ``bind_loop()``
        so coroutines can be scheduled thread-safely via
        ``asyncio.run_coroutine_threadsafe``.
        """
        if self._on_halt_callback is None:
            return
        try:
            result = self._on_halt_callback()
        except Exception as exc:
            logger.error(
                "on_halt_callback_error",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return

        if not asyncio.iscoroutine(result):
            return

        # Prefer the explicitly bound loop (safe from any thread); fall back to
        # get_running_loop() when we are ourselves on the engine loop thread.
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # No bound loop and not running inside one — close the coroutine
                # explicitly so the interpreter does not emit an unawaited-coroutine
                # warning, and surface that observability is degraded.
                result.close()
                logger.warning("halt_callback_coroutine_no_loop")
                return

        try:
            future = asyncio.run_coroutine_threadsafe(result, loop)
            future.add_done_callback(self._halt_callback_done)
        except RuntimeError as exc:
            # Loop is closed or otherwise unusable; close the coroutine cleanly.
            result.close()
            logger.warning("halt_callback_schedule_failed", error=str(exc))

    @staticmethod
    def _halt_callback_done(future: Future[Any]) -> None:
        """Log errors from fire-and-forget halt callback futures."""
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            logger.error(
                "halt_callback_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def trigger_storm(self, reason: str) -> None:
        """Escalate to STORM state. Less severe than trigger_halt -- used for
        transient backpressure conditions that may self-resolve."""
        with self._state_lock:
            if self.state < StormGuardState.STORM:
                now = time.monotonic()
                self._storm_entry_ts = now
                self._de_escalate_count = 0
                self._target_state_reason = reason
                self._transition(StormGuardState.STORM, reason)

        # P1 fix: flush metrics + audit outside _state_lock.
        self._emit_pending_transition()

    def trigger_halt(self, reason: str) -> None:
        """Manual or Supervisor override to force HALT.

        Thread-safe: callable from any thread (engine loop, supervisor, daemon
        lease-refresh thread, broker callback thread). The coroutine halt-callback
        is scheduled via ``_fire_halt_callback`` which uses ``bind_loop()``'s
        engine-loop reference for cross-thread dispatch (P0-I4).

        H1: marks every in-flight dispatch ticket as ``halted=True`` under
        ``_state_lock``. Callers blocked in ``await broker.place_order()`` will
        observe ``halted=True`` when they call ``end_dispatch`` and can emit a
        defensive cancel for the order that completed during the HALT window.

        The reason opens a cause that holds HALT until it is released on its own terms
        (``risk/halt_causes.py``).
        """
        self._enter_halt(reason, opens_cause=True)

    def _enter_halt(self, reason: str, *, opens_cause: bool) -> None:
        fire_callback = False
        with self._state_lock:
            now = time.monotonic()
            if self.state == StormGuardState.NORMAL or self.state == StormGuardState.WARM:
                self._storm_entry_ts = now
            self._halt_entry_ts = now
            self._de_escalate_count = 0
            _, fire_callback = self._transition(StormGuardState.HALT, reason)
            self._halt_reason = reason
            causes = self._halt_causes
            if causes is not None and opens_cause:
                causes.note(reason)
            # H1: notify in-flight dispatches of the transition.
            for ticket in self._inflight_dispatch_tickets.values():
                ticket["halted"] = True

        if fire_callback:
            self._fire_halt_callback()
        if causes is not None:
            causes.write_new()

        self._emit_pending_transition()

    def attach_halt_causes(self, causes: HaltCauses) -> None:
        """Hold HALT on the open causes in *causes*, those an earlier process left included.

        Boot only. A HALT entered before this call is given its cause here.
        """
        restored = causes.restore()
        with self._state_lock:
            if self.state == StormGuardState.HALT and self._halt_reason:
                causes.note(self._halt_reason)
            self._halt_causes = causes
        causes.write_new()
        if restored:
            self.trigger_halt(f"HALT_CAUSES_RESTORED: {', '.join(restored)}")

    @property
    def halt_causes(self) -> HaltCauses | None:
        """The open causes HALT is held on, or None when none were attached (read-only)."""
        return self._halt_causes

    def waive_recovery_cooldowns(self) -> None:
        """Operator reset: let the next clean ``update()`` de-escalate at once.

        Ages the HALT and STORM entry times past their cooldowns and primes the consecutive-clear count.
        They are ``time.monotonic()`` readings, which start near zero at boot, so no constant means "long
        ago": 0.0 left HALT standing for the rest of the cooldown on a host booted less than that ago.
        Every HALT hold still applies. Thread-safe.
        """
        with self._state_lock:
            now = time.monotonic()
            self._halt_entry_ts = now - 2 * self._halt_cooldown_s
            self._storm_entry_ts = now - 2 * self._storm_cooldown_s
            self._de_escalate_count = self._de_escalate_threshold

    def validate(self, intent: OrderIntent) -> tuple[bool, str]:
        """RiskEngine's StormGuard gate: the state policy, then broker back-pressure.

        Back-pressure is checked here and not in ``_validate_locked`` because
        that body also opens dispatch tickets (``begin_dispatch``) for orders
        already on their way to the broker; a ticket refused there is not a
        refused order, only a lost HALT-TOCTOU cancel. ``OrderAdapter`` asks
        ``backpressure_blocks`` itself just before dispatch.
        """
        with self._state_lock:
            ok, reason = self._validate_locked(intent)
        if ok and self.backpressure_blocks(intent):
            return False, "BROKER_BACKPRESSURE"
        return ok, reason

    def set_broker_stall_provider(self, provider: Callable[[], int] | None) -> None:
        """Wire ``() -> int`` nanoseconds of broker order-path silence.

        ``OrderAdapter.broker_silence_ns`` in production. Bound after
        construction, like ``set_position_provider``: StormGuard is built
        before the adapter.
        """
        self._broker_stall_provider = provider

    def broker_silence_ns(self) -> int:
        """Current broker order-path silence; 0 when unwired or the provider fails."""
        provider = self._broker_stall_provider
        if provider is None:
            return 0
        try:
            return max(0, int(provider()))
        except Exception:  # noqa: BLE001 - a broken probe must not block orders or the breaker
            return 0

    def backpressure_blocks(self, intent: OrderIntent) -> bool:
        """True iff ``intent`` must wait for the broker to answer before it may go.

        Same exemptions as STORM: only NEW and AMEND are held, and not when
        they reduce the position or the strategy is HALT-exempt. Stateless:
        it reads the silence now, so the first answer releases it.
        """
        threshold_us = self.thresholds.broker_backpressure_silence_us
        if threshold_us <= 0:
            return False
        if intent.intent_type not in (IntentType.NEW, IntentType.AMEND):
            return False
        if self.broker_silence_ns() < threshold_us * 1000:
            return False
        if intent.strategy_id in self._halt_exempt_strategies:
            return False
        if self._intent_reduces_position(intent):
            return False
        return True

    def _publish_broker_silence(self, silence_us: int) -> None:
        try:
            self.metrics.order_broker_silence_seconds.set(silence_us / 1_000_000)  # precision-time
        except Exception:  # noqa: BLE001 - observability must never break the breaker
            logger.debug("broker_silence_publish_failed", exc_info=True)

    def _validate_locked(self, intent: OrderIntent) -> tuple[bool, str]:
        """H4: policy body for validate / check_and_submit. Caller MUST
        hold ``self._state_lock``. Split out so ``check_and_submit`` can
        run the validation and the downstream queue-put under one lock
        acquisition, closing the race between the state read and the put.
        """
        if self.position_conflict and intent.intent_type != IntentType.CANCEL:
            return False, "POSITION_CONFLICT"
        if self.state == StormGuardState.HALT:
            if intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT):
                return True, "OK"
            if self._intent_reduces_position(intent):
                return True, "HALT_REDUCE_ONLY"
            if intent.strategy_id in self._halt_exempt_strategies:
                logger.warning(
                    "stormguard_halt_exempt_bypass",
                    strategy_id=intent.strategy_id,
                    intent_type=intent.intent_type.name,
                    symbol=intent.symbol,
                )
                try:
                    self.metrics.stormguard_halt_exempt_bypass_total.inc()
                except Exception:
                    pass
                return True, "HALT_EXEMPT"
            return False, "STORMGUARD_HALT"
        if self.state == StormGuardState.STORM:
            if intent.intent_type in (IntentType.NEW, IntentType.AMEND):
                if self._intent_reduces_position(intent):
                    return True, "STORM_REDUCE_ONLY"
                if intent.strategy_id in self._halt_exempt_strategies:
                    logger.warning(
                        "stormguard_storm_exempt_bypass",
                        strategy_id=intent.strategy_id,
                        symbol=intent.symbol,
                    )
                    return True, "STORM_EXEMPT"
                return False, "STORMGUARD_STORM_BLOCKED"
        elif self.state != StormGuardState.NORMAL and self.state != StormGuardState.WARM:
            if intent.intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT):
                return False, "STORMGUARD_INVALID_STATE"
        return True, "OK"

    def check_and_submit(
        self,
        intent: OrderIntent,
        submit_fn: Callable[[], Any],
    ) -> tuple[bool, str]:
        """H4: atomic HALT check + submit. Acquires ``_state_lock`` once,
        runs validation, and — if approved — calls ``submit_fn`` while
        the lock is still held. A concurrent ``trigger_halt`` blocks on
        the lock; either it preempts (intent sees HALT) or it runs after
        submit_fn returned (submission completes before HALT). Either
        ordering is consistent, eliminating the post-approve race that
        the 3-layer gate patched at the cost of inconsistent telemetry.

        ``submit_fn`` must be non-blocking (e.g. ``queue.put_nowait``);
        blocking inside the lock would stall all other StormGuard
        transitions.
        """
        with self._state_lock:
            ok, reason = self._validate_locked(intent)
            if ok:
                submit_fn()
            return ok, reason

    def begin_dispatch(self, intent: OrderIntent) -> tuple[bool, str, int | None]:
        """H1: atomic HALT validation + ticket allocation for async dispatches.

        Returns ``(ok, reason, ticket_id)``. When ``ok`` is True the caller
        has been issued an in-flight dispatch ticket which must be paired
        with a single ``end_dispatch(ticket_id)`` call regardless of how
        the dispatch terminates (success, exception, timeout). When ``ok``
        is False ``ticket_id`` is None and no cleanup is required.

        Unlike ``check_and_submit`` this is safe to use around an ``await``
        on the broker SDK because the lock is **not** held across the
        call; instead a concurrent ``trigger_halt`` flips the ticket's
        ``halted`` flag (under ``_state_lock``), which the caller observes
        in ``end_dispatch`` and uses to drive a defensive cancel — even if
        the broker accepted the order during the HALT window.
        """
        with self._state_lock:
            ok, reason = self._validate_locked(intent)
            if not ok:
                return False, reason, None
            ticket_id = self._next_ticket_id
            self._next_ticket_id += 1
            self._inflight_dispatch_tickets[ticket_id] = {"halted": False}
            return True, reason, ticket_id

    def end_dispatch(self, ticket_id: int) -> bool:
        """H1: drop the ticket allocated by ``begin_dispatch`` and report
        whether HALT was triggered while it was outstanding.

        Returns True iff a HALT transition occurred between
        ``begin_dispatch`` and ``end_dispatch`` for this ticket. The caller
        should treat True as "broker may have accepted the order during
        the HALT window — emit a defensive cancel". False means either the
        dispatch completed before any HALT, or the ticket id is unknown
        (idempotent cleanup on shutdown / unit-test paths).
        """
        with self._state_lock:
            ticket = self._inflight_dispatch_tickets.pop(ticket_id, None)
        if ticket is None:
            return False
        return bool(ticket.get("halted", False))

    def set_position_provider(self, provider: Callable[[str, str], int] | None) -> None:
        """Bug 21: wire position provider post-construction.

        Bootstrap creates StormGuard before the position store is available.
        RiskEngine injects its own ``_current_strategy_symbol_net_position``
        here so reducing orders can bypass HALT/STORM safely.
        """
        self._position_provider = provider

    def _intent_reduces_position(self, intent: OrderIntent) -> bool:
        """True only for a positive quantity that reduces without crossing zero.

        When ``position_provider`` is not wired (e.g. unit tests), returns False
        — conservative default that preserves the original HALT blocking.
        """
        provider = self._position_provider
        if provider is None:
            return False
        try:
            current = int(provider(intent.symbol, intent.strategy_id) or 0)
        except Exception:  # noqa: BLE001
            return False
        if isinstance(intent.qty, bool):
            return False
        try:
            qty = operator.index(intent.qty)
        except TypeError:
            return False
        if current == 0 or qty <= 0 or qty > abs(current):
            return False
        if intent.side not in (Side.BUY, Side.SELL):
            return False
        signed = qty if intent.side == Side.BUY else -qty
        return abs(current + signed) < abs(current)

    def set_session_active(self, active: bool) -> None:
        """Inform StormGuard whether any trading session is currently open.

        When no session is active, feed gap evaluation is suppressed to avoid
        spurious STORM transitions during expected inter-session breaks.
        """
        self._session_active = active

    def report_feature_failure(self, count: int) -> None:
        """Escalate to STORM when FeatureEngine has consecutive failures.

        This is a targeted escalation: it sets ``_feature_failure_active`` so
        that :meth:`report_feature_recovery` can clear the condition.  If the
        system is already at STORM or higher for another reason, this is a
        no-op on state but still marks the feature-failure flag.
        """
        with self._state_lock:
            self._feature_failure_active = True
            self._feature_failure_storm_ts = time.monotonic()
            if self.state < StormGuardState.STORM:
                self._de_escalate_count = 0
                self._storm_entry_ts = self._feature_failure_storm_ts
                self._transition(
                    StormGuardState.STORM,
                    f"FeatureEngine consecutive failures: {count}",
                )
        # P1 fix: flush transition metrics + audit outside _state_lock.
        self._emit_pending_transition()
        try:
            self.metrics.feature_engine_escalation_total.inc()
        except Exception:
            pass
        logger.warning(
            "stormguard_feature_failure_escalation",
            consecutive_failures=count,
        )

    _FEATURE_RECOVERY_HOLD_S: float = float(os.getenv("HFT_STORMGUARD_FEATURE_RECOVERY_HOLD_S", "5"))  # noqa: precision-ok (duration, not financial)

    def report_feature_recovery(self) -> None:
        """Clear feature-failure flag after FeatureEngine recovers.

        Does NOT transition state directly — the next ``update()`` cycle will
        re-evaluate all conditions (latency, order RTT, feed gap) and
        de-escalate only if ALL reasons have cleared.  This prevents the bug
        where feature recovery incorrectly de-escalates STORM caused by
        multiple concurrent conditions.

        Anti-flap: recovery is suppressed if less than
        ``_FEATURE_RECOVERY_HOLD_S`` seconds have passed since the last
        feature-failure escalation.
        """
        with self._state_lock:
            if not self._feature_failure_active:
                return
            # Anti-flap: hold STORM for a minimum period
            elapsed = time.monotonic() - self._feature_failure_storm_ts
            if elapsed < self._FEATURE_RECOVERY_HOLD_S:
                logger.debug(
                    "stormguard_feature_recovery_suppressed",
                    elapsed_s=round(elapsed, 2),
                    hold_s=self._FEATURE_RECOVERY_HOLD_S,
                )
                return
            self._feature_failure_active = False
            # Don't transition — let update() handle de-escalation so that
            # other active STORM conditions (latency, feed gap) are respected.
        logger.info("feature_engine_recovered_flag_cleared")

    def report_norm_failure(self, count: int) -> None:
        """Escalate to STORM when normalizer has consecutive failures.

        Mirrors :meth:`report_feature_failure` for the normalizer domain.
        Sets ``_norm_failure_active`` independently of feature-failure flag.
        """
        with self._state_lock:
            self._norm_failure_active = True
            self._norm_failure_storm_ts = time.monotonic()
            if self.state < StormGuardState.STORM:
                self._de_escalate_count = 0
                self._storm_entry_ts = self._norm_failure_storm_ts
                self._transition(
                    StormGuardState.STORM,
                    f"Normalizer consecutive failures: {count}",
                )
        # P1 fix: flush transition metrics + audit outside _state_lock.
        self._emit_pending_transition()
        try:
            self.metrics.norm_engine_escalation_total.inc()
        except Exception:
            pass
        logger.warning(
            "stormguard_norm_failure_escalation",
            consecutive_failures=count,
        )

    def report_norm_recovery(self) -> None:
        """Clear normalizer-failure flag after normalizer recovers.

        Mirrors :meth:`report_feature_recovery` for the normalizer domain.
        Anti-flap hold period applies independently.
        """
        with self._state_lock:
            if not self._norm_failure_active:
                return
            elapsed = time.monotonic() - self._norm_failure_storm_ts
            if elapsed < self._FEATURE_RECOVERY_HOLD_S:
                logger.debug(
                    "stormguard_norm_recovery_suppressed",
                    elapsed_s=round(elapsed, 2),
                    hold_s=self._FEATURE_RECOVERY_HOLD_S,
                )
                return
            self._norm_failure_active = False
        logger.info("normalizer_recovered_flag_cleared")

    def is_halt_exempt(self, strategy_id: str) -> bool:
        """Public API: check if a strategy is halt-exempt."""
        return strategy_id in self._halt_exempt_strategies

    def set_halt_exempt_sink(
        self,
        sink: Callable[[str], None] | None,
        on_failure: Callable[[str], None] | None = None,
    ) -> None:
        """Mirror every halt-exemption revocation into an external control word, synchronously.

        The sink is called with the revoked strategy id under ``_state_lock`` from
        ``revoke_halt_exemption``, after the exemption set changed and before the
        revocation returns, so a compiled reader sees it on its next decision.
        It must not block or take locks. A sink that raises never aborts the
        revocation: the failure is logged and ``on_failure`` (same contract, same
        thread) is called so the reader can fail closed; if that raises too it is
        logged and the revocation still completes.
        """
        with self._state_lock:
            self._halt_exempt_sink = sink
            self._halt_exempt_failure_sink = on_failure

    def _notify_halt_exempt_revoked(self, strategy_id: str) -> None:
        for subscriber, failure_sink in self._exempt_subscribers:
            try:
                subscriber(strategy_id)
            except Exception:
                logger.exception("halt_exempt_subscriber_failed")
                if failure_sink is not None:
                    try:
                        failure_sink(strategy_id)
                    except Exception:
                        logger.exception("halt_exempt_subscriber_failure_sink_failed")
        sink = self._halt_exempt_sink
        if sink is None:
            return
        try:
            sink(strategy_id)
        except Exception as exc:
            logger.error("halt_exempt_sink_failed", strategy_id=strategy_id, error=repr(exc))
            failure = self._halt_exempt_failure_sink
            if failure is None:
                return
            try:
                failure(strategy_id)
            except Exception as failure_exc:
                logger.error("halt_exempt_failure_sink_failed", strategy_id=strategy_id, error=repr(failure_exc))

    def add_halt_exempt_sink(self, sink: Any, on_failure: Any = None) -> Callable[[], None]:
        entry = (sink, on_failure)
        with self._state_lock:
            self._exempt_subscribers += (entry,)

        def remove() -> None:
            with self._state_lock:
                self._exempt_subscribers = tuple(s for s in self._exempt_subscribers if s is not entry)

        return remove

    def revoke_halt_exemption(self, strategy_id: str) -> bool:
        """Runtime kill switch: revoke halt-exempt status for a strategy.

        Thread-safe. Uses frozenset replacement under lock; the halt-exempt sink
        (set_halt_exempt_sink) has run before this returns.
        """
        with self._state_lock:
            if strategy_id in self._halt_exempt_strategies:
                self._halt_exempt_strategies = self._halt_exempt_strategies - {strategy_id}
                self._notify_halt_exempt_revoked(strategy_id)
                logger.warning("halt_exempt_revoked", strategy_id=strategy_id)
                return True
            return False

    _MAX_HALT_EXEMPT_STRATEGIES = 50

    def grant_halt_exemption(self, strategy_id: str) -> bool:
        """Runtime grant: add halt-exempt status (audit logged).

        Thread-safe. Uses frozenset replacement under lock.
        Returns False if cardinality limit (_MAX_HALT_EXEMPT_STRATEGIES) reached.
        """
        with self._state_lock:
            if len(self._halt_exempt_strategies) >= self._MAX_HALT_EXEMPT_STRATEGIES:
                logger.warning(
                    "halt_exempt_grant_rejected_cardinality",
                    strategy_id=strategy_id,
                    current=len(self._halt_exempt_strategies),
                    limit=self._MAX_HALT_EXEMPT_STRATEGIES,
                )
                return False
            self._halt_exempt_strategies = self._halt_exempt_strategies | {strategy_id}
            logger.warning("halt_exempt_granted", strategy_id=strategy_id)
            return True

    def is_safe(self) -> bool:
        return self.state < StormGuardState.HALT

    def set_reconciliation_hold(self, hold: bool) -> None:
        """Set or clear reconciliation hold on HALT de-escalation.

        When ``hold=True``, HALT will not auto-recover via ``update()`` until
        ReconciliationService confirms drift is resolved (calls with ``hold=False``).
        Thread-safe.
        """
        with self._state_lock:
            old = self._reconciliation_hold
            self._reconciliation_hold = hold
            self._notify_position_conflict()
        if old != hold:
            logger.warning(
                "stormguard_reconciliation_hold_changed",
                hold=hold,
                current_state=self.state.name,
            )

    @property
    def reconciliation_hold(self) -> bool:
        """Whether reconciliation hold is active (read-only)."""
        return self._reconciliation_hold

    def set_position_conflict(self, source: str, active: bool) -> None:
        """Record whether *source* says the platform's and the broker's positions disagree.

        While any source does, only cancels pass, in every state and for every strategy.
        This is stricter than HALT, which still lets a close through: when the broker
        reports flat and the platform holds a lot, one of them is wrong, and a "closing"
        order sent on the wrong one opens a position. Sources are independent, so one
        clearing never releases another's. Thread-safe.
        """
        with self._state_lock:
            old = self._position_conflict_sources
            new = old | {source} if active else old - {source}
            self._position_conflict_sources = new
            self._notify_position_conflict()
        if old != new:
            logger.warning("stormguard_position_conflict_changed", sources=sorted(new), current_state=self.state.name)

    def add_position_conflict_sink(
        self, sink: Callable[[bool], None], on_failure: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Mirror ``position_conflict`` into an external control word, synchronously.

        The sink runs under ``_state_lock`` with the current value, once here and on every
        ``set_position_conflict`` and ``set_reconciliation_hold`` before they return, so a compiled
        reader sees a conflict on its next decision. It must not block or take locks. A sink that
        raises never undoes the change: it is logged and ``on_failure`` (same contract) runs so the
        reader can refuse. Returns the function that removes the sink.
        """
        entry = (sink, on_failure)
        with self._state_lock:
            self._conflict_subscribers += (entry,)
            self._notify_position_conflict()

        def remove() -> None:
            with self._state_lock:
                self._conflict_subscribers = tuple(s for s in self._conflict_subscribers if s is not entry)

        return remove

    def _notify_position_conflict(self) -> None:
        conflict = self.position_conflict
        for sink, on_failure in self._conflict_subscribers:
            if not _call_conflict_sink(sink, conflict, "position_conflict_sink_failed"):
                _call_conflict_sink(on_failure, conflict, "position_conflict_failure_sink_failed")

    @property
    def position_conflict(self) -> bool:
        """Whether the books disagree, so nothing but a cancel may be sent (read-only)."""
        return self._reconciliation_hold or bool(self._position_conflict_sources)

    @property
    def state_reason(self) -> str:
        """Why the guard is in its current state (read-only).

        ``StormGuard Transition`` carries this at the moment of the change and
        never again, so anything logging a *sustained* state -- the HALT status
        line in ``services/system.py`` -- had no way to say what it was holding
        for. Reads the live value, which is the one the gate acts on: on
        2026-09-08 a HALT logged for four hours as ``Drawdown -233bps`` while
        the exported drawdown gauge read something else entirely.

        In HALT the entry reason alone can mislead: a HALT entered for one cause
        can later be held by another (the daily hard limit tripping during a
        queue-drop HALT never calls ``trigger_halt`` again), so the active holds
        are named too.
        """
        if self.state != StormGuardState.HALT:
            return self._target_state_reason
        holds = [
            name
            for name, held in (
                ("kill_switch", self._kill_switch_hold),
                ("manual_latch", self._manual_latch_hold),
                ("reconciliation", self._reconciliation_hold),
                ("daily_loss", self._daily_loss_hold),
                ("boot_recovery", self._boot_recovery_hold),
                ("position_conflict", bool(self._position_conflict_sources)),
            )
            if held
        ]
        if self._halt_causes is not None:
            holds.extend(self._halt_causes.reasons())
        reason = self._halt_reason or self._target_state_reason
        if holds:
            return f"{reason} (held by {'+'.join(holds)})"
        return reason

    def set_daily_loss_hold(self, hold: bool) -> None:
        """Set or clear the daily-loss hold on HALT de-escalation.

        When ``hold=True``, HALT will not auto-recover via ``update()``. The
        risk engine keeps this in sync with
        ``DailyLossLimitValidator.halt_triggered``, which clears only at the
        05:00 daily reset or an operator force-reset.
        Thread-safe.
        """
        with self._state_lock:
            old = self._daily_loss_hold
            self._daily_loss_hold = hold
        if old != hold:
            logger.warning(
                "stormguard_daily_loss_hold_changed",
                hold=hold,
                current_state=self.state.name,
            )

    @property
    def daily_loss_hold(self) -> bool:
        """Whether the daily-loss hold is active (read-only)."""
        return self._daily_loss_hold

    def set_kill_switch_hold(self, hold: bool) -> None:
        """Set or clear the kill-switch hold on HALT de-escalation.

        ``HFTSystem`` keeps this in sync with the latch file on every supervise
        tick, so removing the file (``hft risk resume``) releases the hold and
        HALT de-escalates through the normal cooldown. A startup recovery halt
        additionally pins it for the process lifetime: that process holds an
        empty position store and has its checkpoint writer suppressed, so it
        must not resume without a restart no matter what happens to the file.
        Thread-safe.
        """
        with self._state_lock:
            old = self._kill_switch_hold
            self._kill_switch_hold = hold
        # Exported on every call (the supervisor calls this each tick), so the gauge cannot drift from the hold.
        try:
            self.metrics.kill_switch_active.set(1 if hold else 0)
        except Exception as exc:  # noqa: BLE001 - metrics must never break the halt path
            logger.warning("kill_switch_gauge_failed", error=str(exc))
        if old != hold:
            logger.warning(
                "stormguard_kill_switch_hold_changed",
                hold=hold,
                current_state=self.state.name,
            )

    @property
    def kill_switch_hold(self) -> bool:
        """Whether the kill-switch hold is active (read-only)."""
        return self._kill_switch_hold

    def set_manual_latch_hold(self, hold: bool) -> None:
        """Set or clear the manual-latch hold on HALT de-escalation.

        ``HFTSystem`` sets this every supervise tick from the presence of the
        files under ``manual_latches.latch_dir()``. Removing them
        (``hft risk rearm``) releases the hold and HALT de-escalates through the
        normal cooldown. Thread-safe.
        """
        with self._state_lock:
            old = self._manual_latch_hold
            self._manual_latch_hold = hold
        if old != hold:
            logger.warning(
                "stormguard_manual_latch_hold_changed",
                hold=hold,
                current_state=self.state.name,
            )

    @property
    def manual_latch_hold(self) -> bool:
        """Whether the manual-latch hold is active (read-only)."""
        return self._manual_latch_hold

    def engage_boot_recovery_halt(self, reason: str) -> None:
        """Enter HALT and hold it until automatic restart recovery releases it.

        The hold is set before the transition so no ``update()`` running on
        another thread can de-escalate between the two. NEW is blocked by HALT;
        CANCEL and reduce-only orders still pass ``_validate_locked``.

        ``update()`` refuses to de-escalate HALT while the hold is set, the same
        shape as the kill-switch and manual-latch holds. Only automatic restart
        recovery (``execution/auto_recovery.py``) clears it, once every working
        order is cancelled, the broker has quiesced, and the store matches the
        broker; no operator action is involved. The blocked de-escalation is
        logged at debug because it is the expected state of every boot tick.
        Thread-safe.
        """
        with self._state_lock:
            self._boot_recovery_hold = True
        self._enter_halt(reason, opens_cause=False)
        logger.warning("stormguard_boot_recovery_hold_engaged", reason=reason)

    def release_boot_recovery_hold(self) -> None:
        """Clear the boot-recovery hold; HALT then de-escalates through ``update()``.

        Release, not a forced transition: any other hold still in force
        (kill switch, manual latch, daily loss, reconciliation) keeps HALT, and
        the normal cooldown and consecutive-clear hysteresis still apply.
        Thread-safe.
        """
        with self._state_lock:
            old = self._boot_recovery_hold
            self._boot_recovery_hold = False
        if old:
            logger.warning("stormguard_boot_recovery_hold_released", current_state=self.state.name)

    @property
    def boot_recovery_hold(self) -> bool:
        """Whether the boot-recovery hold is active (read-only)."""
        return self._boot_recovery_hold
