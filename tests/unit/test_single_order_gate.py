"""One order gate, whatever path the order took (risk redesign B2).

``OrderAdapter.execute`` holds the dispatch guards: platform reduce-only, the
circuit breakers, the rate limits, and now ``HFT_ORDER_MODE``. With the gateway
on, ``GatewayService`` used to put commands straight onto ``_api_queue`` and
skip all of them. These tests run the same guard through both paths and
require the same outcome.

The risk-engine fast path (FastGate) is covered here too:
it may not block an exit, and the Python price cap still applies.
"""

from __future__ import annotations

import asyncio
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    RiskDecision,
    Side,
    StormGuardState,
)
from hft_platform.core import timebase
from hft_platform.core.rate_limiter import PerSymbolRateResult
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.deadletter import RejectionReason


def _intent(intent_type: IntentType = IntentType.NEW, *, side: Side = Side.BUY, key: str = "k1") -> OrderIntent:
    return OrderIntent(
        intent_id=7,
        strategy_id="s1",
        symbol="TMFK6",
        intent_type=intent_type,
        side=side,
        price=46_600 * 10_000,
        qty=1,
        idempotency_key=key,
    )


def _cmd(intent: OrderIntent) -> OrderCommand:
    now = timebase.now_ns()
    return OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=now + 10_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=now,
    )


@pytest.fixture(autouse=True)
def _adapter_deps():
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as mm,
        patch("hft_platform.order.adapter.LatencyRecorder") as ml,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as md,
    ):
        mm.get.return_value = MagicMock()
        ml.get.return_value = MagicMock()
        md.return_value = AsyncMock()
        yield


def _adapter(tmp_path, monkeypatch, *, gateway_on: bool, order_mode: str = "sim"):
    from hft_platform.order.adapter import OrderAdapter

    monkeypatch.setenv("HFT_GATEWAY_ENABLED", "1" if gateway_on else "0")
    monkeypatch.setenv("HFT_ORDER_MODE", order_mode)
    cfg = tmp_path / "order_config.yaml"
    cfg.write_text("rate_limits: {}\ncircuit_breaker: {}\n")
    client = MagicMock(spec=["place_order", "get_exchange", "cancel_order", "update_order"])
    oa = OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(), broker_client=client)
    oa.per_symbol_rate_limiter = MagicMock()
    oa.per_symbol_rate_limiter.check.return_value = PerSymbolRateResult.OK
    oa.strategy_cb_mgr = MagicMock()
    oa.strategy_cb_mgr.is_open.return_value = False
    oa.circuit_breaker = MagicMock()
    oa.circuit_breaker.is_open.return_value = False
    oa.rate_limiter = MagicMock()
    oa.rate_limiter.check.return_value = True
    oa.shadow_sink = MagicMock()
    oa.shadow_sink.enabled = False
    oa.platform_degrade_controller = None
    oa._storm_guard = None
    oa._record_local_reject = MagicMock()
    # Accepted commands stay on ``_api_queue``: no worker drains it here.
    oa.running = True
    return oa


def _arm(oa, guard: str) -> None:
    if guard == "circuit_breaker":
        oa.circuit_breaker.is_open.return_value = True
    elif guard == "rate_limit":
        oa.rate_limiter.check.return_value = False
    elif guard == "platform_reduce_only":
        controller = MagicMock()
        controller.reduce_only_active = True
        controller.reference_net_qty_after_fills.return_value = 0
        oa.platform_degrade_controller = controller
    elif guard == "order_mode_disabled":
        oa._order_mode = "disabled"
    elif guard == "order_mode_sim_on_real_session":
        oa.client.mode = "real"
    else:
        raise AssertionError(guard)


