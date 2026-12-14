"""Shared limits for broker fills and their persisted retry records."""

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side

MAX_I64 = (1 << 63) - 1


def validate_fill(fill: FillEvent) -> None:
    """Reject invalid values before replay. Zero timestamps are allowed on legacy rows."""
    if not isinstance(fill.side, Side):
        raise ValueError("invalid fill side")
    if type(fill.qty) is not int or not 0 < fill.qty <= MAX_I64:
        raise ValueError("invalid fill quantity")
    for value in (fill.price, fill.match_ts_ns, fill.ingest_ts_ns, fill.decision_price, fill.arrival_price):
        if type(value) is not int or not 0 <= value <= MAX_I64:
            raise ValueError("invalid fill price or timestamp")
    for charge in (fill.fee, fill.tax):
        if type(charge) is not int or not -MAX_I64 - 1 <= charge <= MAX_I64:
            raise ValueError("invalid fill charge")
    for identifier in (fill.symbol, fill.account_id):
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("missing fill identity")
    for text in (fill.fill_id, fill.order_id, fill.strategy_id, fill.client_order_id, fill.trace_id):
        if not isinstance(text, str):
            raise ValueError("invalid fill identity")
