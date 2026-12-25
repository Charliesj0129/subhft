"""OrderAdapter: each refusal before the broker says NOT_SENT, tells the strategy, and leaves no trace."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.order import adapter as adapter_module
from hft_platform.order.adapter import DispatchOutcome, OrderAdapter, PerSymbolRateResult

SYMBOL = "TMFR1"
SCALE = 10_000


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    config = tmp_path / "order.yaml"
    config.write_text("circuit_breaker:\n  threshold: 5\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    with patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange.return_value = "TAIFEX"
        order_adapter = OrderAdapter(str(config), asyncio.Queue(), client)
        order_adapter._broker_codec = MagicMock()
        order_adapter._metadata = SimpleNamespace(price_scale=lambda _symbol: SCALE)
        order_adapter.price_codec = SimpleNamespace(descale=lambda _symbol, price: price / SCALE)
        order_adapter._call_api = AsyncMock(return_value={"seq_no": "S1"})
        yield order_adapter


@pytest.fixture
def refused(monkeypatch):
    calls = AsyncMock()
    monkeypatch.setattr(OrderAdapter, "_reject_before_dispatch", calls)
    return calls


def _intent(side: Side = Side.BUY, qty: int = 1, kind: IntentType = IntentType.NEW, **fields) -> OrderIntent:
    return OrderIntent(1, "S", SYMBOL, kind, side, 100 * SCALE, qty, **fields)


def _cmd(intent: OrderIntent | None = None, state: int = 0, **fields) -> OrderCommand:
    return OrderCommand(7, intent or _intent(), 2**62, state, **fields)


def _guard(state: object = StormGuardState.NORMAL, exempt: bool = False) -> SimpleNamespace:
    return SimpleNamespace(state=state, is_halt_exempt=lambda _strategy: exempt, backpressure_blocks=lambda _i: False)


def _run(adapter: OrderAdapter, cmd: OrderCommand, prepare_only: bool = True):
    return asyncio.run(adapter.execute_with_outcome(cmd, prepare_only=prepare_only))


def test_a_broken_backpressure_probe_does_not_hold_orders(adapter) -> None:
    adapter._storm_guard = SimpleNamespace(backpressure_blocks=lambda _intent: 1 // 0)
    assert adapter._backpressure_blocks(_intent()) is False


@pytest.mark.parametrize("state", [0, 1, 2])
def test_every_known_state_below_halt_lets_a_new_order_through(adapter, refused, state) -> None:
    adapter._storm_guard = _guard(StormGuardState(state))
    assert _run(adapter, _cmd(state=0)) is True
    assert _run(adapter, _cmd(state=state)) is True
    refused.assert_not_awaited()


@pytest.mark.parametrize(
    ("stamped", "live", "reason"),
    [
        (4, 0, "dispatch_unknown_guard"),
        (0, 4, "dispatch_unknown_guard"),
        (3, 0, "dispatch_halt_reject"),
        (0, 3, "dispatch_halt_reject"),
    ],
)
def test_an_unknown_or_halted_guard_refuses_whichever_side_reports_it(adapter, refused, stamped, live, reason) -> None:
    adapter._storm_guard = _guard(live)
    assert _run(adapter, _cmd(state=stamped)) is DispatchOutcome.NOT_SENT
    assert refused.await_args.args[3] == reason


def test_a_halt_exempt_strategy_passes_a_halt_that_is_stamped_or_live(adapter, refused) -> None:
    adapter._storm_guard = _guard(StormGuardState.HALT, exempt=True)
    assert _run(adapter, _cmd(state=3)) is True


def _per_symbol_limit(adapter: OrderAdapter) -> None:
    adapter.per_symbol_rate_limiter = MagicMock()
    adapter.per_symbol_rate_limiter.check.return_value = PerSymbolRateResult.HARD


def _strategy_breaker(adapter: OrderAdapter) -> None:
    adapter.strategy_cb_mgr = MagicMock()
    adapter.strategy_cb_mgr.is_open.return_value = True


def _useless_client(adapter: OrderAdapter) -> None:
    adapter.client = SimpleNamespace(mode="simulation")


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (_per_symbol_limit, "per_symbol_rate_limit"),
        (_strategy_breaker, "strategy_circuit_breaker_open"),
        (_useless_client, "client_validation_failed"),
    ],
)
def test_a_local_refusal_is_reported_as_never_sent(adapter, refused, arrange, reason) -> None:
    arrange(adapter)
    assert _run(adapter, _cmd()) is DispatchOutcome.NOT_SENT
    assert refused.await_args.args[3] == reason


def test_a_client_that_cannot_place_orders_counts_as_a_failure(adapter, refused) -> None:
    _useless_client(adapter)
    _run(adapter, _cmd())
    assert adapter.circuit_breaker.failure_count == 1


def test_a_repeat_refused_for_a_full_window_is_booked(adapter, refused, monkeypatch) -> None:
    booked = MagicMock()
    monkeypatch.setattr(OrderAdapter, "_record_local_reject", booked)
    adapter._dedup_store = MagicMock()
    adapter._dedup_store.check_or_reserve_protected.return_value = SimpleNamespace(
        key="", reason_code="DEDUP_CAPACITY", approved=False
    )
    adapter.live_orders["S:1"] = {}
    assert _run(adapter, _cmd(_intent(idempotency_key="k"))) is False
    booked.assert_called_once()
    refused.assert_not_awaited()


class _Controller:
    def __init__(self, reference: int | None = None) -> None:
        self.reduce_only_active = True
        self.reference = reference

    def reference_net_qty_after_fills(self, _symbol: str, _local_net: int) -> int | None:
        return self.reference

    def allow_intent(self, **_fields) -> bool:
        return True


def test_an_accepted_close_uses_up_the_lot_it_closes(adapter, refused) -> None:
    adapter.platform_degrade_controller = _Controller(reference=1)
    adapter.position_store = SimpleNamespace(
        positions={"a": SimpleNamespace(symbol=SYMBOL, net_qty=1, strategy_id="S")}
    )
    adapter.running = False
    assert _run(adapter, _cmd(_intent(Side.SELL)), prepare_only=False) is True
    assert adapter._platform_reduce_only_new_order_allowed(_intent(Side.SELL)) is False


def test_an_unknown_reference_position_leaves_only_the_platform_book(adapter) -> None:
    adapter.platform_degrade_controller = _Controller(reference=None)
    assert adapter._platform_reduce_only_new_order_allowed(_intent(Side.SELL)) is False
    adapter.position_store = SimpleNamespace(
        positions={"a": SimpleNamespace(symbol=SYMBOL, net_qty=1, strategy_id="S")}
    )
    assert adapter._platform_reduce_only_new_order_allowed(_intent(Side.SELL)) is True
    assert adapter._platform_reduce_only_new_order_allowed(_intent(Side.BUY)) is False


def test_a_controller_without_a_mode_is_not_reduce_only(adapter) -> None:
    adapter.platform_degrade_controller = controller = _Controller(reference=1)
    del controller.reduce_only_active
    assert adapter._platform_degrade_allows(_intent(Side.BUY)) is True


@pytest.mark.parametrize(
    ("net", "side", "opens", "capacity"),
    [(1, Side.SELL, False, 1), (-1, Side.BUY, False, 1), (1, Side.BUY, True, 0), (0, Side.SELL, True, 0)],
)
def test_one_lot_can_be_closed(adapter, net, side, opens, capacity) -> None:
    adapter.platform_degrade_controller = _Controller(reference=net)
    assert adapter._intent_opens_risk(_intent(side)) is opens
    assert adapter._close_capacity(net, side) == capacity


def test_shadow_mode_counts_the_order_against_its_symbol(adapter, refused) -> None:
    adapter.shadow_sink = MagicMock(enabled=True)
    adapter.per_symbol_rate_limiter = MagicMock()
    assert _run(adapter, _cmd()) is DispatchOutcome.NOT_SENT
    adapter.per_symbol_rate_limiter.record.assert_called_once_with(SYMBOL)


@pytest.mark.parametrize("sent", [True, False])
def test_only_a_sent_order_commits_its_key_as_approved(adapter, refused, monkeypatch, sent) -> None:
    monkeypatch.setattr(OrderAdapter, "_dispatch_to_api", AsyncMock(return_value=sent))
    commit, latency = MagicMock(), MagicMock()
    monkeypatch.setattr(OrderAdapter, "_dedup_commit", commit)
    monkeypatch.setattr(OrderAdapter, "_record_queue_latency", latency)
    adapter.running = False
    cmd = _cmd(_intent(idempotency_key="k"), created_ns=5 if sent else 0)
    assert _run(adapter, cmd, prepare_only=False) is sent
    assert [call.args for call in commit.call_args_list] == ([("k", True, "OK", 7)] if sent else [])
    assert latency.called is sent


def test_an_allowed_order_mode_gives_an_empty_reason(adapter) -> None:
    assert adapter._order_mode_refusal(_intent(kind=IntentType.CANCEL)) == ""
    assert adapter._order_mode_refusal(_intent()) == ""


def test_a_position_without_a_quantity_or_price_counts_as_zero(adapter) -> None:
    adapter.position_store = SimpleNamespace(positions={"a": SimpleNamespace(symbol=SYMBOL)})
    assert adapter._platform_net_position_for_symbol(SYMBOL) == 0
    assert adapter._platform_reference_price_for_symbol(SYMBOL) == 0
    adapter.position_store = SimpleNamespace(positions={"a": SimpleNamespace(symbol=SYMBOL, avg_price_scaled=None)})
    assert adapter._platform_reference_price_for_symbol(SYMBOL) == 0


@pytest.mark.parametrize(("reference", "requested", "price"), [(5, 1, 1), (1, 0, SCALE + 1), (2 * SCALE, 0, 3 * SCALE)])
def test_a_forced_buy_is_priced_at_least_one_point_above_the_reference(adapter, reference, requested, price) -> None:
    positions = {"a": SimpleNamespace(symbol=SYMBOL, avg_price_scaled=reference)}
    adapter.position_store = SimpleNamespace(positions=positions)
    assert adapter._force_flat_price(SYMBOL, Side.BUY, requested) == price


@pytest.mark.parametrize(("late_ns", "allowed"), [(0, True), (1, False)])
def test_an_order_may_still_go_at_its_deadline(adapter, monkeypatch, late_ns, allowed) -> None:
    adapter._admission = owner = object()
    adapter._storm_guard = _guard()
    monkeypatch.setattr(adapter_module.time, "monotonic_ns", lambda: 2**62 + late_ns)
    assert adapter._send_guard(_cmd(), owner) is allowed


@pytest.mark.parametrize(
    ("state", "exempt", "net", "allowed"),
    [
        (0, False, 0, True),
        (1, False, 0, True),
        (2, False, 0, True),
        (3, False, 0, False),
        (3, True, 0, True),
        (3, False, 1, True),
        (4, False, 0, False),
        (1.0, False, 0, False),
        (True, False, 0, False),
        (None, False, 0, False),
    ],
)
def test_the_last_guard_reads_only_a_known_state(adapter, monkeypatch, state, exempt, net, allowed) -> None:
    adapter._admission = owner = object()
    adapter._storm_guard = _guard(state, exempt)
    monkeypatch.setattr(OrderAdapter, "_intent_reduces_position", lambda _self, _intent: net > 0)
    assert adapter._send_guard(_cmd(), owner) is allowed


@pytest.mark.parametrize("repeat", [False, True])
def test_a_new_order_without_its_reservation_is_refused(adapter, refused, repeat) -> None:
    adapter._admission = SimpleNamespace(matches_unsent=lambda _cmd: False)
    if repeat:
        adapter.live_orders["S:1"] = {}
    assert asyncio.run(adapter._dispatch_to_api(_cmd())) is False
    assert refused.await_count == (0 if repeat else 1)
    adapter._call_api.assert_not_awaited()


def test_an_order_without_a_codec_resolves_its_key_as_refused(adapter, refused, monkeypatch) -> None:
    commit = MagicMock()
    monkeypatch.setattr(OrderAdapter, "_dedup_commit", commit)
    adapter._broker_codec = None
    assert asyncio.run(adapter._dispatch_to_api(_cmd(_intent(idempotency_key="k")))) is False
    commit.assert_called_once_with("k", False, "no_broker_codec", 7)


def test_an_unbounded_gateway_order_resolves_its_key_as_refused(adapter, refused) -> None:
    adapter._gateway_enabled = True
    adapter._gateway_dedup = MagicMock()
    adapter._gateway_exposure = None
    intent = _intent(idempotency_key="k", price_type="MKT", tif=TIF.IOC)
    assert asyncio.run(adapter._dispatch_to_api(_cmd(intent))) is False
    adapter._gateway_dedup.commit.assert_called_once_with("k", False, "gateway_unbounded_market_order", 0)


def _assert_no_trace(adapter: OrderAdapter) -> None:
    adapter._call_api.assert_not_awaited()
    assert adapter.live_orders == {}
    assert adapter._live_order_intents == {}
    assert adapter._pending_order_keys == set()
    assert adapter._pending_fill_index == {}


def test_a_resting_market_order_is_refused_without_a_trace(adapter) -> None:
    assert asyncio.run(adapter._dispatch_to_api(_cmd(_intent(price_type="MKT", tif=TIF.ROD)))) is False
    _assert_no_trace(adapter)


@pytest.mark.parametrize("certificate", [{"ca_active": False}, {}])
def test_a_required_certificate_that_is_not_active_refuses_without_a_trace(adapter, certificate) -> None:
    adapter.client = SimpleNamespace(mode="", activate_ca=True, **certificate)
    assert asyncio.run(adapter._dispatch_to_api(_cmd())) is False
    _assert_no_trace(adapter)


@pytest.mark.parametrize(
    "client", [{"mode": "simulation", "activate_ca": True}, {"mode": "", "activate_ca": False}, {"mode": ""}]
)
def test_a_certificate_is_not_asked_for_where_it_is_not_used(adapter, client) -> None:
    pending = []

    async def call_api(*_args, **_kwargs):
        pending.extend(adapter._pending_order_keys)
        return {"seq_no": "S1"}

    adapter._call_api = call_api
    adapter.client = SimpleNamespace(**client, place_order=MagicMock())
    assert asyncio.run(adapter._dispatch_to_api(_cmd())) is True
    assert pending == ["S:1"]