def _gateway(oa) -> GatewayService:
    intent = _intent()
    risk_engine = MagicMock()
    risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
    risk_engine.create_command.side_effect = lambda i: _cmd(i)
    storm_guard = MagicMock()
    storm_guard.state = StormGuardState.NORMAL
    storm_guard.is_halt_exempt.return_value = False
    return GatewayService(
        channel=LocalIntentChannel(maxsize=8, ttl_ms=0),
        risk_engine=risk_engine,
        order_adapter=oa,
        exposure_store=ExposureStore(),
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=storm_guard,
        policy=GatewayPolicy(storm_guard=storm_guard),
    )


async def _via_gateway(oa) -> None:
    svc = _gateway(oa)
    await svc._process_envelope(IntentEnvelope(intent=_intent(), enqueued_ns=0, ack_token="t"))


async def _via_risk_engine_path(oa) -> None:
    await oa.execute(_cmd(_intent()))


_GUARDS = [
    ("circuit_breaker", RejectionReason.CIRCUIT_BREAKER),
    ("rate_limit", RejectionReason.RATE_LIMIT),
    ("platform_reduce_only", RejectionReason.PLATFORM_REDUCE_ONLY),
    ("order_mode_disabled", RejectionReason.ORDER_MODE),
    ("order_mode_sim_on_real_session", RejectionReason.ORDER_MODE),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_on", [False, True], ids=["gateway_off", "gateway_on"])
@pytest.mark.parametrize(("guard", "reason"), _GUARDS, ids=[g for g, _ in _GUARDS])
async def test_order_gate_refuses_the_same_order_with_gateway_on_and_off(
    tmp_path, monkeypatch, gateway_on, guard, reason
):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=gateway_on)
    _arm(oa, guard)

    await (_via_gateway(oa) if gateway_on else _via_risk_engine_path(oa))

    assert oa._api_queue.qsize() == 0, "a refused order reached the broker queue"
    oa._record_local_reject.assert_called_once()
    assert oa._record_local_reject.call_args.args[1] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_on", [False, True], ids=["gateway_off", "gateway_on"])
async def test_order_gate_passes_an_unguarded_order_on_both_paths(tmp_path, monkeypatch, gateway_on):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=gateway_on)

    await (_via_gateway(oa) if gateway_on else _via_risk_engine_path(oa))

    assert oa._api_queue.qsize() == 1
    oa._record_local_reject.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("guard", "reason"), _GUARDS, ids=[g for g, _ in _GUARDS])
async def test_gateway_refusal_releases_exposure_and_commits_dedup(tmp_path, monkeypatch, guard, reason):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    _arm(oa, guard)
    svc = _gateway(oa)

    await svc._process_envelope(IntentEnvelope(intent=_intent(key="kx"), enqueued_ns=0, ack_token="t"))

    rec = svc._dedup.check_or_reserve("kx")
    assert rec is not None and rec.approved is False and rec.reason_code == "ORDER_GATE_REJECT"
    assert svc._exposure.get_exposure("default", "s1", "TMFK6") == 0
    assert svc._exposure.get_global_notional() == 0
    assert svc._dispatched == 0 and svc._rejected == 1
    assert oa._api_queue.empty()
    assert oa._record_local_reject.call_args.args[1] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_gateway_uncertain_adapter_dispatch_retains_exposure(tmp_path, monkeypatch, raises):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    oa.running = False
    oa._dispatch_to_api = AsyncMock(side_effect=RuntimeError("unknown") if raises else None, return_value=False)
    svc = _gateway(oa)

    await svc._process_envelope(IntentEnvelope(intent=_intent(key="kx"), enqueued_ns=0, ack_token="t"))

    assert svc._exposure.get_exposure("default", "s1", "TMFK6") == 466_000_000
    assert svc._exposure.get_global_notional() == 466_000_000
    assert svc._dedup.check_or_reserve("kx") is not None
    oa._dispatch_to_api.assert_awaited_once()


