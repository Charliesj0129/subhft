"""CE2-04: ExposureStore — atomic CAS exposure tracking with integer arithmetic.

Architecture (D2):
- Lock scope: dict lookup + integer arithmetic only (~200 ns).
- All values are scaled integers (Precision Law).
- CANCEL/FORCE_FLAT intents skip check_and_update.
- AMEND intents compute delta exposure against the original order's reservation.
- Symbol cardinality is bounded by _max_symbols (CE2-12); zero-balance eviction
  runs before rejecting new symbols.
- Per-order tracking enables identity-based release after confirmation.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from structlog import get_logger

from hft_platform.contracts.strategy import IntentType, OrderIntent
from hft_platform.risk.admission import MODE_ENFORCE, pending_ledger_mode

if TYPE_CHECKING:
    from hft_platform.contracts.ref import ContractRef

logger = get_logger("gateway.exposure")


def _ttl_release_enabled() -> bool:
    """Age-based release is on unless the boot flag HFT_PENDING_LEDGER is enforce."""
    return pending_ledger_mode() != MODE_ENFORCE


def order_key_for(intent: Any) -> str:
    """The per-order exposure key of a NEW intent: its idempotency key, else the admission order key.

    A runner-built intent carries no idempotency key. The admission ledger names such an order
    "strategy_id:intent_id"; the exposure record uses the same name, so every admitted NEW has a
    per-order record and the retire hook can find it.
    """
    key = getattr(intent, "idempotency_key", "") or ""
    if key:
        return str(key)
    strategy_id = getattr(intent, "strategy_id", "")
    intent_id = getattr(intent, "intent_id", 0)
    return f"{strategy_id}:{intent_id}"


class ExposureLimitError(RuntimeError):
    """Raised when ExposureStore cannot admit a new symbol entry after eviction."""


@dataclass(slots=True)
class ExposureKey:
    """Identifies a single exposure bucket.

    ``symbol`` remains the canonical string key for the internal dict
    (avoiding per-tick ContractRef hashing).
    ``contract`` is optional structured metadata (Gate 3) carried for
    observability.
    When both are set we trust ``symbol`` (callers build it via
    :meth:`from_intent` which derives it from ``contract.display()`` when
    ``contract`` is set).
    """

    account: str
    strategy_id: str
    symbol: str
    contract: Optional["ContractRef"] = field(default=None, compare=False)

    @classmethod
    def from_intent(
        cls,
        intent: OrderIntent,
        *,
        account: str = "default",
    ) -> "ExposureKey":
        """Build an :class:`ExposureKey` from an :class:`OrderIntent`.

        When ``intent.contract`` is set, its ``display()`` is used as the
        canonical ``symbol`` — this guarantees identical bucketing between
        intents that carry a structured ref and intents that only carry
        ``symbol``. The raw ``contract`` is stored for downstream
        observability and migration consumers.
        """
        contract: Any = getattr(intent, "contract", None)
        if contract is not None:
            try:
                canonical = contract.display()
            except Exception:  # noqa: BLE001 — defensive; fall back to symbol
                canonical = intent.symbol
        else:
            canonical = intent.symbol
        return cls(
            account=account,
            strategy_id=intent.strategy_id,
            symbol=canonical,
            contract=contract,
        )


@dataclass(slots=True)
class ExposureLimits:
    max_notional_scaled: int = 0  # 0 = unlimited per account and strategy
    global_max_notional_scaled: int = 0  # 0 = unlimited global


class ExposureStore:
    """Thread-safe per-account/strategy/symbol notional tracker.

    Env vars:
        HFT_EXPOSURE_GLOBAL_MAX_NOTIONAL: global max notional (scaled int; 0=disabled)
        HFT_EXPOSURE_MAX_SYMBOLS: max unique (acct, strategy, symbol) entries (default 10_000)
        HFT_EXPOSURE_MAX_ORDERS: max outstanding tracked orders (default 10_000)
    """

    def __init__(
        self,
        global_max_notional: int | None = None,
        limits: Optional[dict[str, ExposureLimits]] = None,
        max_symbols: int | None = None,
    ) -> None:
        _gmax = (
            global_max_notional
            if global_max_notional is not None
            else int(os.getenv("HFT_EXPOSURE_GLOBAL_MAX_NOTIONAL", "0"))
        )
        self._global_max: int = _gmax
        self._max_symbols: int = (
            max_symbols if max_symbols is not None else int(os.getenv("HFT_EXPOSURE_MAX_SYMBOLS", "10000"))
        )
        self._max_orders: int = max(1, int(os.getenv("HFT_EXPOSURE_MAX_ORDERS", "10000")))
        # acct → strategy_id → symbol → notional_scaled
        self._exposure: dict[str, dict[str, dict[str, int]]] = {}
        self._symbol_count: int = 0  # tracks total leaf entries
        self._global_notional: int = 0
        self._strategy_notional = dict[tuple[str, str], int]()
        self._lock = threading.Lock()
        self._limits: dict[str, ExposureLimits] = limits or {}

        self._order_notionals: dict[str, int] = {}  # order_key → reserved notional
        self._order_ts: dict[str, float] = {}  # order_key → monotonic timestamp
        self._order_exp_keys: dict[str, tuple[str, str, str]] = {}  # order_key → (acct, strat, sym)
        self._order_commands: dict[str, Any] = {}
        self._pending_amend_deltas: dict[str, int] = {}
        self._pending_amend_keys: dict[str, Any] = {}
        self._pending_amend_commands: dict[str, Any] = {}
        self._released_orders: dict[str, None] = {}
        self.ttl_release_enabled: bool = _ttl_release_enabled()

    # ── Hot path ──────────────────────────────────────────────────────────

    def _evict_zeroes(self) -> None:
        """Remove leaf entries with zero notional. Called under self._lock."""
        # A rejected downward amend may restore a temporarily empty bucket.
        rollback_buckets = {
            self._order_exp_keys[target] for target, delta in self._pending_amend_deltas.items() if delta < 0
        }
        removed = 0
        for acct, strat_map in list(self._exposure.items()):
            for strat_id, sym_map in list(strat_map.items()):
                for sym, val in list(sym_map.items()):
                    if val == 0 and (acct, strat_id, sym) not in rollback_buckets:
                        del sym_map[sym]
                        removed += 1
                if not sym_map:
                    del strat_map[strat_id]
            if not strat_map:
                del self._exposure[acct]
        self._symbol_count -= removed

    def _admit_symbol(self, key):
        """Create a zero-balance bucket under the store lock."""
        if key.symbol in self._exposure.get(key.account, {}).get(key.strategy_id, {}):
            return
        if self._symbol_count >= self._max_symbols:
            self._evict_zeroes()
            if self._symbol_count >= self._max_symbols:
                logger.warning(
                    "exposure_symbol_limit_reached",
                    max_symbols=self._max_symbols,
                    account=key.account,
                    strategy_id=key.strategy_id,
                    symbol=key.symbol,
                )
                raise ExposureLimitError(
                    f"ExposureStore symbol limit ({self._max_symbols}) reached; "
                    f"cannot admit ({key.account}, {key.strategy_id}, {key.symbol})"
                )
        self._exposure.setdefault(key.account, {}).setdefault(key.strategy_id, {})[key.symbol] = 0
        self._symbol_count += 1

    def check_and_update(
        self,
        key: ExposureKey,
        intent: OrderIntent,
        *,
        order_key: str = "",
        reservation_id: object | None = None,
    ) -> tuple[bool, str]:
        """Atomic check-and-update with per-order tracking.

        Returns (approved: bool, reason: str).
        CANCEL/FORCE_FLAT intents always return (True, "OK").
        AMEND intents compute delta exposure against the original reservation.

        Args:
            order_key: Unique key for per-order tracking (e.g. idempotency_key).
                If empty, per-order tracking is skipped (backward compat).

        Raises:
            ExposureLimitError: if a new symbol entry cannot be admitted even
                after zero-balance eviction (CE2-12 memory bound).
        """
        return self.check_and_update_typed(
            key,
            intent_type=intent.intent_type,
            price=intent.price,
            qty=intent.qty,
            order_key=order_key,
            reservation_id=reservation_id,
            target_order_key=intent.target_order_id or "",
            price_type=getattr(intent, "price_type", "LMT"),
        )

    def _adjust_notional(self, account, strategy, symbol, delta):
        """Apply an exposure delta under the store lock."""
        strategy_key = (account, strategy)
        strat_exp = self._exposure[account][strategy]
        current = strat_exp.get(symbol, 0)
        updated = max(0, current + delta)
        strat_exp[symbol] = updated
        applied = updated - current
        self._global_notional += applied
        strategy_total = self._strategy_notional.get(strategy_key, 0) + applied
        if strategy_total:
            self._strategy_notional[strategy_key] = strategy_total
        else:
            self._strategy_notional.pop(strategy_key, None)

    def _check_amend_impl(
        self,
        key: ExposureKey,
        target_key: str,
        amend_key: object,
        new_notional: int,
    ) -> tuple[bool, str]:
        """Check AMEND delta exposure against limits.

        Computes delta = new_notional - old_notional (from per-order tracking).
        An untracked original reserves the full new notional, as on main.
        """
        with self._lock:
            bucket = (key.account, key.strategy_id, key.symbol)
            reserved_bucket = self._order_exp_keys.get(target_key)
            if reserved_bucket is None:
                if len(self._order_notionals) >= self._max_orders:
                    return False, "ORDER_RESERVATION_CAPACITY"
            if reserved_bucket is not None and reserved_bucket != bucket:
                return False, "AMEND_EXPOSURE_KEY_MISMATCH"

            old_notional = self._order_notionals.get(target_key, 0)

            new_notional = max(old_notional, new_notional)
            delta = new_notional - old_notional

            if delta > 0:
                # Check global limit for the positive delta
                if self._global_max > 0 and self._global_notional + delta > self._global_max:
                    return False, "GLOBAL_EXPOSURE_LIMIT"

                # Check per-strategy limit for the positive delta
                strat_limits = self._limits.get(key.strategy_id)
                if strat_limits and strat_limits.max_notional_scaled > 0:
                    current = self._strategy_notional.get((key.account, key.strategy_id), 0)
                    if current + delta > strat_limits.max_notional_scaled:
                        return False, "STRATEGY_EXPOSURE_LIMIT"

            self._admit_symbol(key)
            self._adjust_notional(key.account, key.strategy_id, key.symbol, delta)

            # Update per-order record and save delta for possible rollback
            if target_key:
                self._released_orders.pop(target_key, None)
                self._order_notionals[target_key] = old_notional + delta
                self._order_ts[target_key] = time.monotonic()
                self._order_exp_keys.setdefault(target_key, bucket)
                self._pending_amend_deltas[target_key] = delta
                self._pending_amend_keys[target_key] = amend_key
                self._pending_amend_commands.pop(target_key, None)

        return True, "OK"

    def check_and_update_typed(
        self,
        key: ExposureKey,
        *,
        intent_type: int,
        price: int,
        qty: int,
        order_key: str = "",
        target_order_key: str = "",
        price_type: str = "LMT",
        reservation_id: object | None = None,
    ) -> tuple[bool, str]:
        """Typed fast-path variant using primitive fields (avoids OrderIntent materialization)."""
        if int(intent_type) in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT)):
            return True, "OK"

        if int(price) < 0 or int(qty) < 0:
            return False, "EXPOSURE_INVALID_PRICE_OR_QTY"

        if int(price) == 0:
            return False, "EXPOSURE_UNPRICED_ORDER"
        if int(intent_type) == int(IntentType.NEW):
            if price_type != "LMT" and str(price_type).strip().upper() in ("MKT", "MKP"):
                return False, "EXPOSURE_UNBOUNDED_MARKET_NEW"

        if int(intent_type) == int(IntentType.AMEND):
            target_key = target_order_key or order_key
            new_notional = int(price) * int(qty)
            return self._check_amend_impl(key, target_key, reservation_id or order_key or object(), new_notional)

        if price <= 0 or qty <= 0:
            return False, "INVALID_EXPOSURE_ORDER"
        notional = int(price) * int(qty)

        with self._lock:
            if order_key:
                if order_key in self._order_notionals:
                    return False, "ORDER_ALREADY_RESERVED"
                if len(self._order_notionals) >= self._max_orders:
                    return False, "ORDER_RESERVATION_CAPACITY"
            if self._global_max > 0 and self._global_notional + notional > self._global_max:
                return False, "GLOBAL_EXPOSURE_LIMIT"

            strat_limits = self._limits.get(key.strategy_id)
            if strat_limits and strat_limits.max_notional_scaled > 0:
                current = self._strategy_notional.get((key.account, key.strategy_id), 0)
                if current + notional > strat_limits.max_notional_scaled:
                    return False, "STRATEGY_EXPOSURE_LIMIT"

            self._admit_symbol(key)
            self._adjust_notional(key.account, key.strategy_id, key.symbol, notional)

            # Per-order tracking
            if order_key:
                self._released_orders.pop(order_key, None)
                self._order_notionals[order_key] = notional
                self._order_ts[order_key] = time.monotonic()
                self._order_exp_keys[order_key] = (key.account, key.strategy_id, key.symbol)

        return True, "OK"

    def release_exposure(
        self,
        key: ExposureKey,
        intent: OrderIntent,
        *,
        order_key: str = "",
        reservation_id: object | None = None,
    ) -> None:
        """Reduce exposure on rejection.  Uses per-order tracking when available.

        - CANCEL: no-op (CANCEL does not reserve exposure).
        - AMEND: rolls back the delta committed by check_and_update.
        - NEW: releases via per-order tracking if order_key provided; a keyless intent releases the
          record named by ``order_key_for`` unless another command owns it, and only a store that
          never held such a record falls back to notional subtraction (a key already released
          subtracts nothing).
        """
        if intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return

        if intent.intent_type == IntentType.AMEND:
            target_key = intent.target_order_id or order_key
            if target_key:
                self._rollback_amend(key, target_key, reservation_id or order_key or intent.idempotency_key)
            return

        _ok = order_key or intent.idempotency_key
        if _ok:
            self.release_by_order(_ok)
            return

        derived = order_key_for(intent)
        with self._lock:
            if derived in self._order_notionals:
                owner = getattr(self._order_commands.get(derived), "intent", None)
                if owner is None or owner is intent:
                    self._release_by_order_locked(derived)
                return
            if derived in self._released_orders:
                return

        # Legacy fallback: release by notional value
        notional = intent.price * intent.qty
        with self._lock:
            if key.symbol in self._exposure.get(key.account, {}).get(key.strategy_id, {}):
                self._adjust_notional(key.account, key.strategy_id, key.symbol, -notional)

    def release_exposure_typed(
        self,
        key: ExposureKey,
        *,
        intent_type: int,
        price: int,
        qty: int,
        order_key: str = "",
        target_order_key: str = "",
        reservation_id: object | None = None,
    ) -> None:
        if int(intent_type) in (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT)):
            return

        if int(intent_type) == int(IntentType.AMEND):
            target_key = target_order_key or order_key
            if target_key:
                self._rollback_amend(key, target_key, reservation_id or order_key)
            return

        # NEW path — prefer per-order release
        if order_key:
            self.release_by_order(order_key)
            return

        # Legacy fallback
        notional = int(price) * int(qty)
        with self._lock:
            if key.symbol in self._exposure.get(key.account, {}).get(key.strategy_id, {}):
                self._adjust_notional(key.account, key.strategy_id, key.symbol, -notional)

    # ── Per-order lifecycle ──────────────────────────────────────────────

    def has_order(self, order_key: str) -> bool:
        """Check whether a NEW key is still reserved, under the store lock."""
        with self._lock:
            return order_key in self._order_notionals

    def release_by_order(self, order_key: str) -> int:
        """Release exposure for a specific order.  Returns released notional."""
        with self._lock:
            return self._release_by_order_locked(order_key)

    def _remember_released_locked(self, order_key: str) -> None:
        """Remember a released per-order key so the legacy notional fallback cannot subtract it a second time.

        Bounded by the order-record cap: the oldest key is forgotten first.
        """
        self._released_orders.pop(order_key, None)
        self._released_orders[order_key] = None
        while len(self._released_orders) > self._max_orders:
            del self._released_orders[next(iter(self._released_orders))]

    def _release_by_order_locked(self, order_key: str) -> int:
        if order_key in self._order_notionals:
            self._remember_released_locked(order_key)
        notional = self._order_notionals.pop(order_key, 0)
        self._order_ts.pop(order_key, None)
        exp_tuple = self._order_exp_keys.pop(order_key, None)
        self._order_commands.pop(order_key, None)
        self._pending_amend_deltas.pop(order_key, None)
        self._pending_amend_keys.pop(order_key, None)
        self._pending_amend_commands.pop(order_key, None)
        if notional > 0 and exp_tuple:
            acct, strat, sym = exp_tuple
            if sym in self._exposure.get(acct, {}).get(strat, {}):
                self._adjust_notional(acct, strat, sym, -notional)
        return notional

    def bind_order_command(self, order_key: str, command: Any) -> None:
        """Associate a gateway NEW reservation with its actual adapter command."""
        with self._lock:
            if order_key in self._order_notionals:
                self._order_commands[order_key] = command

    def has_order_command(self, order_key: str) -> bool:
        """Check whether a reservation owns a command with the same order key."""
        with self._lock:
            command = self._order_commands.get(order_key)
            intent = getattr(command, "intent", None)
            return intent is not None and order_key_for(intent) == order_key

    def release_by_command(self, order_key: str, command: Any) -> int:
        """Release only the reservation owned by this locally rejected command."""
        with self._lock:
            if self._order_commands.get(order_key) is not command:
                return 0
            return self._release_by_order_locked(order_key)

    def bind_amend_command(self, target_key: str, reservation_id: object, command: Any) -> None:
        """Carry the reservation identity to the command without changing its contract."""
        with self._lock:
            if self._pending_amend_keys.get(target_key) is reservation_id:
                self._pending_amend_commands[target_key] = command

    def release_amend_command(self, key: ExposureKey, target_key: str, command: Any) -> None:
        with self._lock:
            if self._pending_amend_commands.get(target_key) is not command:
                return
            reservation_id = self._pending_amend_keys.get(target_key)
        self._rollback_amend(key, target_key, reservation_id)

    def _rollback_amend(self, key: ExposureKey, target_key: str, amend_key: object) -> None:
        """Undo the delta committed by a rejected AMEND."""
        with self._lock:
            if not amend_key or self._pending_amend_keys.get(target_key) != amend_key:
                return
            if self._order_exp_keys.get(target_key) != (key.account, key.strategy_id, key.symbol):
                return
            self._pending_amend_keys.pop(target_key, None)
            self._pending_amend_commands.pop(target_key, None)
            delta = self._pending_amend_deltas.pop(target_key, 0)
            if delta == 0:
                if self._order_notionals.get(target_key) == 0:
                    self._release_by_order_locked(target_key)
                return
            # Reverse the delta
            if key.symbol in self._exposure.get(key.account, {}).get(key.strategy_id, {}):
                self._adjust_notional(key.account, key.strategy_id, key.symbol, -delta)
            # Restore per-order notional to pre-amend value
            if target_key in self._order_notionals:
                remaining = max(0, self._order_notionals[target_key] - delta)
                if remaining:
                    self._order_notionals[target_key] = remaining
                else:
                    self._order_notionals[target_key] = 0
                    self._release_by_order_locked(target_key)

    def expire_stale_orders(self, max_age_s: float) -> int:
        """Release reservations by age, even though age does not prove terminal state.

        Disabled (returns 0, releases nothing) when HFT_PENDING_LEDGER=enforce at
        construction: the pending ledger keeps an unconfirmed order's exposure.
        """
        if not getattr(self, "ttl_release_enabled", True):
            return 0
        now = time.monotonic()
        with self._lock:
            expired = [key for key, ts in self._order_ts.items() if now - ts > max_age_s]
        count = 0
        for key in expired:
            with self._lock:
                timestamp = self._order_ts.get(key)
                if timestamp is None or now - timestamp <= max_age_s:
                    continue
                notional = self._release_by_order_locked(key)
            if notional > 0:
                count += 1
                logger.info("exposure_order_expired", order_key=key, notional=notional)
        return count

    def get_exposure(self, account: str, strategy_id: str, symbol: str) -> int:
        """Read current exposure (thread-safe snapshot)."""
        with self._lock:
            return self._exposure.get(account, {}).get(strategy_id, {}).get(symbol, 0)

    @property
    def global_notional(self) -> int:
        """Current global exposure notional (thread-safe snapshot)."""
        with self._lock:
            return self._global_notional

    def get_global_notional(self) -> int:
        with self._lock:
            return self._global_notional
