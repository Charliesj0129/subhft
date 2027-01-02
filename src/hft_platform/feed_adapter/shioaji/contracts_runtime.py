from __future__ import annotations

import datetime as dt
import json
import math
import random
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.core.background_tasks import spawn_retained
from hft_platform.core.market_calendar import get_calendar, taifex_delivery_cutoff
from hft_platform.feed_adapter.shioaji._compat import contract_member, is_leaf_contract, iter_contract_category
from hft_platform.feed_adapter.shioaji._infra import (
    acquire_login_slot,
    client_float,
    release_login_slot,
)
from hft_platform.feed_adapter.shioaji.family_populator import _root_from_code

logger = get_logger("feed_adapter.contracts_runtime")

try:
    import shioaji as sj
except Exception:  # pragma: no cover
    sj = None

if TYPE_CHECKING:
    from hft_platform.feed_adapter.shioaji.client import ShioajiClient

# Month number → TAIFEX month letter (A=Jan .. L=Dec)
_MONTH_LETTERS = "ABCDEFGHIJKL"

CONTRACT_REFRESH_POLL_S = 60.0
CONTRACT_REFRESH_RETRY_BASE_S = 300.0
CONTRACT_REFRESH_RETRY_MAX_S = 3600.0
CONTRACT_REFRESH_RETRY_JITTER = 0.1

#: Bounded label values for ``contract_update_events_total``. The SDK declares
#: ``ContractAction`` = FORCE|CHECK and ``ContractUpdateSecurityType`` =
#: ALL|IND|STK|FUT|OPT (``_core.pyi:116-126``), but these arrive as foreign enum
#: objects whose ``str()`` we do not control, and a future SDK may add variants.
#: Anything unrecognised collapses to ``other`` rather than minting a new
#: Prometheus series — same discipline as ``classify_login_failure``.
_CONTRACT_EVENT_ACTIONS = frozenset({"force", "check"})
_CONTRACT_EVENT_SECURITY_TYPES = frozenset({"all", "ind", "stk", "fut", "opt"})


@dataclass(frozen=True)
class _SharedRebuild:
    """One cycle's contract rebuild, shared across the pooled facades.

    The rebuild is process-global data wearing a per-facade coat. Every pooled
    facade resolves ``HFT_CONTRACT_CACHE_PATH`` to the *same* file
    (``config/contracts.json``, 13 MB on THESHOW) and every facade is logged in
    to the same broker account, so their SDK contract stores are identical.
    Measured on THESHOW 2026-08-03: four facades produced identical diffs on
    every hourly cycle (54 727 contracts, ``removed_count`` and
    ``relevant_count`` matching to the digit), each paying a full read → walk →
    write, spanning ~11 s per hour.

    Note what that ~11 s is *not*. The walk below already runs behind
    ``acquire_login_slot`` with a 2 s minimum gap, so the four walks are
    serialised, and ``sdk_walk_ms`` — timed from before the cache read — bills
    each facade for its wait in that queue. The 2026-08-05 readings
    (1197.7 / 3391.4 / 5619.4 / 7975.9 ms, steps of ~2.2 s) are therefore three
    facades queueing, not four contending for the GIL. The real cost is
    ~1.2 s of GIL-held walk **times four**, plus three 2 s stagger gaps spent
    waiting to repeat work that was already done. Sharing removes both.

    Only the *global* half of the cycle lives here. ``relevant_count`` stays
    per-facade because each facade subscribes to its own ~74-symbol shard, and
    that half is a set intersection over 74 codes — the cheap part. ``added`` /
    ``removed`` are kept whole (not the truncated ``[:200]`` log lists) for the
    same reason ``_compute_diff_payload`` computes relevance pre-truncation.

    Nothing large is retained: adds/removes are single digits in a normal cycle,
    so this holds a few dozen strings, not the 54 727-contract list.
    """

    mono: float
    contracts_before: int
    contracts_after: int
    added: tuple[str, ...]
    removed: tuple[str, ...]


#: Guards ``_shared_rebuild``. Distinct from ``ShioajiClient._contract_refresh_lock``,
#: which is *per client* and therefore serialises nothing across pooled facades.
_shared_rebuild_lock = threading.Lock()
_shared_rebuild: _SharedRebuild | None = None

#: The right to perform this cycle's rebuild. Held for the *shareable* part of a
#: refresh only — from before the cache read until just after the result is
#: published — so a sibling that blocks here wakes up to a finished rebuild
#: instead of starting a redundant one.
#:
#: This is the barrier, and it has to be: the first attempt at sharing (PR #392)
#: published on completion and checked on arrival, which cannot ever trade,
#: because the facades arrive *closer together* than one rebuild takes. Measured
#: on THESHOW 2026-08-05: four arrivals spanning **1.494 s** (07:19:29.230 →
#: 07:19:30.724) against a **2.028 s** time-to-publish, so all four sailed past
#: an empty slot and did the work four times over — `ok=4`, `ok_shared` absent.
#: A handoff must be claimed at arrival, never published at completion.
_rebuild_slot_lock = threading.Lock()


def _acquire_rebuild_slot(timeout_s: float) -> bool:
    """Claim this cycle's rebuild, or wait out whichever facade already has it.

    Returns True if the caller now owns the slot (and must release it), False if
    the wait expired — in which case the caller falls back to its own rebuild
    rather than blocking a refresh thread indefinitely behind a wedged sibling.
    """
    if timeout_s <= 0:
        return _rebuild_slot_lock.acquire(blocking=False)
    return _rebuild_slot_lock.acquire(timeout=timeout_s)


def _release_rebuild_slot() -> None:
    """Release the rebuild slot, tolerating a double release.

    The slot is released from several exit paths (publish, integrity failure,
    the outer ``finally``), each guarded by the caller's ``rebuild_slot_held``
    flag — deliberately *not* named ``slot_held``, which this function already
    uses for the unrelated login slot. Swallowing the unheld case keeps a
    bookkeeping slip from turning into a crash on the refresh thread.
    """
    try:
        _rebuild_slot_lock.release()
    except RuntimeError:
        logger.debug("contract_refresh_slot_released_unheld")


def _publish_shared_rebuild(rebuild: _SharedRebuild) -> None:
    global _shared_rebuild
    with _shared_rebuild_lock:
        _shared_rebuild = rebuild


def _take_shared_rebuild(max_age_s: float) -> _SharedRebuild | None:
    """Return this cycle's rebuild if another facade already did the work.

    **Only meaningful when called while holding the rebuild slot.** Called on
    arrival it is always empty — see ``_rebuild_slot_lock`` for the measurement
    that proves it. Holding the slot means any sibling that was going to produce
    a rebuild has already finished and published it.

    ``max_age_s`` must stay well under the refresh interval so a facade whose
    thread has drifted does its own rebuild rather than silently inheriting a
    stale one — in particular the *next* hourly cycle must not inherit this one.
    """
    with _shared_rebuild_lock:
        shared = _shared_rebuild
    if shared is None:
        return None
    if (time.monotonic() - shared.mono) > max_age_s:
        return None
    return shared


def _reset_shared_rebuild() -> None:
    """Test hook — the module globals would otherwise leak between tests."""
    global _shared_rebuild
    with _shared_rebuild_lock:
        _shared_rebuild = None
    if _rebuild_slot_lock.locked():
        _release_rebuild_slot()


def _classify_contract_event_field(value: Any, allowed: frozenset[str]) -> str:
    """Map an SDK enum (or anything else) onto a bounded lowercase label.

    The enums stringify as ``ContractAction.FORCE`` / ``ContractUpdateSecurityType.FUT``
    depending on SDK version, so take the trailing dotted segment and only accept
    it if it is a known variant.
    """
    if value is None:
        return "unknown"
    raw = getattr(value, "name", None) or str(value)
    token = str(raw).rsplit(".", 1)[-1].strip().lower()
    return token if token in allowed else "other"


def _compute_diff_payload(
    *,
    version: int,
    codes_before: set[str],
    codes_after: set[str],
    subscribed: set[str],
) -> dict[str, Any]:
    """Build the ``_contract_refresh_last_diff`` payload for one refresh cycle.

    ``relevant_count`` / ``relevant_codes`` capture the intersection of
    ``(added | removed)`` with currently-subscribed codes and are computed
    on the **full** add/remove sets — not on the truncated ``[:200]`` log
    lists. The 2026-05-12 resubscribe storm hit because a 680-removed-code
    cleanup used the truncated lists for the relevance decision, missing
    the overlap that sorted past position 200.

    The parameter is named ``subscribed`` (not ``subscribed_codes``) so the
    rebind-guard regex in ``test_resubscribe_concurrent.py`` doesn't flag
    callers that pass the live ``c.subscribed_codes`` set by keyword.
    """
    return _diff_payload_from_delta(
        version=version,
        contracts_before=len(codes_before),
        contracts_after=len(codes_after),
        added=sorted(codes_after - codes_before),
        removed=sorted(codes_before - codes_after),
        subscribed=subscribed,
    )


def _diff_payload_from_delta(
    *,
    version: int,
    contracts_before: int,
    contracts_after: int,
    added: Sequence[str],
    removed: Sequence[str],
    subscribed: set[str],
) -> dict[str, Any]:
    """Build the diff payload from an already-computed add/remove delta.

    Split out of ``_compute_diff_payload`` so a pooled facade reusing another
    facade's rebuild pays only for its own ``relevant_*`` fields — the add/remove
    delta is identical across facades, the subscription shard is not.
    """
    relevant = (set(added) | set(removed)) & set(subscribed or ())
    return {
        "version": int(version),
        "contracts_before": int(contracts_before),
        "contracts_after": int(contracts_after),
        "added_count": len(added),
        "removed_count": len(removed),
        "added_codes": list(added[:200]),
        "removed_codes": list(removed[:200]),
        "relevant_count": len(relevant),
        "relevant_codes": sorted(relevant)[:50],
    }