@pytest.mark.asyncio
async def test_gateway_respects_adapter_execute_override_and_retains_unknown_exposure(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    oa.execute = AsyncMock(return_value=False)
    svc = _gateway(oa)

    await svc._process_envelope(IntentEnvelope(intent=_intent(key="kx"), enqueued_ns=0, ack_token="t"))

    oa.execute.assert_awaited_once()
    assert svc._exposure.get_global_notional() == 466_000_000


@pytest.mark.asyncio
async def test_gateway_local_amend_refusal_preserves_original_exposure(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    _arm(oa, "circuit_breaker")
    svc = _gateway(oa)
    exp_key = ExposureKey("default", "s1", "TMFK6")
    assert svc._exposure.check_and_update_typed(
        exp_key, intent_type=IntentType.NEW, price=400_000_000, qty=1, order_key="original"
    ) == (True, "OK")
    intent = _intent(IntentType.AMEND, key="amend")
    intent.target_order_id = "original"
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)

    await svc._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="t"))

    assert svc._exposure.get_global_notional() == 400_000_000
    assert svc._exposure.has_order("original")
    assert svc._dedup.check_or_reserve("amend").reason_code == "ORDER_GATE_REJECT"


# ── HFT_ORDER_MODE at dispatch ────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.FORCE_FLAT, IntentType.AMEND])
async def test_order_mode_disabled_refuses_every_order_but_a_cancel(tmp_path, monkeypatch, intent_type):
    oa = _adapter(tmp_path, monkeypatch, gateway_on=False, order_mode="disabled")

    accepted = await oa.execute(_cmd(_intent(intent_type)))

    assert accepted is False
    assert oa._api_queue.qsize() == 0
    assert oa._record_local_reject.call_args.args[1] == RejectionReason.ORDER_MODE


@pytest.mark.asyncio
async def test_order_mode_disabled_still_sends_a_cancel(tmp_path, monkeypatch):
    oa = _adapter(tmp_path, monkeypatch, gateway_on=False, order_mode="disabled")

    accepted = await oa.execute(_cmd(_intent(IntentType.CANCEL)))

    assert accepted is True
    assert oa._api_queue.qsize() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order_mode", "session", "refused"),
    [
        ("sim", "real", True),
        ("sim", "simulation", False),
        ("live", "real", False),
        ("real", "real", False),
    ],
)
async def test_order_mode_sim_refuses_a_real_session(tmp_path, monkeypatch, order_mode, session, refused):
    oa = _adapter(tmp_path, monkeypatch, gateway_on=False, order_mode=order_mode)
    oa.client.mode = session

    accepted = await oa.execute(_cmd(_intent(IntentType.FORCE_FLAT, side=Side.SELL)))

    assert accepted is not refused
    assert oa._api_queue.qsize() == (0 if refused else 1)


@pytest.mark.asyncio
async def test_order_mode_is_rechecked_at_the_broker_boundary(tmp_path, monkeypatch):
    """The HALT drain calls ``_dispatch_to_api`` directly, past ``execute``."""
    oa = _adapter(tmp_path, monkeypatch, gateway_on=False, order_mode="disabled")

    sent = await oa._dispatch_to_api(_cmd(_intent(IntentType.FORCE_FLAT, side=Side.SELL)))

    assert sent is False
    oa.client.place_order.assert_not_called()
    assert oa._record_local_reject.call_args.args[1] == RejectionReason.ORDER_MODE


def test_shioaji_facade_reports_its_session_mode():
    from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade

    facade = ShioajiClientFacade.__new__(ShioajiClientFacade)
    facade._client = MagicMock(mode="simulation")
    assert facade.mode == "simulation"


# ── Risk-engine fast paths ────────────────────────────────────────────────


