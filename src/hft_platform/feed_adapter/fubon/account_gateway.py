"""Fubon account and inventory queries.

Wraps the Fubon SDK (fubon_neo 2.5.0) futures/options accounting queries.
Provides both low-level SDK wrapper methods and BrokerProtocol-aligned methods.

Real shapes (introspected from the 2.5.0 wheel)::

    sdk.futopt_accounting.query_margin_equity(account)     -> Result[list[Equity]]
    sdk.futopt_accounting.query_hybrid_position(account)   -> Result[list[HybridPosition]]
    sdk.futopt_accounting.query_single_position(account)   -> Result[list[Position]]
    sdk.futopt_accounting.close_position_record(account, start_date, end_date=None)
                                                           -> Result[list[CloseRecord]]

Every call needs the trading ``Account`` returned by login and answers with a
``Result`` envelope.  A failed or malformed envelope raises here; the
BrokerProtocol methods turn that into "unknown" (``None``) rather than "empty",
because 2.5.0 reports a genuinely empty book as success with an empty list.

Position rows.  ``query_single_position`` answers one SDK ``Position`` per open leg: ``symbol`` is the
*product* code (``FITX``), ``expiry_date`` its month, ``buy_sell`` a pyo3 ``BSAction`` (no ``.name``,
``str()`` is ``BSAction.Buy``), ``orig_lots`` the held lots, ``tradable_lot`` the lots free to close and
``price`` the cost as a float.  Reconciliation, startup recovery and automatic restart recovery read
``code`` and ``quantity`` instead, so ``get_positions`` hands them :class:`FubonBrokerPosition`` records:
one per trading symbol (``FITX`` + ``202612`` -> ``TXFL6`` through the SDK's own ``convert_symbol``), the
signed net lots (long +, short -) and the volume-weighted cost as scaled int x10000.  A row that cannot be
read that way raises :class:`FubonPositionError`; ``get_positions`` turns the raise into ``None``
(unknown), never into a smaller or empty book.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from structlog import get_logger

from hft_platform.feed_adapter.fubon.execution_callbacks import FubonSymbolResolver
from hft_platform.feed_adapter.fubon.open_orders import _as_int, _get
from hft_platform.feed_adapter.fubon.order_codec import (
    FubonSdkResultError,
    _enum_name,
    float_price_to_scaled,
    unwrap_sdk_result,
)

logger = get_logger("feed_adapter.fubon.account_gateway")

_LONG_SIDES = frozenset({"b", "buy"})
_SHORT_SIDES = frozenset({"s", "sell"})


class FubonPositionError(ValueError):
    """A Fubon position row cannot be read as signed lots under one trading symbol."""


@dataclass(frozen=True, slots=True)
class FubonBrokerPosition:
    """One trading symbol's net broker position, in the shape reconciliation reads.

    ``quantity`` is signed int lots (long +, short -), so no ``direction`` travels with it: the
    reconciler rejects a signed quantity that also names a direction.  ``price`` is the volume-weighted
    cost of the rows on the net side as scaled int x10000, 0 when a row of that side carries none or the
    symbol is net flat.
    """

    code: str
    quantity: int
    price: int


def _side_sign(row: Any) -> int:
    """+1 for a buy leg, -1 for a sell leg; anything else is refused (pyo3 enums have no ``.name``)."""
    raw = _get(row, "buy_sell")
    text = "" if raw is None else _enum_name(raw).rpartition(".")[2].strip().lower()
    if text in _LONG_SIDES:
        return 1
    if text in _SHORT_SIDES:
        return -1
    raise FubonPositionError(f"position row has unknown direction {str(raw)[:32]!r}")


def _held_lots(row: Any) -> int:
    """``orig_lots`` as a non-negative int; a missing, fractional, negative or boolean count is refused.

    ``tradable_lot`` can lag ``orig_lots`` while a closing order rests, but never exceeds it; a row
    where it does is contradictory and refused.
    """
    lots = _as_int(_get(row, "orig_lots"))
    if lots is None or lots < 0:
        raise FubonPositionError(f"position row has unreadable orig_lots {str(_get(row, 'orig_lots'))[:32]!r}")
    tradable_raw = _get(row, "tradable_lot")
    if tradable_raw is not None:
        tradable = _as_int(tradable_raw)
        if tradable is None or tradable < 0 or tradable > lots:
            raise FubonPositionError(f"position row has tradable_lot {str(tradable_raw)[:32]!r} over orig_lots {lots}")
    return lots


def _scaled_cost(row: Any) -> int | None:
    """The row's cost price as scaled int x10000; None when it carries none, refused when unreadable."""
    raw = _get(row, "price")
    if raw is None:
        return None
    try:
        return float_price_to_scaled(raw)
    except ValueError as exc:
        raise FubonPositionError(f"position row has unreadable price {str(raw)[:32]!r}") from exc


