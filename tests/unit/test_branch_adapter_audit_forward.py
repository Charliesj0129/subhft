"""Branch tests for OrderAdapter._audit_log_order forwarding to the explanation assembler.

The assembler is observability-only. Each audit event must reach it under the
right key (the order's own key, or the cancel target's), a missing key must be
dropped, and nothing here may raise into the order path.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.order.adapter import OrderAdapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as get_dlq,
    ):
        registry.get.return_value = MagicMock()
        latency.get.return_value = MagicMock()
        get_dlq.return_value = AsyncMock()
        client = MagicMock()
        client.place_order = MagicMock(return_value={"seq_no": "A1", "ord_no": "B2"})
        client.cancel_order = MagicMock(return_value={})
        client.update_order = MagicMock(return_value={})
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


def _intent(
    intent_id: int = 1,
    strategy_id: str = "s1",
    symbol: str = "TMFL6",
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    qty: int = 1,
    price: int = 215_000_000,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=price,
        qty=qty,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1, created_ns: int = 0) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=created_ns,
    )


def _row(**fields: Any) -> dict[str, Any]:
    return dict(fields)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        pytest.param(
            _row(event="dispatched", intent_type="NEW", order_key="s1:1", qty=1),
            ("on_command", {"client_order_id": "s1:1"}),
            id="new_dispatched_goes_to_on_command",
        ),
        pytest.param(
            _row(event="dispatched", intent_type="CANCEL", order_key="s1:2", target_key="s1:1"),
            ("on_cancel", {"client_order_id": "s1:1"}),
            id="cancel_dispatched_recorded_on_target",
        ),
        pytest.param(
            _row(event="dispatched", intent_type="AMEND", order_key="s1:3", target_key="s1:1"),
            ("on_cancel", {"client_order_id": "s1:1"}),
            id="amend_dispatched_recorded_on_target",
        ),
        pytest.param(
            _row(event="cancel_no_op_already_inflight", order_key="s1:4", target_key="s1:1"),
            ("on_cancel", {"client_order_id": "s1:1"}),
            id="cancel_noop_inflight_recorded_on_target",
        ),
        pytest.param(
            _row(event="cancel_no_op_already_terminal", order_key="s1:5", target_key="s1:1"),
            ("on_cancel", {"client_order_id": "s1:1"}),
            id="cancel_noop_terminal_recorded_on_target",
        ),
        pytest.param(
            _row(event="dispatch_failed", intent_type="NEW", order_key="s1:6"),
            ("on_cancel", {"client_order_id": "s1:6"}),
            id="dispatch_failed_recorded_on_own_key",
        ),
    ],
)
def test_audit_log_forwards_event_to_assembler(adapter, row, expected):
    assembler = MagicMock()
    adapter._explanation_assembler = assembler
    method, kwargs = expected

    adapter._audit_log_order(row)

    called = getattr(assembler, method)
    called.assert_called_once()
    assert called.call_args.kwargs["client_order_id"] == kwargs["client_order_id"]
    payload = called.call_args.kwargs.get("command_payload", called.call_args.kwargs.get("cancel_payload"))
    assert payload == row
    other = "on_cancel" if method == "on_command" else "on_command"
    getattr(assembler, other).assert_not_called()


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(event="dispatched", intent_type="NEW"), id="missing_order_key"),
        pytest.param(_row(event="dispatched", intent_type="NEW", order_key=""), id="empty_order_key"),
        pytest.param(_row(event="dispatched", intent_type="CANCEL", order_key="s1:2"), id="cancel_without_target"),
        pytest.param(
            _row(event="dispatched", intent_type="AMEND", order_key="s1:3", target_key=""), id="amend_empty_target"
        ),
        pytest.param(_row(event="cancel_no_op_already_inflight", order_key="s1:4"), id="noop_inflight_without_target"),
        pytest.param(_row(event="cancel_no_op_already_terminal", order_key="s1:5"), id="noop_terminal_without_target"),
        pytest.param(_row(event="dispatched", intent_type="FORCE_FLAT", order_key="s1:7"), id="force_flat_dispatched"),
        pytest.param(_row(event="phantom_bound", intent_type="NEW", order_key="s1:8"), id="unrelated_event"),
    ],
)
def test_audit_log_drops_rows_the_assembler_cannot_key(adapter, row):
    assembler = MagicMock()
    adapter._explanation_assembler = assembler

    adapter._audit_log_order(row)

    assembler.on_command.assert_not_called()
    assembler.on_cancel.assert_not_called()


def test_audit_log_without_assembler_still_writes_audit_row(adapter):
    writer = MagicMock()
    adapter.set_audit_writer(writer)
    adapter.set_explanation_assembler(None)
    row = _row(event="dispatched", intent_type="NEW", order_key="s1:1")

    adapter._audit_log_order(row)

    writer.log_order.assert_called_once_with(row)


def test_audit_log_assembler_failure_does_not_reach_order_path(adapter):
    assembler = MagicMock()
    assembler.on_command.side_effect = RuntimeError("assembler down")
    adapter._explanation_assembler = assembler
    writer = MagicMock()
    adapter.set_audit_writer(writer)
    row = _row(event="dispatched", intent_type="NEW", order_key="s1:1")

    adapter._audit_log_order(row)

    assembler.on_command.assert_called_once()
    writer.log_order.assert_called_once_with(row)