def _engine(config: dict, position: int = 0):
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
    yaml.dump(config, tmp)
    tmp.close()
    with (
        patch("hft_platform.risk.engine.MetricsRegistry") as mock_mr,
        patch("hft_platform.risk.engine.LatencyRecorder") as mock_lr,
        patch("hft_platform.recorder.audit.get_audit_writer"),
    ):
        mock_mr.get.return_value = MagicMock()
        mock_lr.get.return_value = MagicMock()
        from hft_platform.risk.engine import RiskEngine

        return RiskEngine(
            config_path=tmp.name,
            intent_queue=asyncio.Queue(),
            order_queue=asyncio.Queue(),
            position_provider=lambda _symbol, _sid=None: position,
        )


_CFG = {
    "global_defaults": {"max_price_cap": 100_000.0, "tick_size": 1.0, "price_band_ticks": 1_000_000},
    "strategies": {},
}


def test_fast_gate_kill_flag_does_not_block_a_force_flat():
    engine = _engine(_CFG, position=1)
    engine._fast_gate = MagicMock()
    engine._fast_gate.check.return_value = (False, 1)  # FASTGATE_KILL_SWITCH

    flat = engine.evaluate(_intent(IntentType.FORCE_FLAT, side=Side.SELL))
    opener = engine.evaluate(_intent(IntentType.NEW, side=Side.BUY))

    assert flat.approved, flat.reason_code
    assert not opener.approved and opener.reason_code == "FASTGATE_KILL_SWITCH"


def test_fast_gate_kill_flag_does_not_block_a_reducing_order():
    engine = _engine(_CFG, position=1)
    engine._fast_gate = MagicMock()
    engine._fast_gate.check.return_value = (False, 1)

    cover = engine.evaluate(_intent(IntentType.NEW, side=Side.SELL))

    assert cover.approved, cover.reason_code
    engine._fast_gate.check.assert_not_called()


def test_per_root_price_cap_rejects_the_order():
    cfg = {"global_defaults": {**_CFG["global_defaults"], "max_price_cap_root_TMF": 40_000.0}, "strategies": {}}
    engine = _engine(cfg)

    decision = engine.evaluate(_intent(IntentType.NEW, side=Side.BUY))  # 46,600 > the 40,000 TMF cap

    assert not decision.approved
    assert "CAP" in str(decision.reason_code).upper()


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["queue_full", "shadow"])
async def test_gateway_local_refusal_commits_and_releases_once(tmp_path, monkeypatch, refusal):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    if refusal == "queue_full":
        oa._api_queue = asyncio.Queue(maxsize=1)
        oa._api_queue.put_nowait(_cmd(_intent(key="occupied")))
    else:
        oa.shadow_sink.enabled = True
    feedback = asyncio.Queue()
    oa.set_rejection_sink(feedback)
    svc = _gateway(oa)
    intent = _intent(key="refused")
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
    envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="t")

    await svc._process_envelope(envelope)
    await svc._process_envelope(envelope)

    record = svc._dedup.check_or_reserve_protected("refused")
    assert record.approved is False
    assert svc._exposure.global_notional == 0
    assert feedback.qsize() == 1
    oa.client.place_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["amend", "cancel", "amend_after_cancel"])
async def test_gateway_coalesced_amend_resolves_dedup_and_exposure(tmp_path, monkeypatch, replacement):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    svc = _gateway(oa)
    base = ExposureKey("default", "s1", "TMFK6")
    assert svc._exposure.check_and_update_typed(
        base, intent_type=IntentType.NEW, price=100, qty=1, order_key="original"
    ) == (True, "OK")

    async def submit(kind, key, price):
        intent = _intent(kind, key=key)
        intent.target_order_id = "original"
        intent.price = price
        svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
        await svc._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=key))
        cmd = oa._api_queue.get_nowait()
        oa._api_queue.task_done()
        oa._store_pending(cmd)

    if replacement == "amend_after_cancel":
        await submit(IntentType.CANCEL, "cancel", 0)
        await submit(IntentType.AMEND, "amend1", 200)
        dropped = "amend1"
        expected = 100
    else:
        await submit(IntentType.AMEND, "amend1", 200)
        await submit(IntentType.AMEND if replacement == "amend" else IntentType.CANCEL, "next", 300)
        dropped = "amend1"
        expected = 300 if replacement == "amend" else 100
    record = svc._dedup.check_or_reserve_protected(dropped)
    assert record is not None and record.approved is False
    assert svc._exposure.global_notional == expected


