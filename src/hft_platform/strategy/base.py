import os
from abc import ABC
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Union

from structlog import get_logger

# Fill/Order Events might be imported from contracts or events
from hft_platform.contracts.execution import FillEvent, OrderEvent, is_order_terminal
from hft_platform.contracts.ref import ContractFamily
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, RiskFeedback, Side
from hft_platform.core.timebase import now_ns as _now_ns
from hft_platform.events import BidAskEvent, FeatureUpdateEvent, GapEvent, LOBStatsEvent, TickEvent
from hft_platform.feature.engine import (
    QUALITY_FLAG_GAP,
    QUALITY_FLAG_OUT_OF_ORDER,
    QUALITY_FLAG_STATE_RESET,
    _StatsTupleProxy,
)

# Mask of quality flags that indicate corrupted/unreliable feature data.
# PARTIAL (warmup incomplete) is acceptable — strategies may use partial data.
# STALE_INPUT is acceptable — features computed from slightly old input.
QUALITY_FLAGS_CORRUPT = QUALITY_FLAG_GAP | QUALITY_FLAG_STATE_RESET | QUALITY_FLAG_OUT_OF_ORDER

logger = get_logger("strategy")

# When HFT_STRICT_PRICE_MODE=1, float prices raise TypeError instead of warning.
# Enables CI enforcement of the Precision Law (no float prices in production).
_STRICT_PRICE = os.getenv("HFT_STRICT_PRICE_MODE", "1") == "1"


class StrategyContext:
    """Read-only context passed to strategy."""

    __slots__ = (
        "positions",
        "strategy_id",
        "_intent_factory",
        "_price_scaler",
        "_lob_source",
        "_lob_l1_source",
        "_feature_source",
        "_feature_view_source",
        "_feature_set_source",
        "_feature_profile_source",
        "_feature_tuple_get",
        "_feature_staleness_source",
        "_staleness_counter",
        "_publish_sink",
    )

    def __init__(
        self,
        positions,
        strategy_id: str,
        intent_factory: Callable[..., OrderIntent],
        price_scaler: Callable[[str, int | Decimal], int],
        lob_source: Callable[[str], Optional[Dict]] | None = None,
        lob_l1_source: Callable[[str], Optional[tuple]] | None = None,
        feature_source: Callable[[str, str], Optional[int | float]] | None = None,
        feature_view_source: Callable[[str], Optional[Dict]] | None = None,
        feature_set_source: Callable[[], str] | None = None,
        feature_profile_source: Callable[[], str | None] | None = None,
        feature_tuple_source: Callable[[str], Optional[tuple]] | None = None,
        feature_staleness_source: Callable[[str], Optional[int]] | None = None,
        staleness_counter: Any = None,
        publish_sink: Callable[[str, dict], None] | None = None,
    ):
        self.positions = positions
        self.strategy_id = strategy_id
        self._intent_factory = intent_factory
        self._price_scaler = price_scaler
        self._lob_source = lob_source
        self._lob_l1_source = lob_l1_source
        self._feature_source = feature_source
        self._feature_view_source = feature_view_source
        self._feature_set_source = feature_set_source
        self._feature_profile_source = feature_profile_source
        self._feature_tuple_get = feature_tuple_source
        self._feature_staleness_source = feature_staleness_source
        self._staleness_counter = staleness_counter
        self._publish_sink = publish_sink

    def place_order(
        self,
        *,
        symbol: str,
        side: Side,
        price: int | Decimal,
        qty: int,
        tif: TIF = TIF.LIMIT,
        intent_type: IntentType = IntentType.NEW,
        target_order_id: Optional[str] = None,
        price_type: str = "LMT",
    ) -> OrderIntent:
        # Auto-scaling convenience: int = already scaled, Decimal = needs scaling
        if isinstance(price, int):
            scaled_price = price
        elif isinstance(price, Decimal):
            scaled_price = self.scale_price(symbol, price)
        else:
            # Legacy float support — raise in strict mode, warn otherwise.
            if _STRICT_PRICE:
                raise TypeError(
                    f"Float price rejected (HFT_STRICT_PRICE_MODE=1): "
                    f"symbol={symbol!r} price={price!r} — use int (scaled) or Decimal"
                )
            logger.warning(
                "Float price deprecated - use int (scaled) or Decimal",
                symbol=symbol,
                price=price,
            )
            scaled_price = self.scale_price(symbol, Decimal(str(price)))

        return self._intent_factory(
            strategy_id=self.strategy_id,
            symbol=symbol,
            side=side,
            price=scaled_price,
            qty=qty,
            tif=tif,
            intent_type=intent_type,
            target_order_id=target_order_id,
            price_type=price_type,
        )

    def scale_price(self, symbol: str, price: int | Decimal) -> int:
        return self._price_scaler(symbol, price)

    def get_l1_scaled(self, symbol: str) -> Optional[tuple]:
        """Preferred L1 fast path over dict snapshots.

        Returns a tuple:
          (timestamp_ns, best_bid, best_ask, mid_price_x2, spread_scaled, bid_depth, ask_depth)
        All price fields are scaled integers.
        """
        if self._lob_l1_source is None:
            return None
        return self._lob_l1_source(symbol)

    def get_feature(self, symbol: str, feature_id: str) -> Optional[int | float]:
        if self._feature_source is None:
            return None
        return self._feature_source(symbol, feature_id)

    def is_feature_stale(self, symbol: str, max_age_ns: int) -> bool:
        """Return True if feature data for *symbol* is older than *max_age_ns* or was never updated."""
        if self._feature_staleness_source is None:
            return True
        ts = self._feature_staleness_source(symbol)
        if ts is None:
            stale = True
        else:
            stale = (_now_ns() - ts) > max_age_ns
        if stale and self._staleness_counter is not None:
            try:
                self._staleness_counter.inc()
            except Exception:  # noqa: BLE001
                pass
        return stale

    def get_feature_view(self, symbol: str) -> Optional[Dict]:
        if self._feature_view_source is None:
            return None
        return self._feature_view_source(symbol)

    def get_feature_tuple(self, symbol: str) -> Optional[tuple]:
        if self._feature_tuple_get is None:
            return None
        return self._feature_tuple_get(symbol)

    def get_feature_set_id(self) -> Optional[str]:
        if self._feature_set_source is None:
            return None
        try:
            return self._feature_set_source()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return None

    def get_feature_profile_id(self) -> Optional[str]:
        if self._feature_profile_source is None:
            return None
        try:
            return self._feature_profile_source()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return None

    def publish_state(self, channel: str, payload: dict) -> None:
        """Non-blocking publish to monitoring. Drops on backpressure."""
        if self._publish_sink is not None:
            try:
                self._publish_sink(channel, payload)
            except Exception:
                pass