def _net_side_cost(entries: list[tuple[int, int, int | None]], net: int) -> int:
    """Volume-weighted cost of the legs on the net side; 0 when flat or any of those legs has no price."""
    if net == 0:
        return 0
    side = [(lots, cost) for sign, lots, cost in entries if sign == (1 if net > 0 else -1)]
    if any(cost is None for _, cost in side):
        return 0
    return sum(lots * (cost or 0) for lots, cost in side) // sum(lots for lots, _ in side)


def translate_positions(rows: list[Any], symbols: FubonSymbolResolver) -> list[FubonBrokerPosition]:
    """Fold SDK ``Position`` rows into one :class:`FubonBrokerPosition` per trading symbol.

    Rows of one symbol are netted (a long and a short leg of the same contract offset); an empty list is an
    empty book.

    Raises:
        FubonPositionError: a row has an unknown direction, non-integer or contradictory lots, or an
            unreadable price.
        FubonSymbolConversionError: a row's product code cannot be converted to its trading symbol.
    """
    legs: dict[str, list[tuple[int, int, int | None]]] = {}
    for row in rows:
        code = symbols.resolve(row)
        legs.setdefault(code, []).append((_side_sign(row), _held_lots(row), _scaled_cost(row)))
    out: list[FubonBrokerPosition] = []
    for code, entries in legs.items():
        net = sum(sign * lots for sign, lots, _ in entries)
        out.append(FubonBrokerPosition(code=code, quantity=net, price=_net_side_cost(entries, net)))
    return out


