"""Open-order listing for the Fubon futures/options adapter.

``sdk.futopt.get_order_results(account, market_type)`` answers every order of the day, working,
cancelled and filled alike (the SDK's own docstring: "Get today's all orders; active, canceled, or
filled"), so the orders that still rest at the broker are found by status.  Each row is normalised
here into one :class:`FubonOrderRecord` and mapped to an explicit :class:`OrderState`::

    open      the order may still rest at the broker (status 0, 4 or 10)
    closed    proven finished: cancelled (30), cancelled after a partial fill (40), filled (50),
              failed (90), each with the fill evidence that status implies
    unknown   anything else: a status that is missing, not an integer or not in the table, or a
              closed status whose fill evidence is missing or contradicts it

Fail closed: the listing handed to automatic restart recovery holds every record that is not
``closed``, so an ``unknown`` order keeps the engine in HALT and recovery keeps retrying instead of
rearming.  Only 10 and 30 appear in the SDK's own docstring examples (a modified or new order with
status 10, a cancel with status 30).  0, 4, 40, 50 and 90 are not confirmed by any recorded response in
this repository; if the broker uses other codes the effect is a permanent HALT, never a rearm with a
live order, and ``scripts/roadmap/fubon_open_orders_probe.py`` prints every code the test
environment returns so the table can be confirmed or corrected.

Prices are scaled int x10000 (``after_price``, the working price), quantities are int lots, and the
exchange time (``date`` plus ``last_time``, read as Asia/Taipei wall clock) is kept as UTC epoch
nanoseconds next to its text.  The broker order number, sequence number and the ``user_def`` token
travel on the record; the raw SDK row is kept so a cancel can hand the SDK what it needs.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from structlog import get_logger

from hft_platform.feed_adapter.fubon.order_codec import _enum_name, float_price_to_scaled

logger = get_logger("feed_adapter.fubon.open_orders")

OPEN_ORDER_MARKETS: tuple[str, ...] = ("Future", "FutureNight", "Option", "OptionNight")

STATUS_RESERVED = 0
STATUS_RISK_CHECK = 4
STATUS_WORKING = 10
STATUS_CANCELLED = 30
STATUS_CANCELLED_AFTER_PARTIAL_FILL = 40
STATUS_FILLED = 50
STATUS_FAILED = 90

OPEN_STATUS_CODES: dict[int, str] = {
    STATUS_RESERVED: "reserved",
    STATUS_RISK_CHECK: "risk_check",
    STATUS_WORKING: "working",
}
CLOSED_STATUS_CODES: dict[int, str] = {
    STATUS_CANCELLED: "cancelled",
    STATUS_CANCELLED_AFTER_PARTIAL_FILL: "cancelled_after_partial_fill",
    STATUS_FILLED: "filled",
    STATUS_FAILED: "failed",
}

_EPOCH_ORDINAL = dt.date(1970, 1, 1).toordinal()
_SECONDS_PER_DAY = 86_400
_NS_PER_SECOND = 1_000_000_000
_TAIPEI_UTC_OFFSET_S = 8 * 3600


class OrderState(StrEnum):
    """Whether an order may still rest at the broker."""

    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FubonOrderRef:
    """The ``order`` view of a record: the ids and token the OrderAdapter reads from a listed order."""

    id: str
    seqno: str
    custom_field: str


@dataclass(frozen=True, slots=True)
class FubonOrderRecord:
    """One of today's Fubon futures/options orders, normalised.

    ``price`` is scaled int x10000 (0 when the row carries none), ``qty`` and ``filled_qty`` are
    int lots, ``exch_ts_ns`` is UTC epoch nanoseconds (0 when the row's date or time is missing or
    unreadable) and ``product`` is the product code as the SDK reports it (for example ``FITX``), not
    the trading symbol.  ``raw`` is the SDK row cancel and modify act on.
    """

    order_no: str
    seq_no: str
    order_id: str
    user_def: str
    product: str
    expiry_date: str
    side: str
    qty: int
    filled_qty: int
    price: int
    status_code: int | None
    state: OrderState
    market_type: str
    exch_time: str
    exch_ts_ns: int
    order: FubonOrderRef
    raw: Any

    @property
    def partially_filled(self) -> bool:
        """True while the order still works and some, not all, of its lots have filled."""
        return self.state is OrderState.OPEN and 0 < self.filled_qty < self.qty


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_int(value: Any) -> int | None:
    """An integer from an int, an integral float or a numeric string; None for anything else (bool included)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _closed_is_corroborated(code: int, filled_qty: int | None) -> bool:
    """A closed status counts only when the filled lots agree with it."""
    if code == STATUS_CANCELLED:
        return True
    if code in (STATUS_CANCELLED_AFTER_PARTIAL_FILL, STATUS_FILLED):
        return filled_qty is not None and filled_qty > 0
    return filled_qty is None or filled_qty == 0


