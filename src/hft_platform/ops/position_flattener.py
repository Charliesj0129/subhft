from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import structlog

from hft_platform.contracts.constants import FLATTENER_STRATEGY_ID
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core import timebase

logger = structlog.get_logger("position_flattener")


@dataclass(slots=True)
class FlattenResult:
    submitted: int = 0
    partially_closed: int = 0
    failed: int = 0
    failed_symbols: list[str] = field(default_factory=list)

    @property
    def fully_closed(self) -> int:
        """Backwards-compatible alias. Note: these are submitted, not confirmed fills."""
        return self.submitted


def flatten_error(result: Any) -> RuntimeError | None:
    """An error for a flatten that left a position or an order open, for callers that retry; None when it did not."""
    failed = getattr(result, "failed", 0)
    if not isinstance(failed, int) or failed <= 0:
        return None
    return RuntimeError(f"flatten left {failed} open: {', '.join(getattr(result, 'failed_symbols', []))}")


class PositionFlattener:
    __slots__ = ("_position_store", "_order_adapter", "_flatten_deadline_s", "_intent_counter")

    def __init__(
        self,
        position_store: Any,
        order_adapter: Any,
        flatten_deadline_s: int = 120,
    ) -> None:
        self._position_store = position_store
        self._order_adapter = order_adapter
        self._flatten_deadline_s = flatten_deadline_s
        self._intent_counter = 0

    async def flatten_all(self) -> FlattenResult:
        """End every order and flatten all open positions."""
        return await self._flatten_symbols(None)

    async def flatten_track(self, track_id: str, symbols: list[str]) -> FlattenResult:
        """End the orders on a track's symbols and flatten their positions."""
        return await self._flatten_symbols(symbols)

    async def flatten_strategy(self, strategy_id: str) -> FlattenResult:
        """Flatten every position: the position store is not asked per strategy."""
        return await self._flatten_symbols(None)

    def _get_open_positions(self) -> dict[str, int]:
        """Get all non-zero positions from the position store."""
        store = self._position_store
        if hasattr(store, "get_open_positions"):
            raw_positions = store.get_open_positions()
            return {symbol: int(qty) for symbol, qty in raw_positions.items() if int(qty) != 0}
        # Fallback: iterate the store's positions, including lots carried
        # across a restart that no fill has merged yet.
        open_view = getattr(store, "snapshot_open_positions", None)
        if callable(open_view) or hasattr(store, "positions"):
            positions: dict[str, int] = {}
            source = open_view() if callable(open_view) else store.positions
            for pos in source.values():
                symbol = getattr(pos, "symbol", "")
                net_qty = int(getattr(pos, "net_qty", pos) or 0)
                if symbol and net_qty != 0:
                    positions[symbol] = positions.get(symbol, 0) + net_qty
            return positions
        return {}

    async def _flatten_symbols(self, symbols: list[str] | None) -> FlattenResult:
        """End the orders on *symbols* (None: all), then close every position left on them.

        Orders end first, also on a symbol that holds nothing: one that stays could open a position again. A
        position that closed while they ended counts as submitted. An order that would not end counts as failed.

        A failed submit is retried once; a symbol whose retry succeeds counts as partly
        closed. A symbol whose intent could not even be built sent nothing and failed, and so did one the
        adapter refused; that one is not sent again, because a send that timed out may have reached the broker.
        """
        result = FlattenResult()
        held = self._positions_on(symbols)
        targets = list(held)

        try:
            async with asyncio.timeout(self._flatten_deadline_s):
                if not await self._cancel_pending(symbols):
                    result.failed += 1
                    result.failed_symbols.append("RESTING_ORDERS")
                if held:
                    await asyncio.sleep(0.1)  # Brief pause for cancel confirmations
                positions = self._positions_on(symbols)
                targets = list(held | positions)

                for symbol in targets:
                    qty = positions.get(symbol, 0)
                    if qty == 0:
                        result.submitted += 1
                        continue

                    close_side = Side.SELL if qty > 0 else Side.BUY
                    close_qty = abs(qty)

                    intent: OrderIntent | None = None
                    try:
                        self._intent_counter += 1
                        intent = OrderIntent(
                            intent_id=self._intent_counter,
                            strategy_id=FLATTENER_STRATEGY_ID,
                            symbol=symbol,
                            intent_type=IntentType.FORCE_FLAT,
                            side=close_side,
                            price=0,  # market order (price=0 convention)
                            qty=close_qty,
                            timestamp_ns=timebase.now_ns(),
                        )
                        if await self._submit_intent(intent):
                            result.submitted += 1
                        else:
                            logger.error("flatten_symbol_not_sent", symbol=symbol)
                            result.failed += 1
                            result.failed_symbols.append(symbol)
                    except Exception as e:
                        logger.error("flatten_symbol_failed", symbol=symbol, error=str(e))
                        try:
                            if intent is None:
                                raise RuntimeError("flatten intent could not be built") from e
                            if not await self._submit_intent(intent):
                                raise RuntimeError("flatten intent was not sent") from e
                            result.partially_closed += 1
                        except Exception:
                            result.failed += 1
                            result.failed_symbols.append(symbol)

        except TimeoutError:
            logger.error("flatten_timeout", deadline_s=self._flatten_deadline_s)
            # Count remaining unflatten symbols as failed
            closing_failed = result.failed - ("RESTING_ORDERS" in result.failed_symbols)
            result.failed += len(targets) - result.submitted - result.partially_closed - closing_failed

        return result

    def _positions_on(self, symbols: list[str] | None) -> dict[str, int]:
        positions = self._get_open_positions()
        return positions if symbols is None else {s: q for s, q in positions.items() if s in symbols}

    async def _cancel_pending(self, symbols: list[str] | None) -> bool:
        """End the orders on the given symbols, None for all; False when the adapter says some are still live."""
        adapter = self._order_adapter
        still_live: object = 0
        if hasattr(adapter, "cancel_all_for_symbols"):
            still_live = await adapter.cancel_all_for_symbols(symbols)
        elif hasattr(adapter, "cancel_all"):
            await adapter.cancel_all()
        return not (isinstance(still_live, int) and still_live > 0)

    async def _submit_intent(self, intent: OrderIntent) -> bool:
        """Submit a FORCE_FLAT intent through the order adapter; False when the adapter says it sent nothing."""
        adapter = self._order_adapter
        if hasattr(adapter, "submit_intent"):
            return await adapter.submit_intent(intent) is not False
        else:
            raise RuntimeError("OrderAdapter has no submit_intent method")