def _diff_should_resubscribe(diff: dict[str, Any]) -> bool:
    """Gate the ``policy='diff'`` resubscribe branch on diff relevance.

    Prefers ``relevant_count`` (computed pre-truncation by
    ``_compute_diff_payload``). Falls back to the legacy "any add/remove
    is relevant" check when the diff dict lacks ``relevant_count`` — keeps
    backwards-compat with diff dicts produced before this helper landed
    (older crash-recovery state files, test fixtures, etc.).
    """
    if "relevant_count" in diff:
        return int(diff.get("relevant_count") or 0) > 0
    return bool(diff.get("added_codes") or diff.get("removed_codes"))


def _contract_type_counts(contracts: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"stock": 0, "future": 0, "option": 0, "index": 0, "other": 0}
    for contract in contracts:
        kind = str(contract.get("type", "") or "").strip().lower()
        if kind in counts:
            counts[kind] += 1
        else:
            counts["other"] += 1
    return counts


def _symbols_require_derivative_contracts(symbols: list[dict[str, Any]]) -> bool:
    for sym in symbols:
        exchange = str(sym.get("exchange", "") or "").strip().upper()
        if exchange in {"TAIFEX", "FUT", "OPT"}:
            return True
    return False


def _read_contract_status(api: Any) -> str:
    """Return ``api.Contracts.status`` as text, ``"missing"`` when absent, or ``"unavailable:<ExcType>"``.

    Reported when the refresh re-reads the SDK's contract store, so the log says
    which load it is serialising rather than implying a broker round-trip.

    This is a log field, so it must never be the reason a refresh fails. On a
    logged-out shioaji 1.7.x facade, ``api.Contracts`` is not absent -- reading it
    *raises* ``shioaji.AuthError("Not authenticated")``, and a ``getattr`` default
    only absorbs ``AttributeError``. On THESHOW 2026-12-13 that exception left
    ``refresh_contracts_and_symbols`` between taking the refresh lock and the
    ``try`` that releases it, and ended the refresh thread.
    """
    try:
        contracts = getattr(api, "Contracts", None)
        if contracts is None:
            return "missing"
        return str(getattr(contracts, "status", None))
    except Exception as exc:
        return f"unavailable:{type(exc).__name__}"


class StaleInstrumentError(Exception):
    """Raised when a contract's delivery_date is strictly before today.

    Same-day expiry (rollover day) is permitted: the front month must remain
    tradeable on the day the previous month rolls off. Only contracts whose
    delivery_date is in the past trigger this error.
    """

    __slots__ = ("code", "delivery_date")

    def __init__(self, *, code: str, delivery_date: dt.date) -> None:
        self.code = code
        self.delivery_date = delivery_date
        super().__init__(
            f"stale_instrument_subscription_blocked: code={code!r} delivery_date={delivery_date.isoformat()}"
        )


def _is_undated(value: Any) -> bool:
    """True when the SDK is saying "this instrument has no delivery date".

    Shioaji says that two ways. ``None`` is the obvious one. The other is an
    **empty string**, which is what every stock and index contract carries --
    and the empty string used to fall through to ``_coerce_delivery_date`` and
    raise ``ValueError``, so ``assert_no_stale_subscriptions`` logged
    ``stale_instrument_delivery_date_unparseable`` once per equity on every
    boot. On THESHOW that was 50 warnings per start for a field that was
    correctly empty; the function's own docstring already said an empty string
    means "undated", so the gate was warning about the case it had documented
    as normal.

    A blank-but-not-empty value (whitespace) is treated the same way: there is
    no date in it either, and no operator action would follow from the warning.
    A value that is present but malformed still raises, because that one is a
    real SDK quirk worth seeing.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _coerce_delivery_date(value: Any) -> dt.date:
    """Accept a date object or a YYYYMMDD/YYYY-MM-DD/YYYY/MM/DD string."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    s = str(value).replace("/", "").replace("-", "")
    if len(s) >= 8:
        return dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    raise ValueError(f"unparseable delivery_date: {value!r}")


def _cache_date_text(value: Any) -> Any:
    """Render an SDK date the way the contract cache has always stored it.

    shioaji 1.5.6 returned ``delivery_date`` as the string ``"2026/11/18"``;
    1.7.9 returns ``datetime.date``, which ``json.dump`` rejects, so every
    hourly rebuild after the 1.7.9 deploy died before writing the cache
    (THESHOW 10/28-11/01: 332 x "Object of type date is not JSON
    serializable"). Keeping the old text means readers that compare the raw
    string, such as the options expiry selector, see one format on both SDKs.
    """
    if isinstance(value, dt.datetime):
        value = value.date()
    if isinstance(value, dt.date):
        return value.strftime("%Y/%m/%d")
    return value


def _futures_tick_size(c: Any) -> float | None:
    """Minimum price step of a future: ``FuturesInfo.tick`` in the SDK, ``None`` when unusable."""
    value = contract_member(c, "tick")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _normalize_contract_row(c: Any, exchange: str, kind: str) -> dict[str, Any]:
    """Flatten one SDK contract into a contract-cache row.

    The root is ``category`` on 1.5.6 (and for 1.7.9 stocks, where it is the
    industry code) and ``root`` on 1.7.9 ``FuturesInfo``/``OptionInfo``, which
    have neither ``category`` nor ``symbol``. A row without a root falls back
    to ``derive_root`` in ``ContractIndex``, which reads ``TMFK6`` as ``TMFK``
    and ``TX141400K6`` as ``TX``, so ``TMF@front`` would match nothing and the
    universe roll would refuse the whole rebuild.

    ``tick_size`` is taken for futures only. A stock contract has no tick field,
    and an option's step depends on its premium, so one number would be wrong
    for part of its price range. The SDK has no price scale: that is ours.
    """
    right = getattr(c, "option_right", None) or getattr(c, "right", None)
    if right is not None:
        right = getattr(right, "value", right)
    code = getattr(c, "code", None)
    root = getattr(c, "category", None) or contract_member(c, "root") or getattr(c, "symbol", None)
    if not root and kind == "future" and code:
        root = _root_from_code(str(code)) or None
    payload = {
        "code": code,
        "symbol": getattr(c, "symbol", None),
        "name": getattr(c, "name", None),
        "exchange": exchange,
        "type": kind,
        "root": root,
        "tick_size": _futures_tick_size(c) if kind == "future" else None,
        "delivery_date": _cache_date_text(getattr(c, "delivery_date", None)),
        "strike": getattr(c, "strike_price", None) or getattr(c, "strike", None),
        "right": right,
    }
    if kind == "future":
        # The option strike window is centred on the nearest TXF future's ``reference``
        # (``pick_underlying_price``). Futures only: an option's ``reference`` is its premium,
        # the wrong number to centre on, and ~50k option rows would bloat the hourly cache.
        payload["reference"] = getattr(c, "reference", None)
    return {k: v for k, v in payload.items() if v is not None}


def assert_not_expired(contract: Any, *, today: dt.date) -> None:
    """Refuse to subscribe to expired contracts (rollover-day-safe).

    Strict less-than: ``delivery_date < today`` raises ``StaleInstrumentError``.
    Same-day expiry (``delivery_date == today``) is permitted so the front
    month remains tradeable through its rollover day.

    ``today`` is keyword-only and required so callers commit to a specific
    date (improves testability and freezes time at the boundary).
    """
    raw = getattr(contract, "delivery_date", None)
    if _is_undated(raw):
        return  # contract has no delivery_date → not a dated contract
    delivery_date = _coerce_delivery_date(raw)
    if delivery_date < today:
        code = str(getattr(contract, "code", "<unknown>"))
        raise StaleInstrumentError(code=code, delivery_date=delivery_date)


def assert_no_stale_subscriptions(
    symbols: Any,
    lookup: Any,
    *,
    today: dt.date,
    log: Any = logger,
) -> None:
    """Iterate subscribed symbols, refuse startup if any contract is expired.

    ``symbols`` is the broker client's ``symbols`` list (each entry a mapping
    with ``code`` / ``exchange`` keys plus a product-type key). ``lookup`` is
    a broker-supplied callable ``(exchange, code, product_type) -> contract |
    None`` — typically a thin wrapper around ``md_client._get_contract``.

    On stale contract: emits a structlog ``stale_instrument_subscription_blocked``
    error event with the offending code + delivery_date, then re-raises so
    bootstrap fails closed.

    An unparseable ``delivery_date`` is *not* a refusal. This gate exists to
    catch expired contracts, not to validate the SDK's field formatting —
    blocking startup over a malformed field would make the whole feed hostage
    to a cosmetic quirk. Those are logged and skipped.

    Instruments with **no** delivery date at all — every stock and index,
    which Shioaji reports as an empty string — are counted, not narrated. They
    used to fall into the unparseable branch and emit one warning each on every
    boot: 50 per start on THESHOW, for a field that was correctly empty. A
    normal condition logged per instrument is how a container log stops being
    readable.

    Emits ``stale_instrument_gate_passed`` on a clean pass so the check's own
    execution is observable; a safety gate that leaves no trace when it
    succeeds cannot be distinguished from one that never ran. Its ``checked`` /
    ``undated`` / ``skipped`` split is what replaces the per-instrument lines.
    """
    checked = 0
    skipped = 0
    undated = 0
    for sym in symbols:
        if not isinstance(sym, dict):
            continue
        code = sym.get("code")
        exchange = sym.get("exchange")
        if not code or not exchange:
            continue
        product_type = sym.get("product_type") or sym.get("security_type") or sym.get("type")
        contract = lookup(str(exchange), str(code), product_type)
        if contract is None:
            continue
        if _is_undated(getattr(contract, "delivery_date", None)):
            undated += 1
            continue
        try:
            assert_not_expired(contract, today=today)
            checked += 1
        except StaleInstrumentError as exc:
            log.error(
                "stale_instrument_subscription_blocked",
                code=exc.code,
                delivery_date=exc.delivery_date.isoformat(),
                today=today.isoformat(),
            )
            raise
        except (ValueError, TypeError) as exc:
            skipped += 1
            log.warning(
                "stale_instrument_delivery_date_unparseable",
                code=str(code),
                error=str(exc),
            )
    log.info(
        "stale_instrument_gate_passed",
        checked=checked,
        undated=undated,
        skipped=skipped,
        today=today.isoformat(),
    )


