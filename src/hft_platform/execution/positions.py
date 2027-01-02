import dataclasses
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from operator import attrgetter
from typing import Any, Dict

from structlog import get_logger

from hft_platform.contracts.execution import FillEvent, PositionDelta, Side
from hft_platform.core.pricing import PriceCodec, SymbolMetadataPriceScaleProvider
from hft_platform.execution.fill_identity import APPLIED_FILLS_MAX, AppliedFills, fill_digest
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.observability.metrics import MetricsRegistry

logger = get_logger("positions")

_PNL_SCALE: int = 10_000  # scaled int x10000 per NTD
_MIN_PEAK_SCALED: int = int(os.getenv("HFT_DRAWDOWN_MIN_PEAK_SCALED", "100000000"))
_realized_pnl_scaled = attrgetter("realized_pnl_scaled")


@dataclass(slots=True)
class Position:
    """Position state using integer fixed-point arithmetic (no float for financial calc).

    All price/pnl/fee values are stored as scaled integers to comply with Precision Law.
    Use descaled_* properties for display purposes only.
    """

    account_id: str
    strategy_id: str
    symbol: str

    net_qty: int = 0
    avg_price_scaled: int = 0  # Fixed-point integer (scaled by price scale)

    realized_pnl_scaled: int = 0  # Fixed-point integer
    fees_scaled: int = 0  # Fixed-point integer

    last_update_ts: int = 0

    # Properties for backward compatibility and display (descaled to human-readable)
    @property
    def avg_price(self) -> int:
        """Return scaled avg_price for internal use (backward compat)."""
        return self.avg_price_scaled

    @property
    def realized_pnl(self) -> int:
        """Return scaled realized_pnl for internal use (backward compat)."""
        return self.realized_pnl_scaled

    @property
    def fees(self) -> int:
        """Return scaled fees for internal use (backward compat)."""
        return self.fees_scaled

    def descaled_avg_price(self, scale: int) -> float:
        """Descale avg_price for display purposes only."""
        return self.avg_price_scaled / scale if scale else 0.0

    def descaled_realized_pnl(self, scale: int) -> float:
        """Descale realized_pnl for display purposes only."""
        return self.realized_pnl_scaled / scale if scale else 0.0

    def descaled_fees(self, scale: int) -> float:
        """Descale fees for display purposes only."""
        return self.fees_scaled / scale if scale else 0.0

    def update(self, fill: FillEvent, scale: int = 1, contract_multiplier: int = 1) -> None:
        """Update position with fill using integer-only arithmetic.

        Args:
            fill: The fill event with price already in scaled integer form.
            scale: Price scale factor (kept for API compat, but fill.price is already scaled).
            contract_multiplier: Contract point value multiplier. Stocks=1, futures=point_value.
                For TMF (微台指) = 10, MXF (小台指) = 50, TXF (台指期) = 200.
        """
        # fill.price is already in fixed-point scaled integer
        fill_qty = fill.qty
        fill_price_scaled = fill.price  # Already scaled integer from FillEvent

        is_buy = fill.side == Side.BUY
        signed_fill_qty = fill_qty if is_buy else -fill_qty

        # Accumulate fees (already scaled). ``fill.fee`` is the all-in charge (commission + tax, see
        # FeeBreakdown.total); ``fill.tax`` is only its tax part, so adding both counted the tax twice.
        self.fees_scaled += fill.fee

        # Check if closing: signs are different
        current_sign = 1 if self.net_qty > 0 else -1 if self.net_qty < 0 else 0
        fill_sign = 1 if is_buy else -1

        closing = current_sign != 0 and fill_sign != current_sign

        if closing:
            # qty to close is min(abs(net), abs(fill_qty))
            close_qty = min(abs(self.net_qty), fill_qty)

            # PnL calculation using integer arithmetic
            # PnL = (Exit Price - Entry Price) * Qty * ContractMultiplier for LONG
            # PnL = (Entry Price - Exit Price) * Qty * ContractMultiplier for SHORT
            # Stocks: multiplier=1, Futures: multiplier=point_value (e.g. TMF=10, MXF=50, TXF=200)
            if is_buy:  # Covering a SHORT
                pnl = (self.avg_price_scaled - fill_price_scaled) * close_qty * contract_multiplier
            else:  # Selling a LONG
                pnl = (fill_price_scaled - self.avg_price_scaled) * close_qty * contract_multiplier

            self.realized_pnl_scaled += pnl

            # Update Net Qty
            self.net_qty += signed_fill_qty

            # If we flipped position side, remaining qty starts new avg price
            if (current_sign > 0 and self.net_qty < 0) or (current_sign < 0 and self.net_qty > 0):
                self.avg_price_scaled = fill_price_scaled
            elif self.net_qty == 0:
                self.avg_price_scaled = 0

        else:
            # Increasing position or flat -> open
            # Weighted avg: (OldNet * OldAvg + FillQty * FillPrice) / NewNet
            # Integer division (truncation is acceptable for HFT)

            if self.net_qty == 0:
                self.avg_price_scaled = fill_price_scaled
                self.net_qty += signed_fill_qty
            else:
                # Integer arithmetic: multiply first, divide last.
                # Use round() to prevent systematic truncation drift from //.
                total_val = (self.net_qty * self.avg_price_scaled) + (signed_fill_qty * fill_price_scaled)
                self.net_qty += signed_fill_qty
                if self.net_qty != 0:
                    # Integer-only division with rounding to nearest (Python ints: no overflow)
                    self.avg_price_scaled = (2 * total_val + self.net_qty) // (2 * self.net_qty)

        self.last_update_ts = fill.match_ts_ns