def classify_order_status(status: Any, filled_qty: int | None) -> OrderState:
    """Map an order status code to open, closed or unknown; anything not proven closed is not closed."""
    code = _as_int(status)
    if code is None:
        return OrderState.UNKNOWN
    if code in OPEN_STATUS_CODES:
        return OrderState.OPEN
    if code in CLOSED_STATUS_CODES and _closed_is_corroborated(code, filled_qty):
        return OrderState.CLOSED
    return OrderState.UNKNOWN


def _side_text(raw: Any) -> str:
    """``Buy`` or ``Sell`` from a pyo3 ``BSAction`` (no ``.name``, ``str()`` is ``BSAction.Buy``), else its text."""
    if raw is None:
        return ""
    text = _enum_name(raw).strip()
    lowered = text.lower()
    if lowered in ("b", "buy"):
        return "Buy"
    if lowered in ("s", "sell"):
        return "Sell"
    return text


def _scaled_price(raw: Any) -> int:
    """A broker price as scaled int x10000 through its four-decimal text; 0 when absent or unreadable."""
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        return float_price_to_scaled(float(raw) if isinstance(raw, str) else raw)
    except (TypeError, ValueError):
        logger.warning("fubon_order_price_unreadable", value=str(raw)[:32])
        return 0


def exchange_ts_ns(date_text: Any, time_text: Any) -> int:
    """UTC epoch ns of a row's ``date`` (YYYY/MM/DD) and ``last_time`` (HH:MM:SS), Taipei clock; 0 if unreadable."""
    try:
        year, month, day = (int(part) for part in str(date_text).replace("-", "/").split("/"))
        hour, minute, second = (int(part) for part in str(time_text or "00:00:00").split(".")[0].split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
            return 0
        days = dt.date(year, month, day).toordinal() - _EPOCH_ORDINAL
    except (TypeError, ValueError, OverflowError):
        return 0
    seconds = days * _SECONDS_PER_DAY + hour * 3600 + minute * 60 + second
    return (seconds - _TAIPEI_UTC_OFFSET_S) * _NS_PER_SECOND


def normalize_order_result(raw: Any, queried_market: str = "") -> FubonOrderRecord:
    """Normalise one ``FutOptOrderResult`` row (object or dict).

    A field that is missing or unreadable falls back to an empty text or 0; a row whose status or fill
    evidence cannot be read comes out ``unknown``, which the listing keeps.
    """
    order_no = _text(_get(raw, "order_no"))
    seq_no = _text(_get(raw, "seq_no"))
    user_def = _text(_get(raw, "user_def"))
    lot = _as_int(_get(raw, "lot"))
    after_lot = _as_int(_get(raw, "after_lot"))
    filled = _as_int(_get(raw, "filled_lot"))
    status = _get(raw, "status")
    price_raw = _get(raw, "after_price")
    market = _get(raw, "market_type")
    row_date = _text(_get(raw, "date"))
    row_time = _text(_get(raw, "last_time"))
    if after_lot is not None and after_lot > 0:
        qty = after_lot
    else:
        qty = lot if lot is not None and lot > 0 else 0
    return FubonOrderRecord(
        order_no=order_no,
        seq_no=seq_no,
        order_id=order_no,
        user_def=user_def,
        product=_text(_get(raw, "symbol")),
        expiry_date=_text(_get(raw, "expiry_date")),
        side=_side_text(_get(raw, "buy_sell")),
        qty=qty,
        filled_qty=filled if filled is not None else 0,
        price=_scaled_price(price_raw if price_raw is not None else _get(raw, "price")),
        status_code=_as_int(status),
        state=classify_order_status(status, filled),
        market_type=_enum_name(market) if market is not None else queried_market,
        exch_time=f"{row_date} {row_time}".strip(),
        exch_ts_ns=exchange_ts_ns(row_date, row_time),
        order=FubonOrderRef(id=order_no, seqno=seq_no, custom_field=user_def),
        raw=raw,
    )
