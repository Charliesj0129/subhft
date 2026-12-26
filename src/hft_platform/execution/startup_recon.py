"""WU-02: Crash Recovery Position Verification.

One-shot async check comparing broker positions vs local PositionStore
at startup, before the trading loop begins.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List

from structlog import get_logger

from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
from hft_platform.contracts.ref import FutureRef, parse_display
from hft_platform.core import timebase
from hft_platform.core.market_calendar import get_calendar, taifex_delivery_cutoff, taifex_third_wednesday
from hft_platform.core.symbol_classifier import is_futures_symbol
from hft_platform.execution.checkpoint import checkpoint_applied_fills
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import (
    PositionDiscrepancy,
    ReconciliationService,
    _extract_positions_error,
)
from hft_platform.observability.metrics import MetricsRegistry

logger = get_logger("startup_recon")


def _set_recon_status(value: int) -> None:
    metrics = MetricsRegistry.get()
    if metrics is not None:
        metrics.startup_recon_status.set(value)


def _set_recon_positions_loaded(value: int) -> None:
    metrics = MetricsRegistry.get()
    if metrics is not None:
        metrics.startup_recon_positions_loaded.set(value)


def _set_recon_auto_corrected(value: int) -> None:
    metrics = MetricsRegistry.get()
    if metrics is not None:
        metrics.startup_recon_auto_corrected.set(value)


def _set_recon_not_comparable(value: int) -> None:
    metrics = MetricsRegistry.get()
    if metrics is not None:
        metrics.startup_recon_not_comparable.set(value)


#: Order modes under which the broker cannot confirm the platform's own
#: positions, because orders are routed to a paper venue while
#: ``list_positions()`` reads the real account. Mirrors
#: ``execution.reconciliation._NON_COMPARABLE_ORDER_MODES`` and the sim aliases
#: in ``services.bootstrap._ORDER_MODE_ALIASES``.
_NON_COMPARABLE_ORDER_MODES = frozenset({"sim", "simulation", "paper"})

_BLOCK_ENV = "HFT_STARTUP_RECON_BLOCK"
_CHECKPOINT_PATH_ENV = "HFT_POSITION_CHECKPOINT_PATH"
_DEFAULT_CHECKPOINT_PATH = ".state/position_checkpoint.json"


def _settled_delivery_date(symbol: str, *, cutoff: date) -> date | None:
    """Delivery date of the monthly TAIFEX future ``symbol`` if it settled before ``cutoff``.

    None for anything that is not a monthly future code (stocks, options,
    R1/R2 families, unparseable text) and for a contract still trading.

    Derived from the code, not looked up: once a contract settles the broker
    delists it, so there is no record left to read a ``delivery_date`` from.
    The date is the third Wednesday, or the next trading day when that is a
    holiday. Query the underlying exchange calendar directly because
    ``MarketCalendar.is_trading_day`` falls back to weekdays on lookup failure.
    Calendar failures and unsupported roots propagate so recovery can halt.
    """
    try:
        ref = parse_display(symbol, base_year=cutoff.year)
    except ValueError:
        return None
    if not isinstance(ref, FutureRef):
        return None
    if ref.root not in {"TMF", "TXF", "MXF", "TEF", "TFF"}:
        raise ValueError("monthly settlement calendar unavailable for contract root")
    calendar = get_calendar()._cal
    if calendar is None:
        raise ValueError("monthly settlement calendar unavailable")
    delivered = taifex_third_wednesday(ref.expiry.year, ref.expiry.month)
    for _ in range(14):
        if calendar.is_session(delivered):
            return delivered if delivered < cutoff else None
        delivered += timedelta(days=1)
    raise ValueError("monthly delivery calendar has no trading day within 14 days")


@dataclass(slots=True)
class RecoveryResult:
    """Outcome of startup position recovery."""

    source: str  # "dual", "broker_only", "checkpoint_only", "empty"
    positions_loaded: int = 0
    auto_corrected: int = 0
    halted: bool = False
    mismatches: list[dict] = field(default_factory=list)


class StartupPositionVerifier:
    """One-shot verifier that compares broker vs local positions at startup."""

    def __init__(
        self,
        client: Any,
        position_store: PositionStore,
        *,
        blocking: bool | None = None,
        checkpoint_path: str | None = None,
        qty_threshold: int | None = None,
        futures_qty_threshold: int | None = None,
        order_mode: str | None = None,
    ) -> None:
        self.client = client
        self.store = position_store
        # Under a paper order path the live account cannot confirm the
        # platform's own positions, so ``broker_qty == 0`` carries no
        # information about them. See ``_recover_dual``.
        self._order_mode = (order_mode or os.environ.get("HFT_ORDER_MODE", "")).strip().lower()
        # Set when a valid checkpoint is read; ``_write_to_store`` uses it to
        # bank the realized PnL no restored position ends up carrying.
        self._ckpt_total_rpnl: int | None = None
        #: ``checkpoint_identity()`` of the running engine, set by bootstrap.
        #: A checkpoint stamped with a different identity is not restored.
        self.identity: Dict[str, str] | None = None
        self.keep_local_on_mismatch: bool = False

        if blocking is not None:
            self.blocking = blocking
        else:
            self.blocking = os.environ.get(_BLOCK_ENV, "0") == "1"

        self.checkpoint_path = checkpoint_path or os.environ.get(_CHECKPOINT_PATH_ENV, _DEFAULT_CHECKPOINT_PATH)

        self._qty_threshold = (
            qty_threshold if qty_threshold is not None else int(os.environ.get("HFT_STARTUP_RECON_QTY_THRESHOLD", "10"))
        )
        self._futures_qty_threshold = (
            futures_qty_threshold
            if futures_qty_threshold is not None
            else int(os.environ.get("HFT_STARTUP_RECON_FUTURES_QTY_THRESHOLD", "2"))
        )

        self.discrepancies: List[PositionDiscrepancy] = []
        self.status: int = 0

    async def verify(self) -> List[PositionDiscrepancy]:
        """Run the one-shot verification.

        Returns the list of discrepancies found (empty means positions match).
        Updates the ``startup_recon_status`` Prometheus gauge.

        If *blocking* is ``True`` and discrepancies are found, raises
        ``RuntimeError`` to prevent the system from starting.
        """
        logger.info(
            "startup_recon: starting position verification",
            blocking=self.blocking,
            checkpoint_path=self.checkpoint_path,
        )
        t0 = timebase.now_ns()

        try:
            # 1. Fetch broker positions
            fill_gen_before = getattr(self.store, "fill_generation", None)
            broker_map = await self._fetch_broker_positions()

            # 2. Build local position map
            local_accounts: set[str] = set()
            local_map = self._build_local_map(local_accounts)

            # 3. Optionally merge checkpoint data (for symbols not in local store)
            if self.checkpoint_path:
                from hft_platform.execution.checkpoint import (
                    PositionCheckpointWriter,  # noqa: PLC0415
                    checkpoint_identity_mismatch,  # noqa: PLC0415
                )

                ckpt_data = PositionCheckpointWriter.load_checkpoint(self.checkpoint_path)
                if ckpt_data is not None and checkpoint_identity_mismatch(ckpt_data, self.identity):
                    ckpt_data = None
                if ckpt_data is not None:
                    ckpt_positions = ckpt_data.get("positions", {})
                    # Aggregate symbol-level qty from per-strategy checkpoint entries
                    checkpoint_map: Dict[str, int] = {}
                    for _key, pos_data in ckpt_positions.items():
                        sym = pos_data.get("symbol", _key.split(":")[-1])
                        account = pos_data.get("account_id") or self._parse_composite_key(_key)[0]
                        if pos_data.get("net_qty", 0) and account:
                            local_accounts.add(str(account))
                        checkpoint_map[sym] = checkpoint_map.get(sym, 0) + pos_data.get("net_qty", 0)
                    if checkpoint_map:
                        logger.info(
                            "startup_recon: loaded checkpoint",
                            symbols=len(checkpoint_map),
                        )
                        for sym, qty in checkpoint_map.items():
                            if sym not in local_map:
                                local_map[sym] = qty

            if len(local_accounts) > 1:
                raise ValueError("broker position snapshot has no account attribution")

            with self.store._fill_lock:
                if fill_gen_before != getattr(self.store, "fill_generation", None):
                    raise ValueError("broker position snapshot straddled a fill")
                self.discrepancies = ReconciliationService._compute_discrepancies(
                    local_map,
                    broker_map,
                )

                elapsed_us = (timebase.now_ns() - t0) // 1000
                if self.discrepancies:
                    self.status = 2
                    _set_recon_status(2)
                    logger.warning(
                        "startup_recon: discrepancies found",
                        count=len(self.discrepancies),
                        elapsed_us=elapsed_us,
                        discrepancies=[
                            {
                                "symbol": d.symbol,
                                "local": d.local_qty,
                                "broker": d.broker_qty,
                                "diff": d.diff,
                            }
                            for d in self.discrepancies
                        ],
                    )
                else:
                    self.status = 1
                    _set_recon_status(1)
                    logger.info(
                        "startup_recon: positions match",
                        symbols_checked=len(set(local_map) | set(broker_map)),
                        elapsed_us=elapsed_us,
                    )

        except Exception as exc:
            self.status = 3
            _set_recon_status(3)
            logger.error(
                "startup_recon: verification failed",
                error=str(exc),
            )
            if self.blocking:
                raise RuntimeError(f"startup_recon: verification error in blocking mode — {exc}") from exc

        if self.blocking and self.status == 2:
            raise RuntimeError(
                f"startup_recon: {len(self.discrepancies)} position "
                f"discrepancies found in blocking mode — refusing to start"
            )

        return self.discrepancies

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _fetch_broker_positions(self) -> Dict[str, int]:
        """Fetch positions from broker and return {symbol: qty} map."""
        raw_positions = await asyncio.to_thread(self.client.get_positions)
        if raw_positions is None or _extract_positions_error(self.client):
            raise ValueError("broker position snapshot unavailable or incomplete")
        return ReconciliationService._build_broker_map(raw_positions)

    def _build_local_map(self, accounts: set[str] | None = None) -> Dict[str, int]:
        """Build {symbol: qty} map from PositionStore."""
        local_map: Dict[str, int] = {}
        for _key, pos in self.store.snapshot_open_positions().items():
            symbol = pos.symbol
            if accounts is not None and pos.net_qty and getattr(pos, "account_id", None):
                accounts.add(str(pos.account_id))
            local_map[symbol] = local_map.get(symbol, 0) + pos.net_qty
        return local_map

    # ------------------------------------------------------------------
    # Position Recovery (dual-source merge + graduated response)
    # ------------------------------------------------------------------

    async def recover(
        self,
        *,
        trading_date: str | None = None,
        account_id: str = "default",
    ) -> RecoveryResult:
        """Dual-source position recovery with graduated response.

        Bug 15 fix: uses the TAIFEX-aware trading-date helper (not plain
        calendar date) so checkpoints written during the 00:00-05:00
        overnight session window align with recovery. A ±1 calendar-day
        tolerance is also applied so that checkpoints written just before
        the 05:00 session close are still accepted if restart occurs
        minutes later (see ``_ckpt_date_within_tolerance``).
        """
        from hft_platform.execution.checkpoint import (
            PositionCheckpointWriter,
            _taifex_trading_date,
        )

        if trading_date is None:
            trading_date = _taifex_trading_date()

        logger.info("position_recovery: starting", trading_date=trading_date)
        fill_gen_before = self.store.fill_generation

        # 1. Load checkpoint
        ckpt_data = None
        ckpt_positions: Dict[str, Dict[str, Any]] = {}
        ckpt_valid = False
        ckpt_aggregates: tuple[int, int] | None = None
        ckpt_unproven = False
        self._ckpt_total_rpnl = None

        if self.checkpoint_path:
            ckpt_data = PositionCheckpointWriter.load_checkpoint(self.checkpoint_path)
            if ckpt_data is not None and self._refuse_foreign_checkpoint(ckpt_data):
                ckpt_data = None
            if ckpt_data is not None:
                ckpt_td = ckpt_data.get("trading_date")
                if self._ckpt_date_within_tolerance(ckpt_td, trading_date):
                    ckpt_valid = True
                    ckpt_positions = ckpt_data.get("positions", {})
                    # M2: Restore portfolio-level aggregates so StormGuard drawdown
                    # resumes from the correct high-watermark after crash recovery.
                    #
                    # Presence, not truthiness. A checkpoint recording peak=0 and
                    # total=0 is a *valid* record, and it still needs rebanking
                    # whenever the surviving positions do not themselves sum to
                    # zero -- a retained position at +100000 against an evicted
                    # -100000 totals zero, but restores as +100000 and inflates
                    # peak by the same amount. Reading the checkpoint's own zero
                    # as "no checkpoint aggregates" is what made that invisible;
                    # only a genuinely absent field means a pre-M2 checkpoint.
                    has_aggregates = (
                        ckpt_data.get("peak_equity_scaled") is not None
                        or ckpt_data.get("total_realized_pnl_scaled") is not None
                    )
                    if has_aggregates:
                        peak_equity = int(ckpt_data.get("peak_equity_scaled") or 0)
                        total_rpnl = int(ckpt_data.get("total_realized_pnl_scaled") or 0)
                        ckpt_aggregates = (peak_equity, total_rpnl)
                    logger.info("position_recovery: checkpoint valid", symbols=len(ckpt_positions))
                else:
                    stale = ckpt_data.get("positions", {}).values()
                    ckpt_unproven = any(isinstance(p, dict) and p.get("net_qty", 0) for p in stale)
                    logger.warning(
                        "position_recovery: checkpoint stale",
                        checkpoint_date=ckpt_td,
                        current_date=trading_date,
                    )
            elif os.path.exists(self.checkpoint_path):
                ckpt_unproven = True
                logger.error("position_recovery: checkpoint unreadable", path=self.checkpoint_path)
            else:
                logger.info("position_recovery: no checkpoint found")

        # 2. Query broker
        broker_map: Dict[str, int] = {}
        broker_available = False
        try:
            broker_map = await self._fetch_broker_positions()
            broker_available = True
            logger.info("position_recovery: broker positions fetched", symbols=len(broker_map))
        except Exception as exc:
            logger.warning("position_recovery: broker unavailable", error=str(exc))

        with self.store._fill_lock:
            if fill_gen_before != 0 or self.store.fill_generation != fill_gen_before:
                logger.error("position_recovery: fill raced with recovery; refusing baseline")
                _set_recon_status(3)
                result = RecoveryResult(source="fill_race", halted=True)
            else:
                if ckpt_aggregates is not None:
                    peak_equity, total_rpnl = ckpt_aggregates
                    self.store._restore_portfolio_aggregates_locked(peak_equity, total_rpnl)
                    self._ckpt_total_rpnl = total_rpnl
                if ckpt_valid and broker_available:
                    result = self._recover_dual(ckpt_positions, broker_map, account_id)
                elif broker_available and self._no_local_book(ckpt_unproven, broker_map):
                    _set_recon_status(3)
                    held = [
                        {"symbol": s, "broker_qty": q, "action": "halt_no_local_book"} for s, q in broker_map.items()
                    ]
                    result = RecoveryResult(source="no_local_book", halted=True, mismatches=held)
                elif broker_available:
                    result = self._recover_broker_only(broker_map, account_id)
                elif ckpt_valid:
                    result = self._recover_checkpoint_only(ckpt_positions, account_id)
                else:
                    _set_recon_status(3)
                    result = RecoveryResult(source="empty", halted=True)
                self._rebank_unaccounted_realized_pnl()
                self._restore_applied_fills(ckpt_data, result)
        return result

    def _restore_applied_fills(self, ckpt_data: Dict[str, Any] | None, result: RecoveryResult) -> None:
        """Take over the checkpoint's list of contained deals when the book restored is the checkpoint's own.

        Not for a checkpoint of an unproven account, nor when recovery corrected a quantity
        or restored nothing: the list would then describe another book. Caller holds the fill lock.
        """

        if ckpt_data is None:
            return
        log = checkpoint_applied_fills(ckpt_data)
        own = bool(self.identity) and isinstance(ckpt_data.get("identity"), dict)
        kept = all(m.get("action") in ("kept_local_conflict", "dropped_settled") for m in result.mismatches)
        restored = result.source == "checkpoint_only" or (result.source == "dual" and not result.halted)
        if log is not None and own and kept and restored:
            self.store._restore_applied_fills_locked(log)

    def _no_local_book(self, ckpt_unproven: bool, broker_map: Dict[str, int]) -> bool:
        """True when the broker's positions would be taken with no platform record to check them against.

        Only where an operator is asked instead (``keep_local_on_mismatch``). Under a paper
        order path the account's lots are not the platform's, so they are loaded as before.
        """
        if not self.keep_local_on_mismatch:
            return False
        comparable = self._order_mode not in _NON_COMPARABLE_ORDER_MODES
        return ckpt_unproven or (comparable and any(broker_map.values()))

    def _refuse_foreign_checkpoint(self, ckpt_data: Dict[str, Any]) -> bool:
        """True when the checkpoint belongs to another broker, account or venue.

        Its positions and PnL aggregates are then not restored: recovery falls
        back to the broker snapshot, as when there is no checkpoint. The file is
        renamed aside rather than left for the next periodic write to overwrite,
        so the other engine's state can still be inspected.
        """
        from hft_platform.execution.checkpoint import checkpoint_identity_mismatch  # noqa: PLC0415

        mismatched = checkpoint_identity_mismatch(ckpt_data, self.identity)
        if not mismatched:
            if self.identity and not isinstance(ckpt_data.get("identity"), dict):
                logger.warning("position_recovery: checkpoint has no identity (legacy), restoring once")
            return False
        aside = f"{self.checkpoint_path}.foreign.{timebase.now_ns()}"
        try:
            os.replace(self.checkpoint_path, aside)
        except OSError as exc:
            aside = ""
            logger.warning("position_recovery: foreign checkpoint not moved aside", error=str(exc))
        logger.error(
            "position_recovery: checkpoint identity mismatch, not restored",
            mismatched_fields=mismatched,
            moved_to=aside,
        )
        try:
            from hft_platform.observability.metrics import MetricsRegistry  # noqa: PLC0415

            if (metrics := MetricsRegistry.get()) is not None:
                metrics.startup_warnings_total.labels(component="checkpoint_identity").inc()
        except Exception as exc:  # noqa: BLE001 - metrics must never block recovery
            logger.debug("checkpoint_identity_metric_failed", error=str(exc))
        return True

    @staticmethod
    def _ckpt_date_within_tolerance(
        ckpt_td: str | None,
        current_td: str,
        tolerance_days: int = 1,
    ) -> bool:
        """Bug 15: accept checkpoint if ``ckpt_td`` is within ±tolerance_days
        of ``current_td``.

        This guards the 00:00-05:00 TAIFEX night-session rollover window
        where a checkpoint written at 04:59 (trading_date=D-1) should still
        be recognised by a recovery run at 05:01 (trading_date=D).

        Returns False on missing or malformed dates; caller then logs
        ``checkpoint stale`` at warning level.
        """
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo

        if not ckpt_td or len(ckpt_td) != 8 or not ckpt_td.isdecimal():
            return False
        if ckpt_td == current_td:
            return True
        try:
            a = _dt.strptime(ckpt_td, "%Y%m%d")
            b = _dt.strptime(current_td, "%Y%m%d")
        except ValueError:
            return False
        delta_days = abs((a - b).days)
        if delta_days == 0:
            return True
        if delta_days > tolerance_days:
            return False

        # Only treat adjacent trading dates as equivalent during the brief
        # 05:00 handover window where a just-written night-session checkpoint
        # can legitimately straddle the TAIFEX trading-date rollover.
        now_tpe = _dt.fromtimestamp(timebase.now_s(), tz=ZoneInfo("Asia/Taipei"))
        return now_tpe.hour == 5 and now_tpe.minute <= 5

    @staticmethod
    def _parse_composite_key(key: str) -> tuple[str, str, str]:
        """Parse ``account:strategy:symbol`` or ``account:symbol`` composite key.

        Returns ``(account_id, strategy_id, symbol)``; strategy_id may be empty.
        """
        parts = key.split(":")
        if len(parts) >= 3:
            return parts[0], parts[1], ":".join(parts[2:])
        if len(parts) == 2:
            return parts[0], "", parts[1]
        return "", "", key

    def _recover_dual(
        self,
        ckpt_positions: Dict[str, Dict[str, Any]],
        broker_map: Dict[str, int],
        account_id: str,
        *,
        delivery_cutoff: date | None = None,
    ) -> RecoveryResult:
        """Cross-validate checkpoint vs broker, apply graduated response.

        Comparison is at symbol-level (broker reports symbol-level only).
        Storage preserves per-strategy granularity from checkpoint.

        ``delivery_cutoff`` is the earliest delivery date still trading;
        contracts delivering before it have settled. Defaults to now.
        """
        cutoff = delivery_cutoff if delivery_cutoff is not None else taifex_delivery_cutoff(timebase.now_ns())
        accounts = {
            str(data.get("account_id") or self._parse_composite_key(key)[0] or account_id)
            for key, data in ckpt_positions.items()
            if data.get("net_qty", 0)
        }
        if len(accounts) > 1:
            _set_recon_status(3)
            return RecoveryResult(
                source="dual",
                halted=True,
                mismatches=[{"action": "halt_account_attribution_unavailable"}],
            )
        all_symbols = set(broker_map.keys())
        for pos_data in ckpt_positions.values():
            sym = pos_data.get("symbol", "")
            if sym:
                all_symbols.add(sym)

        # Build symbol-level qty by ACCUMULATING across strategies
        ckpt_qty_map: Dict[str, int] = {}
        # Group checkpoint entries by symbol (preserving composite keys)
        ckpt_entries_by_symbol: Dict[str, list[tuple[str, Dict[str, Any]]]] = {}
        for _key, pos_data in ckpt_positions.items():
            sym = pos_data.get("symbol", _key.split(":")[-1])
            ckpt_qty_map[sym] = ckpt_qty_map.get(sym, 0) + pos_data.get("net_qty", 0)
            ckpt_entries_by_symbol.setdefault(sym, []).append((_key, pos_data))

        mismatches: list[dict] = []
        has_critical = False
        auto_corrected = 0
        not_comparable = 0
        merged: Dict[str, Dict[str, Any]] = {}
        sim_unverifiable = self._order_mode in _NON_COMPARABLE_ORDER_MODES

        for symbol in all_symbols:
            ckpt_qty = ckpt_qty_map.get(symbol, 0)
            broker_qty = broker_map.get(symbol, 0)
            classification = self._classify_discrepancy(symbol, ckpt_qty, broker_qty)

            entries = ckpt_entries_by_symbol.get(symbol, [])

            # Exactly ONE direction is undefined under a paper order path: a
            # position the checkpoint holds and the live account reports as 0.

            # That is the configured routing, not drift, and on 2026-09-04 it
            # halted the engine on checkpoint -4 vs broker 0.
            #
            # The opposite direction stays fully meaningful and is deliberately
            # NOT suppressed: a position the BROKER reports and the platform
            # does not hold was placed outside this platform, and paper routing
            # explains nothing about it. Same partition as
            # ``ReconciliationService`` draws for the steady-state loop.
            has_open_entries = any(data.get("net_qty", 0) != 0 for _, data in entries)
            if (
                broker_qty == 0
                and has_open_entries
                and (sim_unverifiable or ckpt_qty == 0 or self.keep_local_on_mismatch)
            ):
                try:
                    settled_on = _settled_delivery_date(symbol, cutoff=cutoff)
                except Exception as exc:
                    has_critical = True
                    mismatches.append({"symbol": symbol, "action": "halt_settlement_unproven"})
                    logger.warning("settlement_calendar_unavailable", symbol=symbol, error=str(exc))
                    continue
                if settled_on is not None:
                    has_critical = has_critical or ckpt_qty == 0
                    if ckpt_qty != 0:
                        auto_corrected += 1
                    mismatches.append(
                        {
                            "symbol": symbol,
                            "checkpoint_qty": ckpt_qty,
                            "broker_qty": broker_qty,
                            "action": "halt_settlement_unproven" if ckpt_qty == 0 else "dropped_settled",
                        }
                    )
                    logger.warning(
                        "expired_contract_settlement_unproven"
                        if ckpt_qty == 0
                        else "expired_contract_position_settled",
                        symbol=symbol,
                        qty=ckpt_qty,
                        delivery_date=settled_on.isoformat(),
                        delivery_cutoff=cutoff.isoformat(),
                        order_mode=self._order_mode,
                        consequence=(
                            "recovery halted pending settlement evidence and accounting"
                            if ckpt_qty == 0
                            else "not restored; the exchange settled it and the settlement PnL is not booked"
                        ),
                    )
                    continue
            if sim_unverifiable and broker_qty == 0 and has_open_entries:
                not_comparable += 1
                mismatches.append(
                    {
                        "symbol": symbol,
                        "checkpoint_qty": ckpt_qty,
                        "broker_qty": broker_qty,
                        "action": "preserved_not_comparable",
                    }
                )
                # Restore the checkpoint unchanged. ``ckpt_total == target_qty``
                # so the per-strategy split is preserved exactly.
                self._distribute_correction(entries, ckpt_qty, account_id, merged, symbol=symbol)
                continue

            if classification in {"critical", "minor"}:
                resolved = self._resolve_quantity_mismatch(
                    entries, ckpt_qty, broker_qty, account_id, merged, symbol, mismatches
                )
                has_critical = has_critical or not resolved
                auto_corrected += int(resolved)
            else:
                if broker_qty != 0 or entries:
                    self._distribute_correction(entries, broker_qty, account_id, merged, symbol=symbol)

        _set_recon_not_comparable(not_comparable)
        if not_comparable:
            logger.warning(
                "startup_recon_not_comparable_under_sim_order_mode",
                order_mode=self._order_mode,
                symbols=[m["symbol"] for m in mismatches if m["action"] == "preserved_not_comparable"],
                consequence=(
                    "checkpoint positions cannot be confirmed against a live account "
                    "while orders route to paper; restored as recorded, never halted on"
                ),
            )

        if has_critical:
            _set_recon_status(3)
            return RecoveryResult(source="dual", halted=True, mismatches=mismatches)

        loaded = self._write_to_store(merged, account_id)
        # 1 means "positions match". A book that could not be compared has not
        # matched anything, and a startup that verified nothing must not read as
        # a clean pass on the one gauge an operator looks at.
        status_val = 2 if (auto_corrected > 0 or not_comparable > 0) else 1
        _set_recon_status(status_val)
        _set_recon_positions_loaded(loaded)
        _set_recon_auto_corrected(auto_corrected)
        return RecoveryResult(
            source="dual",
            positions_loaded=loaded,
            auto_corrected=auto_corrected,
            mismatches=mismatches,
        )

    def _distribute_correction(
        self,
        entries: list[tuple[str, Dict[str, Any]]],
        target_qty: int,
        account_id: str,
        merged: Dict[str, Dict[str, Any]],
        symbol: str = "",
    ) -> None:
        """Write checkpoint entries into *merged*, adjusting to match broker qty.

        For single-strategy entries: straightforward replacement.
        For multi-strategy: assign broker qty to the first entry and zero the rest
        (conservative approach — avoids inventing strategy-level splits the broker
        cannot confirm).
        """
        if not entries:
            if target_qty != 0 and symbol:
                key = f"{account_id}:{MANUAL_STRATEGY_ID}:{symbol}"
                merged[key] = {
                    "symbol": symbol,
                    "net_qty": target_qty,
                    # -1, not 0, for the same reason ``_recover_broker_only``
                    # gives below: the broker told us a quantity and not a cost
                    # basis, and every downstream consumer detects "unknown
                    # basis" with ``avg_price_scaled < 0``
                    # (checkpoint.py:138, checkpoint.py:155, positions.py:586).
                    # A 0 here is not a sentinel -- it is read as a real fill at
                    # price zero, so unrealized PnL accrues at mid x qty x
                    # multiplier on every tick and the first close books the
                    # entire notional as profit.
                    "avg_price_scaled": -1,
                    "realized_pnl_scaled": 0,
                    "fees_scaled": 0,
                    "account_id": account_id,
                    "strategy_id": MANUAL_STRATEGY_ID,
                }
                logger.info(
                    "position_recovery: created entry from broker",
                    symbol=symbol,
                    qty=target_qty,
                )
            return
        if len(entries) == 1:
            key, data = entries[0]
            ckpt_acct, ckpt_strat, sym = self._parse_composite_key(key)
            merged[key] = {
                "symbol": data.get("symbol", sym),
                "net_qty": target_qty,
                "avg_price_scaled": data.get("avg_price_scaled", 0),
                "realized_pnl_scaled": data.get("realized_pnl_scaled", 0),
                "fees_scaled": data.get("fees_scaled", 0),
                "account_id": ckpt_acct or account_id,
                "strategy_id": ckpt_strat,
            }
            return
        # Multi-strategy: preserve per-strategy split from checkpoint when total
        # matches. Otherwise assign proportionally (rounded, remainder to first).
        ckpt_total = sum(d.get("net_qty", 0) for _, d in entries)
        # First pass: compute adjusted quantities per entry.
        adj_qtys: list[int] = []
        for i, (_key, data) in enumerate(entries):
            entry_qty = data.get("net_qty", 0)
            if ckpt_total == target_qty:
                adj_qtys.append(entry_qty)
            elif ckpt_total != 0:
                adj_qtys.append(round(entry_qty * target_qty / ckpt_total))
            else:
                adj_qtys.append(target_qty if i == 0 else 0)
        # Remainder correction: ensure sum equals target_qty exactly.
        remainder = target_qty - sum(adj_qtys)
        if remainder != 0:
            adj_qtys[0] += remainder
        # Second pass: write into merged dict.
        for idx, (key, data) in enumerate(entries):
            ckpt_acct, ckpt_strat, sym = self._parse_composite_key(key)
            merged[key] = {
                "symbol": data.get("symbol", sym),
                "net_qty": adj_qtys[idx],
                "avg_price_scaled": data.get("avg_price_scaled", 0),
                "realized_pnl_scaled": data.get("realized_pnl_scaled", 0),
                "fees_scaled": data.get("fees_scaled", 0),
                "account_id": ckpt_acct or account_id,
                "strategy_id": ckpt_strat,
            }

    def _resolve_quantity_mismatch(
        self,
        entries: list[tuple[str, Dict[str, Any]]],
        ckpt_qty: int,
        broker_qty: int,
        account_id: str,
        merged: Dict[str, Dict[str, Any]],
        symbol: str,
        mismatches: list[dict],
    ) -> bool:
        """Record a checkpoint/broker quantity mismatch; True when it was resolved.

        Without ``keep_local_on_mismatch`` it is a halt, as it always was. With it the
        checkpoint's lots are restored as recorded and recovery goes on: nothing here
        proves which book is right. The exception is a lot the live account holds and a
        paper platform never had, which is loaded at the broker's quantity.
        """
        external = ckpt_qty == 0 and self._order_mode in _NON_COMPARABLE_ORDER_MODES
        action = "halt"
        if self.keep_local_on_mismatch:
            action = "broker_truth" if external else "kept_local_conflict"
        mismatches.append(
            {
                "symbol": symbol,
                "checkpoint_qty": ckpt_qty,
                "broker_qty": broker_qty,
                "action": action,
            }
        )
        if not self.keep_local_on_mismatch:
            return False
        if external:
            self._apply_broker_truth(entries, broker_qty, account_id, merged, symbol=symbol)
        else:
            for key, data in entries:
                ckpt_acct, ckpt_strat, _sym = self._parse_composite_key(key)
                history = ckpt_strat and (data.get("realized_pnl_scaled", 0) or data.get("fees_scaled", 0))
                if data.get("net_qty", 0) or history:
                    owner = {"account_id": ckpt_acct or account_id, "strategy_id": ckpt_strat}
                    merged[key] = {**owner, **data}
        return True

    def _apply_broker_truth(
        self,
        entries: list[tuple[str, Dict[str, Any]]],
        broker_qty: int,
        account_id: str,
        merged: Dict[str, Dict[str, Any]],
        symbol: str,
    ) -> None:
        """Restore *symbol* at the broker's quantity, keeping the checkpoint's attribution.

        The split across strategies follows ``_distribute_correction``. A cost
        basis is kept only where the corrected entry is the same side as the
        recorded one and no larger: a lot that flipped side or grew has an
        unknown basis, written as the ``-1`` sentinel every consumer detects.
        """
        recorded = {key: int(data.get("net_qty", 0) or 0) for key, data in entries}
        before = set(merged)
        self._distribute_correction(entries, broker_qty, account_id, merged, symbol=symbol)
        touched = (set(merged) - before) | (set(recorded) & set(merged))
        for key in touched:
            data = merged[key]
            old_qty = recorded.get(key, 0)
            new_qty = int(data.get("net_qty", 0) or 0)
            same_side = (old_qty > 0 and new_qty > 0) or (old_qty < 0 and new_qty < 0)
            if new_qty != 0 and not (same_side and abs(new_qty) <= abs(old_qty)):
                data["avg_price_scaled"] = -1

    def _recover_broker_only(self, broker_map: Dict[str, int], account_id: str) -> RecoveryResult:
        """Use broker positions only (no valid checkpoint).

        Broker APIs report symbol-level totals without per-strategy attribution.
        Uses ``MANUAL_STRATEGY_ID`` to explicitly mark manual/orphan ownership.
        StrategyRunner dispatches ``MANUAL`` positions to matching strategies on first
        fill via the lookup in ``positions_by_strategy.get(MANUAL_STRATEGY_ID)``.
        """
        merged: Dict[str, Dict[str, Any]] = {}
        for symbol, qty in broker_map.items():
            if qty != 0:
                # avg_price_scaled=0 causes massive fake PnL on first close.
                # Use a sentinel -1 so downstream can detect "unknown cost basis"
                # and avoid treating first close as profit from zero.
                key = f"{account_id}:{MANUAL_STRATEGY_ID}:{symbol}"
                merged[key] = {
                    "symbol": symbol,
                    "net_qty": qty,
                    "avg_price_scaled": -1,
                    "realized_pnl_scaled": 0,
                    "fees_scaled": 0,
                    "account_id": account_id,
                    "strategy_id": MANUAL_STRATEGY_ID,
                }
        loaded = self._write_to_store(merged, account_id)
        _set_recon_status(1)
        _set_recon_positions_loaded(loaded)
        return RecoveryResult(source="broker_only", positions_loaded=loaded)

    def _recover_checkpoint_only(
        self,
        ckpt_positions: Dict[str, Dict[str, Any]],
        account_id: str,
    ) -> RecoveryResult:
        """Use checkpoint positions only (broker unavailable).

        Preserves per-strategy granularity from checkpoint composite keys.
        """
        merged: Dict[str, Dict[str, Any]] = {}
        for _key, pos_data in ckpt_positions.items():
            ckpt_acct, ckpt_strat, sym = self._parse_composite_key(_key)
            qty = pos_data.get("net_qty", 0)
            if qty != 0 or (ckpt_strat and (pos_data.get("realized_pnl_scaled", 0) or pos_data.get("fees_scaled", 0))):
                merged[_key] = {
                    "symbol": pos_data.get("symbol", sym),
                    "net_qty": qty,
                    "avg_price_scaled": pos_data.get("avg_price_scaled", 0),
                    "realized_pnl_scaled": pos_data.get("realized_pnl_scaled", 0),
                    "fees_scaled": pos_data.get("fees_scaled", 0),
                    "account_id": ckpt_acct or account_id,
                    "strategy_id": ckpt_strat,
                }
        loaded = self._write_to_store(merged, account_id)
        _set_recon_status(3)
        _set_recon_positions_loaded(loaded)
        return RecoveryResult(source="checkpoint_only", positions_loaded=loaded, halted=True)

    def _classify_discrepancy(self, symbol: str, ckpt_qty: int, broker_qty: int) -> str:
        """Returns 'match', 'minor', or 'critical'."""
        if ckpt_qty == broker_qty:
            return "match"
        diff = abs(ckpt_qty - broker_qty)
        # Side mismatch (long vs short) is always critical
        if (ckpt_qty > 0 and broker_qty < 0) or (ckpt_qty < 0 and broker_qty > 0):
            return "critical"
        threshold = self._futures_qty_threshold if self._is_futures(symbol) else self._qty_threshold
        return "minor" if diff <= threshold else "critical"

    @staticmethod
    def _is_futures(symbol: str) -> bool:
        """Heuristic: futures symbols contain common TAIFEX prefixes.

        Delegates to :func:`hft_platform.core.symbol_classifier.is_futures_symbol`
        to keep a single source of truth shared with ``ReconciliationService``.
        """
        return is_futures_symbol(symbol)

    def _write_to_store(self, positions: Dict[str, Dict[str, Any]], account_id: str) -> int:
        """Write recovered positions into PositionStore via load_recovery.

        Positions are stored as pending recovery entries.  When the entry
        includes a ``strategy_id`` the key is ``account:strategy:symbol``
        so each strategy receives its own recovered position on first fill.
        """
        count = 0
        for _key, data in positions.items():
            self.store.load_recovery(
                account_id=data.get("account_id", account_id),
                symbol=data.get("symbol", _key.split(":")[-1]),
                net_qty=data["net_qty"],
                avg_price_scaled=data.get("avg_price_scaled", 0),
                realized_pnl_scaled=data.get("realized_pnl_scaled", 0),
                fees_scaled=data.get("fees_scaled", 0),
                strategy_id=data.get("strategy_id", ""),
            )
            count += 1
        return count

    def _rebank_unaccounted_realized_pnl(self) -> None:
        """Make the store reproduce the checkpoint's total from what it holds.

        Recovery reinstates fewer positions than the checkpoint recorded --
        ``load_recovery`` drops flat entries, the broker-sourced paths replace
        the checkpoint's positions -- so the realized PnL the survivors carry is
        short of the total that was just restored. The first *opening* fill
        recomputes the total from positions + recovery + bank and that shortfall
        disappears, while ``_peak_equity_scaled`` keeps it: the difference is
        reported as drawdown that never happened.

        Caller holds the store's fill lock. Called on recovery exits with a
        checkpoint, including the halted ones. Those
        leave the store holding restored aggregates and no positions at all,
        which is the largest shortfall of the lot -- a halt that also leaves the
        store internally inconsistent is not fail-closed.
        """
        ckpt_total = self._ckpt_total_rpnl
        if ckpt_total is None:
            return
        banked = self.store._rebank_unaccounted_realized_pnl_locked(ckpt_total)
        if banked:
            logger.info(
                "position_recovery: unaccounted realized PnL banked",
                banked_scaled=banked,
                total_realized_pnl_scaled=ckpt_total,
            )