class FubonAccountGateway:
    """Fubon futures/options account and position queries."""

    __slots__ = ("_sdk", "_account", "_symbols", "log")

    def __init__(self, sdk: Any, account: Any = None) -> None:
        self._sdk = sdk
        self._account = account
        self._symbols = FubonSymbolResolver(sdk)
        self.log = logger

    def set_account(self, account: Any) -> None:
        """Bind the trading account returned by login (every query needs it)."""
        self._account = account

    def _pick_account(self, account: Any = None) -> Any:
        """Return the SDK account to query.

        A BrokerProtocol caller may pass an account *id string*; the SDK needs
        its own ``Account`` object, so a string (or None) means the stored one.
        """
        picked = self._account if account is None or isinstance(account, str) else account
        if picked is None:
            raise RuntimeError("FubonAccountGateway: no trading account (login has not completed)")
        return picked

    def _query_list(self, method: str, *args: Any, account: Any = None) -> list[Any]:
        """Run ``sdk.futopt_accounting.<method>(account, *args)`` and return its list.

        Raises:
            FubonSdkResultError: failed envelope, or ``data`` is not a list (a
                missing answer is never read as an empty one).
        """
        if self._sdk is None:
            raise RuntimeError("FubonAccountGateway: no SDK")
        call = getattr(self._sdk.futopt_accounting, method)
        data = unwrap_sdk_result(call(self._pick_account(account), *args), method)
        if not isinstance(data, list):
            raise FubonSdkResultError(f"{method}: expected a list, got {type(data).__name__}")
        return data

    # ------------------------------------------------------------------ #
    # Low-level SDK wrappers
    # ------------------------------------------------------------------ #

    def get_margin(self, account: Any = None) -> list[Any]:
        """Get margin equity (``query_margin_equity``).

        Returns:
            List of ``Equity`` records (one per currency).
        """
        try:
            result = self._query_list("query_margin_equity", account=account)
            self.log.info("fubon_get_margin", count=len(result))
            return result
        except Exception as exc:
            self.log.error("fubon_get_margin_failed", error=str(exc))
            raise

    def get_single_positions(self, account: Any = None) -> list[Any]:
        """Get single-leg positions (``query_single_position``)."""
        try:
            result = self._query_list("query_single_position", account=account)
            self.log.info("fubon_get_single_positions", count=len(result))
            return result
        except Exception as exc:
            self.log.error("fubon_get_single_positions_failed", error=str(exc))
            raise

    def get_hybrid_positions(self, account: Any = None) -> list[Any]:
        """Get positions including spread combinations (``query_hybrid_position``)."""
        try:
            result = self._query_list("query_hybrid_position", account=account)
            self.log.info("fubon_get_hybrid_positions", count=len(result))
            return result
        except Exception as exc:
            self.log.error("fubon_get_hybrid_positions_failed", error=str(exc))
            raise

    # ------------------------------------------------------------------ #
    # BrokerProtocol-aligned methods
    # ------------------------------------------------------------------ #

    def get_positions(self) -> list[Any] | None:
        """Get positions (BrokerProtocol-aligned).

        Reads :meth:`get_single_positions` and folds its SDK rows into one
        :class:`FubonBrokerPosition` per trading symbol (signed net lots), the
        shape the platform's per-symbol reconciliation compares against.

        Returns:
            List of :class:`FubonBrokerPosition` (``[]`` = broker confirmed flat),
            or None when the broker state could not be read or a row could not be
            translated (unknown direction, non-integer lots, unconvertible symbol).
        """
        try:
            return translate_positions(self.get_single_positions(), self._symbols)
        except Exception as exc:
            self.log.error("fubon_get_positions_failed", error=str(exc))
            # Protocol: None = broker state unknown; [] = confirmed empty.
            # Failure must return None so reconciliation doesn't treat
            # "broker unreachable" as "confirmed no positions".
            return None

    def get_account_balance(self, account: Any = None) -> Any:
        """Get account balance (BrokerProtocol-aligned).

        Delegates to :meth:`get_margin` (the futures margin equity).

        Args:
            account: SDK ``Account`` to query; None or an id string uses the
                account stored at login.

        Returns:
            The list of ``Equity`` records, or empty dict on failure.
        """
        try:
            return self.get_margin(account)
        except Exception as exc:
            self.log.error("fubon_get_account_balance_failed", error=str(exc))
            return {}

    def list_position_detail(self, account: Any = None) -> list[Any]:
        """Query per-position detail incl. unrealized P&L (BrokerProtocol-aligned).

        Uses ``query_single_position``; each ``Position`` carries ``profit_or_loss``.

        Args:
            account: SDK ``Account``; None or an id string uses the stored account.

        Returns:
            List of position detail records, or ``[]`` on failure.
        """
        try:
            return self.get_single_positions(account)
        except Exception as exc:
            self.log.error("fubon_list_position_detail_failed", error=str(exc))
            return []

    def list_profit_loss(
        self,
        account: Any = None,
        begin_date: str | None = None,
        end_date: str | None = None,
    ) -> list[Any]:
        """Query closed-position (realized P&L) records (BrokerProtocol-aligned).

        Uses ``close_position_record(account, start_date, end_date=None)``; the
        dates are passed to the SDK as given.

        Args:
            account: SDK ``Account``; None or an id string uses the stored account.
            begin_date: Start date (required by the SDK).
            end_date: End date; omitted means today.

        Returns:
            List of ``CloseRecord`` records, or ``[]`` on failure.
        """
        if begin_date is None:
            self.log.warning("fubon_list_profit_loss_unavailable", reason="begin_date required")
            return []
        try:
            args: tuple[Any, ...] = (begin_date,) if end_date is None else (begin_date, end_date)
            result = self._query_list("close_position_record", *args, account=account)
            self.log.info(
                "fubon_list_profit_loss",
                count=len(result),
                begin_date=begin_date,
                end_date=end_date,
            )
            return result
        except Exception as exc:
            self.log.error(
                "fubon_list_profit_loss_failed",
                error=str(exc),
                begin_date=begin_date,
                end_date=end_date,
            )
            return []
