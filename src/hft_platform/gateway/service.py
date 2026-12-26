"""CE2-03: GatewayService — owns RiskEngine + OrderAdapter dispatch loop.

Architecture (D2):
- Runs as a single asyncio task; serializes all intent processing.
- RiskEngine.evaluate() is called synchronously (CPU-only, no I/O).
- RiskEngine.run() is NOT started as a separate task.
- Processing pipeline per envelope:
    1. dedup.check_or_reserve(idempotency_key) → return cached if hit
    2. policy.gate(intent, sg_state)            → reject if policy blocks
    3. exposure.check_and_update(key, intent)   → reject if overshoot
    4. risk_engine.evaluate(intent)             → synchronous
    5. risk_engine.create_command(intent)       → synchronous
    6. await order_adapter.execute(cmd)         → the order gate; False = refused
    7. dedup.commit(key, approved, reason, cmd_id) [after dispatch outcome]
- Latency histogram CE2-07 wraps steps 1-7.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from structlog import get_logger

from hft_platform.contracts.strategy import IntentType, RiskFeedback
from hft_platform.core import timebase
from hft_platform.gateway.channel import (
    IntentEnvelope,
    LocalIntentChannel,
    TypedIntentEnvelope,
)
from hft_platform.gateway.dedup import IdempotencyStore, RefusalReleaseLedger
from hft_platform.gateway.exposure import ExposureKey, ExposureLimitError, ExposureStore, order_key_for
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.observability.metrics import cap_reject_reason
from hft_platform.order.dispatch_outcome import DispatchOutcome

logger = get_logger("gateway.service")


def _bool_env(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _obs_policy() -> str:
    value = str(os.getenv("HFT_GATEWAY_OBS_POLICY", os.getenv("HFT_OBS_POLICY", ""))).strip().lower()
    if value in {"minimal", "balanced", "debug"}:
        return value
    return ""


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return max(1, int(default))


def _get_trace_sampler():
    try:
        from hft_platform.diagnostics.trace import get_trace_sampler

        return get_trace_sampler()
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return None


class GatewayService:
    """Orchestrates intent validation and dispatch in a single asyncio task.

    Parameters mirror plan D2:
        channel:        LocalIntentChannel — receives intents from StrategyRunner
        risk_engine:    RiskEngine — evaluate() + create_command() called synchronously
        order_adapter:  OrderAdapter — _api_queue.put_nowait(cmd)
        exposure_store: ExposureStore
        dedup_store:    IdempotencyStore
        storm_guard:    StormGuard
        policy:         GatewayPolicy
    """

    def __init__(
        self,
        channel: LocalIntentChannel,
        risk_engine: Any,  # deferred: RiskEngine lives in hft_platform.risk — avoids circular import
        order_adapter: Any,  # deferred: OrderAdapter lives in hft_platform.execution — avoids circular import
        exposure_store: ExposureStore,
        dedup_store: IdempotencyStore,
        storm_guard: Any,  # deferred: StormGuard lives in hft_platform.risk — avoids circular import
        policy: GatewayPolicy,
        leader_lease: Any | None = None,
        rejection_sink: asyncio.Queue | None = None,
        admission: Any | None = None,
    ) -> None:
        self._channel = channel
        self._admission = admission
        self._risk_engine = risk_engine
        self._order_adapter = order_adapter

        self._execute_with_outcome = vars(type(order_adapter)).get("execute_with_outcome")
        self._exposure = exposure_store
        bind_retire = getattr(admission, "set_retire_hook", None)
        if callable(bind_retire):
            bind_retire(self._release_retired_exposure)
        if self._execute_with_outcome is not None and hasattr(order_adapter, "_gateway_exposure"):
            order_adapter._gateway_exposure = exposure_store
        self._dedup = dedup_store
        if self._execute_with_outcome is not None and hasattr(order_adapter, "_gateway_dedup"):
            order_adapter._gateway_dedup = dedup_store
        self._storm_guard = storm_guard
        self._policy = policy
        self._rejection_sink: asyncio.Queue | None = rejection_sink
        dedup_window = getattr(dedup_store, "window_size", None)
        self._capacity_refusal_ledger = RefusalReleaseLedger(dedup_window if isinstance(dedup_window, int) else None)
        # Wire channel TTL expiry callback so strategy gets RiskFeedback
        # even when the envelope is dropped at the channel level (Bug #5b).
        if hasattr(channel, "set_on_ttl_expired"):
            channel.set_on_ttl_expired(self._on_channel_ttl_expired)
        self.running = False
        self._dispatched = 0
        self._rejected = 0
        self._dedup_hits = 0
        self._metrics = None
        self._metrics_owner_id: int | None = None
        self._gateway_reject_metric_cache: dict[str, Any] = {}
        self._gateway_dispatch_latency_metric = None
        self._gateway_depth_metric = None
        self._gateway_dlq_metric = None
        self._gateway_exposure_metric = None
        self._gateway_dedup_hits_metric = None
        self._gateway_reject_counter = 0
        self._gateway_latency_counter = 0
        self._gateway_depth_counter = 0
        self._gateway_dedup_counter = 0
        self._trace_sampler = _get_trace_sampler()
        self._leader_lease = leader_lease
        if self._leader_lease is None and _bool_env(os.getenv("HFT_GATEWAY_HA_ENABLED", "0")):
            try:
                from hft_platform.gateway.leader_lease import FileLeaderLease

                lease_path = os.getenv("HFT_GATEWAY_LEADER_LEASE_PATH", ".state/gateway_leader.lock")
                self._leader_lease = FileLeaderLease(lease_path=lease_path)
            except Exception as _exc:  # noqa: BLE001
                self._leader_lease = None
        try:
            self._leader_lease_refresh_s = max(0.05, float(os.getenv("HFT_GATEWAY_LEADER_LEASE_REFRESH_S", "0.5")))
        except ValueError:
            self._leader_lease_refresh_s = 0.5
        self._leader_lease_task: asyncio.Task | None = None
        self._leader_is_active = bool(
            getattr(self._leader_lease, "is_leader", lambda: True)() if self._leader_lease is not None else True
        )
        obs_policy = _obs_policy()
        default_every = 1 if obs_policy in {"", "debug"} else (4 if obs_policy == "balanced" else 16)
        default_latency_every = 1 if obs_policy in {"", "debug"} else (4 if obs_policy == "balanced" else 16)
        default_depth_every = 8 if obs_policy in {"", "debug"} else (16 if obs_policy == "balanced" else 64)
        default_reject_every = 1
        default_dedup_every = 8 if obs_policy in {"", "debug"} else (16 if obs_policy == "balanced" else 64)
        self._gateway_metrics_sample_every = _int_env("HFT_GATEWAY_METRICS_SAMPLE_EVERY", default_every)
        self._gateway_latency_sample_every = _int_env(
            "HFT_GATEWAY_LATENCY_SAMPLE_EVERY",
            default_latency_every,
        )
        self._gateway_depth_sample_every = _int_env(
            "HFT_GATEWAY_DEPTH_SAMPLE_EVERY",
            default_depth_every,
        )
        self._gateway_reject_sample_every = _int_env(
            "HFT_GATEWAY_REJECT_METRICS_SAMPLE_EVERY",
            default_reject_every,
        )
        self._gateway_dedup_sample_every = _int_env(
            "HFT_GATEWAY_DEDUP_METRICS_SAMPLE_EVERY",
            default_dedup_every,
        )
        self._metrics_enabled = not (
            obs_policy == "minimal" and _bool_env(os.getenv("HFT_GATEWAY_METRICS", "1"), default=True) is False
        )
        self._metrics_enabled = _bool_env(os.getenv("HFT_GATEWAY_METRICS", "1"), default=self._metrics_enabled)
        self._refresh_metrics_registry()

    # ── Main loop ─────────────────────────────────────────────────────────

    async def _exposure_expiry_loop(self) -> None:
        """Periodically expire stale per-order exposure reservations."""
        ttl_s = float(os.getenv("HFT_EXPOSURE_ORDER_TTL_S", "30"))
        interval_s = max(5.0, ttl_s / 3)
        while self.running:
            try:
                await asyncio.sleep(interval_s)
                if hasattr(self._exposure, "expire_stale_orders"):
                    expired = self._exposure.expire_stale_orders(ttl_s)
                    if expired > 0:
                        logger.info("exposure_ttl_expired", count=expired, ttl_s=ttl_s)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("exposure_expiry_loop_error", error=str(exc))

    async def run(self) -> None:
        self.running = True
        logger.info("GatewayService started")
        self._exposure_expiry_task: asyncio.Task | None = None
        try:
            if self._leader_lease is not None:
                await self._leader_lease_tick()
                self._leader_lease_task = asyncio.create_task(self._leader_lease_loop())
            if getattr(self._exposure, "ttl_release_enabled", True):
                self._exposure_expiry_task = asyncio.create_task(self._exposure_expiry_loop())
            while self.running:
                receive_raw = getattr(self._channel, "receive_raw", None)
                if callable(receive_raw):
                    envelope = await receive_raw()
                else:
                    envelope = await self._channel.receive()
                try:
                    await self._process_envelope(envelope)
                except Exception as exc:
                    logger.error(
                        "GatewayService envelope error",
                        ack_token=envelope.ack_token,
                        error=str(exc),
                    )
                finally:
                    self._channel.task_done()
        except asyncio.CancelledError:
            logger.info("GatewayService stopping")
        finally:
            self.running = False
            expiry_task = self._exposure_expiry_task
            self._exposure_expiry_task = None
            if expiry_task is not None:
                expiry_task.cancel()
                try:
                    await expiry_task
                except (asyncio.CancelledError, Exception):
                    pass
            lease_task = self._leader_lease_task
            self._leader_lease_task = None
            if lease_task is not None:
                lease_task.cancel()
                try:
                    await lease_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                    pass
            if self._leader_lease is not None:
                try:
                    self._leader_lease.release()
                    self._leader_is_active = False
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                    pass
            # Persist dedup state on clean shutdown (async-safe: run in thread)
            try:
                await asyncio.to_thread(self._dedup.persist)
            except Exception as exc:
                logger.warning("Dedup persist on shutdown failed", error=str(exc))

    async def _process_envelope(self, envelope: IntentEnvelope | TypedIntentEnvelope) -> None:
        typed_frame = envelope.payload if isinstance(envelope, TypedIntentEnvelope) else None
        if typed_frame is not None and hasattr(self._risk_engine, "typed_frame_view"):
            intent = self._risk_engine.typed_frame_view(typed_frame)
        else:
            intent = envelope.intent  # type: ignore[union-attr]
        if getattr(self._trace_sampler, "enabled", False):
            self._trace_order_intent(intent, envelope.ack_token, typed_frame is not None)
        key = getattr(intent, "idempotency_key", "")
        is_typed_view = typed_frame is not None
        intent_type_value = int(intent.intent_type)
        t0 = time.perf_counter_ns()

        has_order = getattr(self._exposure, "has_order", None)
        if key and intent_type_value == int(IntentType.NEW) and callable(has_order) and has_order(key):
            has_order_command = getattr(self._exposure, "has_order_command", None)
            if not callable(has_order_command) or not has_order_command(key):
                self._rejected += 1
                self._emit_reject("ORDER_ALREADY_RESERVED")
                self._emit_trace(
                    "gateway_reject", getattr(intent, "trace_id", ""), {"reason": "ORDER_ALREADY_RESERVED"}
                )
                self._record_latency(t0)
                return

        # Strategy producers can omit keys. Recovery uncertainty still applies.
        if (
            not key
            and getattr(self._dedup, "recovery_incomplete", False) is True
            and intent_type_value not in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT))
        ):
            self._rejected += 1
            self._emit_reject("DEDUP_CAPACITY")
            self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "DEDUP_CAPACITY"})
            self._feed_back_capacity_refusal(intent, order_key_for(intent))
            self._record_latency(t0)
            return

        # Step 1: Dedup check
        if key:
            protected_check = getattr(type(self._dedup), "check_or_reserve_protected", None)
            if protected_check is not None:
                existing = protected_check(self._dedup, key)
            elif is_typed_view and hasattr(self._dedup, "check_or_reserve_typed"):
                existing = self._dedup.check_or_reserve_typed(key)
            else:
                existing = self._dedup.check_or_reserve(key)
            if (
                existing is not None
                and getattr(existing, "key", None) == ""
                and existing.reason_code == "DEDUP_CAPACITY"
            ):
                if intent_type_value in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT)):
                    key = ""
                    existing = None
                else:
                    self._rejected += 1
                    self._emit_reject("DEDUP_CAPACITY")
                    self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "DEDUP_CAPACITY"})
                    self._feed_back_capacity_refusal(intent, key)
                    self._record_latency(t0)
                    return
        else:
            existing = None
        if existing is not None:
            if existing.approved is not None:
                has_order = getattr(self._exposure, "has_order", None)
                if intent_type_value == int(IntentType.NEW) and callable(has_order) and has_order(key):
                    self._rejected += 1
                    self._emit_reject("ORDER_ALREADY_RESERVED")
                # Committed dedup hit — return cached decision
                self._dedup_hits += 1
                self._inc_dedup_hit_metric()
                self._emit_trace(
                    "gateway_dedup_hit",
                    getattr(intent, "trace_id", ""),
                    {
                        "ack_token": envelope.ack_token,
                        "key": key,
                        "approved": existing.approved,
                        "reason": getattr(existing, "reason_code", ""),
                    },
                )
                logger.debug(
                    "Dedup hit — returning cached decision",
                    key=key,
                    approved=existing.approved,
                    reason=existing.reason_code,
                )
                return
            # Bug #7: Reserved but not yet committed (in-flight duplicate).
            # Reject to prevent race where two envelopes with the same key
            # both proceed through the pipeline and double-commit.
            self._dedup_hits += 1
            self._inc_dedup_hit_metric()
            logger.warning(
                "Dedup in-flight duplicate rejected",
                key=key,
                ack_token=envelope.ack_token,
            )
            self._rejected += 1
            self._emit_reject("DEDUP_IN_FLIGHT")
            self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "DEDUP_IN_FLIGHT"})

            self._record_latency(t0)
            return

        # Step 1b: Per-intent TTL check (mirrors RiskEngine.run() line 409)
        has_order = getattr(self._exposure, "has_order", None)
        if key and intent_type_value == int(IntentType.NEW) and callable(has_order) and has_order(key):
            self._dedup.commit(key, False, "ORDER_ALREADY_RESERVED", 0)
            self._rejected += 1
            self._emit_reject("ORDER_ALREADY_RESERVED")
            self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "ORDER_ALREADY_RESERVED"})
            self._record_latency(t0)
            return

        _ttl_ns = getattr(intent, "ttl_ns", 0)
        _ts_ns = getattr(intent, "timestamp_ns", 0)
        if _ttl_ns > 0 and _ts_ns > 0:
            _age_ns = timebase.now_ns() - _ts_ns
            if _age_ns > _ttl_ns:
                logger.warning(
                    "gateway_intent_ttl_expired",
                    intent_id=getattr(intent, "intent_id", 0),
                    strategy_id=getattr(intent, "strategy_id", ""),
                    symbol=getattr(intent, "symbol", ""),
                    age_ms=_age_ns / 1_000_000,
                    ttl_ms=_ttl_ns / 1_000_000,
                )
                if key:
                    if is_typed_view and hasattr(self._dedup, "commit_typed"):
                        self._dedup.commit_typed(key, False, "TTL_EXPIRED", 0)
                    else:
                        self._dedup.commit(key, False, "TTL_EXPIRED", 0)
                self._rejected += 1
                self._emit_reject("TTL_EXPIRED")
                self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "TTL_EXPIRED"})
                self._send_rejection_feedback(intent, "TTL_EXPIRED")
                self._record_latency(t0)
                return

        # Step 2: Policy gate (strategy_id: reduce-only needs its position)
        sg_state = self._storm_guard.state
        _strategy_id = str(getattr(intent, "strategy_id", ""))
        if is_typed_view and hasattr(self._policy, "gate_typed"):
            # Bug 22: pass symbol/side/qty so typed fast-path also enables
            # reduce-only bypass in HALT/DEGRADE (same as slow path via gate()).
            allowed, reason = self._policy.gate_typed(
                intent_type_value,
                sg_state,
                strategy_id=_strategy_id,
                symbol=str(getattr(intent, "symbol", "")),
                side=int(getattr(intent, "side", 0) or 0),
                qty=int(getattr(intent, "qty", 0) or 0),
            )
        else:
            allowed, reason = self._policy.gate(intent, sg_state)
        if not allowed:
            self._rejected += 1
            if is_typed_view and hasattr(self._dedup, "commit_typed"):
                self._dedup.commit_typed(key, False, reason, 0)
            else:
                self._dedup.commit(key, False, reason, 0)
            self._emit_reject(reason)
            self._emit_trace(
                "gateway_reject",
                getattr(intent, "trace_id", ""),
                {"reason": reason, "stage": "policy", "ack_token": envelope.ack_token},
            )
            logger.debug("Gateway policy rejected", reason=reason, ack_token=envelope.ack_token)
            self._send_rejection_feedback(intent, reason)
            self._record_latency(t0)
            return

        # Step 3: Exposure check. ``ExposureKey.from_intent`` derives the
        # canonical symbol from ``intent.contract.display()`` when set
        # (Gate 3) so bucketing is stable across structured/legacy intents.
        exp_key = ExposureKey.from_intent(intent, account="default")
        _order_key = key
        if not _order_key and intent_type_value == int(IntentType.NEW):
            _order_key = order_key_for(intent)
        _target_order_key = getattr(intent, "target_order_id", "") or ""
        _reservation_id = object() if intent_type_value == int(IntentType.AMEND) else None
        _reservation_arg = {"reservation_id": _reservation_id} if _reservation_id is not None else {}
        if intent_type_value not in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT)):
            try:
                if is_typed_view and hasattr(self._exposure, "check_and_update_typed"):
                    exp_ok, exp_reason = self._exposure.check_and_update_typed(
                        exp_key,
                        intent_type=intent_type_value,
                        price=int(intent.price),
                        qty=int(intent.qty),
                        order_key=_order_key,
                        target_order_key=_target_order_key,
                        price_type=getattr(intent, "price_type", "LMT"),
                        **_reservation_arg,
                    )
                else:
                    exp_ok, exp_reason = self._exposure.check_and_update(
                        exp_key,
                        intent,
                        order_key=_order_key,
                        **_reservation_arg,
                    )
            except ExposureLimitError as exc:
                # Symbol-cardinality hard limit reached; reject and commit dedup so
                # the same key is not retried in a busy-loop (CE2-12).
                self._rejected += 1
                if is_typed_view and hasattr(self._dedup, "commit_typed"):
                    self._dedup.commit_typed(key, False, "EXPOSURE_SYMBOL_LIMIT", 0)
                else:
                    self._dedup.commit(key, False, "EXPOSURE_SYMBOL_LIMIT", 0)
                self._emit_reject("EXPOSURE_SYMBOL_LIMIT")
                self._emit_trace(
                    "gateway_reject",
                    getattr(intent, "trace_id", ""),
                    {"reason": "EXPOSURE_SYMBOL_LIMIT", "stage": "exposure", "ack_token": envelope.ack_token},
                )
                logger.error(
                    "GatewayService exposure symbol limit hit",
                    ack_token=envelope.ack_token,
                    error=str(exc),
                )
                self._send_rejection_feedback(intent, "EXPOSURE_SYMBOL_LIMIT")
                self._record_latency(t0)
                return
            if not exp_ok:
                self._rejected += 1
                if is_typed_view and hasattr(self._dedup, "commit_typed"):
                    self._dedup.commit_typed(key, False, exp_reason, 0)
                else:
                    self._dedup.commit(key, False, exp_reason, 0)
                self._emit_reject(exp_reason)
                self._emit_trace(
                    "gateway_reject",
                    getattr(intent, "trace_id", ""),
                    {"reason": exp_reason, "stage": "exposure", "ack_token": envelope.ack_token},
                )
                logger.debug(
                    "Gateway exposure rejected",
                    reason=exp_reason,
                    ack_token=envelope.ack_token,
                )
                if exp_reason != "ORDER_ALREADY_RESERVED":
                    self._send_rejection_feedback(intent, exp_reason)
                self._record_latency(t0)
                return

        # Step 4: Risk evaluate (synchronous, CPU-only)
        try:
            if typed_frame is not None and hasattr(self._risk_engine, "evaluate_typed_frame"):
                decision = self._risk_engine.evaluate_typed_frame(typed_frame, intent_view=intent)
            else:
                decision = self._risk_engine.evaluate(intent)
        except Exception:
            # Release exposure reserved in step 3 before re-raising
            self._release_exposure(
                is_typed_view, intent_type_value, exp_key, intent, _order_key, _target_order_key, _reservation_id
            )

            if key:
                if intent_type_value == int(IntentType.NEW):
                    if is_typed_view and hasattr(self._dedup, "commit_typed"):
                        self._dedup.commit_typed(key, False, "risk_evaluation_failed", 0)
                    else:
                        self._dedup.commit(key, False, "risk_evaluation_failed", 0)
                elif is_typed_view and hasattr(self._dedup, "release_typed"):
                    self._dedup.release_typed(key)
                else:
                    self._dedup.release(key)
            if intent_type_value == int(IntentType.NEW):
                self._send_rejection_feedback(intent, "risk_evaluation_failed")
            raise

        if decision.approved and not self._is_dispatch_leader():
            self._rejected += 1
            if is_typed_view and hasattr(self._dedup, "commit_typed"):
                self._dedup.commit_typed(key, False, "NOT_LEADER", 0)
            else:
                self._dedup.commit(key, False, "NOT_LEADER", 0)
            self._emit_reject("NOT_LEADER")
            self._emit_trace(
                "gateway_reject",
                getattr(intent, "trace_id", ""),
                {"reason": "NOT_LEADER", "stage": "ha_lease", "ack_token": envelope.ack_token},
            )
            self._release_exposure(
                is_typed_view, intent_type_value, exp_key, intent, _order_key, _target_order_key, _reservation_id
            )
            logger.debug("Gateway standby suppressed broker dispatch (not leader)", ack_token=envelope.ack_token)
            self._send_rejection_feedback(intent, "NOT_LEADER")
            self._record_latency(t0)
            self._update_channel_depth_metric()
            return

        # Step 5: Create command
        if decision.approved:
            try:
                if typed_frame is not None and hasattr(self._risk_engine, "create_command_from_typed_frame"):
                    cmd = self._risk_engine.create_command_from_typed_frame(typed_frame, intent_view=intent)
                else:
                    cmd = self._risk_engine.create_command(decision.intent)
            except Exception:
                self._release_exposure(
                    is_typed_view, intent_type_value, exp_key, intent, _order_key, _target_order_key, _reservation_id
                )
                if key:
                    if intent_type_value == int(IntentType.NEW):
                        if is_typed_view and hasattr(self._dedup, "commit_typed"):
                            self._dedup.commit_typed(key, False, "command_build_failed", 0)
                        else:
                            self._dedup.commit(key, False, "command_build_failed", 0)
                    elif is_typed_view and hasattr(self._dedup, "release_typed"):
                        self._dedup.release_typed(key)
                    else:
                        self._dedup.release(key)
                if intent_type_value == int(IntentType.NEW):
                    self._send_rejection_feedback(intent, "command_build_failed")
                raise
            if not self._admit_command(
                cmd,
                intent,
                key,
                is_typed_view,
                intent_type_value,
                exp_key,
                _order_key,
                _target_order_key,
                _reservation_id,
                envelope.ack_token,
                t0,
            ):
                return
            # Step 6: Hand the command to the order gate (``OrderAdapter.execute``).
            # It used to go straight onto ``_api_queue``, which skipped every
            # guard ``execute`` runs -- platform reduce-only, the circuit
            # breakers, the rate limits, the order-mode check -- so with the
            # gateway on those controls existed on one path only.
            if intent_type_value == int(IntentType.NEW) and _order_key:
                self._exposure.bind_order_command(_order_key, cmd)
            elif _reservation_id is not None and self._execute_with_outcome is not None:
                self._exposure.bind_amend_command(_target_order_key or _order_key, _reservation_id, cmd)
            try:
                execute_with_outcome = self._execute_with_outcome
                if execute_with_outcome is None or "execute" in getattr(self._order_adapter, "__dict__", {}):
                    accepted = await self._order_adapter.execute(cmd)
                else:
                    accepted = await execute_with_outcome(self._order_adapter, cmd)
            except Exception:
                self._release_refused_exposure(
                    cmd,
                    is_typed_view,
                    intent_type_value,
                    exp_key,
                    intent,
                    _order_key,
                    _target_order_key,
                    _reservation_id,
                )
                raise
            if accepted is True:
                self._dispatched += 1
                # Commit dedup as approved only after successful dispatch
                queued = (
                    self._execute_with_outcome is not None
                    and hasattr(self._order_adapter, "_gateway_dedup")
                    and "execute" not in getattr(self._order_adapter, "__dict__", {})
                    and self._order_adapter.running
                )
                if not queued:
                    if is_typed_view and hasattr(self._dedup, "commit_typed"):
                        self._dedup.commit_typed(key, True, "OK", int(cmd.cmd_id))
                    else:
                        self._dedup.commit(key, True, "OK", int(cmd.cmd_id))
                self._emit_trace(
                    "gateway_dispatch",
                    getattr(intent, "trace_id", ""),
                    {
                        "ack_token": envelope.ack_token,
                        "typed": bool(typed_frame is not None),
                        "cmd_id": int(cmd.cmd_id),
                    },
                )
            else:
                # The gate refused it and has already booked the refusal and,
                # for a NEW, fed it back to the strategy; feeding back again
                # here would release the strategy's pending slot twice.
                self._rejected += 1
                if accepted is DispatchOutcome.NOT_SENT:
                    if is_typed_view and hasattr(self._dedup, "commit_typed"):
                        self._dedup.commit_typed(key, False, "ORDER_GATE_REJECT", 0)
                    else:
                        self._dedup.commit(key, False, "ORDER_GATE_REJECT", 0)
                self._emit_reject("ORDER_GATE_REJECT")
                self._emit_trace(
                    "gateway_reject",
                    getattr(intent, "trace_id", ""),
                    {"reason": "ORDER_GATE_REJECT", "stage": "order_gate", "ack_token": envelope.ack_token},
                )
                if accepted is DispatchOutcome.NOT_SENT:
                    if self._admission is not None:
                        self._admission.release(cmd)
                    self._release_exposure(
                        is_typed_view,
                        intent_type_value,
                        exp_key,
                        intent,
                        _order_key,
                        _target_order_key,
                        _reservation_id,
                    )
                else:
                    self._release_refused_exposure(
                        cmd,
                        is_typed_view,
                        intent_type_value,
                        exp_key,
                        intent,
                        _order_key,
                        _target_order_key,
                        _reservation_id,
                    )

        else:
            self._rejected += 1
            if is_typed_view and hasattr(self._dedup, "commit_typed"):
                self._dedup.commit_typed(key, False, decision.reason_code, 0)
            else:
                self._dedup.commit(key, False, decision.reason_code, 0)
            self._emit_reject(decision.reason_code)
            self._emit_trace(
                "gateway_reject",
                getattr(intent, "trace_id", ""),
                {"reason": decision.reason_code, "stage": "risk", "ack_token": envelope.ack_token},
            )
            # Release exposure on rejection (was reserved in step 3)
            self._release_exposure(
                is_typed_view, intent_type_value, exp_key, intent, _order_key, _target_order_key, _reservation_id
            )
            logger.debug(
                "Risk rejected intent",
                reason=decision.reason_code,
                ack_token=envelope.ack_token,
            )
            self._send_rejection_feedback(intent, decision.reason_code)

        self._record_latency(t0)
        self._update_channel_depth_metric()

    def _admit_command(
        self,
        cmd: Any,
        intent: Any,
        key: str,
        is_typed_view: bool,
        intent_type_value: int,
        exp_key: ExposureKey,
        order_key: str,
        target_order_key: str,
        reservation_id: object | None,
        ack_token: Any,
        t0: int,
    ) -> bool:
        """Step 5b: reserve pending exposure in the shared admission before the order gate.

        The same SharedAdmission object the gateway-off RiskEngine path uses, so
        both paths give one decision for one ledger state. A refusal is booked
        like a risk rejection and the step-3 exposure is released.
        """
        admission = self._admission
        if admission is None:
            return True
        admitted, reason = admission.admit(cmd)
        if admitted:
            return True
        self._rejected += 1
        if is_typed_view and hasattr(self._dedup, "commit_typed"):
            self._dedup.commit_typed(key, False, reason, 0)
        else:
            self._dedup.commit(key, False, reason, 0)
        self._emit_reject(reason)
        self._emit_trace(
            "gateway_reject",
            getattr(intent, "trace_id", ""),
            {"reason": reason, "stage": "admission", "ack_token": ack_token},
        )
        self._release_exposure(
            is_typed_view, intent_type_value, exp_key, intent, order_key, target_order_key, reservation_id
        )
        self._send_rejection_feedback(intent, reason)
        self._record_latency(t0)
        self._update_channel_depth_metric()
        return False

    def _release_retired_exposure(self, cmd: Any) -> None:
        """Retire hook of the shared admission: give back the per-order exposure of a retired NEW command.

        Identity-checked (release_by_command), so a newer reservation under the same key is never touched,
        and a repeat finds nothing to release.
        """
        intent = cmd.intent
        if int(intent.intent_type) == int(IntentType.NEW):
            self._exposure.release_by_command(order_key_for(intent), cmd)

    def _release_refused_exposure(
        self,
        cmd: Any,
        is_typed_view: bool,
        intent_type_value: int,
        exp_key: ExposureKey,
        intent: Any,
        order_key: str,
        target_order_key: str,
        reservation_id: object | None,
    ) -> None:
        """Give back the step-3 exposure of a command the order gate refused or raised on, under enforce.

        Without the shared admission the exposure stays until the TTL sweep, as before. With it the
        sweep is off, so the exposure must leave with the reservation: released here when the command
        never reached the broker (admission.release succeeds), kept while the reservation is held
        because the order may exist, and then released by the retire hook when a fill or terminal ends it.
        """
        admission = self._admission
        if admission is None:
            return
        admission.release(cmd)
        if admission.reserved(int(cmd.cmd_id)):
            return
        self._release_exposure(
            is_typed_view, intent_type_value, exp_key, intent, order_key, target_order_key, reservation_id
        )

    # ── Rejection feedback ──────────────────────────────────────────────

    def _release_exposure(
        self,
        is_typed_view: bool,
        intent_type_value: int,
        exp_key: ExposureKey,
        intent: Any,
        order_key: str,
        target_order_key: str,
        reservation_id: object | None,
    ) -> None:
        """Release the exposure step 3 reserved for an intent that was not dispatched."""
        if intent_type_value == int(IntentType.CANCEL):
            return
        reservation_arg = {"reservation_id": reservation_id} if reservation_id is not None else {}
        if is_typed_view and hasattr(self._exposure, "release_exposure_typed"):
            self._exposure.release_exposure_typed(
                exp_key,
                intent_type=intent_type_value,
                price=int(intent.price),
                qty=int(intent.qty),
                order_key=order_key,
                target_order_key=target_order_key,
                **reservation_arg,
            )
        else:
            self._exposure.release_exposure(exp_key, intent, order_key=order_key, **reservation_arg)

    def _send_rejection_feedback(self, intent: Any, reason_code: str) -> None:
        """Send RiskFeedback to strategy via shared rejection queue.

        Mirrors the pattern in RiskEngine.run() so strategies receive
        on_risk_feedback() callbacks regardless of gateway vs legacy path.
        """

        if self._rejection_sink is None or getattr(intent, "intent_type", None) != IntentType.NEW:
            return
        try:
            self._rejection_sink.put_nowait(
                RiskFeedback(
                    intent_id=getattr(intent, "intent_id", 0),
                    strategy_id=getattr(intent, "strategy_id", ""),
                    symbol=getattr(intent, "symbol", ""),
                    reason_code=reason_code,
                    timestamp_ns=timebase.now_ns(),
                    side=getattr(intent, "side", None),
                )
            )
        except asyncio.QueueFull:
            logger.warning("gateway_rejection_sink_overflow", reason=reason_code)
            try:
                metrics = self._metrics_or_refresh()
                if metrics is not None:
                    metrics.rejection_sink_overflow_total.inc()
            except Exception:  # noqa: BLE001
                pass

    def _feed_back_capacity_refusal(self, intent: Any, key: str) -> None:
        """Release the strategy pending slot for a NEW the full dedup window refused.

        The window holds no record for the refused key, so nothing was reserved,
        committed or dispatched: the strategy incremented its pending counter at
        submit and only this feedback decrements it. Without it R47 keeps
        pending_buy counted after capacity returns and never quotes the cover
        again.

        The evidence that tells a fresh refusal from a duplicate of a live order
        is the exposure store, not the refusal text. A key whose committed
        record was evicted from the window can still own a live reservation;
        that order's slot belongs to the live order, so no feedback is sent.

        The same intent processed again is refused again but releases nothing:
        the strategy decrements on the feedback alone, so a second one would
        free a slot that belongs to another live order.
        """
        has_order = getattr(self._exposure, "has_order", None)
        if callable(has_order) and has_order(key):
            return
        if not self._capacity_refusal_ledger.claim(
            str(getattr(intent, "strategy_id", "")), int(getattr(intent, "intent_id", 0)), key
        ):
            return
        self._send_rejection_feedback(intent, "DEDUP_CAPACITY")

    def set_rejection_sink(self, sink: asyncio.Queue | None) -> None:
        """Public setter for rejection feedback queue (bootstrap wiring)."""
        self._rejection_sink = sink

    def _on_channel_ttl_expired(self, envelope: Any) -> None:
        """Callback from LocalIntentChannel when envelope expires at channel level.

        Extracts intent info from the envelope and sends RiskFeedback so the
        strategy is notified of the drop (Bug #5b: channel TTL was silent).
        """
        intent = getattr(envelope, "intent", None)
        if intent is None:
            # TypedIntentEnvelope — extract from payload tuple
            payload = getattr(envelope, "payload", None)
            if payload and len(payload) >= 15 and payload[4] == int(IntentType.NEW):
                if not self._claim_expired_new(str(payload[14] or "")):
                    return
                self._send_rejection_feedback_fields(
                    intent_id=int(payload[1]),
                    strategy_id=str(payload[2]),
                    symbol=str(payload[3]),
                    side=int(payload[5]),
                    reason_code="CHANNEL_TTL_EXPIRED",
                )
                self._emit_trace("gateway_reject", str(payload[13] or ""), {"reason": "CHANNEL_TTL_EXPIRED"})
                return
        if intent is not None and getattr(intent, "intent_type", None) == IntentType.NEW:
            if not self._claim_expired_new(getattr(intent, "idempotency_key", "")):
                return
            self._send_rejection_feedback(intent, "CHANNEL_TTL_EXPIRED")
            self._emit_trace("gateway_reject", getattr(intent, "trace_id", ""), {"reason": "CHANNEL_TTL_EXPIRED"})

    def _claim_expired_new(self, key: str) -> bool:
        """Record a keyed expiry once, without disturbing an existing order."""
        if not key:
            return False
        has_order = getattr(self._exposure, "has_order", None)
        if callable(has_order) and has_order(key):
            return False
        if self._dedup.check_or_reserve_protected(key) is not None:
            return False
        self._dedup.commit(key, False, "CHANNEL_TTL_EXPIRED", 0)
        return True

    def _send_rejection_feedback_fields(
        self, intent_id: int, strategy_id: str, symbol: str, side: int | None, reason_code: str
    ) -> None:
        """Send RiskFeedback from raw fields (for typed envelopes without materialized intent)."""
        if self._rejection_sink is None:
            return
        from hft_platform.contracts.strategy import Side as SideEnum

        try:
            _side = SideEnum(side) if side is not None else None
        except (ValueError, TypeError):
            _side = None
        try:
            self._rejection_sink.put_nowait(
                RiskFeedback(
                    intent_id=intent_id,
                    strategy_id=strategy_id,
                    symbol=symbol,
                    reason_code=reason_code,
                    timestamp_ns=timebase.now_ns(),
                    side=_side,
                )
            )
        except asyncio.QueueFull:
            logger.warning("gateway_rejection_sink_overflow", reason=reason_code)
            try:
                metrics = self._metrics_or_refresh()
                if metrics is not None:
                    metrics.rejection_sink_overflow_total.inc()
            except Exception:  # noqa: BLE001
                pass

    # ── Policy control ───────────────────────────────────────────────────

    def set_halt(self) -> None:
        """Propagate HALT from supervisor to gateway policy."""
        self._policy.set_halt()

    def set_normal(self) -> None:
        """Reset gateway policy to NORMAL (manual recovery after HALT)."""
        self._policy.set_normal()

    # ── Health ────────────────────────────────────────────────────────────

    def get_health(self) -> dict:
        """Return basic health snapshot (used by system.py supervisor)."""
        return {
            "running": self.running,
            "dispatched": self._dispatched,
            "rejected": self._rejected,
            "dedup_hits": self._dedup_hits,
            "channel_depth": self._channel.qsize(),
            "policy_mode": self._policy.mode.value,
            "leader_active": self._is_dispatch_leader(),
        }

    # ── Private helpers ───────────────────────────────────────────────────

    def _emit_reject(self, reason: str) -> None:
        if not self._metrics_enabled:
            return
        try:
            self._gateway_reject_counter = (self._gateway_reject_counter + 1) % self._gateway_reject_sample_every
            if self._gateway_reject_counter != 0:
                return
            metrics = self._metrics_or_refresh()
            if metrics is None:
                return
            # Bounded label: see ``cap_reject_reason``. Same rejection strings as
            # the risk counter -- fixing one and leaving the twin is how the
            # first copy got missed.
            code = cap_reject_reason(reason)
            child = self._gateway_reject_metric_cache.get(code)
            if child is None:
                child = metrics.gateway_reject_total.labels(reason=code)
                self._gateway_reject_metric_cache[code] = child
            child.inc()
        except Exception as exc:  # noqa: BLE001
            logger.debug("metrics_emit_failed", stage="emit_reject", error=str(exc))

    def _record_latency(self, t0: int) -> None:
        if not self._metrics_enabled:
            return
        try:
            self._gateway_latency_counter = (self._gateway_latency_counter + 1) % self._gateway_latency_sample_every
            if self._gateway_latency_counter != 0:
                return
            metrics = self._metrics_or_refresh()
            if metrics is None:
                return
            metric = self._gateway_dispatch_latency_metric or metrics.gateway_dispatch_latency_ns
            self._gateway_dispatch_latency_metric = metric
            metric.observe(time.perf_counter_ns() - t0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("metrics_emit_failed", stage="record_latency", error=str(exc))

    def _update_channel_depth_metric(self) -> None:
        if not self._metrics_enabled:
            return
        try:
            self._gateway_depth_counter = (self._gateway_depth_counter + 1) % self._gateway_depth_sample_every
            if self._gateway_depth_counter != 0:
                return
            metrics = self._metrics_or_refresh()
            if metrics is None:
                return
            metric = self._gateway_depth_metric or metrics.gateway_intent_channel_depth
            self._gateway_depth_metric = metric
            metric.set(self._channel.qsize())
            dlq_metric = self._gateway_dlq_metric or metrics.gateway_dlq_size
            self._gateway_dlq_metric = dlq_metric
            dlq_metric.set(self._channel.dlq_size())
            exposure_metric = self._gateway_exposure_metric or metrics.gateway_exposure_global_notional_scaled
            self._gateway_exposure_metric = exposure_metric
            exposure_metric.set(self._exposure.global_notional)
        except Exception as exc:  # noqa: BLE001
            logger.debug("metrics_emit_failed", stage="channel_depth", error=str(exc))

    def _refresh_metrics_registry(self) -> None:
        try:
            from hft_platform.observability.metrics import MetricsRegistry

            self._metrics = MetricsRegistry.get()
            self._metrics_owner_id = id(self._metrics) if self._metrics is not None else None
            self._gateway_reject_metric_cache.clear()
            if self._metrics is not None:
                self._gateway_dispatch_latency_metric = self._metrics.gateway_dispatch_latency_ns
                self._gateway_depth_metric = self._metrics.gateway_intent_channel_depth
                self._gateway_dlq_metric = self._metrics.gateway_dlq_size
                self._gateway_exposure_metric = self._metrics.gateway_exposure_global_notional_scaled
                self._gateway_dedup_hits_metric = self._metrics.gateway_dedup_hits_total
            else:
                self._gateway_dispatch_latency_metric = None
                self._gateway_depth_metric = None
                self._gateway_dlq_metric = None
                self._gateway_exposure_metric = None
                self._gateway_dedup_hits_metric = None
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._metrics = None
            self._metrics_owner_id = None
            self._gateway_reject_metric_cache.clear()
            self._gateway_dispatch_latency_metric = None
            self._gateway_depth_metric = None
            self._gateway_dlq_metric = None
            self._gateway_exposure_metric = None
            self._gateway_dedup_hits_metric = None

    def _trace_order_intent(self, intent: Any, ack_token: Any, typed: bool) -> None:
        """Record that the gateway took this intent, giving it an identity first when it has none."""
        try:
            from hft_platform.diagnostics.trace import ensure_trace_id

            trace_id = ensure_trace_id(intent)
            payload = {
                "strategy_id": str(getattr(intent, "strategy_id", "")),
                "symbol": str(getattr(intent, "symbol", "")),
                "intent_id": int(getattr(intent, "intent_id", 0)),
                "intent_type": int(getattr(intent, "intent_type", 0)),
                "ack_token": ack_token,
                "typed": typed,
            }
        except Exception as exc:
            logger.warning("order_intent_trace_failed", error_type=type(exc).__name__)
            return
        self._emit_trace("order_intent", trace_id, payload)

    def _emit_trace(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        sampler = self._trace_sampler
        if sampler is None:
            return
        try:
            sampler.emit_always(stage=stage, trace_id=str(trace_id or ""), payload=payload)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass

    def _metrics_or_refresh(self):
        metrics = self._metrics
        if metrics is None:
            self._refresh_metrics_registry()
            return self._metrics
        owner_id = id(metrics)
        if owner_id != self._metrics_owner_id:
            self._refresh_metrics_registry()
            return self._metrics
        return metrics

    def _inc_dedup_hit_metric(self) -> None:
        if not self._metrics_enabled:
            return
        try:
            self._gateway_dedup_counter = (self._gateway_dedup_counter + 1) % self._gateway_dedup_sample_every
            if self._gateway_dedup_counter != 0:
                return
            metrics = self._metrics_or_refresh()
            if metrics is None:
                return
            metric = self._gateway_dedup_hits_metric or metrics.gateway_dedup_hits_total
            self._gateway_dedup_hits_metric = metric
            metric.inc()
        except Exception as exc:
            logger.debug("metrics_emit_failed", stage="dedup_hit", error=str(exc))

    async def _leader_lease_loop(self) -> None:
        while self.running and self._leader_lease is not None:
            try:
                await self._leader_lease_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                self._leader_is_active = False
            await asyncio.sleep(self._leader_lease_refresh_s)

    async def _leader_lease_tick(self) -> None:
        lease = self._leader_lease
        if lease is None:
            self._leader_is_active = True
            return
        try:
            self._leader_is_active = bool(await asyncio.to_thread(lease.tick))
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._leader_is_active = False

    def _is_dispatch_leader(self) -> bool:
        if self._leader_lease is None:
            return True
        return bool(self._leader_is_active)