_TARGET_CODE_MISMATCH_WARN_CAP = 256
_TARGET_CODE_MISMATCH_WARNED: set[str] = set()


def _warn_target_code_mismatch(contract: Any, config_code: str, delivery_code: str) -> None:
    target = getattr(contract, "target_code", None)
    if not isinstance(target, str):
        return
    target = target.strip()
    if not target or target == delivery_code or config_code in _TARGET_CODE_MISMATCH_WARNED:
        return
    if len(_TARGET_CODE_MISMATCH_WARNED) >= _TARGET_CODE_MISMATCH_WARN_CAP:
        return
    _TARGET_CODE_MISMATCH_WARNED.add(config_code)
    logger.warning(
        "contract_target_code_mismatch",
        alias=config_code,
        target_code=target,
        delivery_code=delivery_code,
    )


def derive_callback_code(contract: Any, config_code: str) -> str:
    """Derive the actual callback code from a Shioaji contract object.

    For R1/R2/C0/C1 continuous contracts, contract.code equals the alias
    (e.g. "TMFR1") but quote callbacks arrive with the resolved month code
    (e.g. "TMFE6"). This function reconstructs the month code from the
    contract's delivery_month or delivery_date attribute.

    Returns config_code unchanged if derivation fails or isn't needed.
    """
    # Only attempt derivation for alias-style codes
    suffix = config_code[-2:] if len(config_code) >= 4 else ""
    is_alias = suffix in ("R1", "R2", "C0", "C1")
    if not is_alias:
        # Regular month code — check contract.code directly
        actual = getattr(contract, "code", None)
        return actual if actual and actual != config_code else config_code

    # Extract root symbol (e.g. "TMF" from "TMFR1")
    root = config_code[:-2]

    # Try delivery_month first (format: "YYYY/MM" or "YYYYMM")
    dm = getattr(contract, "delivery_month", None)
    if dm:
        dm_str = str(dm).replace("/", "")
        if len(dm_str) >= 6:
            try:
                month = int(dm_str[4:6])
                year_digit = int(dm_str[3])  # last digit of year
                if 1 <= month <= 12:
                    letter = _MONTH_LETTERS[month - 1]
                    delivery_code = f"{root}{letter}{year_digit}"
                    _warn_target_code_mismatch(contract, config_code, delivery_code)
                    return delivery_code
            except (ValueError, IndexError):
                pass

    # Fallback: try delivery_date (format: "YYYY/MM/DD" or "YYYYMMDD")
    dd = getattr(contract, "delivery_date", None)
    if dd:
        dd_str = str(dd).replace("/", "").replace("-", "")
        if len(dd_str) >= 8:
            try:
                month = int(dd_str[4:6])
                year_digit = int(dd_str[3])
                if 1 <= month <= 12:
                    letter = _MONTH_LETTERS[month - 1]
                    delivery_code = f"{root}{letter}{year_digit}"
                    _warn_target_code_mismatch(contract, config_code, delivery_code)
                    return delivery_code
            except (ValueError, IndexError):
                pass

    # Could not derive — fall back to contract.code
    actual = getattr(contract, "code", None)
    return actual if actual else config_code


def _without_reference(row: dict[str, Any]) -> dict[str, Any]:
    """The contract row as the symbol rebuild sees it: only futures carry ``reference``, so only they are copied."""
    if "reference" not in row:
        return row
    return {k: v for k, v in row.items() if k != "reference"}


class _LockHold:
    """A lock taken once and released at most once, from as many places as need to.

    ``refresh_contracts_and_symbols`` releases the refresh lock early on purpose (before the status file is
    written, so the file does not report the lock busy) and its outer finally releases it on every other
    exit. Releasing a plain ``threading.Lock`` twice raises, or, worse, releases the next holder's hold.
    """

    __slots__ = ("_held", "_lock")

    def __init__(self, lock: Any) -> None:
        self._lock = lock
        self._held = False

    def acquire(self) -> bool:
        """Try to take the lock without blocking; the hold then owns the release."""
        self._held = bool(self._lock.acquire(blocking=False))
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._lock.release()


PASS_OK = "ok"
PASS_FAILED = "failed"
PASS_IDLE = "idle"


def _counts_after_pass(outcome: str, failures: int, idle: int) -> tuple[int, int]:
    """(consecutive failed passes, consecutive passes that did nothing) once a pass ended with outcome."""
    if outcome == PASS_FAILED:
        return failures + 1, 0
    if outcome == PASS_IDLE:
        return failures, idle + 1
    return 0, 0


_DEAD_SESSION_MARKERS = ("sessionnotestablished", "to be established", "token is expired")
_QUOTE_SILENCE_BEFORE_RELOGIN_S = 60.0


def _is_dead_session(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _DEAD_SESSION_MARKERS)


