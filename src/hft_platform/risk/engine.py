import asyncio
import collections
import copy
import dataclasses
import os
import threading
import time
from numbers import Integral
from typing import Any, Callable

import yaml
from structlog import get_logger

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    RiskDecision,
    RiskFeedback,
    Side,
    StormGuardState,
    typed_intent_side,
)
from hft_platform.core import timebase
from hft_platform.core.background_tasks import spawn_retained
from hft_platform.core.pricing import PriceScaleProvider
from hft_platform.gateway.dedup import RefusalReleaseLedger
from hft_platform.observability.latency import LatencyRecorder
from hft_platform.observability.metrics import MetricsRegistry, cap_reject_reason
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.risk.validators import (
    DailyLossLimitValidator,
    ExpiringContractValidator,
    MaxNotionalValidator,
    PerSymbolNotionalValidator,
    PositionLimitValidator,
    PriceBandValidator,
    RiskValidator,
    _reduces_with_pending,
)

logger = get_logger("risk_engine")
_VALID_INTENT_TYPES = (IntentType.NEW, IntentType.AMEND, IntentType.CANCEL, IntentType.FORCE_FLAT)
_VALID_SIDES = (Side.BUY, Side.SELL)
_NO_RECOVERY_MAP = object()


def _checked_position_qty(value: Any) -> int:
    if type(value) is int:
        return value
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError("position quantity is not an integer")
    return int(value)


# Serialises the command-id counter when the per-engine opt-in lock (HFT_RISK_CMD_ID_LOCK) is off.
# `+= 1` on an attribute is a read-modify-write: without the GIL two threads can take one id.
# Commands are minted per order, not per tick, and the section is a single add, so one shared
# lock costs nothing and keeps every engine (including ones built without __init__) safe.
_CMD_ID_FALLBACK_LOCK = threading.Lock()

_KNOWN_ERROR_TYPES = frozenset(
    {
        "ValueError",
        "TypeError",
        "KeyError",
        "AttributeError",
        "IndexError",
        "RuntimeError",
        "TimeoutError",
        "OSError",
        "IOError",
        "ConnectionError",
        "asyncio.TimeoutError",
        "Exception",
    }
)


def _feedback_side(intent: Any) -> Side | None:
    side = typed_intent_side(intent)
    if side is None:
        return None
    try:
        return Side(side)
    except ValueError:
        return None


def _cap_error_type(e: Exception) -> str:
    """Map exception type name to a known label value to cap Prometheus cardinality."""
    name = type(e).__name__
    return name if name in _KNOWN_ERROR_TYPES else "other"


def _obs_policy() -> str:
    value = str(os.getenv("HFT_RISK_OBS_POLICY", os.getenv("HFT_OBS_POLICY", ""))).strip().lower()
    if value in {"minimal", "balanced", "debug"}:
        return value
    return ""


def _get_trace_sampler() -> Any | None:
    try:
        from hft_platform.diagnostics.trace import get_trace_sampler

        return get_trace_sampler()
    except Exception as exc:
        logger.warning("trace_sampler_unavailable", error=str(exc))
        return None