@pytest.mark.asyncio
async def test_gateway_priority_preemption_resolves_refused_new(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    oa._api_queue = asyncio.Queue(maxsize=1)
    feedback = asyncio.Queue()
    oa.set_rejection_sink(feedback)
    svc = _gateway(oa)
    first = _intent(key="new")
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=first)
    await svc._process_envelope(IntentEnvelope(intent=first, enqueued_ns=0, ack_token="new"))
    cancel = _intent(IntentType.CANCEL, key="cancel")
    cancel.target_order_id = "another"
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=cancel)
    await svc._process_envelope(IntentEnvelope(intent=cancel, enqueued_ns=0, ack_token="cancel"))
    assert svc._dedup.check_or_reserve_protected("new").approved is False
    assert svc._exposure.global_notional == 0
    assert feedback.qsize() == 1
    assert oa._api_queue.get_nowait().intent is cancel


@pytest.mark.asyncio
async def test_gateway_shadow_amend_does_not_release_new_pending_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    oa.shadow_sink.enabled = True
    feedback = asyncio.Queue()
    oa.set_rejection_sink(feedback)
    svc = _gateway(oa)
    key = ExposureKey("default", "s1", "TMFK6")
    assert svc._exposure.check_and_update_typed(
        key, intent_type=IntentType.NEW, price=100, qty=1, order_key="original"
    ) == (True, "OK")
    intent = _intent(IntentType.AMEND, key="amend")
    intent.target_order_id = "original"
    intent.price = 200
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
    await svc._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend"))
    assert feedback.empty()
    assert svc._exposure.global_notional == 100
    assert svc._dedup.check_or_reserve_protected("amend").approved is False


@pytest.mark.asyncio
async def test_gateway_untracked_amend_reserves_full_notional_and_queues(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    svc = _gateway(oa)
    key = ExposureKey("default", "s1", "TMFK6")
    assert svc._exposure.check_and_update_typed(
        key, intent_type=IntentType.NEW, price=100, qty=1, order_key="new-dedup-key"
    ) == (True, "OK")
    intent = _intent(IntentType.AMEND, key="amend-dedup-key")
    intent.target_order_id = "broker-order-id"
    intent.price = 200
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
    await svc._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend"))
    assert oa._api_queue.get_nowait().intent is intent
    assert svc._exposure.global_notional == 300
    assert svc._exposure.has_order("new-dedup-key")
    assert svc._exposure.has_order("broker-order-id")


@pytest.mark.asyncio
async def test_untracked_amend_local_refusal_reclaims_reservation_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    oa = _adapter(tmp_path, monkeypatch, gateway_on=True)
    oa._api_queue = asyncio.Queue(maxsize=1)
    oa._api_queue.put_nowait(_cmd(_intent(IntentType.CANCEL, key="occupied")))
    svc = _gateway(oa)
    svc._exposure._max_orders = 1
    intent = _intent(IntentType.AMEND, key="amend")
    intent.target_order_id = "unknown-original"
    intent.price = 200
    svc._risk_engine.evaluate.return_value = RiskDecision(approved=True, intent=intent)
    await svc._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend"))
    assert svc._dedup.check_or_reserve_protected("amend").approved is False
    assert svc._exposure.global_notional == 0
    assert not svc._exposure.has_order("unknown-original")
    key = ExposureKey("default", "s1", "TMFK6")
    assert svc._exposure.check_and_update_typed(
        key, intent_type=IntentType.NEW, price=100, qty=1, order_key="next"
    ) == (True, "OK")
