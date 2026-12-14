from dataclasses import dataclass
from enum import IntEnum
from typing import Any

# Reuse Side/TIF from strategy if possible, but execution might have broader enums
from hft_platform.contracts.strategy import Side


def require_open_orders(value: object) -> list[Any]:
    """Only the broker protocol's materialized list can prove an empty order book."""
    if not isinstance(value, list):
        raise ValueError("invalid open order snapshot")
    orders = value.copy()
    if any(trade is None for trade in orders):
        raise ValueError("missing open order")
    return orders


class OrderStatus(IntEnum):
    PENDING_SUBMIT = 0
    SUBMITTED = 1
    PARTIALLY_FILLED = 2
    FILLED = 3
    CANCELLED = 4
    FAILED = 5


@dataclass(slots=True)
class OrderEvent:
    """
    Normalized Order Status Update.
    """

    order_id: str  # Broker ID (ordno/seqno)
    strategy_id: str  # Derived from user_def or map
    symbol: str
    status: OrderStatus
    submitted_qty: int
    filled_qty: int
    remaining_qty: int
    price: int  # Fixed-point
    side: Side
    ingest_ts_ns: int  # Local receive time
    broker_ts_ns: int  # Broker event time
    client_order_id: str = ""  # Stable internal order key ("strategy_id:intent_id")

    # A failed modification describes the request, not the resting order.
    rejected_operation: str = ""


def is_order_terminal(event: Any) -> bool:
    status = event.status
    return (
        type(status) in (int, OrderStatus)
        and status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.FAILED)
        and not getattr(event, "rejected_operation", "")
    )


@dataclass(slots=True)
class FillEvent:
    """
    Trade Execution.
    """

    fill_id: str  # Broker deal ID
    account_id: str  # Broker Account ID
    order_id: str
    strategy_id: str
    symbol: str
    side: Side
    qty: int
    price: int  # Fixed-point (x10000)
    fee: int  # Fixed-point (x10000) NTD; ALL-IN charge = commission + tax (FeeBreakdown.total)
    tax: int  # Fixed-point (x10000) NTD; the tax part, ALREADY INCLUDED in fee: informational, never add to fee
    ingest_ts_ns: int
    match_ts_ns: int

    # TCA: passthrough from OrderCommand for slippage decomposition
    decision_price: int = 0  # LOB mid-price at signal time (x10000)
    arrival_price: int = 0  # Price at order submit time (x10000)
    client_order_id: str = ""  # Stable internal order key ("strategy_id:intent_id")
    # L8 (loop_v1): trace_id propagated from OrderIntent → OrderCommand →
    # FillEvent so OrderExplanationAssembler can join on (trace_id,
    # client_order_id). Default empty for legacy callers (broker DLQ replay,
    # phantom fills) — the assembler treats empty as "no explanation row".
    trace_id: str = ""


@dataclass(slots=True)
class PositionDelta:
    """
    Incremental update for Risk/UI.
    """

    account_id: str
    strategy_id: str
    symbol: str
    net_qty: int
    avg_price: int  # Fixed-point
    realized_pnl: int  # Fixed-point
    unrealized_pnl: int  # Fixed-point
    delta_source: str  # "FILL", "RECONCILE", "MARK"