class RiskEngine:
    __slots__ = (
        "config_path",
        "intent_queue",
        "order_queue",
        "running",
        "config",
        "metrics",
        "latency",
        "_reject_metric_cache",
        "_reject_metric_cache_owner_id",
        "_reject_metric_counter",
        "_reject_metric_sample_every",
        "validators",
        "storm_guard",
        "_cmd_id_lock_enabled",
        "_cmd_id_lock",
        "_monotonic_cmd_id",
        "_fast_gate",
        "_fast_gate_reason_map",
        "_trace_sampler",
        "_notification_dispatcher",
        "_order_dlq",
        "_ORDER_DLQ_MAX",
        "_dlq_ttl_ns",
        "_dlq_drain_interval",
        "_dlq_drain_counter",
        "_position_provider",
        "_pending_provider",
        "_config_reload_failed",
        "_config_reload_lock",
        "_config_state_lock",
        "_config_generation",
        "_config_state_sink",
        "_config_state_subscribers",
        "_rejection_sink",
        "_greeks_validator",
        "_greeks_provider",
        "_oq_full_consecutive",
        "_oq_full_halt_threshold",
        "_seen_new_ledger",
        "_admission",
        "__dict__",
    )

    def __init__(
        self,
        config_path: str,
        intent_queue: asyncio.Queue,
        order_queue: asyncio.Queue,
        price_scale_provider: PriceScaleProvider | None = None,
        storm_guard: StormGuard | None = None,
        notification_dispatcher: Any | None = None,
        position_provider: Any | None = None,
        rejection_sink: asyncio.Queue | None = None,
        greeks_provider: Any | None = None,
        pending_provider: Any | None = None,
    ):
        self.config_path = config_path
        self.intent_queue = intent_queue  # Input
        self.order_queue = order_queue  # Output
        self.running = False
        self.load_config()
        self.metrics = MetricsRegistry.get()
        self.latency = LatencyRecorder.get()
        self._reject_metric_cache: dict[tuple[str, str], Any] = {}
        self._reject_metric_cache_owner_id: int | None = id(self.metrics) if self.metrics is not None else None
        self._reject_metric_counter = 0
        risk_obs_policy = _obs_policy()
        default_reject_every = 1 if risk_obs_policy in {"", "debug", "balanced"} else 4
        self._reject_metric_sample_every = self._parse_sample_every(
            "HFT_RISK_REJECT_METRICS_SAMPLE_EVERY",
            default=default_reject_every,
        )
        self._position_provider = position_provider
        self._pending_provider = pending_provider
        self._config_reload_failed = False
        self._config_reload_lock = threading.Lock()
        self._config_state_lock = threading.Lock()
        self._config_generation = 0
        self._config_state_sink: Callable[[bool], None] | None = None
        self._config_state_subscribers: tuple[Callable[[bool], None], ...] = ()

        # Validators — Bug 21: share position_provider so each validator can bypass
        # its gate when the order strictly reduces |net_position| (cover / exit).
        _pos_provider = self._current_strategy_symbol_net_position
        self.validators: list[RiskValidator] = [
            PriceBandValidator(self.config, price_scale_provider),
            MaxNotionalValidator(
                self.config, price_scale_provider, position_provider=_pos_provider, pending_provider=pending_provider
            ),
            PerSymbolNotionalValidator(
                self.config, price_scale_provider, position_provider=_pos_provider, pending_provider=pending_provider
            ),
            PositionLimitValidator(
                self.config,
                price_scale_provider,
                position_provider=_pos_provider,
                pending_provider=pending_provider,
            ),
            DailyLossLimitValidator(
                self.config, price_scale_provider, position_provider=_pos_provider, pending_provider=pending_provider
            ),
            ExpiringContractValidator(
                self.config, price_scale_provider, position_provider=_pos_provider, pending_provider=pending_provider
            ),
        ]
        shared_scale_cache: dict[str, int] = {}
        for validator in self.validators:
            if hasattr(validator, "_shared_scale_cache"):
                validator._shared_scale_cache = shared_scale_cache
        self.storm_guard = storm_guard if storm_guard is not None else StormGuard()
        # Bug 21: share position_provider with StormGuard so reducing orders
        # can bypass HALT/STORM rejection (prevents R47 deadlock).
        try:
            self.storm_guard.set_position_provider(self._current_strategy_symbol_net_position)
        except Exception:  # noqa: BLE001 — defensive: never break engine init
            logger.warning("stormguard_position_provider_wire_failed", exc_info=True)
        # StormGuard keys in the risk config apply from boot, not only after a
        # SIGHUP. Before this a threshold could be changed on a running host
        # only through an env var, i.e. a container recreate; a YAML edit plus
        # the normal stop/start now reaches it. Env still wins (reload
        # re-applies it on top), and a config that sets none of the keys
        # changes nothing.
        self._apply_stormguard_config()
        self._notification_dispatcher = notification_dispatcher
        self._cmd_id_lock_enabled = self._bool_env(os.getenv("HFT_RISK_CMD_ID_LOCK", "0"), default=False)
        self._cmd_id_lock = threading.Lock() if self._cmd_id_lock_enabled else None
        self._monotonic_cmd_id = 0
        self._fast_gate = self._init_fast_gate()
        self._fast_gate_reason_map = {
            1: "FASTGATE_KILL_SWITCH",
            2: "FASTGATE_BAD_PRICE_NEG",
            3: "FASTGATE_BAD_PRICE_MAX",
            4: "FASTGATE_BAD_QTY_MAX",
            5: "FASTGATE_BAD_QTY_NEG",
        }
        self._trace_sampler = _get_trace_sampler()
        self._ORDER_DLQ_MAX: int = 256
        self._order_dlq: collections.deque = collections.deque(maxlen=self._ORDER_DLQ_MAX)
        self._dlq_ttl_ns: int = int(float(os.getenv("HFT_RISK_DLQ_TTL_S", "30")) * 1_000_000_000)
        self._dlq_drain_interval: int = int(os.getenv("HFT_RISK_DLQ_DRAIN_INTERVAL", "1"))
        self._dlq_drain_counter: int = 0
        self._rejection_sink = rejection_sink
        # Gradual queue-full degradation: STORM first, HALT after N consecutive failures
        self._oq_full_consecutive: int = 0
        self._oq_full_halt_threshold: int = int(os.getenv("HFT_ORDER_QUEUE_FULL_HALT_THRESHOLD", "3"))
        self._seen_new_ledger = RefusalReleaseLedger()
        self._admission: Any | None = None
        self._greeks_provider = greeks_provider
        self._greeks_validator: Any | None = None
        self._configure_greeks(self.config)
        self.log_effective_thresholds("boot")

    def _configure_greeks(self, config: dict[str, Any]) -> None:
        enabled = bool(config.get("greeks_limits", {}).get("enabled", False))
        if self._greeks_provider is not None or enabled:
            try:
                from hft_platform.risk.greeks_limit_validator import GreeksLimitValidator

                self._greeks_validator = GreeksLimitValidator(config, self._greeks_provider)
            except ImportError:
                if enabled:
                    raise
                self._greeks_validator = None
                logger.warning("greeks_limit_validator_unavailable")
        else:
            self._greeks_validator = None

    # Per-strategy keys a validator reads; anything else under ``strategies``
    # belongs to the strategy itself, not to the gate.
    _STRATEGY_RISK_KEYS: tuple[str, ...] = ("max_position_lots", "max_position", "max_notional", "symbol_limits")

    def effective_thresholds(self) -> dict[str, Any]:
        """Every limit the gate enforces right now, in operator units.

        Read back from the validators and StormGuard after their own defaults
        and env overrides are applied, not from the YAML: a missing key shows up
        as the default the code fell back to. Thresholds used to come from
        code defaults, env and YAML with nothing saying which won, which is how
        an order-RTT breaker ran on stale numbers and a loop-lag default sat
        1000x away from compose.
        """
        out: dict[str, Any] = {"config_path": str(self.config_path)}
        for v in self.validators:
            if isinstance(v, MaxNotionalValidator):
                out["max_notional_ntd"] = v._default_max_notional_raw
            elif isinstance(v, PerSymbolNotionalValidator):
                out["per_symbol_max_notional_ntd"] = v._default_per_symbol_max_notional_raw
            elif isinstance(v, PositionLimitValidator):
                out["max_position_lots"] = v._default_max_position_lots
            elif isinstance(v, PriceBandValidator):
                out["price_caps"] = {k: val for k, val in v.defaults.items() if str(k).startswith("max_price_cap")}
            elif isinstance(v, DailyLossLimitValidator):
                # 1 NTD == price_scale accumulator units (see DailyLossLimitValidator).
                scale = int((v.config.get("intraday_pnl") or {}).get("price_scale", 10_000)) or 10_000
                out["daily_loss"] = {
                    "intraday_pnl_enabled": v._intraday_pnl_enabled,
                    "soft_limit_ntd": v._soft_limit_threshold_scaled // scale,
                    "hard_limit_ntd": v._hard_limit_threshold_scaled // scale,
                    "soft_recovery_ntd": v._soft_recovery_threshold_scaled // scale,
                    "soft_limit_cooldown_s": v._soft_limit_cooldown_ns // 1_000_000_000,
                    "position_loss_limit_ntd": v._position_loss_limit_scaled // scale,
                    "fallback_max_daily_loss_ntd": v._default_max_daily_loss // scale,
                }
        strategies = self.config.get("strategies", {}) or {}
        out["strategies"] = {
            str(sid): {k: cfg[k] for k in self._STRATEGY_RISK_KEYS if k in cfg}
            for sid, cfg in strategies.items()
            if isinstance(cfg, dict) and any(k in cfg for k in self._STRATEGY_RISK_KEYS)
        }
        for block in ("loss_exit", "expiry_guard"):
            out[block] = self.config.get(block)
        thresholds = getattr(self.storm_guard, "thresholds", None)
        if thresholds is not None and dataclasses.is_dataclass(thresholds):
            out["stormguard"] = dataclasses.asdict(thresholds)
        out["fast_gate"] = self._fast_gate is not None
        return out

    def log_effective_thresholds(self, trigger: str) -> None:
        """One ``risk_thresholds_effective`` line at boot and on every reload."""
        try:
            logger.info("risk_thresholds_effective", trigger=trigger, **self.effective_thresholds())
        except Exception as exc:  # noqa: BLE001 - a report must never break engine init
            logger.warning("risk_thresholds_effective_failed", trigger=trigger, error=str(exc))

    def _fast_path_exempt(self, intent: Any) -> bool:
        """True for an intent that bypasses FastGate.

        CANCEL, FORCE_FLAT, and orders that shrink the strategy's net position
        without crossing flat: the exits the Python validators exempt.
        """
        intent_type = int(getattr(intent, "intent_type", IntentType.NEW))
        if intent_type in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT)):
            return True
        qty = int(getattr(intent, "qty", 0) or 0)
        symbol = str(getattr(intent, "symbol", "") or "")
        if qty <= 0 or not symbol:
            return False
        try:
            net = self._current_strategy_symbol_net_position(symbol, str(getattr(intent, "strategy_id", "")))
            return _reduces_with_pending(net, intent, self._pending_provider)
        except Exception:  # noqa: BLE001 — unknown position: not provably reducing
            return False

    def _current_strategy_symbol_net_position(self, symbol: str, strategy_id: str) -> int:
        provider = self._position_provider
        if provider is None:
            raise RuntimeError("position provider unavailable")
        if callable(provider):
            return _checked_position_qty(provider(symbol, strategy_id))

        recovery = getattr(provider, "_recovery_positions", _NO_RECOVERY_MAP)
        lock = getattr(provider, "_fill_lock", None)
        if recovery is not _NO_RECOVERY_MAP:
            if not isinstance(recovery, dict):
                raise RuntimeError("recovery positions unavailable")

            if lock is None or not lock.acquire(blocking=False):
                raise RuntimeError("position snapshot unavailable")
            try:
                net_qty = 0
                for pos in provider.positions.values():
                    pos_symbol = pos.symbol
                    if not isinstance(pos_symbol, str) or not pos_symbol:
                        raise ValueError("position has invalid symbol")
                    if pos_symbol != symbol:
                        continue
                    owner = pos.strategy_id
                    if not isinstance(owner, str) or not owner:
                        raise ValueError("position has invalid strategy")
                    if owner == strategy_id:
                        net_qty += _checked_position_qty(pos.net_qty)
                for entry in recovery.values():
                    if not isinstance(entry, dict):
                        raise ValueError("invalid recovery position")
                    entry_symbol = entry.get("symbol")
                    if not isinstance(entry_symbol, str) or not entry_symbol:
                        raise ValueError("recovery position has no symbol")
                    if entry_symbol != symbol:
                        continue
                    owner = entry.get("strategy_id")
                    if not isinstance(owner, str) or not owner:
                        raise ValueError("recovery position has invalid strategy")
                    if owner == strategy_id:
                        net_qty += _checked_position_qty(entry["net_qty"])
                return net_qty
            finally:
                lock.release()

        positions = provider.positions
        net_qty = 0
        for pos in positions.values():
            pos_symbol = pos.symbol
            if not isinstance(pos_symbol, str) or not pos_symbol:
                raise ValueError("position has invalid symbol")
            if pos_symbol != symbol:
                continue
            owner = pos.strategy_id
            if not isinstance(owner, str) or not owner:
                raise ValueError("position has invalid strategy")
            if owner != strategy_id:
                continue
            net_qty += _checked_position_qty(pos.net_qty)
        return net_qty

    @staticmethod
    def _bool_env(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    @classmethod
    def _parse_sample_every(cls, name: str, default: int = 1) -> int:
        try:
            return max(1, int(os.getenv(name, str(default))))
        except ValueError:
            return max(1, int(default))

    def _init_fast_gate(self) -> Any | None:
        if not self._bool_env(os.getenv("HFT_RISK_FAST_GATE", "0"), default=False):
            return None

        from hft_platform.risk.fast_gate import FastGate

        defaults = self.config.get("global_defaults", {})
        risk_cfg = self.config.get("risk", {})
        try:
            scale = int(os.getenv("HFT_RISK_FAST_GATE_PRICE_SCALE", "10000"))
        except ValueError:
            scale = 10_000
        max_price_cap = float(defaults.get("max_price_cap", 5000.0))  # precision-config
        all_caps = [max_price_cap]
        for key in ("max_price_cap_futures", "max_price_cap_options"):
            val = defaults.get(key)
            if val is not None:
                all_caps.append(float(val))
        coarse_cap = max(all_caps)
        max_price_scaled = int(coarse_cap * max(1, scale))
        max_qty = int(
            os.getenv(
                "HFT_RISK_FAST_GATE_MAX_QTY",
                str(risk_cfg.get("max_order_size", defaults.get("max_qty", 1_000_000))),
            )
        )
        create_shm = self._bool_env(os.getenv("HFT_RISK_FAST_GATE_CREATE_SHM", "0"), default=False)
        gate = FastGate(max_price=max_price_scaled, max_qty=max_qty, create_shm=create_shm, price_scale=scale)
        logger.info(
            "FastGate enabled",
            max_price_scaled=max_price_scaled,
            max_qty=max_qty,
            create_shm=create_shm,
        )
        return gate

    def load_config(self) -> None:
        with open(self.config_path, "r") as f:
            self.config = yaml.safe_load(f)

    def _apply_stormguard_config(self) -> None:
        sg = self.storm_guard
        reload_thresholds = getattr(sg, "reload_thresholds", None)
        has_thresholds = getattr(sg, "config_has_thresholds", None)
        if reload_thresholds is None or has_thresholds is None:
            return

        if has_thresholds(self.config):
            reload_thresholds(self.config)

    def add_config_state_sink(self, sink: Callable[[bool], None]) -> Callable[[], None]:
        with self._config_state_lock:
            self._config_state_subscribers += (sink,)
            sink(self._config_reload_failed)

        def remove() -> None:
            with self._config_state_lock:
                self._config_state_subscribers = tuple(s for s in self._config_state_subscribers if s is not sink)

        return remove

    def set_config_state_sink(self, sink: Callable[[bool], None] | None) -> None:
        """Mirror the config-reload state into an external control word, synchronously.

        The sink is called with True the moment a reload begins (every intent
        except CANCEL / FORCE_FLAT is then rejected with RISK_CONFIG_RELOAD_FAILED),
        with False when the reload finished and was not superseded, and once here
        with the current state. It runs under ``_config_state_lock``, so it must
        not block or take locks; a sink that raises is logged and never aborts the
        reload, and the reader's next periodic mirror covers the missed call.
        """
        with self._config_state_lock:
            self._config_state_sink = sink
            self._notify_config_state(self._config_reload_failed)

    def _notify_config_state(self, inconsistent: bool) -> None:
        for subscriber in self._config_state_subscribers:
            try:
                subscriber(inconsistent)
            except Exception:
                logger.exception("risk_config_state_subscriber_failed")
        sink = self._config_state_sink
        if sink is None:
            return
        try:
            sink(inconsistent)
        except Exception as exc:
            logger.error("risk_config_state_sink_failed", inconsistent=inconsistent, error=repr(exc))

    def _begin_config_reload(self) -> int | None:
        with self._config_state_lock:
            acquired = self._config_reload_lock.acquire(blocking=False)
            self._config_reload_failed = True
            self._config_generation += 1
            self._notify_config_state(True)
            return self._config_generation if acquired else None

    def _finish_config_reload(self, generation: int) -> bool:
        with self._config_state_lock:
            if self._config_generation == generation:
                self._config_reload_failed = False
                self._notify_config_state(False)
                return True
            return False

    def reload_config(self) -> None:
        """Re-read strategy_limits.yaml and update validators with new thresholds."""
        generation = self._begin_config_reload()
        if generation is None:
            logger.warning("risk_config_reload_already_running")
            return
        try:
            old_config = self.config
            self.load_config()
            new_config = self.config

            # Log diff of key settings
            old_defaults = old_config.get("global_defaults", {})
            new_defaults = new_config.get("global_defaults", {})
            changed: dict[str, dict[str, Any]] = {}
            for key in set(old_defaults) | set(new_defaults):
                if old_defaults.get(key) != new_defaults.get(key):
                    changed[key] = {"old": old_defaults.get(key), "new": new_defaults.get(key)}

            self._apply_config_reload(new_config)

            # Reload StormGuard thresholds
            if hasattr(self.storm_guard, "reload_thresholds"):
                self.storm_guard.reload_thresholds(new_config)
            self.log_effective_thresholds("sighup")
            if not self._finish_config_reload(generation):
                logger.warning("risk_config_reload_superseded_retry_required")
                return

            logger.info(
                "Risk config reloaded via SIGHUP",
                changed_keys=list(changed.keys()),
                changes=changed,
            )
        except Exception as exc:
            logger.error("Risk config reload failed", error=str(exc))
        finally:
            self._config_reload_lock.release()

    def on_config_reload(self, new_config: dict[str, Any]) -> None:
        """Callback invoked by ConfigWatcher when strategy_limits.yaml changes.

        Updates internal config and clears all validator caches so that
        subsequent checks pick up the new limits.
        """
        generation = self._begin_config_reload()
        if generation is None:
            raise RuntimeError("risk config reload already running")
        try:
            snapshot = copy.deepcopy(new_config)
            self._apply_config_reload(snapshot)
            if hasattr(self.storm_guard, "reload_thresholds"):
                self.storm_guard.reload_thresholds(snapshot)
            if not self._finish_config_reload(generation):
                logger.warning("risk_config_reload_superseded_retry_required")
        finally:
            self._config_reload_lock.release()

    def _apply_config_reload(self, new_config: dict[str, Any]) -> None:
        self.config = new_config
        self._configure_greeks(new_config)
        for v in self.validators:
            # Delegate to the validator, which rebinds config, clears caches AND
            # re-derives the scalars it snapshotted in __init__. This loop used
            # to do only the first two, so raising `max_price_cap` or
            # tightening `intraday_pnl.hard_limit_ntd` over SIGHUP changed
            # nothing while still logging a successful reload — the caches were
            # simply re-populated from the stale `_*_raw` values. StormGuard
            # already had a proper `reload_thresholds`; the validators did not.
            reload_fn = getattr(v, "reload", None)
            if callable(reload_fn):
                reload_fn(new_config)
                continue
            for attr in list(vars(v)):
                if "cache" in attr.lower():
                    obj = getattr(v, attr, None)
                    if isinstance(obj, dict):
                        obj.clear()
            v.config = new_config
            v.defaults = new_config.get("global_defaults", {})
            v.strat_configs = new_config.get("strategies", {})
        logger.info("RiskEngine config reloaded", strategies=list(new_config.get("strategies", {}).keys()))

    async def run(self) -> None:
        self.running = True
        logger.info("RiskEngine started")

        while self.running:
            intent_dequeued = False
            first_sight = True
            try:
                intent: OrderIntent = await self.intent_queue.get()
                intent_dequeued = True
                first_sight = self._first_sight(intent)
                if self._tracing():
                    self._emit_trace("order_intent", intent, {"intent_id": getattr(intent, "intent_id", 0)})

                # TTL expiry check — reject stale intents before evaluation
                if intent.ttl_ns > 0 and intent.timestamp_ns > 0:
                    age_ns = timebase.now_ns() - intent.timestamp_ns
                    if age_ns > intent.ttl_ns:
                        logger.warning(
                            "risk_intent_ttl_expired",
                            intent_id=intent.intent_id,
                            strategy_id=intent.strategy_id,
                            symbol=intent.symbol,
                            age_ms=age_ns / 1_000_000,
                            ttl_ms=intent.ttl_ns / 1_000_000,
                        )
                        self._emit_reject_metric(intent.strategy_id, "TTL_EXPIRED")
                        self._emit_trace("risk_reject", intent, {"stage": "ttl", "reason": "TTL_EXPIRED"})
                        if self._rejection_sink is not None and self._may_send_feedback(
                            intent, first_sight, "TTL_EXPIRED"
                        ):
                            try:
                                self._rejection_sink.put_nowait(
                                    RiskFeedback(
                                        intent_id=intent.intent_id,
                                        strategy_id=intent.strategy_id,
                                        symbol=intent.symbol,
                                        reason_code="TTL_EXPIRED",
                                        timestamp_ns=timebase.now_ns(),
                                        side=_feedback_side(intent),
                                    )
                                )
                            except asyncio.QueueFull:
                                self.metrics.rejection_sink_overflow_total.inc()
                        self.intent_queue.task_done()
                        intent_dequeued = False
                        continue

                start_ns = time.perf_counter_ns()
                decision = self.evaluate(intent)
                duration = time.perf_counter_ns() - start_ns
                if self.latency:
                    self.latency.record(
                        "risk",
                        duration,
                        trace_id=intent.trace_id,
                        symbol=intent.symbol,
                        strategy_id=intent.strategy_id,
                    )

                if decision.approved:
                    cmd = self.create_command(decision.intent)
                    # A reducing (cover) order is a safety order. StormGuard
                    # already approves them in HALT -- ``_validate_locked``
                    # returns ``(True, "HALT_REDUCE_ONLY")`` -- and every
                    # validator returns ``REDUCE_ONLY_BYPASS``; this gate then
                    # rejected them anyway, because it only counted
                    # CANCEL/FORCE_FLAT/halt-exempt. Nothing is halt-exempt in
                    # any shipped config, so a strategy holding a position
                    # during HALT could not unwind it. That is the deadlock the
                    # comment on ``set_position_provider`` says the wiring was
                    # added to prevent; the layer above StormGuard reimposed it.
                    _is_safety_order = (
                        cmd.intent.intent_type
                        in (
                            IntentType.CANCEL,
                            IntentType.FORCE_FLAT,
                        )
                        or self._is_halt_exempt(intent.strategy_id)
                        or self._cmd_reduces_position(cmd)
                    )
                    if self.storm_guard.state == StormGuardState.HALT and not _is_safety_order:
                        logger.warning(
                            "risk_engine_blocked_by_halt",
                            cmd_id=cmd.cmd_id,
                            strategy_id=intent.strategy_id,
                            symbol=intent.symbol,
                        )
                        try:
                            self.metrics.risk_halt_blocked_total.inc()
                        except Exception:
                            pass
                        self._emit_reject_metric(intent.strategy_id, "HALT_BLOCKED_POST_APPROVE")
                        self._emit_trace(
                            "risk_reject", intent, {"stage": "post_approve", "reason": "HALT_BLOCKED_POST_APPROVE"}
                        )
                        if self._rejection_sink is not None and self._may_send_feedback(
                            intent, first_sight, "HALT_BLOCKED_POST_APPROVE"
                        ):
                            try:
                                self._rejection_sink.put_nowait(
                                    RiskFeedback(
                                        intent_id=getattr(intent, "intent_id", 0),
                                        strategy_id=getattr(intent, "strategy_id", ""),
                                        symbol=getattr(intent, "symbol", ""),
                                        reason_code="HALT_BLOCKED_POST_APPROVE",
                                        timestamp_ns=timebase.now_ns(),
                                        side=_feedback_side(intent),
                                    )
                                )
                            except asyncio.QueueFull:
                                self.metrics.rejection_sink_overflow_total.inc()
                    elif self._admit_command(cmd, intent, first_sight):
                        try:
                            self.order_queue.put_nowait(cmd)
                            self._oq_full_consecutive = 0
                        except asyncio.QueueFull:
                            logger.error(
                                "order_queue_full_in_risk",
                                cmd_id=cmd.cmd_id,
                                strategy_id=cmd.intent.strategy_id,
                                symbol=cmd.intent.symbol,
                            )
                            self.metrics.order_queue_full_total.inc()
                            # Evict oldest BEFORE append so we can send rejection
                            # (maxlen auto-evict is silent — we need the callback).
                            if len(self._order_dlq) >= self._ORDER_DLQ_MAX:
                                evicted_cmd, _ = self._order_dlq.popleft()
                                self._send_dlq_rejection(evicted_cmd, "dlq_overflow_evicted")
                                self.metrics.risk_dlq_overflow_total.inc()
                            self._order_dlq.append((cmd, time.monotonic_ns()))
                            self._oq_full_consecutive += 1
                            if self._oq_full_consecutive >= self._oq_full_halt_threshold:
                                self.storm_guard.trigger_halt("order_queue_full_persistent")
                            else:
                                self.storm_guard.trigger_storm("order_queue_full")
                else:
                    logger.warning("Order Rejected by Risk", sid=intent.strategy_id, reason=decision.reason_code)
                    self._emit_reject_metric(intent.strategy_id, decision.reason_code)
                    # In real system: Feedback to strategy via side channel
                    if self._rejection_sink is not None and self._may_send_feedback(
                        intent, first_sight, decision.reason_code
                    ):
                        try:
                            self._rejection_sink.put_nowait(
                                RiskFeedback(
                                    intent_id=getattr(intent, "intent_id", 0),
                                    strategy_id=getattr(intent, "strategy_id", ""),
                                    symbol=getattr(intent, "symbol", ""),
                                    reason_code=decision.reason_code,
                                    timestamp_ns=timebase.now_ns(),
                                    side=_feedback_side(intent),
                                )
                            )
                        except asyncio.QueueFull:
                            self.metrics.rejection_sink_overflow_total.inc()

                self.intent_queue.task_done()
                intent_dequeued = False

                # Periodic DLQ drain
                self._dlq_drain_counter += 1
                if self._dlq_drain_counter >= self._dlq_drain_interval:
                    self._dlq_drain_counter = 0
                    self._drain_order_dlq()
            except asyncio.CancelledError:
                if intent_dequeued:
                    self.intent_queue.task_done()
                logger.info("RiskEngine stopped")
                break
            except Exception as e:  # noqa: BLE001 — wraps external risk validators
                logger.exception("RiskEngine error", error=str(e), error_type=type(e).__name__)
                try:
                    self.metrics.risk_engine_error_total.labels(error_type=_cap_error_type(e)).inc()
                except Exception:  # noqa: BLE001 — metric failure must not mask original error
                    pass
                if self._rejection_sink is not None and self._may_send_feedback(
                    intent, first_sight, "risk_engine_error"
                ):
                    try:
                        self._rejection_sink.put_nowait(
                            RiskFeedback(
                                intent_id=getattr(intent, "intent_id", 0),
                                strategy_id=getattr(intent, "strategy_id", ""),
                                symbol=getattr(intent, "symbol", ""),
                                reason_code="risk_engine_error",
                                timestamp_ns=timebase.now_ns(),
                                side=_feedback_side(intent),
                            )
                        )
                    except asyncio.QueueFull:
                        try:
                            self.metrics.rejection_sink_overflow_total.inc()
                        except Exception:
                            pass
                if intent_dequeued:
                    self.intent_queue.task_done()

    def _first_sight(self, intent: OrderIntent) -> bool:
        """False for a NEW this engine already handled, True for anything else.

        A strategy increments its pending counter once per NEW and
        ``on_risk_feedback`` decrements on the feedback alone. A repeat of a NEW
        already approved (a live order) or already fed back must therefore get no
        rejection feedback: it would free the original order's slot, or release
        the same slot twice. Only a NEW ever took a slot, so other intent types
        always count as first sight.
        """
        if getattr(intent, "intent_type", None) != IntentType.NEW:
            return True
        ledger = getattr(self, "_seen_new_ledger", None)
        if ledger is None:
            ledger = RefusalReleaseLedger()
            self._seen_new_ledger = ledger
        return ledger.claim(intent.strategy_id, intent.intent_id, getattr(intent, "idempotency_key", ""))

    def _may_send_feedback(self, intent: OrderIntent, first_sight: bool, reason: str) -> bool:
        """True when a rejection of ``intent`` may be fed back to the strategy."""
        if self._rejection_sink is None:
            return False
        if first_sight:
            return True
        logger.warning(
            "risk_rejection_of_repeat_not_fed_back",
            intent_id=getattr(intent, "intent_id", 0),
            strategy_id=getattr(intent, "strategy_id", ""),
            symbol=getattr(intent, "symbol", ""),
            reason=reason,
        )
        return False

    def _revalidate_for_dlq(self, cmd: OrderCommand) -> bool:
        """Full risk re-validation for DLQ replay.

        Returns True if the command is still safe to replay, False if it should
        be dropped. Use the complete current decision, including the reload
        latch, fast gate, StormGuard and optional Greeks gate.
        """
        intent = cmd.intent
        # Cancel / force-flat orders are always safe to replay.
        if intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return True

        decision = self.evaluate(intent)
        if decision.approved:
            admission = getattr(self, "_admission", None)
            if admission is None:
                return True
            admitted, reason = admission.revalidate(cmd)
            if admitted:
                return True
            decision = RiskDecision(approved=False, intent=intent, reason_code=reason)
        logger.warning(
            "risk_dlq_revalidation_rejected",
            cmd_id=cmd.cmd_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            reason=decision.reason_code,
        )
        self.metrics.risk_dlq_revalidation_rejected_total.inc()
        return False

    def _send_dlq_rejection(self, cmd: OrderCommand, reason: str) -> None:
        """Send RiskFeedback for a DLQ entry that will not be retried.

        Sets ``was_approved=True`` so the strategy can distinguish
        "risk-approved but never dispatched" from "risk-rejected".
        With pending admission enforced, the command's reservation is released
        first: every caller passes a command that will never be sent.
        """
        self._emit_trace("risk_reject", cmd.intent, {"stage": "order_dlq", "reason": reason})
        admission = getattr(self, "_admission", None)
        if admission is not None:
            admission.release(cmd)
        if self._rejection_sink is None:
            logger.error(
                "dlq_rejection_no_sink",
                strategy_id=getattr(cmd.intent, "strategy_id", ""),
                symbol=getattr(cmd.intent, "symbol", ""),
                reason=reason,
                cmd_id=cmd.cmd_id,
            )
            return
        intent = cmd.intent
        try:
            self._rejection_sink.put_nowait(
                RiskFeedback(
                    intent_id=getattr(intent, "intent_id", 0),
                    strategy_id=getattr(intent, "strategy_id", ""),
                    symbol=getattr(intent, "symbol", ""),
                    reason_code=reason,
                    timestamp_ns=timebase.now_ns(),
                    side=_feedback_side(intent),
                    was_approved=True,
                )
            )
        except asyncio.QueueFull:
            self.metrics.rejection_sink_overflow_total.inc()
            logger.error(
                "dlq_rejection_feedback_lost",
                strategy_id=getattr(intent, "strategy_id", ""),
                symbol=getattr(intent, "symbol", ""),
                reason=reason,
                cmd_id=cmd.cmd_id,
            )

    def _cmd_reduces_position(self, cmd: OrderCommand) -> bool:
        """Bug 25 helper: True iff replaying this DLQ command strictly reduces
        ``|net_position|`` without crossing flat. Used to preserve cover orders
        through HALT/STORM clears so a stuck short/long can still unwind.

        Returns False conservatively when no position_provider is available.
        """
        intent = cmd.intent
        if self._position_provider is None:
            return False
        try:
            # Through the wrapper, NOT the raw slot. bootstrap.py wires
            # ``position_provider=position_store`` -- a PositionStore INSTANCE,
            # which has __slots__ and no __call__ -- so calling the slot
            # directly raised TypeError on every single invocation, the bare
            # except swallowed it, and this returned False for every command.
            # _drain_order_dlq then classified every queued cover as an opener
            # and evicted it the moment StormGuard escalated: exactly the
            # stuck-position deadlock the Bug 21/25 wiring exists to prevent.
            # ``_current_strategy_symbol_net_position`` handles both the
            # callable and the object shape, and is what StormGuard,
            # GatewayPolicy and every validator already use.
            current = int(self._current_strategy_symbol_net_position(intent.symbol, intent.strategy_id))
            return _reduces_with_pending(current, intent, self._pending_provider)
        except Exception:
            logger.warning(
                "cmd_reduces_position_provider_failed",
                symbol=getattr(intent, "symbol", ""),
                strategy_id=getattr(intent, "strategy_id", ""),
                exc_info=True,
            )
            return False

    def _drain_order_dlq(self) -> None:
        """Drain stale-filtered DLQ entries back into order_queue.

        Bug 25 (2026-04-17): during HALT/STORM, preserve reducing (cover) orders
        so a stuck position can still unwind. Opening orders are still cleared.
        Downstream OrderAdapter (Bug 24) allows reducing orders through HALT.
        """
        if not self._order_dlq:
            return
        # During HALT or STORM, clear OPENING orders but keep REDUCING covers —
        # reducing intents are allowed through HALT by StormGuard/adapter (Bug 21/24).
        if self.storm_guard.state >= StormGuardState.STORM:
            sg_label = "halt" if self.storm_guard.state == StormGuardState.HALT else "storm"
            kept: list[tuple[OrderCommand, int]] = []
            cleared = 0
            # P1-7: snapshot before iteration so any re-entrant mutation of
            # ``self._order_dlq`` triggered by ``_send_dlq_rejection``
            # (rejection sink callbacks may, in principle, re-enqueue) cannot
            # raise "deque mutated during iteration" or skip entries.
            snapshot = list(self._order_dlq)
            for cmd, ts in snapshot:
                if self._cmd_reduces_position(cmd):
                    kept.append((cmd, ts))
                else:
                    self._send_dlq_rejection(cmd, f"dlq_{sg_label}_cleared")
                    cleared += 1
            self._order_dlq.clear()
            for item in kept:
                self._order_dlq.append(item)
            if cleared > 0:
                logger.warning(
                    "risk_dlq_cleared_during_escalation",
                    cleared=cleared,
                    preserved_covers=len(kept),
                    sg_state=sg_label,
                )
                self.metrics.risk_dlq_expired_total.inc(cleared)
            if not kept:
                return
            # Fall through and drain the preserved covers normally.
        now_ns = time.monotonic_ns()
        ttl_ns = self._dlq_ttl_ns
        drained = 0
        expired = 0
        while self._order_dlq:
            cmd, enqueued_ns = self._order_dlq[0]
            # Re-check escalated state during drain (TOCTOU defense-in-depth).
            # Bug 25: preserve reducing covers; only clear opening orders.
            # Covers that survive the check fall through to normal drain below.
            if self.storm_guard.state >= StormGuardState.STORM and not self._cmd_reduces_position(cmd):
                kept_mid: list[tuple[OrderCommand, int]] = []
                cleared_mid = 0
                # P1-7: snapshot the DLQ before the rebuild loop so any
                # re-entrant append from ``_send_dlq_rejection`` (or a callback
                # it triggers) cannot perturb iteration. Mid-loop appends
                # remain invisible to this pass — they will be processed on
                # the next ``_drain_order_dlq`` invocation.
                snapshot_mid = list(self._order_dlq)
                for c, ts in snapshot_mid:
                    if self._cmd_reduces_position(c):
                        kept_mid.append((c, ts))
                    else:
                        self._send_dlq_rejection(c, "dlq_storm_cleared")
                        cleared_mid += 1
                self._order_dlq.clear()
                for item in kept_mid:
                    self._order_dlq.append(item)
                if cleared_mid > 0:
                    logger.warning(
                        "risk_dlq_cleared_during_escalation_mid_drain",
                        cleared=cleared_mid,
                        preserved_covers=len(kept_mid),
                    )
                    self.metrics.risk_dlq_expired_total.inc(cleared_mid)
                if not kept_mid:
                    break
                # Reducing covers remain in queue; fall through to normal drain.
                continue
            # Expire stale entries (DLQ TTL)
            if now_ns - enqueued_ns > ttl_ns:
                self._order_dlq.popleft()
                self._send_dlq_rejection(cmd, "dlq_ttl_expired")
                expired += 1
                continue
            # Expire commands whose execution deadline has passed
            if cmd.deadline_ns > 0 and now_ns > cmd.deadline_ns:
                self._order_dlq.popleft()
                self._send_dlq_rejection(cmd, "dlq_deadline_expired")
                expired += 1
                continue
            # Re-validate position limit before replaying
            if not self._revalidate_for_dlq(cmd):
                self._order_dlq.popleft()
                self._send_dlq_rejection(cmd, "dlq_revalidation_failed")
                expired += 1
                continue
            # Try to push back to order_queue
            try:
                self.order_queue.put_nowait(cmd)
                self._order_dlq.popleft()
                drained += 1
            except asyncio.QueueFull:
                break  # Queue still full — stop draining
        if expired > 0:
            logger.warning(
                "risk_dlq_entries_expired",
                expired=expired,
                remaining=len(self._order_dlq),
            )
            self.metrics.risk_dlq_expired_total.inc(expired)
        if drained > 0:
            self.metrics.risk_dlq_drained_total.inc(drained)

    def evaluate(self, intent: Any) -> RiskDecision:  # noqa: C901
        if self._tracing():
            self._emit_trace("risk_check", intent, {"intent_type": getattr(intent, "intent_type", None)})
        config_generation = self._config_generation
        price = getattr(intent, "price", None)
        if price is not None and (isinstance(price, bool) or not isinstance(price, int)):
            self._emit_trace("risk_reject", intent, {"stage": "type_check", "reason": "FLOAT_PRICE"})
            return self._reject(intent, "FLOAT_PRICE")

        intent_type = getattr(intent, "intent_type", None)
        if (
            isinstance(intent_type, bool)
            or not (isinstance(intent_type, int) or isinstance(intent_type, Integral))
            or intent_type not in _VALID_INTENT_TYPES
        ):
            self._emit_trace("risk_reject", intent, {"stage": "type_check", "reason": "INVALID_INTENT_TYPE"})
            return self._reject(intent, "INVALID_INTENT_TYPE")
        if price is None and intent_type != IntentType.CANCEL:
            self._emit_trace("risk_reject", intent, {"stage": "type_check", "reason": "INVALID_PRICE_TYPE"})
            return self._reject(intent, "INVALID_PRICE_TYPE")
        if self._config_reload_failed and intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            self._emit_trace("risk_reject", intent, {"stage": "config", "reason": "RISK_CONFIG_RELOAD_FAILED"})
            return self._reject(intent, "RISK_CONFIG_RELOAD_FAILED")
        qty = getattr(intent, "qty", None)
        if intent_type != IntentType.CANCEL and (
            isinstance(qty, bool) or not (isinstance(qty, int) or isinstance(qty, Integral))
        ):
            self._emit_trace("risk_reject", intent, {"stage": "type_check", "reason": "INVALID_QTY_TYPE"})
            return self._reject(intent, "INVALID_QTY_TYPE")
        side = getattr(intent, "side", None)
        if intent_type != IntentType.CANCEL and (
            isinstance(side, bool)
            or not (isinstance(side, int) or isinstance(side, Integral))
            or side not in _VALID_SIDES
        ):
            self._emit_trace("risk_reject", intent, {"stage": "type_check", "reason": "INVALID_SIDE"})
            return self._reject(intent, "INVALID_SIDE")
        # Exit exemptions are applied before consulting FastGate.
        fast_path_exempt = self._fast_gate is not None and self._fast_path_exempt(intent)
        if self._fast_gate is not None and not fast_path_exempt:
            try:
                if int(getattr(intent, "intent_type", IntentType.NEW)) != int(IntentType.CANCEL):
                    ok, code = self._fast_gate.check(int(getattr(intent, "price", 0)), int(getattr(intent, "qty", 0)))
                    if not ok:
                        reason = self._fast_gate_reason_map.get(int(code), "FASTGATE_REJECT")
                        self._emit_trace("risk_reject", intent, {"stage": "fast_gate", "reason": reason})
                        return self._reject(intent, reason)
            except (OSError, RuntimeError) as exc:
                # FastGate failure must fail-closed: reject order when risk gate errors.
                logger.error("FastGate check error — rejecting order (fail-closed)", error=str(exc))
                self._emit_trace("risk_reject", intent, {"stage": "fast_gate", "reason": "FASTGATE_ERROR"})
                return self._reject(intent, "FASTGATE_ERROR")
        # 1. StormGuard Check
        ok, reason = self.storm_guard.validate(intent)
        if not ok:
            self._emit_trace("risk_reject", intent, {"stage": "storm_guard", "reason": reason})
            return self._reject(intent, reason)

        if (
            reason in ("HALT_REDUCE_ONLY", "STORM_REDUCE_ONLY")
            and isinstance(qty, Integral)
            and int(qty) > 0
            and not self._fast_path_exempt(intent)
        ):
            reason = "STORMGUARD_REDUCE_UNVERIFIED"
            self._emit_trace("risk_reject", intent, {"stage": "storm_guard", "reason": reason})
            return self._reject(intent, reason)

        # 2. Hard validators
        for v in self.validators:
            ok, reason = v.check(intent)
            if not ok:
                self._emit_trace(
                    "risk_reject",
                    intent,
                    {"stage": "validator", "reason": reason, "validator": type(v).__name__},
                )
                self._check_daily_loss_halt()
                return self._reject(intent, reason)

        # Check if DailyLossLimitValidator triggered HALT after the validator loop
        self._check_daily_loss_halt()

        if self._greeks_validator is not None and intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            ok, reason = self._greeks_validator.check(intent)
            if not ok:
                self._emit_trace("risk_reject", intent, {"stage": "greeks_limit", "reason": reason})
                return self._reject(intent, reason)

        if intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT) and (
            self._config_reload_failed or config_generation != self._config_generation
        ):
            self._emit_trace("risk_reject", intent, {"stage": "config", "reason": "RISK_CONFIG_CHANGED"})
            return self._reject(intent, "RISK_CONFIG_CHANGED")

        self._emit_trace("risk_approve", intent, {"stage": "evaluate"})
        decision = RiskDecision(True, intent)
        self._audit_risk_decision(intent, decision)
        return decision

    def evaluate_typed_frame(self, frame: Any, *, intent_view: Any | None = None) -> RiskDecision:
        """Risk evaluation on a typed intent frame using a lightweight view object."""
        if intent_view is None:
            intent_view = self.typed_frame_view(frame)
        return self.evaluate(intent_view)  # validators only require attribute access

    def typed_frame_view(self, frame: Any) -> Any:
        try:
            from hft_platform.gateway.channel import typed_frame_to_view

            return typed_frame_to_view(frame)
        except (KeyError, TypeError, ValueError) as exc:
            # Fallback: materialize full OrderIntent if frame is malformed/unsupported
            logger.warning("typed_frame_to_view failed, falling back to full materialization", error=str(exc))
            from hft_platform.gateway.channel import typed_frame_to_intent

            return typed_frame_to_intent(frame)

    def create_command_from_typed_frame(self, frame: Any, *, intent_view: Any | None = None) -> OrderCommand:
        from hft_platform.gateway.channel import typed_frame_to_intent, typed_view_to_intent

        if intent_view is not None:
            if isinstance(intent_view, OrderIntent):
                return self.create_command(intent_view)
            try:
                return self.create_command(typed_view_to_intent(intent_view))
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("typed_view_to_intent failed, falling back to frame materialization", error=str(exc))
        return self.create_command(typed_frame_to_intent(frame))

    def create_typed_command_frame_from_typed_frame(self, frame: Any) -> tuple[Any, ...]:
        """Prototype typed command frame for OrderAdapter typed consume path."""
        cmd_id = self._next_cmd_id()
        deadline = time.monotonic_ns() + 500_000_000
        created_ns = timebase.now_ns()
        frame = self._trace_typed_command(frame, cmd_id, deadline, created_ns)
        return (
            "typed_order_cmd_v1",
            int(cmd_id),
            int(deadline),
            int(self.storm_guard.state),
            int(created_ns),
            frame,
        )

    def _trace_typed_command(self, frame: Any, cmd_id: int, deadline: int, created_ns: int) -> Any:
        sampler = self._trace_sampler
        if sampler is None or not getattr(sampler, "enabled", False):
            return frame
        traced = frame
        try:
            if isinstance(frame, (tuple, list)) and len(frame) >= 16 and frame[0] == "typed_intent_v1":
                intent_view = self.typed_frame_view(frame)
                if not intent_view.trace_id:
                    from hft_platform.diagnostics.trace import ensure_trace_id

                    traced = (*frame[:13], ensure_trace_id(intent_view), *frame[14:])
            else:
                from types import SimpleNamespace

                intent_view = SimpleNamespace(trace_id=f"invalid-typed-command:{created_ns}:{cmd_id}")
            self._emit_trace("risk_command", intent_view, {"cmd_id": cmd_id, "deadline_ns": deadline})
        except Exception as exc:
            logger.warning("risk_typed_command_trace_failed", error=str(exc))
        return traced

    @property
    def monotonic_cmd_id(self) -> int:
        """Thread-safe access to command ID counter."""
        lock = self._cmd_id_lock
        if lock is None:
            return self._monotonic_cmd_id
        with lock:
            return self._monotonic_cmd_id

    def _next_cmd_id(self) -> int:
        """Thread-safe increment and return of command ID (unique and increasing per engine)."""
        lock = self._cmd_id_lock
        if lock is None:
            lock = _CMD_ID_FALLBACK_LOCK
        with lock:
            self._monotonic_cmd_id += 1
            return self._monotonic_cmd_id

    def create_command(self, intent: OrderIntent) -> OrderCommand:
        cmd_id = self._next_cmd_id()
        mono_now_ns = time.monotonic_ns()
        default_ttl_ns = 5_000_000_000
        raw_ttl_ns = getattr(intent, "ttl_ns", 0)
        ttl_ns = int(raw_ttl_ns) if isinstance(raw_ttl_ns, int | float) else 0

        if ttl_ns > 0:
            remaining_ttl_ns = ttl_ns
            raw_timestamp_ns = getattr(intent, "timestamp_ns", 0)
            timestamp_ns = int(raw_timestamp_ns) if isinstance(raw_timestamp_ns, int | float) else 0
            if timestamp_ns > 0:
                age_ns = max(0, timebase.now_ns() - timestamp_ns)
                remaining_ttl_ns = max(1, ttl_ns - age_ns)
            deadline = mono_now_ns + remaining_ttl_ns
        else:
            deadline = mono_now_ns + default_ttl_ns

        cmd = OrderCommand(
            cmd_id=cmd_id,
            intent=intent,
            deadline_ns=deadline,
            storm_guard_state=self.storm_guard.state,
            created_ns=timebase.now_ns(),
            decision_price=intent.decision_price,
        )
        self._emit_trace("risk_command", intent, {"cmd_id": int(cmd_id), "deadline_ns": int(deadline)})
        return cmd

    @property
    def admission(self) -> Any | None:
        """The SharedAdmission bound under HFT_PENDING_LEDGER=enforce, else None."""
        return getattr(self, "_admission", None)

    def attach_admission(self, admission: Any | None) -> None:
        """Bind the shared pending-exposure admission (boot only, before run())."""
        self._admission = admission

    def _admit_command(self, cmd: OrderCommand, intent: OrderIntent, first_sight: bool) -> bool:
        """Reserve pending exposure before cmd is queued; True when it may be queued.

        Without an admission (HFT_PENDING_LEDGER=off) this returns True and the
        path is the pre-ledger one. A refusal is booked and fed back like any
        post-approval rejection.
        """
        admission = getattr(self, "_admission", None)
        if admission is None:
            return True
        admitted, reason = admission.admit(cmd)
        if admitted:
            return True
        logger.warning(
            "risk_admission_rejected",
            cmd_id=cmd.cmd_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            reason=reason,
        )
        self._emit_reject_metric(intent.strategy_id, reason)
        self._emit_trace("risk_reject", intent, {"stage": "admission", "reason": reason})
        if self._rejection_sink is not None and self._may_send_feedback(intent, first_sight, reason):
            try:
                self._rejection_sink.put_nowait(
                    RiskFeedback(
                        intent_id=getattr(intent, "intent_id", 0),
                        strategy_id=getattr(intent, "strategy_id", ""),
                        symbol=getattr(intent, "symbol", ""),
                        reason_code=reason,
                        timestamp_ns=timebase.now_ns(),
                        side=_feedback_side(intent),
                    )
                )
            except asyncio.QueueFull:
                self.metrics.rejection_sink_overflow_total.inc()
        return False

    def _is_halt_exempt(self, strategy_id: str) -> bool:
        """Check if a strategy is halt-exempt via StormGuard's public API.

        ``StormGuard.is_halt_exempt`` is the canonical entry point; the prior
        ``getattr(sg, "_halt_exempt_strategies", ...)`` fallback was a
        compatibility relic from before the public method existed and reached
        through the slot wall, defeating future refactors of the storage
        format. Removed 2026-04-27 alongside RC-3.
        """
        sg = self.storm_guard
        if sg is None:
            return False
        return bool(sg.is_halt_exempt(strategy_id))

    def _emit_reject_metric(self, strategy_id: str, reason: str) -> None:
        metrics = self.metrics
        if metrics is None:
            return
        try:
            self._reject_metric_counter = (self._reject_metric_counter + 1) % self._reject_metric_sample_every
            if self._reject_metric_counter != 0:
                return
            owner_id = id(metrics)
            if self._reject_metric_cache_owner_id != owner_id:
                self._reject_metric_cache.clear()
                self._reject_metric_cache_owner_id = owner_id
            # Bounded label: see ``cap_reject_reason``. The full reason is on the
            # rejection log line immediately above the caller.
            key = (str(strategy_id), cap_reject_reason(str(reason)))
            child = self._reject_metric_cache.get(key)
            if child is None:
                child = metrics.risk_reject_total.labels(strategy=key[0], reason=key[1])
                self._reject_metric_cache[key] = child
            child.inc()
        except Exception as exc:
            logger.debug("reject_metric_emit_failed", error=str(exc))

    def _reject(self, intent: Any, reason: str) -> RiskDecision:
        """Create a rejection decision and audit it."""
        decision = RiskDecision(False, intent, reason)
        self._audit_risk_decision(intent, decision)
        return decision

    def _audit_risk_decision(self, intent: Any, decision: RiskDecision) -> None:
        """Trace and audit the one result every evaluation ends with, without blocking."""
        if self._tracing():
            self._emit_trace("risk_decision", intent, {"approved": decision.approved, "reason": decision.reason_code})
        try:
            from hft_platform.recorder.audit import get_audit_writer

            audit = get_audit_writer()
            audit.log_risk_decision(
                {
                    "strategy_id": str(getattr(intent, "strategy_id", "")),
                    "symbol": str(getattr(intent, "symbol", "")),
                    "intent_type": int(getattr(intent, "intent_type", 0)),
                    "price": int(getattr(intent, "price", 0)),
                    "qty": int(getattr(intent, "qty", 0)),
                    "approved": decision.approved,
                    "reason_code": decision.reason_code,
                }
            )
        except Exception as exc:
            logger.debug("audit_risk_decision_failed", error=str(exc))

    def _tracing(self) -> bool:
        """Whether a trace record would be kept, so that a payload is only built when it is."""
        sampler = getattr(self, "_trace_sampler", None)
        return sampler is not None and getattr(sampler, "enabled", True) is True

    def _emit_trace(self, stage: str, intent: Any, payload: dict[str, Any]) -> None:
        sampler = getattr(self, "_trace_sampler", None)
        if sampler is None or not getattr(sampler, "enabled", True):
            return
        try:
            from hft_platform.diagnostics.trace import ensure_trace_id

            # L5: every risk trace is order-bearing (takes intent), so bypass
            # sample_every — incomplete chains break replay/explain.
            sampler.emit_always(
                stage=stage,
                trace_id=ensure_trace_id(intent),
                payload={
                    "strategy_id": getattr(intent, "strategy_id", ""),
                    "symbol": getattr(intent, "symbol", ""),
                    "source_ts_ns": getattr(intent, "source_ts_ns", 0),
                    **payload,
                },
            )
        except Exception as exc:
            logger.debug("trace_emit_failed", error=str(exc))

    def notify_fill_pnl(self, strategy_id: str, pnl_delta: int) -> None:
        """Forward realized PnL delta to the DailyLossLimitValidator."""
        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator):
                v.record_pnl(strategy_id, pnl_delta)
                return

    def daily_loss_boundary_ns(self) -> int:
        """Start of the trading day the daily loss counts; 0 without that validator."""
        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator):
                return max(int(v.export_state()["boundary_ns"]), v._current_boundary_ns())
        return 0

    def update_unrealized_pnl(self, unrealized_scaled: int, *, complete: bool = False) -> None:
        """Forward unrealized PnL to the DailyLossLimitValidator.

        Also re-evaluates daily loss HALT so that the supervisor loop
        can trigger HALT even when no new intents are arriving.

        ``complete`` is ``MtMSnapshot.complete`` -- True only when every
        non-flat position had a mid-price. It defaults to False so that a
        caller which cannot vouch for the valuation can still raise the stop
        but never lift it.
        """
        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator):
                v.update_unrealized(unrealized_scaled, complete=complete)
                break
        self._check_daily_loss_halt()

    def roll_daily_loss_boundary(self) -> None:
        """Tick the daily-loss reset boundary and re-sync StormGuard's hold.

        Called once per supervisor tick, independently of mark-to-market: the
        boundary is a calendar fact and must not sit behind the MtM calculator
        existing and its last call having succeeded, which is what made the
        2026-08-26 stop permanent.

        This does NOT by itself release a latched stop. The validator rolls the
        calendar and keeps the stop until a fresh PnL snapshot arrives through
        ``update_unrealized_pnl()`` -- see
        ``DailyLossLimitValidator.roll_daily_boundary``. So a broken MtM leaves
        the platform halted rather than trading on an unknown book, and a
        working MtM releases on its next tick.
        """
        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator):
                v.roll_daily_boundary()
                break
        self._sync_daily_loss_hold()

    def _sync_daily_loss_hold(self) -> None:
        """Mirror ``DailyLossLimitValidator.halt_triggered`` onto StormGuard.

        StormGuard recomputes its target state from latency, order RTT and feed
        gap alone, so it cannot see that trading stopped for the day. Without a
        hold, a market-clean tick de-escalates HALT to NORMAL and the still
        latched validator flag re-halts it on the next check -- a ~65 s square
        wave, measured 26 times in production on 2026-08-21.

        The write is guarded by a cheap comparison so the common case (no
        change) is a bool read, not a lock acquire, on the evaluate() path.
        """
        storm_guard = self.storm_guard
        if storm_guard is None:
            return
        setter = getattr(storm_guard, "set_daily_loss_hold", None)
        if setter is None:  # pragma: no cover - older StormGuard stubs in tests
            return
        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator):
                if v.halt_triggered != bool(getattr(storm_guard, "daily_loss_hold", False)):
                    setter(v.halt_triggered)
                return

    def _check_daily_loss_halt(self) -> None:
        """Check if DailyLossLimitValidator has triggered a HALT; if so, escalate StormGuard.

        Also keeps StormGuard's daily-loss hold in sync with the validator's
        latched flag, so HALT stays latched instead of oscillating.

        Non-blocking: Telegram notification is scheduled via asyncio.create_task so it
        never delays the evaluate() hot path.
        """
        # Sync the hold BEFORE the already-in-HALT short circuit. The flag can
        # only clear inside the validator (05:00 reset / _force_reset), and if
        # the short circuit ran first the hold would never be released and HALT
        # would survive the daily reset.
        self._sync_daily_loss_hold()

        if self.storm_guard.state == StormGuardState.HALT:
            return  # Already in HALT — nothing to do

        for v in self.validators:
            if isinstance(v, DailyLossLimitValidator) and v.halt_triggered:
                logger.critical(
                    "DailyLossLimit HALT triggered — escalating StormGuard to HALT",
                    accumulated_loss=v._accumulated_loss,
                    unrealized_pnl=v._unrealized_pnl,
                    daily_unrealized=v.daily_unrealized(),
                )
                self.storm_guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")

                dispatcher = self._notification_dispatcher
                if dispatcher is not None:
                    # H2 / F-5 (2026-04-25): never call ``asyncio.get_event_loop()``
                    # bare — Python 3.12+ raises ``RuntimeError`` from non-loop
                    # threads, and ``_check_daily_loss_halt`` is invoked from
                    # the validate() hot path which can run inside the risk
                    # worker task (loop thread) AND from sync test contexts.
                    # Prefer the loop bound on StormGuard (set by HFTSystem.run
                    # via ``bind_loop``); fall back to ``get_running_loop()``
                    # only when on the loop thread itself.
                    sg_loop = None
                    try:
                        sg_loop = self.storm_guard.get_loop() if self.storm_guard else None
                    except Exception:  # noqa: BLE001
                        sg_loop = None
                    try:
                        running = asyncio.get_running_loop()
                    except RuntimeError:
                        running = None
                    target_loop = sg_loop if sg_loop is not None and not sg_loop.is_closed() else running
                    if target_loop is not None:
                        total_pnl = sum(v._accumulated_loss.values()) + v.daily_unrealized()
                        # Mirror the validator's own selection. Both halt
                        # decision paths in DailyLossLimitValidator pick
                        # ``_hard_limit_threshold_scaled`` when the intraday_pnl
                        # block is enabled -- and prod enables it
                        # (config/env/prod/strategy_limits.yaml, hard_limit_ntd
                        # 5000). Reporting ``_default_max_daily_loss`` therefore
                        # put a 10x-wrong number in the Telegram alert, so
                        # triage read "we halted far too early" instead of "we
                        # hit the intended limit".
                        limit = v._hard_limit_threshold_scaled if v._intraday_pnl_enabled else v._default_max_daily_loss
                        try:
                            if running is target_loop:
                                # Same-thread fast path
                                spawn_retained(dispatcher.notify_daily_loss(total_pnl, limit), name="notify_daily_loss")
                                spawn_retained(
                                    dispatcher.notify_halt("DAILY_LOSS_LIMIT_EXCEEDED"), name="notify_halt_daily_loss"
                                )
                            else:
                                # Cross-thread (validate may be invoked from a
                                # broker/recorder worker thread). Use the
                                # threadsafe scheduler so the coroutine actually
                                # runs instead of being silently closed.
                                asyncio.run_coroutine_threadsafe(
                                    dispatcher.notify_daily_loss(total_pnl, limit),
                                    target_loop,
                                )
                                asyncio.run_coroutine_threadsafe(
                                    dispatcher.notify_halt("DAILY_LOSS_LIMIT_EXCEEDED"),
                                    target_loop,
                                )
                        except RuntimeError as exc:
                            logger.warning(
                                "daily_loss_notification_schedule_failed",
                                error=str(exc),
                            )
                    else:
                        # No loop available (sync test context or pre-startup);
                        # degrade gracefully instead of silently dropping.
                        logger.warning(
                            "daily_loss_notification_skipped_no_loop",
                            msg="No engine loop bound — Telegram daily-loss alert dropped",
                        )
                return