class BaseStrategy(ABC):
    """
    High-level Strategy SDK.
    """

    def __init__(self, strategy_id: str, **kwargs):
        self.strategy_id = strategy_id
        self.config = kwargs

        subs = kwargs.get("subscribe_symbols") or kwargs.get("symbols") or []
        self.symbols = set(subs)
        # Populated by StrategyRegistry from ``contract_families`` in
        # strategies.yaml and read by StrategyRunner to bind a family to a
        # concrete month. Declared here because handle_event's dispatch guard
        # depends on it existing: a strategy that declares a family but has no
        # binding yet must not be handed the whole bus.
        self.contract_families: tuple[ContractFamily, ...] = ()
        self.enabled = True

        self.ctx: Optional[StrategyContext] = None
        self._generated_intents: List[OrderIntent] = []
        self._cancel_inflight_targets: set[str] = set()
        # Market-data events dropped because a declared contract family has no
        # concrete binding yet. Non-zero after the boot window means the
        # resolver never bound the family and the strategy is silent by design.
        self._unbound_dispatch_skipped = 0

    # --- Event Handlers ---

    def on_tick(self, event: TickEvent) -> None:
        """Handle Tick Data."""
        pass

    def on_book_update(self, event: BidAskEvent) -> None:
        """Handle LOB Incremental Updates."""
        pass

    def on_stats(self, event: LOBStatsEvent) -> None:
        """Handle Derived LOB Stats (Mid, Spread)."""
        pass

    def on_features(self, event: FeatureUpdateEvent) -> None:
        """Handle shared feature-plane updates (optional)."""
        pass

    @staticmethod
    def _should_use_features(event: FeatureUpdateEvent) -> bool:
        """Return True if feature quality_flags indicate usable data.

        Rejects GAP, STATE_RESET, and OUT_OF_ORDER flags.
        Accepts PARTIAL and STALE_INPUT (safe for conservative use).
        """
        return (event.quality_flags & QUALITY_FLAGS_CORRUPT) == 0

    def on_fill(self, event: FillEvent) -> None:
        """Handle Fill Reports."""
        pass

    def on_order(self, event: OrderEvent) -> None:
        """Handle Order Status Updates."""
        pass

    def on_gap(self, event: "GapEvent") -> None:
        """Called when RingBufferBus overflow caused missed events.

        Strategies should override this to reset stale internal state
        (e.g. re-request LOB snapshot, clear rolling accumulators).
        Default implementation is a no-op.
        """
        pass

    def on_risk_feedback(self, feedback: "RiskFeedback") -> None:
        """Called when RiskEngine rejects an OrderIntent from this strategy."""
        pass

    # --- Internal Dispatch ---

    def handle_event(
        self,
        ctx: StrategyContext,
        event: Union[TickEvent, BidAskEvent, LOBStatsEvent, FeatureUpdateEvent, FillEvent, OrderEvent, "GapEvent"],
    ) -> List[OrderIntent]:
        self.ctx = ctx
        self._generated_intents.clear()

        # Auto-filter market data by symbol. Fills and orders are exempt: a
        # strategy cares about its own executions regardless of the symbol
        # list (e.g. closing a legacy position on a rolled-off month), and the
        # runner handles targeted private dispatch.
        if hasattr(event, "symbol") and not isinstance(event, (FillEvent, OrderEvent)):
            if self.symbols:
                if event.symbol not in self.symbols:
                    return []
            elif self.contract_families:
                # The strategy declared a family scope, but the resolver has
                # not bound it to a concrete month yet -- the boot window
                # before the first resolve, or a rebind that resolved to
                # nothing. An empty set here means "not bound", NOT "every
                # symbol". Reading it as a wildcard hands a single-instrument
                # strategy the entire bus, and it then prices an unrelated
                # instrument on its own tick grid: on 2026-08-23 R47_MAKER_TMF
                # quoted TXO40900U6 at -20000 (its widening terms are whole
                # TXF points, larger than the option's whole premium) 2.4 s
                # before the TMF binding landed. Fail closed until it does.
                if not self._unbound_dispatch_skipped:
                    logger.warning(
                        "strategy_market_data_skipped_unbound_family",
                        strategy_id=self.strategy_id,
                        symbol=getattr(event, "symbol", ""),
                        families=[str(f) for f in self.contract_families],
                    )
                self._unbound_dispatch_skipped += 1
                return []

        if isinstance(event, (OrderEvent, FillEvent)) and self._consume_execution_feedback(event):
            return []

        if isinstance(event, TickEvent):
            self.on_tick(event)
        elif isinstance(event, BidAskEvent):
            self.on_book_update(event)
        elif isinstance(event, LOBStatsEvent):
            self.on_stats(event)
        elif isinstance(event, tuple) and event and event[0] == "lobstats":
            self.on_stats(_StatsTupleProxy(event))
        elif isinstance(event, FeatureUpdateEvent):
            self.on_features(event)
        elif isinstance(event, GapEvent):
            self.on_gap(event)
        elif isinstance(event, FillEvent):
            self.on_fill(event)
        elif isinstance(event, OrderEvent):
            self.on_order(event)

        return list(self._generated_intents)

    # --- Actions ---

    def buy(self, symbol: str, price: int | Decimal, qty: int, tif: TIF = TIF.LIMIT):
        self._place(symbol, Side.BUY, price, qty, tif)

    def sell(self, symbol: str, price: int | Decimal, qty: int, tif: TIF = TIF.LIMIT):
        self._place(symbol, Side.SELL, price, qty, tif)

    def cancel(self, symbol: str, order_id: str):
        if not self.ctx:
            return
        target_order_id = str(order_id)
        if target_order_id in self._cancel_inflight_targets:
            return
        self._cancel_inflight_targets.add(target_order_id)
        intent = self.ctx.place_order(
            symbol=symbol, side=Side.BUY, price=0, qty=0, intent_type=IntentType.CANCEL, target_order_id=target_order_id
        )
        self._generated_intents.append(intent)

    def _consume_execution_feedback(self, event: OrderEvent | FillEvent) -> bool:
        """A failed change request cannot terminate the underlying order."""
        if isinstance(event, FillEvent) or is_order_terminal(event):
            self._clear_cancel_inflight_target(event.order_id)
            return False
        if event.rejected_operation == "CANCEL":
            self._clear_cancel_inflight_target(event.order_id)
        return bool(event.rejected_operation)

    def _clear_cancel_inflight_target(self, order_id: str) -> None:
        if not order_id:
            return
        oid = str(order_id)
        if oid in self._cancel_inflight_targets:
            self._cancel_inflight_targets.discard(oid)
            return
        for target in tuple(self._cancel_inflight_targets):
            if oid.startswith(target) or target.startswith(oid):
                self._cancel_inflight_targets.discard(target)

    def position(self, symbol: str) -> int:
        if not self.ctx or not self.ctx.positions:
            return 0
        return self.ctx.positions.get(symbol, 0)

    def _place(self, symbol, side, price, qty, tif):
        if not self.ctx:
            return
        intent = self.ctx.place_order(
            symbol=symbol, side=side, price=price, qty=qty, tif=tif, intent_type=IntentType.NEW
        )
        self._generated_intents.append(intent)