class ContractsRuntime:
    """Contracts cache/preflight/refresh runtime."""

    __slots__ = ("_client", "_unsupported_warned", "_resubscribed_diff_version")

    def __init__(self, client: "ShioajiClient") -> None:
        self._client = client
        self._unsupported_warned = False
        self._resubscribed_diff_version: int | None = None

    def _get_contract(
        self,
        exchange: str,
        code: str,
        product_type: str | None = None,
        allow_synthetic: bool = False,
    ) -> Any | None:
        if not self._client.api:
            return None
        if not hasattr(self._client.api, "Contracts"):
            ensure_contracts = getattr(self._client, "_ensure_contracts", None)
            if callable(ensure_contracts):
                ensure_contracts()
        if not hasattr(self._client.api, "Contracts"):
            return None

        exch = str(exchange or "").upper()
        prod = str(product_type or "").strip().lower()
        raw_code = str(code or "").strip().upper()

        if prod in {"index", "idx"} or exch in {"IDX", "INDEX"}:
            idx_exch = exch if exch in {"TSE", "OTC"} else self._client.index_exchange
            idx_group = contract_member(self._client.api.Contracts.Indexs, idx_exch)
            return self._lookup_contract(
                idx_group, code, allow_symbol_fallback=self._client.allow_symbol_fallback, label="index"
            )

        if prod in {"stock", "stk"} or exch in {"TSE", "OTC", "OES"}:
            stocks = getattr(self._client.api.Contracts, "Stocks", None)
            tse_group = contract_member(stocks, "TSE")
            otc_group = contract_member(stocks, "OTC")
            oes_group = contract_member(stocks, "OES")
            if isinstance(stocks, dict):
                tse_group = stocks.get("TSE", tse_group)
                otc_group = stocks.get("OTC", otc_group)
                oes_group = stocks.get("OES", oes_group)

            if exch == "TSE" and tse_group is not None:
                return self._lookup_contract(
                    tse_group,
                    code,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="stock",
                )
            if exch == "OTC" and otc_group is not None:
                return self._lookup_contract(
                    otc_group,
                    code,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="stock",
                )
            if exch == "OES" and oes_group is not None:
                return self._lookup_contract(
                    oes_group,
                    code,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="stock",
                )

            for group in (tse_group, otc_group, oes_group):
                if group is None:
                    continue
                contract = self._lookup_contract(
                    group,
                    code,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="stock",
                )
                if contract:
                    return contract

            if stocks is not None:
                return self._lookup_contract(
                    stocks,
                    code,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="stock",
                )

        if prod in {"future", "futures"} or exch in {"FUT", "FUTURES", "TAIFEX"}:
            # R1/R2 continuous contract alias (e.g. TXFR1 → Contracts.Futures.TXF.TXFR1)
            if len(raw_code) >= 4 and raw_code[-2:] in ("R1", "R2"):
                root = raw_code[:-2]
                root_group = contract_member(self._client.api.Contracts.Futures, root)
                if root_group is not None:
                    r_contract = contract_member(root_group, raw_code)
                    if r_contract is not None:
                        return r_contract

            # Direct product-group lookup for month codes (e.g. TMFE6 → Futures.TMF.TMFE6)
            # Shioaji organises contracts under product groups; top-level iteration
            # may miss them if the container isn't dict-like at the root.
            if len(raw_code) >= 5 and raw_code[-1].isdecimal() and raw_code[-2].isalpha():
                root = raw_code[:-2]
                root_group = contract_member(self._client.api.Contracts.Futures, root)
                if root_group is not None:
                    direct = contract_member(root_group, raw_code)
                    if direct is not None:
                        return direct

            for candidate in self._expand_future_codes(raw_code):
                contract = self._lookup_contract(
                    self._client.api.Contracts.Futures,
                    candidate,
                    allow_symbol_fallback=self._client.allow_symbol_fallback,
                    label="future",
                )
                if contract:
                    return contract

        if prod in {"option", "options"} or exch in {"OPT", "OPTIONS"}:
            contract = self._lookup_contract(
                self._client.api.Contracts.Options,
                raw_code,
                allow_symbol_fallback=self._client.allow_symbol_fallback,
                label="option",
            )
            if contract:
                return contract

        if allow_synthetic and sj:
            return self._build_synthetic_contract(exch, raw_code)

        return None

    def _expand_future_codes(self, code: str) -> list[str]:
        """Expand legacy futures month codes (e.g., TXFD6) to YYYYMM form (TXF202604)."""
        code = str(code or "").strip().upper()
        if not code:
            return []
        candidates = [code]
        if len(code) >= 5:
            month_code = code[-2]
            year_digit = code[-1]
            month_map = {
                "A": "01",
                "B": "02",
                "C": "03",
                "D": "04",
                "E": "05",
                "F": "06",
                "G": "07",
                "H": "08",
                "I": "09",
                "J": "10",
                "K": "11",
                "L": "12",
            }
            if year_digit.isdecimal() and month_code in month_map:
                root = code[:-2]
                year = self._resolve_year_from_digit(int(year_digit))
                alt = f"{root}{year}{month_map[month_code]}"
                if alt not in candidates:
                    candidates.append(alt)
        return candidates

    def _resolve_year_from_digit(self, digit: int) -> int:
        now_year = dt.datetime.fromtimestamp(timebase.now_s(), tz=timebase.TZINFO).year
        base = (now_year // 10) * 10 + digit
        if base < now_year - 1:
            base += 10
        return base

    def _lookup_contract(self, container: Any, code: str, allow_symbol_fallback: bool, label: str) -> Any | None:
        if not container:
            return None

        try:
            return container[code]
        except Exception as exc:
            logger.debug("Direct contract lookup failed", code=code, label=label, error=str(exc))

        def iter_contracts(value: Any):
            iterable = value.values() if isinstance(value, dict) else value
            for item in iterable:
                yield item
                try:
                    if hasattr(item, "__iter__") and not is_leaf_contract(item):
                        for sub in item:
                            yield sub
                except Exception as exc:
                    logger.debug("Error iterating contract sub-items", error=str(exc))
                    continue

        try:
            for contract in iter_contracts(container):
                if getattr(contract, "code", None) == code:
                    return contract
        except Exception as exc:
            logger.warning("Error searching contracts by code", code=code, label=label, error=str(exc))
            return None

        if not allow_symbol_fallback:
            return None

        try:
            for contract in iter_contracts(container):
                if getattr(contract, "symbol", None) == code:
                    logger.warning("Symbol fallback used for contract", code=code, type=label)
                    return contract
        except Exception as exc:
            logger.warning("Error searching contracts by symbol fallback", code=code, label=label, error=str(exc))
            return None
        return None

    def _build_synthetic_contract(self, exchange: str, code: str) -> Any | None:
        try:
            exch_obj = (
                sj.constant.Exchange.TAIFEX if exchange in {"FUT", "FUTURES", "TAIFEX"} else sj.constant.Exchange.TSE
            )
            sec_type = (
                sj.constant.SecurityType.Futures
                if exchange in {"FUT", "FUTURES", "TAIFEX"}
                else sj.constant.SecurityType.Stock
            )
            cat = code[:3] if len(code) >= 3 else code

            contract = sj.contracts.Contract(
                code=code,
                symbol=code,
                name=code,
                category=cat,
                exchange=exch_obj,
                security_type=sec_type,
            )
            logger.info("Constructed synthetic contract", code=code, exchange=exchange)
            return contract
        except Exception as exc:
            logger.error("Failed to construct synthetic contract", error=str(exc))
            return None

    def get_exchange(self, code: str) -> str | None:
        if code in self._client.code_exchange_map:
            return self._client.code_exchange_map[code]
        return None

    def validate_symbols(self) -> list[str]:
        if not self._client.api or not self._client.logged_in:
            return []
        invalid: list[str] = []
        for sym in self._client.symbols:
            code = sym.get("code")
            exchange = sym.get("exchange")
            product_type = sym.get("product_type") or sym.get("security_type") or sym.get("type")
            if not code or not exchange:
                continue
            if not self._client._get_contract(exchange, code, product_type=product_type, allow_synthetic=False):
                invalid.append(code)
        if invalid:
            logger.warning("Unsubscribable symbols detected", count=len(invalid), symbols=invalid[:10])
        return invalid

    def reload_symbols(self) -> None:
        old_map: dict[str, dict[str, Any]] = {}
        for sym in self._client.symbols:
            code = sym.get("code")
            if code:
                old_map[str(code)] = sym
        self._client._load_config()
        self._client.code_exchange_map = {
            s["code"]: s["exchange"] for s in self._client.symbols if s.get("code") and s.get("exchange")
        }

        new_map: dict[str, dict[str, Any]] = {}
        for sym in self._client.symbols:
            code = sym.get("code")
            if code:
                new_map[str(code)] = sym
        removed = set(old_map) - set(new_map)
        added = set(new_map) - set(old_map)

        if not self._client.api or not self._client.logged_in or not self._client.tick_callback:
            # D2: in-place reset preserves object identity for peer readers.
            self._client.subscribed_codes.clear()
            self._client.subscribed_codes.update(new_map.keys())
            self._client.subscribed_count = len(self._client.subscribed_codes)
            self._client._refresh_quote_routes()
            return

        for code in removed:
            self._client._unsubscribe_symbol(old_map[code])
            self._client.subscribed_codes.discard(code)
        for code in added:
            if self._client.subscribed_count >= self._client.MAX_SUBSCRIPTIONS:
                raise ValueError("Subscription limit reached during reload")
            sym = new_map[code]
            if self._client._subscribe_symbol(sym, self._client.tick_callback):
                self._client.subscribed_codes.add(code)
        self._client.subscribed_count = len(self._client.subscribed_codes)
        self._client._refresh_quote_routes()
        # Rebuild alias map after symbol reload
        self._client.alias_to_actual.clear()
        self.resolve_symbol_aliases()

    def is_contract_cache_stale(self) -> bool:
        import datetime

        path = Path(self._client._contract_cache_path)
        if not path.exists():
            return True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            updated_at = data.get("updated_at")
            if not updated_at:
                return True
            dt = datetime.datetime.fromisoformat(updated_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            age_s = (datetime.datetime.fromtimestamp(timebase.now_s(), tz=datetime.timezone.utc) - dt).total_seconds()
            return age_s > self._client._contract_refresh_s
        except Exception as exc:
            logger.warning("Cannot parse contract cache for staleness check", error=str(exc))
            return True

    def write_refresh_status(self, *, result: str, error: str | None = None) -> None:
        refresh_thread = getattr(self._client, "_contract_refresh_thread", None)
        refresh_lock = getattr(self._client, "_contract_refresh_lock", None)
        payload = {
            "updated_at_ns": time.time_ns(),
            "result": str(result),
            "error": (str(error) if error else None),
            "version": int(getattr(self._client, "_contract_refresh_version", 0) or 0),
            "policy": str(getattr(self._client, "_contract_refresh_resubscribe_policy", "none") or "none"),
            "thread_running": bool(getattr(self._client, "_contract_refresh_running", False)),
            "thread_alive": bool(refresh_thread.is_alive()) if refresh_thread is not None else False,
            "lock_busy": bool(refresh_lock.locked()) if refresh_lock is not None else False,
            "cache_path": str(getattr(self._client, "_contract_cache_path", "")),
            "refresh_interval_s": float(getattr(self._client, "_contract_refresh_s", 0.0) or 0.0),
            "last_diff": dict(getattr(self._client, "_contract_refresh_last_diff", {}) or {}),
        }
        self._client._contract_refresh_last_status = payload
        path = str(getattr(self._client, "_contract_refresh_status_path", "") or "").strip()
        if not path:
            return
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f"{p.name}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def refresh_status(self) -> dict[str, object]:
        return {
            "status": dict(self._client._contract_refresh_last_status or {}),
            "version": int(self._client._contract_refresh_version),
            "last_diff": dict(self._client._contract_refresh_last_diff or {}),
            "policy": str(self._client._contract_refresh_resubscribe_policy or "none"),
            "cache_path": str(self._client._contract_cache_path),
            "status_path": str(self._client._contract_refresh_status_path or ""),
            "thread_running": bool(self._client._contract_refresh_running),
            "thread_alive": bool(self._client._contract_refresh_thread.is_alive())
            if self._client._contract_refresh_thread
            else False,
            "lock_busy": bool(self._client._contract_refresh_lock.locked()),
        }

    def refresh_contracts_and_symbols(self) -> None:
        """Run one refresh pass unless another holds the refresh lock; the lock is released on every exit.

        Nothing may sit between hold.acquire() and the try that releases it. A pass that raised anywhere
        after taking the lock used to leave it held for good (the release lived in a finally much further
        down), and every later pass then logged contract_refresh_skipped_locked forever (THESHOW 2026-12-13).
        """
        if not self._client.api:
            return
        hold = _LockHold(self._client._contract_refresh_lock)
        if not hold.acquire():
            logger.info("contract_refresh_skipped_locked")
            self.write_refresh_status(result="skipped_locked")
            try:
                if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_total"):
                    self._client.metrics.contract_refresh_total.labels(result="skipped_locked").inc()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                pass
            return
        try:
            self._refresh_holding_lock(hold)
        finally:
            hold.release()

    def _refresh_holding_lock(self, hold: _LockHold) -> None:
        """One refresh pass. The caller holds the refresh lock through hold and releases it on any exit.

        The pass still releases early, through the same hold, at the points where the status file must not
        report the lock busy (the integrity failures, and just before the final status write); releasing
        twice is a no-op.
        """
        # Pool mode: ``config_path`` points at a QuoteConnectionPool shard, which
        # is also the only mode where the rebuild is safely shareable — see
        # ``_reuse_shared_rebuild``. Computed up front because the reuse decision
        # happens before any of the expensive work.
        is_pool_shard = "/hft_quote_pool_" in str(self._client.config_path)
        rebuild_slot_held = False
        if is_pool_shard:
            # Claim the slot *first*, then look for a result. Whoever gets here
            # first owns the rebuild; the siblings block right here — arriving
            # 0.2-0.7 s apart, well before the owner could publish — and wake to
            # a finished rebuild. Checking before claiming is what made PR #392 a
            # no-op; see ``_rebuild_slot_lock``.
            rebuild_slot_held = _acquire_rebuild_slot(
                client_float(self._client, "_contract_refresh_share_wait_s", 30.0),
            )
            if rebuild_slot_held:
                shared = _take_shared_rebuild(
                    max_age_s=client_float(self._client, "_contract_refresh_share_window_s", 300.0),
                )
                if shared is not None:
                    # Hand the slot on before the per-facade tail: siblings still
                    # queued behind it must not wait for our resubscribe.
                    _release_rebuild_slot()
                    self._reuse_shared_rebuild(shared, hold)
                    return
            else:
                # A wedged owner must not wedge the whole pool. Rebuild alone —
                # correct, just as expensive as before this change.
                logger.warning(
                    "contract_refresh_slot_wait_timeout",
                    wait_s=client_float(self._client, "_contract_refresh_share_wait_s", 30.0),
                )

        # ``owner`` did the rebuild for the pool; ``fallback`` had to do it alone
        # because the handoff failed; ``solo`` is a non-pool client, which has no
        # siblings to share with. A field cycle should read 1x owner + 3x reused
        # and zero fallback — anything else means the barrier is not trading.
        shared_role = "owner" if rebuild_slot_held else ("fallback" if is_pool_shard else "solo")

        # Set when the rebuild below raises, so the metric and the status file
        # stop reporting ``ok`` for a cache that was never written (THESHOW
        # 10/28-11/01: 332 failures, all counted as ``result="ok"``).
        rebuild_error: str | None = None
        codes_before: set[str] = set()
        contracts_before: list[dict[str, Any]] = []
        _t_phase = time.monotonic()
        try:
            cache_path = Path(self._client._contract_cache_path)
            if cache_path.exists():
                old_cache = json.loads(cache_path.read_text(encoding="utf-8"))
                contracts_before = [c for c in old_cache.get("contracts", []) if isinstance(c, dict)]
                codes_before = {str(c.get("code", "")) for c in contracts_before if c.get("code")}
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass
        _ms_cache_read = (time.monotonic() - _t_phase) * 1000.0

        # There is deliberately no broker fetch here any more.
        #
        # ``fetch_contracts`` needs sole ownership of shioaji 1.5.6's Rust
        # ``_core`` client, and this facade's ~74 live subscriptions hold
        # references for the entire session, so the call cannot succeed while we
        # are subscribed. Measured on THESHOW over 24 h: 96 attempts, 96
        # ``fetch_failed``, zero ``ok`` — the poll was pure noise, and it emitted
        # an ERROR line per facade per hour for a call that is unimplementable by
        # construction. Contracts are loaded by *login*, which on this platform
        # happens roughly every 1.6 h per facade, i.e. more often than this hourly
        # poll could have refreshed them even if it worked. Broker-announced
        # changes now arrive as ``SYS/CONTRACT`` pushes via
        # ``register_contract_event_callback`` instead of being polled for.
        #
        # What remains is still worth doing: re-read what the SDK currently
        # holds, rebuild the on-disk cache from it, and diff so a rollover that
        # login picked up still drives resubscription.
        logger.info(
            "contract_refresh_reading_sdk_contracts",
            status=_read_contract_status(self._client.api),
        )

        try:
            from hft_platform.config.symbols import (
                DEFAULT_LIST_PATH,
                ContractCacheRegressionError,
                ContractIndex,
                build_symbols,
                write_contract_cache,
                write_symbols_yaml,
            )

            raw_contracts: list[dict] = []
            _normalize = _normalize_contract_row

            # Serialise the pooled facades. Walking the SDK's contract store is a
            # read, not a fetch, but four facades entering it on the same hourly
            # timer is the same process-wide contention that made concurrent
            # fetches abort. Reuse the login slot rather than add a second
            # primitive. ``False`` means the slot timed out: proceed
            # unserialised (a never-rebuilt cache is worse) and do NOT release a
            # slot we do not hold.
            slot_held = acquire_login_slot(
                min_gap_s=client_float(self._client, "_contract_fetch_stagger_gap_s", 2.0),
                timeout_s=client_float(self._client, "_contract_fetch_stagger_timeout_s", 300.0),
                metrics=getattr(self._client, "metrics", None),
            )
            walk_errors: list[str] = []
            try:
                try:
                    for c in self._client.api.Contracts.Stocks.TSE:
                        raw_contracts.append(_normalize(c, "TSE", "stock"))
                    for c in self._client.api.Contracts.Stocks.OTC:
                        raw_contracts.append(_normalize(c, "OTC", "stock"))
                except Exception as exc:
                    walk_errors.append(str(exc))
                    logger.debug("operation_fallback", error=str(exc))
                try:
                    for c in iter_contract_category(self._client.api.Contracts.Futures):
                        raw_contracts.append(_normalize(c, "TAIFEX", "future"))
                except Exception as exc:
                    walk_errors.append(str(exc))
                    logger.debug("operation_fallback", error=str(exc))
                try:
                    for c in iter_contract_category(self._client.api.Contracts.Options):
                        raw_contracts.append(_normalize(c, "TAIFEX", "option"))
                except Exception as exc:
                    walk_errors.append(str(exc))
                    logger.debug("operation_fallback", error=str(exc))
            finally:
                if slot_held:
                    release_login_slot()
            _ms_sdk_walk = (time.monotonic() - _t_phase) * 1000.0 - _ms_cache_read

            counts_before = _contract_type_counts(contracts_before)
            counts_after = _contract_type_counts(raw_contracts)
            derivatives_before = counts_before["future"] + counts_before["option"]
            derivatives_after = counts_after["future"] + counts_after["option"]
            configured_derivatives = _symbols_require_derivative_contracts(
                [sym for sym in getattr(self._client, "symbols", []) if isinstance(sym, dict)]
            )
            logger.info(
                "contract_refresh_contract_counts",
                before=counts_before,
                after=counts_after,
                configured_derivatives=configured_derivatives,
            )
            if derivatives_after == 0 and (derivatives_before > 0 or configured_derivatives):
                error = (
                    "broker returned no derivative contracts while previous cache or configured symbols "
                    "require derivatives"
                )
                try:
                    logger.error(
                        "contract_refresh_integrity_failed",
                        error=error,
                        before=counts_before,
                        after=counts_after,
                        configured_derivatives=configured_derivatives,
                    )
                    self.write_refresh_status(result="error", error=error)
                    if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_total"):
                        self._client.metrics.contract_refresh_total.labels(result="error").inc()
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                finally:
                    # Nothing was published, so the siblings waiting on the slot
                    # must be released to rebuild for themselves rather than
                    # inherit a cycle that never happened.
                    if rebuild_slot_held:
                        _release_rebuild_slot()
                        rebuild_slot_held = False
                    hold.release()
                quote_silence_s = timebase.now_s() - client_float(self._client, "_last_quote_data_ts", 0.0)
                if quote_silence_s >= _QUOTE_SILENCE_BEFORE_RELOGIN_S and any(map(_is_dead_session, walk_errors)):
                    logger.warning("contract_refresh_session_down_reconnect")
                    self._client.reconnect(reason="contract_refresh_session_down", force=False)
                return

            _t_write = time.monotonic()
            try:
                write_contract_cache(
                    raw_contracts,
                    self._client._contract_cache_path,
                    # The roots the platform trades must survive a rewrite;
                    # any other root may leave the listing (a delisting).
                    protected_codes=[
                        sym.get("code") for sym in getattr(self._client, "symbols", []) if isinstance(sym, dict)
                    ],
                )
            except ContractCacheRegressionError as exc:
                # A partial SDK walk (2026-11-02: no TXF/MXF rows) must not
                # replace the last complete cache: the universe roll and every
                # boot read it. Same exit as the zero-derivatives branch above.
                try:
                    logger.error(
                        "contract_refresh_integrity_failed",
                        error=f"contract cache rewrite refused: {exc}",
                        before=counts_before,
                        after=counts_after,
                        configured_derivatives=configured_derivatives,
                    )
                    self.write_refresh_status(result="error", error=f"contract cache rewrite refused: {exc}")
                    if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_total"):
                        self._client.metrics.contract_refresh_total.labels(result="error").inc()
                except Exception as log_exc:
                    logger.debug("operation_fallback", error=str(log_exc))
                finally:
                    if rebuild_slot_held:
                        _release_rebuild_slot()
                        rebuild_slot_held = False
                    hold.release()
                return
            _ms_cache_write = (time.monotonic() - _t_write) * 1000.0
            # ``contract_cache_last_success_ts`` is deliberately NOT advanced
            # here. It means "when did we last load contracts *from the broker*",
            # and this routine no longer talks to the broker — it re-serialises
            # what login already loaded. Stamping it here would make
            # ``ContractsStaleVsBrokerAnnouncement`` clear itself within an hour
            # of every announcement without anything having been re-read, which
            # is exactly the kind of self-satisfying metric this alert exists to
            # avoid. Login stamps it (``session_runtime``); nothing else should.

            codes_after = {str(c.get("code", "")) for c in raw_contracts if c.get("code")}
            full_added = sorted(codes_after - codes_before)
            full_removed = sorted(codes_before - codes_after)
            self._client._contract_refresh_version += 1
            self._client._contract_refresh_last_diff = _diff_payload_from_delta(
                version=self._client._contract_refresh_version,
                contracts_before=len(codes_before),
                contracts_after=len(codes_after),
                added=full_added,
                removed=full_removed,
                subscribed=set(getattr(self._client, "subscribed_codes", None) or ()),
            )
            # Publish before the symbol rebuild below, not after: the siblings
            # are blocked on the rebuild slot right now, and everything after
            # this point is per-facade work they must not inherit. Publish then
            # release, in that order — releasing first would let a sibling take
            # the slot and find it empty.
            if rebuild_slot_held:
                _publish_shared_rebuild(
                    _SharedRebuild(
                        mono=time.monotonic(),
                        contracts_before=len(codes_before),
                        contracts_after=len(codes_after),
                        added=tuple(full_added),
                        removed=tuple(full_removed),
                    )
                )
                _release_rebuild_slot()
                rebuild_slot_held = False
            added = self._client._contract_refresh_last_diff["added_codes"]
            removed = self._client._contract_refresh_last_diff["removed_codes"]
            logger.info(
                "contract_refresh_diff",
                version=self._client._contract_refresh_last_diff["version"],
                contracts_before=self._client._contract_refresh_last_diff["contracts_before"],
                contracts_after=self._client._contract_refresh_last_diff["contracts_after"],
                added_count=self._client._contract_refresh_last_diff["added_count"],
                removed_count=self._client._contract_refresh_last_diff["removed_count"],
                relevant_count=self._client._contract_refresh_last_diff["relevant_count"],
                shared=shared_role,
            )
            # Phase timings decide whether narrowing the walk is worth a second
            # change: if ``sdk_walk_ms`` dominates, the cost is crossing into the
            # SDK's Rust contract store at all and fewer ``getattr``s per contract
            # will not help; if ``cache_read_ms``/``cache_write_ms`` dominate, the
            # 13 MB JSON round-trip is the target instead.
            logger.info(
                "contract_refresh_phase_timings",
                cache_read_ms=round(_ms_cache_read, 1),
                sdk_walk_ms=round(_ms_sdk_walk, 1),
                cache_write_ms=round(_ms_cache_write, 1),
                contracts=len(raw_contracts),
            )
            try:
                if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_symbols_changed_total"):
                    if not added and not removed:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="same").inc()
                    if added:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="added").inc()
                    if removed:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="removed").inc()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                pass

            _t_build = time.monotonic()
            # Same "still trading" as the universe roll (core/front_month.py).
            # The cache above keeps the futures ``reference`` for the connection pool's options roll and the operator
            # CLI, which move subscriptions on purpose. This rebuild does not: nothing here follows a re-centred
            # option window with a resubscribe (the ``diff`` policy reads the contract-code delta, and
            # ``_resubscribe_all`` only unsubscribes symbols still in ``client.symbols``), so centring on a moving
            # reference would leave ``client.symbols`` naming strikes the broker is not serving.
            contract_index = ContractIndex(
                contracts=[_without_reference(c) for c in raw_contracts],
                as_of=taifex_delivery_cutoff(timebase.now_ns()),
            )
            list_path = Path(Path(self._client.config_path).parent / "symbols.list")
            if not list_path.exists():
                list_path = Path(DEFAULT_LIST_PATH)
            build_result = build_symbols(str(list_path), contract_index)
            logger.info(
                "contract_refresh_symbol_build_ms",
                symbol_build_ms=round((time.monotonic() - _t_build) * 1000.0, 1),
                rebuilt_count=len(build_result.symbols),
            )
            # Pool mode: ``config_path`` points at a QuoteConnectionPool shard
            # (``/tmp/hft_quote_pool_*/symbols_group_<id>.yaml``) which holds
            # only this facade's partition (~universe/num_conns). Writing the
            # full rebuilt universe back here corrupts the partition — the
            # 2026-05-23 root cause where ``symbols_group_0.yaml`` was being
            # promoted to 478 symbols every hour. The pool owns shard
            # composition; refresh only updates the broker contract index here.
            if build_result.symbols and not is_pool_shard:
                write_symbols_yaml(build_result.symbols, self._client.config_path)
                logger.info(
                    "Symbols rebuilt from fresh contracts",
                    count=len(build_result.symbols),
                    errors=len(build_result.errors),
                )
            elif build_result.symbols and is_pool_shard:
                logger.debug(
                    "skip_symbol_yaml_write_in_pool_mode",
                    config_path=str(self._client.config_path),
                    rebuilt_count=len(build_result.symbols),
                )
            if build_result.errors:
                logger.warning("Symbol rebuild had errors", errors=build_result.errors[:5])
        except Exception as exc:
            rebuild_error = str(exc)
            logger.warning("Symbol rebuild failed, keeping existing symbols", error=rebuild_error)

        try:
            self._client._load_config()
            logger.info("Symbol config reloaded after contract refresh", symbol_count=len(self._client.symbols))
        except Exception as exc:
            # Q3-fix (2026-04-27): contract-refresh reload-failure used to be
            # invisible. ``_load_config`` itself now bumps the metric Counter;
            # we additionally raise this from WARNING to ERROR with a
            # ``severity="critical"`` tag and best-effort fan out to the
            # optional dispatcher attached to the client.
            logger.error(
                "Symbol config reload failed after contract refresh",
                error=str(exc),
                severity="critical",
            )
            dispatcher = getattr(self._client, "_notification_dispatcher", None)
            if dispatcher is not None and hasattr(dispatcher, "notify_symbol_reload_failed"):
                try:
                    import asyncio as _asyncio  # local import — non hot-path

                    symbols = getattr(self._client, "symbols", None) or []
                    limit = int(
                        getattr(self._client, "MAX_SUBSCRIPTIONS_PER_CLIENT", 0)
                        or getattr(self._client, "MAX_SUBSCRIPTIONS", 0)
                    )
                    reason = "exceeds_limit" if "exceeds limit" in str(exc).lower() else "other"
                    coro = dispatcher.notify_symbol_reload_failed(
                        reason=reason,
                        count=len(symbols),
                        limit=limit,
                    )
                    # contracts_runtime can be called from a worker thread
                    # (contract_refresh_worker); schedule onto the running
                    # loop if available, otherwise drop after logging.
                    try:
                        spawn_retained(coro, name="notify_symbol_reload_failed")
                    except RuntimeError:
                        try:
                            _asyncio.run(coro)
                        except Exception as run_exc:  # noqa: BLE001
                            logger.warning(
                                "symbol_reload_alert_run_failed",
                                error=str(run_exc),
                            )
                except Exception as notify_exc:  # noqa: BLE001
                    logger.warning(
                        "symbol_reload_alert_dispatch_failed",
                        error=str(notify_exc),
                    )
        finally:
            # Backstop: the slot is normally handed on right after publishing, so
            # reaching here still holding it means the rebuild died before that
            # point. Release before the resubscribe below — siblings blocked on
            # the slot have their own rebuild to do and should not queue behind
            # our per-facade work.
            if rebuild_slot_held:
                _release_rebuild_slot()
                rebuild_slot_held = False
            try:
                if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_total"):
                    self._client.metrics.contract_refresh_total.labels(
                        result="error" if rebuild_error is not None else "ok"
                    ).inc()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                pass
            self._resubscribe_after_refresh()
            hold.release()
            if rebuild_error is not None:
                self.write_refresh_status(result="error", error=rebuild_error)
            else:
                self.write_refresh_status(result="ok")

    def _resubscribe_after_refresh(self, **log_fields: Any) -> None:
        """Resubscribe when the policy asks for it; under policy diff a given diff is applied once.

        A pass that fails before it builds a new diff (the cache write raised) still reaches here with the
        diff of an earlier pass in ``_contract_refresh_last_diff``. Each retry would unsubscribe and
        resubscribe the same symbols again, so the version of the last diff applied is remembered and a
        diff with that version is skipped. A resubscribe that raised leaves the diff unapplied.
        """
        policy = self._client._contract_refresh_resubscribe_policy
        diff = self._client._contract_refresh_last_diff or {}
        should_resub = policy == "all"
        version = diff.get("version")
        if policy == "diff":
            should_resub = _diff_should_resubscribe(diff)
            if should_resub and version is not None and version == self._resubscribed_diff_version:
                logger.info("contract_refresh_resubscribe_already_applied", version=version, **log_fields)
                return
        if should_resub and self._client.logged_in:
            try:
                logger.info(
                    "contract_refresh_resubscribe",
                    policy=policy,
                    relevant_count=diff.get("relevant_count"),
                    **log_fields,
                )
                self._client._resubscribe_all()
                if policy == "diff":
                    self._resubscribed_diff_version = version
            except Exception as exc:
                logger.warning("contract_refresh_resubscribe_failed", error=str(exc))

    def _reuse_shared_rebuild(self, shared: _SharedRebuild, hold: _LockHold) -> None:
        """Complete this facade's refresh cycle from a sibling facade's rebuild.

        Skips the three expensive steps — reading the 13 MB contract cache,
        walking the SDK's ~54 700 contracts, and writing the cache back — because
        a sibling facade has just produced exactly that result from the same file
        and the same broker account. Everything that is genuinely per-facade
        still runs: the relevance half of the diff (this facade's own ~74-symbol
        subscription shard), the resubscribe decision, the config reload, and the
        status file.

        Only reached in pool-shard mode. In single-facade or non-pool
        deployments each client owns its ``config_path`` and must run its own
        ``write_symbols_yaml``, which needs the full contract list — so those
        keep the original path untouched.

        Caller holds ``_contract_refresh_lock`` through ``hold``; this method releases it early (before the
        status write) and the caller releases it on any other exit.
        """
        try:
            self._client._contract_refresh_version += 1
            self._client._contract_refresh_last_diff = _diff_payload_from_delta(
                version=self._client._contract_refresh_version,
                contracts_before=shared.contracts_before,
                contracts_after=shared.contracts_after,
                added=shared.added,
                removed=shared.removed,
                subscribed=set(getattr(self._client, "subscribed_codes", None) or ()),
            )
            diff = self._client._contract_refresh_last_diff
            logger.info(
                "contract_refresh_diff",
                version=diff["version"],
                contracts_before=diff["contracts_before"],
                contracts_after=diff["contracts_after"],
                added_count=diff["added_count"],
                removed_count=diff["removed_count"],
                relevant_count=diff["relevant_count"],
                shared="reused",
                shared_age_s=round(time.monotonic() - shared.mono, 3),
            )
            try:
                if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_symbols_changed_total"):
                    if not shared.added and not shared.removed:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="same").inc()
                    if shared.added:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="added").inc()
                    if shared.removed:
                        self._client.metrics.contract_refresh_symbols_changed_total.labels(change="removed").inc()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))

            try:
                self._client._load_config()
            except Exception as exc:
                logger.error(
                    "Symbol config reload failed after contract refresh",
                    error=str(exc),
                    severity="critical",
                )
        finally:
            try:
                if self._client.metrics and hasattr(self._client.metrics, "contract_refresh_total"):
                    self._client.metrics.contract_refresh_total.labels(result="ok_shared").inc()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
            self._resubscribe_after_refresh(shared="reused")
            hold.release()
            self.write_refresh_status(result="ok_shared")

    def preflight_contracts(self) -> None:
        errors: list[str] = []
        if self.is_contract_cache_stale():
            logger.warning("preflight_contract_cache_stale", path=self._client._contract_cache_path)
            errors.append("contract_cache_stale")
        missing_codes: list[str] = []
        for sym in self._client.symbols:
            code = sym.get("code")
            exchange = sym.get("exchange")
            product_type = sym.get("product_type") or sym.get("security_type") or sym.get("type")
            if not code or not exchange:
                continue
            if not self._client._get_contract(exchange, code, product_type=product_type, allow_synthetic=False):
                missing_codes.append(str(code))
        if missing_codes:
            logger.warning(
                "preflight_missing_contracts",
                missing_count=len(missing_codes),
                missing_sample=missing_codes[:10],
            )
            errors.append(f"missing_contracts:{len(missing_codes)}")
        # RC-1 (2026-04-27): preflight bounds the universe against the
        # per-client ceiling (default 600). The per-conn cap (120) is enforced
        # by QuoteConnectionPool sharding, not at preflight.
        preflight_ceiling = int(
            getattr(self._client, "MAX_SUBSCRIPTIONS_PER_CLIENT", 0) or self._client.MAX_SUBSCRIPTIONS
        )
        if len(self._client.symbols) > preflight_ceiling:
            logger.warning(
                "preflight_subscription_count_exceeded",
                symbol_count=len(self._client.symbols),
                limit=preflight_ceiling,
            )
            errors.append("subscription_count_exceeded")
        logger.info("preflight_complete", passed_all=(len(errors) == 0), errors=errors)

    def resolve_symbol_aliases(self, codes: list[str] | None = None) -> dict[str, str]:
        """Resolve C0/C1/R1/R2 aliases to actual month codes via broker contracts.

        Args:
            codes: List of symbol codes to resolve. If None, resolves all
                   symbols from client.symbols config.

        Returns:
            Mapping of config_code → actual_code for aliases that differ.
            Identity mappings (code == actual) are omitted.
        """
        if codes is None:
            codes = [str(sym.get("code", "")) for sym in self._client.symbols if sym.get("code")]

        alias_map: dict[str, str] = {}
        for code in codes:
            code = str(code).strip()
            if not code:
                continue
            # Find matching symbol config for exchange/product_type
            sym_cfg = next(
                (s for s in self._client.symbols if s.get("code") == code),
                None,
            )
            exchange = (sym_cfg or {}).get("exchange", "FUT")
            product_type = (sym_cfg or {}).get("product_type") or (sym_cfg or {}).get("security_type")
            contract = self._client._get_contract(
                exchange,
                code,
                product_type=product_type,
                allow_synthetic=False,
            )
            if contract:
                actual = derive_callback_code(contract, code)
                if actual != code:
                    alias_map[code] = actual
                    logger.info(
                        "alias_resolved",
                        config_code=code,
                        actual_code=actual,
                    )
        # Merge into client-level map
        self._client.alias_to_actual.update(alias_map)
        return alias_map

    def _on_contract_update_event(self, event: Any) -> None:
        """Broker-thread handler for ``SYS/CONTRACT`` announcements.

        Runs on a shioaji callback thread, so it must stay cheap and must never
        raise back into the SDK — an exception crossing the PyO3 boundary is how
        callback threads die silently. It deliberately does **not** trigger a
        fetch: ``fetch_contracts`` cannot succeed on a subscribed facade, and
        re-entering the SDK from its own callback thread is precisely the
        ``Already borrowed`` re-entry that caused the 04:12 CST cascade. Record
        only; acting on the event is a separate decision.
        """
        try:
            action = _classify_contract_event_field(getattr(event, "action", None), _CONTRACT_EVENT_ACTIONS)
            security_type = _classify_contract_event_field(
                getattr(event, "security_type", None), _CONTRACT_EVENT_SECURITY_TYPES
            )
            check_file_ts = getattr(event, "check_file_ts", None)
            now_s = timebase.now_s()
            self._client._contract_update_last_event_s = now_s
            logger.info(
                "contract_update_event",
                action=action,
                security_type=security_type,
                check_file_ts=(float(check_file_ts) if isinstance(check_file_ts, (int, float)) else None),
            )
            metrics = getattr(self._client, "metrics", None)
            if metrics is not None:
                counter = getattr(metrics, "contract_update_events_total", None)
                if counter is not None:
                    counter.labels(action=action, security_type=security_type).inc()
                gauge = getattr(metrics, "contract_update_last_event_ts", None)
                if gauge is not None:
                    gauge.set(now_s)
        except Exception as exc:  # never let a callback kill the SDK's thread
            logger.warning("contract_update_event_handler_failed", error=str(exc))

    def register_contract_event_callback(self) -> bool:
        """Subscribe to the broker's contract-change announcements.

        shioaji 1.5.x pushes ``SYS/CONTRACT`` events (solace topic
        ``APISUB/V1/SYS/CONTRACT``) carrying ``action`` (FORCE|CHECK),
        ``security_type`` and ``check_file_ts``. This platform had never used the
        API, and instead polled ``fetch_contracts`` hourly — a call that needs
        sole ownership of the SDK's inner client and therefore fails 100% of the
        time on a facade holding 74 subscriptions. The push signal is the one
        that actually works, so register for it even while the reaction is still
        being decided: without it there is no evidence of *when* contracts change.

        Registration failure is logged and reported, never fatal — contracts
        still load at login.
        """
        api = self._client.api
        if api is None:
            logger.warning("Contract event callback deferred; api unavailable")
            self._set_contract_callback_registered(False)
            return False
        setter = getattr(api, "set_contract_event_callback", None)
        self._set_contract_callback_supported(setter is not None)
        if setter is None:
            if not self._unsupported_warned:
                self._unsupported_warned = True
                logger.warning(
                    "contract_event_callback_unsupported",
                    conn_id=str(getattr(self._client, "conn_id", "-")),
                    reason="sdk_exposes_no_contract_update_hook",
                )
            self._set_contract_callback_registered(False)
            return False
        try:
            setter(self._on_contract_update_event)
        except Exception as exc:
            logger.warning("Failed contract event callback registration", error=str(exc))
            self._set_contract_callback_registered(False)
            return False
        logger.info("Contract event callback registered")
        self._set_contract_callback_registered(True)
        return True

    def _set_contract_callback_supported(self, supported: bool) -> None:
        """Publish whether this facade's SDK has the push hook at all.

        Without it every facade reads ``contract_event_callback_registered == 0`` forever, and the
        alert on that gauge cannot tell "registration failed" (fixable) from "the SDK has no hook"
        (not fixable by a restart). The rule uses this gauge to stay quiet in the second case.
        """
        try:
            metrics = getattr(self._client, "metrics", None)
            gauge = getattr(metrics, "contract_event_callback_supported", None) if metrics else None
            if gauge is not None:
                conn_id = str(getattr(self._client, "conn_id", "-"))
                gauge.labels(conn_id=conn_id).set(1 if supported else 0)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))

    def _set_contract_callback_registered(self, registered: bool) -> None:
        """Publish whether the push callback is live.

        Registration success was log-only, which means "registered but the
        broker has been silent" and "never registered at all" looked identical
        on the metrics plane — both are ``contract_update_last_event_ts == 0``.
        An alert cannot be written against a distinction that only exists in the
        logs, so publish it.
        """
        try:
            metrics = getattr(self._client, "metrics", None)
            gauge = getattr(metrics, "contract_event_callback_registered", None) if metrics else None
            if gauge is not None:
                conn_id = str(getattr(self._client, "conn_id", "-"))
                gauge.labels(conn_id=conn_id).set(1 if registered else 0)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))

    def _record_refresh_loop_failure(self, trigger: str, exc: Exception) -> None:
        """Make one failed refresh pass visible, without ever raising out of the loop.

        ``refresh_contracts_and_symbols`` reports its own rebuild errors; this covers
        what escapes it. Each step is guarded separately: if the status write or the
        metric raised from inside the loop's handler, it would end the thread -- the
        very failure this exists to prevent.
        """
        try:
            logger.exception(
                "contract_refresh_loop_iteration_failed",
                conn_id=str(getattr(self._client, "conn_id", "-")),
                trigger=trigger,
                error_type=type(exc).__name__,
                error=str(exc),
            )
        except Exception as log_exc:
            logger.debug("operation_fallback", error=str(log_exc))
        try:
            self.write_refresh_status(result="error", error=f"{type(exc).__name__}: {exc}")
        except Exception as status_exc:
            logger.debug("operation_fallback", error=str(status_exc))
        try:
            metrics = getattr(self._client, "metrics", None)
            if metrics and hasattr(metrics, "contract_refresh_total"):
                metrics.contract_refresh_total.labels(result="error").inc()
        except Exception as metric_exc:
            logger.debug("operation_fallback", error=str(metric_exc))
        self._count_refresh_failure(trigger)

    def _count_refresh_failure(self, trigger: str) -> None:
        """Count one failed pass under what started it; never raises."""
        try:
            metrics = getattr(self._client, "metrics", None)
            if metrics and hasattr(metrics, "contract_refresh_failures_total"):
                metrics.contract_refresh_failures_total.labels(trigger=trigger).inc()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))

    def _set_consecutive_failures(self, failures: int) -> None:
        """Export how many passes in a row failed on this facade; never raises.

        ContractRefreshRetriesFailing reads it per conn_id. A counter summed over the pooled facades let four
        of them reach the threshold together and let one facade's success hide another that kept failing.
        """
        try:
            metrics = getattr(self._client, "metrics", None)
            if metrics and hasattr(metrics, "contract_refresh_consecutive_failures"):
                conn_id = str(getattr(self._client, "conn_id", "-"))
                metrics.contract_refresh_consecutive_failures.labels(conn_id=conn_id).set(failures)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))

    def _run_refresh_pass(self, trigger: str) -> str:
        """Run one pass; PASS_FAILED, PASS_OK, or PASS_IDLE when it did nothing (a raise propagates).

        refresh_contracts_and_symbols reports its own rebuild errors through the status file and returns
        normally, so the loop reads that status to tell a failed pass from a good one. A pass that wrote no
        new status (no api) or only skipped_locked (the lock was held) rebuilt nothing: it is neither a
        success nor a failure, and any status that is not ok, ok_shared or error counts the same.
        """
        before = (self._client._contract_refresh_last_status or {}).get("updated_at_ns")
        self.refresh_contracts_and_symbols()
        status = self._client._contract_refresh_last_status or {}
        if status.get("updated_at_ns") == before:
            return PASS_IDLE
        result = status.get("result")
        if result == "error":
            self._count_refresh_failure(trigger)
            return PASS_FAILED
        if result in ("ok", "ok_shared"):
            return PASS_OK
        return PASS_IDLE

    def _refresh_delay_s(self, consecutive_failures: int) -> float:
        """Seconds until the next pass: the refresh interval after a good pass, a bounded backoff after a bad one.

        Retry k waits base * 2**(k-1) seconds, never more than the retry maximum or the refresh interval,
        spread by +-10%: 5, 10, 20, 40, then every 60 minutes until a pass succeeds. A pass only reads the
        SDK's in-memory contracts, serialised through the process-wide login slot (acquire_login_slot, 2 s
        stagger): it never logs in and never calls fetch_contracts, so retrying cannot add to the broker's
        login or contract-fetch load (docs/runbooks/README.md#contracts-and-symbols).
        """
        interval_s = client_float(self._client, "_contract_refresh_s", 86400.0)
        if consecutive_failures <= 0:
            return interval_s
        base_s = client_float(self._client, "_contract_refresh_retry_base_s", CONTRACT_REFRESH_RETRY_BASE_S)
        cap_s = client_float(self._client, "_contract_refresh_retry_max_s", CONTRACT_REFRESH_RETRY_MAX_S)
        delay_s = min(base_s * 2.0 ** min(consecutive_failures - 1, 16), cap_s, interval_s)
        return delay_s * (1.0 + CONTRACT_REFRESH_RETRY_JITTER * (2.0 * random.random() - 1.0))

    def _futures_session_open(self) -> bool:
        """False also when the calendar cannot say: the refresh then keeps its plain interval."""
        try:
            now = dt.datetime.fromtimestamp(timebase.now_s(), dt.timezone(dt.timedelta(hours=8)))
            return get_calendar().is_trading_hours(now, product_type="future") is True
        except Exception as exc:
            logger.warning("contract_refresh_calendar_unavailable", error=str(exc))
            return False

    def start_contract_refresh_thread(self) -> None:
        if self._client._contract_refresh_running:
            return
        # Register before the poll loop starts. The poll is known-broken on a
        # subscribed facade; this callback is the only working freshness signal.
        self.register_contract_event_callback()
        self._client._contract_refresh_running = True
        self._client._set_thread_alive_metric("contract_refresh", True)
        self.write_refresh_status(result="thread_started")

        def _refresh_loop() -> None:
            """Poll for the next scheduled refresh; one bad pass must not end this thread.

            If the thread does end, the running flag and the liveness gauge must say so. Nothing restarts it:
            ``start_contract_refresh_thread`` returns early while the flag is set. On THESHOW 2026-12-13 a
            logged-out ``api.Contracts`` read raised ``shioaji.AuthError`` out of the first scheduled pass; the
            thread died ("Exception in thread shioaji-contract-refresh") and the flag and gauge stayed True,
            a dead thread reporting alive. The handlers are inside the loop on purpose: HFT-T001
            (scripts/check_discipline.py) rejects a thread-target loop with no broad try/except in it.

            A failing pass (it raised, or reported result=error) is retried after a bounded backoff, not after
            a whole refresh interval: 5, 10, 20, 40 and then every 60 minutes until one succeeds
            (``_refresh_delay_s``). Every failed pass is counted in contract_refresh_failures_total and the run of
            failed passes is exported per facade as contract_refresh_consecutive_failures. A pass
            that did nothing (no api, refresh lock held) is neither: it leaves the failure count alone and is
            retried on the same bounded backoff, so a facade that was not ready is not left a whole interval
            without a refresh. Retrying one only reads memory, so it adds no login and no contract fetch.

            A scheduled pass never runs in a futures session, day or night: rebuilding the contract list holds
            the GIL and stalls the engine. A session makes the next pass due, so the first poll after every close
            runs one and the next session opens on contracts read since. Only a retry runs during a session.
            """
            try:
                failures = 0
                idle = 0
                self._set_consecutive_failures(0)
                try:
                    if self.is_contract_cache_stale():
                        logger.info("Contract cache stale at startup; triggering immediate refresh")
                        failures, idle = _counts_after_pass(self._run_refresh_pass("startup"), failures, idle)
                except Exception as exc:
                    self._record_refresh_loop_failure("startup", exc)
                    failures, idle = failures + 1, 0
                self._set_consecutive_failures(failures)
                next_refresh = time.monotonic() + self._refresh_delay_s(max(failures, idle))
                while self._client._contract_refresh_running:
                    time.sleep(CONTRACT_REFRESH_POLL_S)
                    trigger = "retry" if failures or idle else "scheduled"
                    try:
                        if not self._client._contract_refresh_running:
                            break
                        if trigger == "scheduled" and self._futures_session_open():
                            next_refresh = time.monotonic()
                        elif time.monotonic() >= next_refresh:
                            logger.info(
                                "Scheduled contract refresh starting", trigger=trigger, failures=failures, idle=idle
                            )
                            failures, idle = _counts_after_pass(self._run_refresh_pass(trigger), failures, idle)
                            self._set_consecutive_failures(failures)
                            next_refresh = time.monotonic() + self._refresh_delay_s(max(failures, idle))
                    except Exception as exc:
                        self._record_refresh_loop_failure(trigger, exc)
                        failures, idle = failures + 1, 0
                        self._set_consecutive_failures(failures)
                        next_refresh = time.monotonic() + self._refresh_delay_s(max(failures, idle))
            finally:
                self._client._contract_refresh_running = False
                self._client._set_thread_alive_metric("contract_refresh", False)

        self._client._contract_refresh_thread = threading.Thread(
            target=_refresh_loop,
            name="shioaji-contract-refresh",
            daemon=True,
        )
        self._client._contract_refresh_thread.start()