class PositionStore:
    __slots__ = (
        "positions",
        "_positions_max_size",
        "metrics",
        "metadata",
        "price_codec",
        "_log_fills",
        "_fill_lock",
        "_peak_equity_scaled",
        "_peak_trading_date",
        "_total_realized_pnl_scaled",
        "_evicted_realized_pnl_scaled",
        "_recovery_positions",
        "_recovery_broker_alias",
        "_applied_fills",
        "_applied_cut_ns",
        "__dict__",  # needed for test monkey-patching
    )

    def __init__(self) -> None:
        # map: f"{account}:{strategy}:{symbol}" -> Position
        self.positions: Dict[str, Position] = {}
        self._positions_max_size = int(os.getenv("HFT_POSITIONS_MAX_SIZE", "10000"))
        self.metrics = MetricsRegistry.get()
        self.metadata = SymbolMetadata()
        self.price_codec = PriceCodec(SymbolMetadataPriceScaleProvider(self.metadata))
        self._log_fills = os.getenv("HFT_LOG_FILLS", "0") == "1"
        # Fill writers and reconciliation readers share the same lock.
        self._fill_lock = threading.Lock()
        #: Monotonic count of applied fills, bumped inside ``_fill_lock``.
        #: Reconciliation fences its broker/local sampling on this: the broker
        #: snapshot is fetched before the local one, so a fill landing between
        #: them can make the OLDER broker quantity equal the NEWER local
        #: quantity and produce a clean reading of a book that is not clean.
        #: One int, incremented under a lock already held -- no allocation, no
        #: extra locking on the fill path.
        self._fill_generation: int = 0
        # Recovery positions from crash recovery (keyed by "account:symbol")
        self._recovery_positions: Dict[str, Dict[str, Any]] = {}
        self._recovery_broker_alias = ""
        self._applied_fills: OrderedDict[str, int] = OrderedDict()
        self._applied_cut_ns: int | None = None
        # Portfolio-level tracking (exported drawdown gauge, checkpoint aggregates)
        self._peak_equity_scaled: int = 0  # High watermark of total realized PnL
        #: TAIFEX trading date the high-watermark above belongs to. Empty
        #: until the first drawdown read, so ``StartupReconciler`` -- which
        #: restores the watermark *after* construction -- keeps ownership of
        #: the recovered value.
        self._peak_trading_date: str = ""
        self._total_realized_pnl_scaled: int = 0  # Sum across all positions
        self._evicted_realized_pnl_scaled: int = 0  # Accumulated PnL from evicted flat positions

    def use_symbol_metadata(self, metadata: SymbolMetadata) -> None:
        """Price positions off the platform's shared metadata instead of a private copy.

        A private ``SymbolMetadata`` reads only ``symbols.yaml``, which nothing
        keeps current; rolled contracts reach the shared instance alone. On
        THESHOW 2026-12-22 the file ended at TMFK6, so TMFA7 fell back to a
        multiplier of 1 and every gain and loss entered the daily stop at a
        tenth of its size (fees, which come from the fee schedule, did not).
        """
        self.metadata = metadata
        self.price_codec = PriceCodec(SymbolMetadataPriceScaleProvider(metadata))

    @property
    def total_pnl(self) -> int:
        """Total realized PnL across all positions (scaled int)."""
        return self._total_realized_pnl_scaled

    def get_drawdown_pct(self) -> float:
        """Portfolio drawdown from peak equity as a fraction (0.0 to 1.0).

        Returns 0.0 when peak equity has not reached the minimum threshold
        (cold-start guard) — without this, even tiny fee-induced losses
        produce 100% drawdown vs the just-crossed-zero peak.

        Threshold is read once at module import from
        ``HFT_DRAWDOWN_MIN_PEAK_SCALED`` (default 100_000_000 = 10,000 NTD =
        1000 pts on TMFD6). Bug 10 (2026-04-16) used 2_000_000 (200 NTD)
        which was too tight for HFT-scale low-volume strategies; Bug B
        incident 2026-04-20T01:42 UTC: R47 morning +24 pts → afternoon
        -22 pts pullback computed 92.9% drawdown vs intraday peak,
        triggering false HALT. Operators tune via the env var.
        """
        with self._fill_lock:
            self._roll_peak_equity_if_new_day_locked()
            drawdown = self._get_drawdown_pct_locked()
        # Publish here, not only on the fill path. Until 2026-09-08 the two
        # ``_on_fill`` sites below were the gauge's ONLY writers, which made
        # ``portfolio_drawdown_pct`` refreshable only by the event a drawdown
        # STORM exists to prevent: the gate blocks every non-reducing intent,
        # a flat strategy then produces no fill, and the gauge keeps whatever
        # it last held -- or, after a restart, a clean 0.0. Measured on
        # THESHOW that day: the gauge read 0.0 for 13 minutes while StormGuard
        # was gating on -111 bps and blocking every intent, so the only
        # published drawdown disagreed with the one the risk engine acted on.
        # This is the 1 Hz supervisor read, off the fill hot path.
        self._publish_drawdown_gauge(drawdown)
        return drawdown

    def _publish_drawdown_gauge(self, drawdown: float) -> None:
        """Export the drawdown the risk path just read. Never raises."""
        metrics = self.metrics
        if metrics is None:
            return
        gauge = getattr(metrics, "portfolio_drawdown_pct", None)
        if gauge is None:
            return
        try:
            gauge.set(drawdown)
        except Exception:  # noqa: BLE001 - a metric must not break a risk read
            pass

    def _roll_peak_equity_if_new_day_locked(self) -> None:
        """Re-base the high-watermark at the TAIFEX trading-date rollover.

        Caller MUST hold ``self._fill_lock``.

        ``_peak_equity_scaled`` only ratchets up
        (``_update_portfolio_aggregates``), and the one writer that lowers it,
        ``reset()``, also clears every position and has no production caller.
        The startup path already scopes the mark to a trading date:
        ``StartupReconciler`` restores it while the checkpoint's
        ``trading_date`` is still current and drops it otherwise. A process
        running *through* a rollover never got that reset, so the same engine
        computed a different drawdown depending only on whether it happened to
        restart -- and yesterday's high-watermark went on gating today.

        That is not academic. StormGuard blocks every non-reducing intent at
        ``storm_drawdown_bps``. Once a strategy is flat no intent reduces a
        position, so nothing it can send is permitted, and realised PnL -- the
        only input that could lower the drawdown -- is frozen by the block
        itself. Observed on THESHOW 2026-09-08: ``portfolio_drawdown_pct``
        held at one value to four decimal places for 8 h 29 min across 2,346
        ``STORMGUARD_STORM_BLOCKED`` rejections, with no exit short of an
        operator reset. A gauge that constant is stuck, not stable.
        ``DailyLossLimitValidator._maybe_reset`` already clears its own
        ``_peak_pnl_scaled`` on this boundary; this is the same watermark, one
        module away, that never got the same treatment.

        Positions themselves still carry across the rollover -- the checkpoint
        tolerance exists precisely so they do. Only the mark the drawdown is
        measured *from* re-bases, which is what makes it an intraday figure.

        Re-bases to current realised PnL rather than 0: 0 would leave the gate
        disabled by the ``_MIN_PEAK_SCALED`` cold-start guard until the next
        fill, whereas the session's opening equity is what an intraday
        drawdown is measured from.
        """
        # Imported here, not at module scope: ``checkpoint`` imports this
        # module for ``PositionStore``. Reading the checkpoint's own definition
        # is the point -- a second copy of the boundary is how the in-process
        # and startup answers drift apart again.
        from hft_platform.execution.checkpoint import _taifex_trading_date

        today = _taifex_trading_date()
        previous = self._peak_trading_date
        if previous == today:
            return
        self._peak_trading_date = today
        if not previous:
            # First read of this process: recovery has already decided whether
            # the restored mark is current. Adopt it rather than discard it.
            return
        if self._peak_equity_scaled == self._total_realized_pnl_scaled:
            return
        logger.info(
            "peak_equity_rebased_on_trading_date_rollover",
            prev_trading_date=previous,
            trading_date=today,
            prev_peak_equity_scaled=self._peak_equity_scaled,
            peak_equity_scaled=self._total_realized_pnl_scaled,
        )
        self._peak_equity_scaled = self._total_realized_pnl_scaled

    def _get_drawdown_pct_locked(self) -> float:
        # Caller MUST hold self._fill_lock. Splitting the locked snapshot
        # from the public entry-point avoids re-acquiring a non-reentrant
        # Lock when writers (e.g. _on_fill_python:525) emit drawdown
        # metrics from inside their own critical section.
        peak = self._peak_equity_scaled
        current = self._total_realized_pnl_scaled
        if peak < _MIN_PEAK_SCALED:
            return 0.0
        if current >= peak:
            return 0.0
        return (peak - current) / peak

    def restore_portfolio_aggregates(
        self,
        *,
        peak_equity_scaled: int,
        total_realized_pnl_scaled: int,
    ) -> None:
        """Reinstate the portfolio aggregates a checkpoint recorded."""
        with self._fill_lock:
            self._restore_portfolio_aggregates_locked(peak_equity_scaled, total_realized_pnl_scaled)

    def _restore_portfolio_aggregates_locked(self, peak_equity_scaled: int, total_realized_pnl_scaled: int) -> None:
        """Restore aggregates; caller holds the fill lock."""
        self._peak_equity_scaled = peak_equity_scaled
        self._total_realized_pnl_scaled = total_realized_pnl_scaled
        self._evicted_realized_pnl_scaled = 0

    def rebank_unaccounted_realized_pnl(self, total_realized_pnl_scaled: int) -> int:
        """Make the evicted bank absorb realized PnL no restored position carries.

        Recovery does not reinstate every position a checkpoint recorded, and it
        should not: empty flat entries can be dropped, and the broker-sourced
        paths replace the checkpoint's positions outright. Their realized PnL is
        still money the account made, and ``_peak_equity_scaled`` -- restored
        from the same checkpoint -- still contains it.

        Restoring ``_total_realized_pnl_scaled`` alone does not survive contact
        with the first fill. ``Position.update`` only moves
        ``realized_pnl_scaled`` when a position *closes*, so every *opening*
        fill reaches ``_update_portfolio_aggregates`` with ``pnl_delta == 0`` and takes the
        full-recompute branch, which sums positions + recovery + this bank. Any
        realized PnL none of those three carries vanishes at that moment, while
        the peak keeps it, and the gap is reported as drawdown that never
        happened -- to ``get_drawdown_pct``, the exported drawdown gauge.

        ``_evicted_realized_pnl_scaled`` is already the term for realized PnL
        whose position is gone (the cardinality cap and ``clear_symbol_positions``
        bank into it), so it is where the unaccounted remainder belongs. Setting
        it here makes a recompute reproduce the checkpoint's total exactly.

        The remainder is a balancing term, so it is not clamped: if recovery ever
        reinstates positions carrying *more* realized PnL than the checkpoint
        recorded, the bank goes negative and the total is still exactly the
        checkpoint's. Clamping would trade that exactness for a nicer-looking
        field, and the total is the number the checkpoint and the gauge report.

        Returns the banked amount.
        """
        with self._fill_lock:
            return self._rebank_unaccounted_realized_pnl_locked(total_realized_pnl_scaled)

    def _rebank_unaccounted_realized_pnl_locked(self, total_realized_pnl_scaled: int) -> int:
        """Rebank aggregates; caller holds the fill lock."""
        accounted = sum(p.realized_pnl_scaled for p in self.positions.values()) + sum(
            int(rdata.get("realized_pnl_scaled", 0) or 0)
            for rdata in self._recovery_positions.values()
            if isinstance(rdata, dict)
        )
        self._evicted_realized_pnl_scaled = total_realized_pnl_scaled - accounted
        self._total_realized_pnl_scaled = total_realized_pnl_scaled
        return self._evicted_realized_pnl_scaled

    def net_qty_for_symbol(self, symbol: str, strategy_id: str | None = None) -> int:
        """Return aggregate net_qty for *symbol*, optionally filtered by strategy.

        When *strategy_id* is ``None``, all strategies AND recovery positions
        are included (aggregate view).  When *strategy_id* is provided, only
        positions belonging to that strategy are summed — recovery positions
        are included only if their ``strategy_id`` matches the filter (or if
        they have no ``strategy_id`` and no filter is applied).

        Takes ``_fill_lock`` for the walk: ``on_fill_async`` applies fills on a
        worker thread that inserts into ``positions`` and pops from
        ``_recovery_positions``, which would otherwise raise "dictionary changed
        size during iteration" here. Non-reentrant: never call this while
        holding ``_fill_lock``.
        """
        total = 0
        with self._fill_lock:
            for _key, pos in self.positions.items():
                if getattr(pos, "symbol", None) != symbol:
                    continue
                if strategy_id is not None and getattr(pos, "strategy_id", None) != strategy_id:
                    continue
                total += int(getattr(pos, "net_qty", 0) or 0)
            for rkey, rdata in self._recovery_positions.items():
                if not isinstance(rdata, dict):
                    continue
                rsym = rdata.get("symbol", rkey.rsplit(":", 1)[-1])
                if rsym != symbol:
                    continue
                rstrat = rdata.get("strategy_id", "")
                if strategy_id is not None and rstrat and rstrat != strategy_id:
                    continue
                if strategy_id is not None and not rstrat:
                    # Legacy recovery with no strategy_id: exclude from filtered queries
                    continue
                total += int(rdata.get("net_qty", 0))
        return total

    def net_qty_by_symbol(self) -> dict[str, int]:
        """``net_qty_for_symbol(symbol)`` for every symbol held, read under one ``_fill_lock``."""
        totals: dict[str, int] = {}
        with self._fill_lock:
            for pos in self.positions.values():
                totals[pos.symbol] = totals.get(pos.symbol, 0) + int(pos.net_qty or 0)
            for rkey, rdata in self._recovery_positions.items():
                if isinstance(rdata, dict):
                    symbol = rdata.get("symbol", rkey.rsplit(":", 1)[-1])
                    totals[symbol] = totals.get(symbol, 0) + int(rdata.get("net_qty", 0))
        return totals

    def _update_portfolio_aggregates(self, pnl_delta: int = 0) -> None:
        """Update portfolio-level PnL totals and high-watermark.

        Uses O(1) running delta when *pnl_delta* is provided (normal fill path).
        Falls back to O(n) full recompute when called without delta (e.g., manual
        reconciliation) or when pnl_delta is 0.
        """
        if pnl_delta != 0:
            self._total_realized_pnl_scaled += pnl_delta
        else:
            # Recovery positions count. ``net_qty_for_symbol`` directly above
            # already walks both ``positions`` and ``_recovery_positions``; this
            # recompute used to sum only the former, so the two aggregates in
            # this one file disagreed about what is in the portfolio.
            #
            # The recompute branch is not a rare manual-reconciliation path:
            # ``Position.update`` only moves ``realized_pnl_scaled`` when a
            # position is *closed*, so every opening fill arrives here with
            # ``pnl_delta == 0`` and takes it. On the first opening fill after a
            # crash restart that overwrote the ``_total_realized_pnl_scaled``
            # that recovery had just restored -- dropping the recovered realized
            # PnL to zero, which can trip a false StormGuard drawdown HALT, and
            # the next checkpoint then wrote the wrong number to disk.
            recovery_realized = sum(
                int(rdata.get("realized_pnl_scaled", 0) or 0)
                for rdata in self._recovery_positions.values()
                if isinstance(rdata, dict)
            )
            self._total_realized_pnl_scaled = (
                sum(map(_realized_pnl_scaled, self.positions.values()))
                + self._evicted_realized_pnl_scaled
                + recovery_realized
            )
        if self._total_realized_pnl_scaled > self._peak_equity_scaled:
            self._peak_equity_scaled = self._total_realized_pnl_scaled

    def load_recovery(
        self,
        account_id: str,
        symbol: str,
        net_qty: int,
        avg_price_scaled: int,
        realized_pnl_scaled: int = 0,
        fees_scaled: int = 0,
        strategy_id: str = "",
    ) -> None:
        """Store a recovery position to be merged on first fill.

        When *strategy_id* is provided the recovery entry is keyed by
        ``account:strategy:symbol`` so the correct strategy receives its
        recovered position on first fill.  Without *strategy_id* the key
        is ``account:symbol`` (legacy behaviour, matched within that account).
        """

        if net_qty == 0 and (not strategy_id or (realized_pnl_scaled == 0 and fees_scaled == 0)):
            return
        if strategy_id:
            rkey = f"{account_id}:{strategy_id}:{symbol}"
        else:
            rkey = f"{account_id}:{symbol}"
        self._applied_cut_ns = None
        self._recovery_positions[rkey] = {
            "account_id": account_id,
            "strategy_id": strategy_id,
            "symbol": symbol,
            "net_qty": net_qty,
            "avg_price_scaled": avg_price_scaled,
            "realized_pnl_scaled": realized_pnl_scaled,
            "fees_scaled": fees_scaled,
        }
        logger.info(
            "recovery_position_loaded",
            symbol=symbol,
            strategy_id=strategy_id or "(none)",
            net_qty=net_qty,
            avg_price_scaled=avg_price_scaled,
        )

    def _seed_from_recovery(self, key: str, fill: FillEvent, recovery: Dict[str, Any]) -> None:
        """Pre-seed position state from recovery data before processing first fill."""
        net_qty = recovery["net_qty"]
        avg_price = recovery["avg_price_scaled"]
        rpnl = recovery["realized_pnl_scaled"]
        fees = recovery["fees_scaled"]

        # Sentinel -1 means broker-only recovery with unknown cost basis.
        # Use the first fill price as a proxy to avoid fake PnL from zero basis.
        if avg_price < 0:
            avg_price = fill.price
            logger.warning(
                "recovery_unknown_cost_basis_using_fill_price",
                symbol=fill.symbol,
                fill_price=fill.price,
                net_qty=net_qty,
            )

        pos = Position(
            account_id=fill.account_id,
            strategy_id=fill.strategy_id,
            symbol=fill.symbol,
            net_qty=net_qty,
            avg_price_scaled=avg_price,
            realized_pnl_scaled=rpnl,
            fees_scaled=fees,
        )
        self.positions[key] = pos
        # Warn if recovery had no strategy (broker-only) and qty suggests multi-strategy risk
        recovery_strategy = recovery.get("strategy_id", "")
        if not recovery_strategy and abs(net_qty) > abs(fill.qty):
            logger.warning(
                "recovery_multi_strategy_risk",
                key=key,
                recovery_qty=net_qty,
                fill_qty=fill.qty,
                fill_strategy=fill.strategy_id,
                msg="Broker-only recovery assigned all qty to first fill's strategy. "
                "If multiple strategies trade this symbol, other strategies won't see recovered qty.",
            )
        logger.info("recovery_position_merged", key=key, net_qty=net_qty, avg_price=avg_price)

    def on_fill(self, fill: FillEvent) -> PositionDelta:
        """Process fill with atomic tracker access.

        NOTE: This method acquires a threading.Lock. In async contexts, prefer
        on_fill_async() to avoid blocking the event loop.
        """
        key = self._key(fill.account_id, fill.strategy_id, fill.symbol)
        # Merge recovery and apply the fill under the same lock.
        with self._fill_lock:
            self._fill_generation += 1
            cut_ns, self._applied_cut_ns = self._applied_cut_ns, None
            # Merge recovery position on first fill for this key.

            # Only a key with no live position takes one: seeding never runs on
            # an existing position, so popping for it dropped the recovered lot.
            recovery = None
            if key not in self.positions:
                recovery = self._pop_recovery_for(fill)
            if recovery is not None:
                self._seed_from_recovery(key, fill, recovery)

            delta = self._on_fill_python(fill, key)
            self._note_applied_locked(fill, cut_ns)
            return delta

    def _note_applied_locked(self, fill: FillEvent, cut_ns: int | None) -> None:
        """List *fill* as contained in the book and put the cut back; caller holds the fill lock.

        ``on_fill`` withdraws the cut before it touches the book, so an application that
        raised half way leaves a book that vouches for nothing. So does a deal applied twice.
        """
        digest = fill_digest(fill)
        if digest in self._applied_fills:
            return
        self._applied_fills[digest] = fill.match_ts_ns
        if len(self._applied_fills) > APPLIED_FILLS_MAX:
            _, evicted_ns = self._applied_fills.popitem(last=False)
            cut_ns = None if cut_ns is None else max(cut_ns, evicted_ns)
        self._applied_cut_ns = cut_ns

    def _applied_fill_log_locked(self) -> AppliedFills | None:
        if self._applied_cut_ns is None:
            return None
        return AppliedFills(self._applied_cut_ns, dict(self._applied_fills))

    def applied_fill_log(self) -> AppliedFills | None:
        """Which deals the book contains, or None when something other than fills changed it."""
        with self._fill_lock:
            return self._applied_fill_log_locked()

    def contains_fill(self, fill: FillEvent) -> bool:
        """Whether this deal is known to be in the book, also through the checkpoint it was restored from."""
        with self._fill_lock:
            return fill_digest(fill) in self._applied_fills

    def begin_applied_fill_log(self, cut_ns: int) -> None:
        """Vouch for the book from *cut_ns* on, when it has just been shown equal to the broker's."""
        with self._fill_lock:
            if self._applied_cut_ns is None:
                self._applied_cut_ns = cut_ns

    def _restore_applied_fills_locked(self, log: AppliedFills) -> None:
        """Take over the checkpoint's list with its book; caller holds the fill lock."""
        self._applied_fills = OrderedDict(log.fills)
        self._applied_cut_ns = log.cut_ns

    def realized_before_fill(self, fill: FillEvent) -> int:
        """Gross realized PnL *fill*'s position carries before the fill is applied.

        The baseline the fill's realized delta is measured from. For a key with
        no live position it is the recovered lot the fill will be seeded from:
        that lot's realized PnL is history, already in the restored daily-loss
        accumulators, and reading 0 here counted it a second time as today's.
        """
        key = self._key(fill.account_id, fill.strategy_id, fill.symbol)
        with self._fill_lock:
            pos = self.positions.get(key)
            if pos is not None:
                return pos.realized_pnl_scaled
            rkey = self._recovery_key_for(fill)
            if rkey is None:
                return 0
            rdata = self._recovery_positions[rkey]
            realized = int(rdata.get("realized_pnl_scaled", 0) or 0) if isinstance(rdata, dict) else 0
            alias_key = self._additional_alias_key_for(fill, rkey)
            if alias_key is not None:
                realized += int(self._recovery_positions[alias_key].get("realized_pnl_scaled", 0) or 0)
            return realized

    def _pop_recovery_for(self, fill: FillEvent) -> Dict[str, Any] | None:
        """Take the recovered lot that belongs to *fill*'s strategy, if any. Caller holds ``_fill_lock``."""
        rkey = self._recovery_key_for(fill)
        if rkey is None:
            return None
        alias_key = self._additional_alias_key_for(fill, rkey)
        if alias_key is not None:
            flat = self._recovery_positions[rkey]
            combined = dict(self._recovery_positions[alias_key])
            combined["realized_pnl_scaled"] += flat.get("realized_pnl_scaled", 0)
            combined["fees_scaled"] += flat.get("fees_scaled", 0)
            self._recovery_positions.pop(rkey)
            self._recovery_positions.pop(alias_key)
            return combined
        return self._recovery_positions.pop(rkey)

    def _additional_alias_key_for(self, fill: FillEvent, rkey: str) -> str | None:
        """Find an open alias alongside exact-account flat history, under the fill lock."""
        if rkey not in (f"{fill.account_id}:{fill.strategy_id}:{fill.symbol}", f"{fill.account_id}:{fill.symbol}"):
            return None
        rdata = self._recovery_positions[rkey]
        if not isinstance(rdata, dict) or rdata.get("net_qty", 0):
            return None
        return self._alias_recovery_key_for(fill)

    def _recovery_key_for(self, fill: FillEvent) -> str | None:
        """Key of the recovered lot *fill* would be seeded from. Caller holds ``_fill_lock``."""
        for rkey in (f"{fill.account_id}:{fill.strategy_id}:{fill.symbol}", f"{fill.account_id}:{fill.symbol}"):
            if rkey in self._recovery_positions:
                return rkey
        return self._alias_recovery_key_for(fill)

    def _alias_recovery_key_for(self, fill: FillEvent) -> str | None:
        """Find a single open broker alias without taking another account's lot."""
        alias = self._recovery_broker_alias
        recovery = self._recovery_positions
        for rkey in (
            f"{alias}:{fill.strategy_id}:{fill.symbol}",
            f"{alias}:{fill.symbol}",
            f":{fill.strategy_id}:{fill.symbol}",
            f":{fill.symbol}",
        ):
            rdata = recovery.get(rkey)
            if isinstance(rdata, dict) and rdata.get("net_qty", 0):
                break
        else:
            return None

        candidate = None
        for rkey, rdata in self._recovery_positions.items():
            if not isinstance(rdata, dict) or rdata.get("symbol") != fill.symbol or not rdata.get("net_qty", 0):
                continue
            owner = rdata.get("strategy_id", "")
            if owner and owner != fill.strategy_id:
                continue
            if candidate is not None:
                return None
            candidate = rkey
        if candidate is None:
            return None
        account = self._recovery_positions[candidate].get("account_id")
        if account == "" or (self._recovery_broker_alias and account == self._recovery_broker_alias):
            return candidate
        return None

    async def on_fill_async(self, fill: FillEvent) -> PositionDelta:
        """Async-friendly version that runs fill processing in a thread pool.

        Use this in async contexts to avoid blocking the event loop.
        """
        import asyncio

        return await asyncio.to_thread(self.on_fill, fill)

    def _on_fill_python(self, fill: FillEvent, key: str) -> PositionDelta:
        if key not in self.positions:
            # Evict flat positions if at limit
            if len(self.positions) >= self._positions_max_size:
                self._evict_flat_positions()
            self.positions[key] = Position(fill.account_id, fill.strategy_id, fill.symbol)

        pos = self.positions[key]
        _prev_pnl = pos.realized_pnl_scaled
        # Pass contract_multiplier for futures PnL: stocks=1, futures=point_value
        multiplier = self.metadata.contract_multiplier(fill.symbol)
        pos.update(fill, contract_multiplier=multiplier)
        if self._log_fills:
            logger.info("Fill processed", key=key, net_qty=pos.net_qty, pnl=pos.realized_pnl_scaled)

        # Update portfolio-level aggregates with O(1) delta
        self._update_portfolio_aggregates(pos.realized_pnl_scaled - _prev_pnl)

        # Emit delta / Update PnL Gauge (all values are already scaled integers)
        if self.metrics:
            _sym = self.metrics.cap_symbol(pos.symbol)
            self.metrics.position_pnl_realized.labels(strategy=pos.strategy_id, symbol=_sym).set(
                pos.realized_pnl_scaled
            )
            if hasattr(self.metrics, "portfolio_total_pnl"):
                self.metrics.portfolio_total_pnl.set(self._total_realized_pnl_scaled)
            if hasattr(self.metrics, "portfolio_drawdown_pct"):
                self.metrics.portfolio_drawdown_pct.set(self._get_drawdown_pct_locked())

        # Emit delta (all values are already in scaled fixed-point form)
        return PositionDelta(
            account_id=pos.account_id,
            strategy_id=pos.strategy_id,
            symbol=pos.symbol,
            net_qty=pos.net_qty,
            avg_price=pos.avg_price_scaled,
            realized_pnl=pos.realized_pnl_scaled,
            unrealized_pnl=0,
            delta_source="FILL",
        )

    def _key(self, acc: str, strat: str, sym: str) -> str:
        return f"{acc}:{strat}:{sym}"

    def mark_to_market(self, mid_prices: dict[str, int]) -> int:
        """Compute total unrealized PnL across all open positions.

        Args:
            mid_prices: Map of symbol → current mid_price (scaled int x10000).

        Returns:
            Total unrealized PnL in scaled int x10000.
            Symbols without a positive mid_price contribute 0.

        Takes ``_fill_lock`` for the walk, so a fill applied on the
        ``on_fill_async`` worker cannot change either map mid-iteration and the
        two halves of the sum describe one book. Non-reentrant: never call this
        while holding ``_fill_lock``.
        """
        total = 0
        with self._fill_lock:
            for key, pos in self.positions.items():
                if pos.net_qty == 0:
                    continue
                # Extract symbol from key "{account}:{strategy}:{symbol}"
                symbol = key.rsplit(":", 1)[-1]
                mid = mid_prices.get(symbol)
                if mid is None or mid <= 0:
                    continue
                # Skip positions with unknown cost basis sentinel (-1)
                if pos.avg_price_scaled < 0:
                    continue
                multiplier = self.metadata.contract_multiplier(symbol)
                total += (mid - pos.avg_price_scaled) * pos.net_qty * multiplier

            # Include recovery positions not yet merged into self.positions
            _recovery = getattr(self, "_recovery_positions", None)
            for _rkey, rec in (_recovery or {}).items():
                net_qty = rec["net_qty"]
                if net_qty == 0:
                    continue
                avg_price = rec["avg_price_scaled"]
                # Sentinel -1 means unknown cost basis (broker-only recovery).
                # Skip MtM for this position to avoid astronomical fake PnL.
                if avg_price < 0:
                    continue
                symbol = rec["symbol"]
                mid = mid_prices.get(symbol)
                if mid is None or mid <= 0:
                    continue
                multiplier = self.metadata.contract_multiplier(symbol)
                total += (mid - avg_price) * net_qty * multiplier
        return total

    def snapshot_positions_with_recovery(self) -> tuple[dict, dict]:
        # Atomically snapshot both `positions` and `_recovery_positions`
        # under one acquisition. Callers that merge both views (e.g.
        # StrategyRunner._build_positions_by_strategy) MUST use this
        # instead of two separate snapshots — _seed_from_recovery pops
        # a recovery entry into positions inside its own critical
        # section, so two separate snapshots can lose the entry from
        # both views (positions snap before pop, recovery snap after).
        with self._fill_lock:
            return self._snapshot_positions_with_recovery_locked()

    def _snapshot_positions_with_recovery_locked(self) -> tuple[dict, dict]:
        positions = {k: dataclasses.replace(v) for k, v in self.positions.items()}
        recovery = {k: dict(v) if isinstance(v, dict) else v for k, v in self._recovery_positions.items()}
        return positions, recovery

    def snapshot_checkpoint_state(self) -> tuple[dict, dict, int, int]:
        """Copy positions and portfolio aggregates at the same fill boundary."""
        with self._fill_lock:
            return self._checkpoint_state_locked()

    def _checkpoint_state_locked(self) -> tuple[dict, dict, int, int]:
        positions, recovery = self._snapshot_positions_with_recovery_locked()
        return positions, recovery, self._peak_equity_scaled, self._total_realized_pnl_scaled

    def snapshot_for_checkpoint(self) -> tuple[tuple[dict, dict, int, int], AppliedFills | None]:
        """``snapshot_checkpoint_state`` and the list of deals that very book contains."""
        with self._fill_lock:
            return self._checkpoint_state_locked(), self._applied_fill_log_locked()

    @property
    def fill_generation(self) -> int:
        """Fills applied so far. A fence, not a metric -- see ``_fill_generation``."""
        return self._fill_generation

    def snapshot_positions(self) -> dict:
        """Return a consistent deep copy of positions under fill lock.

        Position objects are mutable dataclasses mutated in-place by on_fill().
        A shallow copy would share Position references, allowing a concurrent
        fill (from broker thread) to mutate fields while the caller (e.g.
        checkpoint writer) reads them — producing torn/inconsistent state.
        dataclasses.replace() copies all fields (all ints/strings, no nested
        mutables) so the snapshot is fully isolated.
        """
        with self._fill_lock:
            return {k: dataclasses.replace(v) for k, v in self.positions.items()}

    def snapshot_open_positions(self) -> dict[str, Position]:
        """Every position the platform holds, including recovered ones not yet traded.

        After a restart, startup recovery parks each carried position in
        ``_recovery_positions`` until the first fill for that key seeds it into
        ``positions``. ``snapshot_positions()`` leaves those out, so anything that
        values or exits the book from it cannot see a lot carried across a
        restart -- and never will if the strategy no longer trades that symbol,
        as after a contract roll. Risk, mark-to-market and the loss exit read
        this view instead.

        Recovered entries are keyed ``recovery:<their key>`` so they can never
        overwrite a live position. A recovered ``avg_price_scaled`` of -1 is the
        "unknown cost basis" sentinel (``startup_recon``) and is passed through:
        callers must not value it.
        """
        with self._fill_lock:
            out = {k: dataclasses.replace(v) for k, v in self.positions.items()}
            for rkey, rdata in self._recovery_positions.items():
                if not isinstance(rdata, dict):
                    continue
                net_qty = int(rdata.get("net_qty", 0) or 0)
                if net_qty == 0:
                    continue
                out[f"recovery:{rkey}"] = Position(
                    account_id=str(rdata.get("account_id", "")),
                    strategy_id=str(rdata.get("strategy_id", "") or ""),
                    symbol=str(rdata.get("symbol", rkey.rsplit(":", 1)[-1])),
                    net_qty=net_qty,
                    avg_price_scaled=int(rdata.get("avg_price_scaled", 0) or 0),
                    realized_pnl_scaled=int(rdata.get("realized_pnl_scaled", 0) or 0),
                    fees_scaled=int(rdata.get("fees_scaled", 0) or 0),
                )
            return out

    def reset(self) -> int:
        """Clear all positions, recovery state, and portfolio aggregates.

        Returns the number of positions cleared. For operational reset scenarios
        where checkpoint + positions need to be zeroed without manual file deletion.
        """
        with self._fill_lock:
            count = len(self.positions)
            self.positions.clear()
            self._recovery_positions.clear()
            self._applied_fills.clear()
            self._applied_cut_ns = None
            self._peak_equity_scaled = 0
            self._total_realized_pnl_scaled = 0
            self._evicted_realized_pnl_scaled = 0
        logger.warning("position_store_reset", cleared_positions=count)
        return count

    def clear_symbol_positions(
        self,
        symbol: str,
        strategy_id: str | None = None,
    ) -> int:
        """Remove position entries for *symbol* from store and recovery.

        Used by reconciliation auto-correct when broker reports 0 for a
        symbol that still has a phantom local position (e.g. expired option,
        manual broker-side close).

        When *strategy_id* is provided, only entries matching that
        ``strategy_id`` are removed. This is important for MANUAL drift
        auto-correct (Bug 14): clearing *all* entries for a symbol would
        also wipe active strategy positions that happen to share the
        symbol, which would silently create a new drift.

        Returns the number of position entries removed.
        """
        with self._fill_lock:

            def _pos_matches(pos: Position) -> bool:
                if pos.symbol != symbol:
                    return False
                if strategy_id is not None and pos.strategy_id != strategy_id:
                    return False
                return True

            def _recovery_matches(rd: Dict[str, Any]) -> bool:
                if rd.get("symbol") != symbol:
                    return False
                if strategy_id is not None and rd.get("strategy_id", "") != strategy_id:
                    return False
                return True

            keys_to_remove = [k for k, pos in self.positions.items() if _pos_matches(pos)]
            for k in keys_to_remove:
                self._evicted_realized_pnl_scaled += self.positions[k].realized_pnl_scaled
                del self.positions[k]
            rkeys_to_remove = [rk for rk, rd in self._recovery_positions.items() if _recovery_matches(rd)]
            if keys_to_remove or rkeys_to_remove:
                self._applied_cut_ns = None
            for rk in rkeys_to_remove:
                # Bank it, exactly as the live-position branch above does. A
                # recovery entry's realized PnL counts toward the portfolio total
                # (_update_portfolio_aggregates sums positions + bank + recovery),
                # so deleting one without banking deletes realized PnL from the
                # account -- the same silent drop that turns a flat book into a
                # false drawdown and HALTs StormGuard.
                rdata = self._recovery_positions[rk]
                if isinstance(rdata, dict):
                    self._evicted_realized_pnl_scaled += int(rdata.get("realized_pnl_scaled", 0) or 0)
                del self._recovery_positions[rk]
        if keys_to_remove or rkeys_to_remove:
            logger.info(
                "symbol_positions_cleared",
                symbol=symbol,
                strategy_id=strategy_id,
                positions_removed=len(keys_to_remove),
                recovery_removed=len(rkeys_to_remove),
            )
        return len(keys_to_remove)

    def _evict_flat_positions(self) -> None:
        """Evict positions with net_qty=0 to free memory."""
        flat_keys = [k for k, pos in self.positions.items() if pos.net_qty == 0]
        if flat_keys:
            # Sort by last_update_ts and remove oldest flat positions
            flat_keys.sort(key=lambda k: self.positions[k].last_update_ts)
            evict_count = min(len(flat_keys), max(1, len(self.positions) // 10))
            evicted = flat_keys[:evict_count]
            for k in evicted:
                # Preserve realized PnL from evicted positions for portfolio aggregates
                self._evicted_realized_pnl_scaled += self.positions[k].realized_pnl_scaled
                del self.positions[k]
            logger.info("Evicted flat positions", count=evict_count, remaining=len(self.positions))
