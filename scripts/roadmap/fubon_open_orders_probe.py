"""Read-only probe of Fubon open-order listing against the official TEST environment.

Lists today's orders through ``FubonClientFacade.list_orders`` and prints, for every order, the raw
status code, the open / closed / unknown state the platform maps it to, and the fields that mapping
reads (``filled_lot``, ``lot``, ``after_lot``, ``function_type``, ``error_message``).  The owner compares the
printed states with what the broker shows for the same orders to confirm the status table in
``hft_platform/feed_adapter/fubon/open_orders.py`` before automatic restart recovery is trusted on Fubon.

Safety:

1. Read only: the only broker calls are login, ``get_order_results`` (once per market) and logout.
   Nothing here places, modifies or cancels an order.
2. Test environment only: refuses to start when ``HFT_ORDER_MODE`` is live, or unless
   ``HFT_FUBON_TEST_URL`` passes the session runtime's ``validate_test_url`` guard and names
   ``wss://neoapitest.fbs.com.tw``.  The check runs before the SDK is constructed (constructing it opens
   the trading websocket).
3. Credentials come from the existing ``HFT_FUBON_*`` environment variables and are never printed.

Place a few orders on the test environment by hand first (one working, one partly filled, one filled, one
cancelled, one rejected) so every state is present, then::

    HFT_ORDER_MODE=sim HFT_FUBON_TEST_URL=wss://neoapitest.fbs.com.tw/TASP/XCPXWS \\
        uv run --extra fubon python scripts/roadmap/fubon_open_orders_probe.py

``--markets Future,Option`` limits the query to those markets (Future, FutureNight, Option, OptionNight)
to find which market answers with an error.  ``--out PATH`` also writes the report there.

Exit codes: 0 listed, 2 refused or could not log in, 5 the listing failed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import structlog

from hft_platform.feed_adapter.fubon import facade as facade_module
from hft_platform.feed_adapter.fubon.facade import FubonClientFacade
from hft_platform.feed_adapter.fubon.open_orders import OPEN_ORDER_MARKETS, FubonOrderRecord, OrderState
from hft_platform.feed_adapter.fubon.session_runtime import (
    ENV_ORDER_MODE,
    ENV_TEST_URL,
    FubonSimSafetyError,
    is_live_order_mode,
    validate_test_url,
)

log = structlog.get_logger("scripts.roadmap.fubon_open_orders_probe")

_TEST_HOST = "neoapitest.fbs.com.tw"
_BROKER_CONFIG = {"broker": "fubon"}
_RAW_FIELDS = ("function_type", "lot", "after_lot", "before_lot", "is_pre_order", "error_message")

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_LIST_FAILED = 5


class ProbeRefusedError(RuntimeError):
    """The probe must not run (unsafe target, bad arguments, no session)."""


def validate_probe_target() -> str:
    """Return the test URL, or raise unless the SDK would only ever reach the Fubon TEST host."""
    if is_live_order_mode():
        raise ProbeRefusedError(f"{ENV_ORDER_MODE} is live: the SDK would target production")
    try:
        url = validate_test_url(os.environ.get(ENV_TEST_URL))
    except FubonSimSafetyError as exc:
        raise ProbeRefusedError(str(exc)) from exc
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "wss" or host != _TEST_HOST:
        raise ProbeRefusedError(f"{ENV_TEST_URL} must be wss://{_TEST_HOST}, got scheme={parts.scheme!r} host={host!r}")
    return url


def _record_row(record: FubonOrderRecord) -> dict[str, Any]:
    raw = record.raw
    return {
        "order_no": record.order_no,
        "seq_no": record.seq_no,
        "user_def": record.user_def,
        "product": record.product,
        "expiry_date": record.expiry_date,
        "market_type": record.market_type,
        "side": record.side,
        "qty": record.qty,
        "filled_qty": record.filled_qty,
        "price_scaled": record.price,
        "status_code": record.status_code,
        "state": str(record.state),
        "partially_filled": record.partially_filled,
        "exch_time": record.exch_time,
        "exch_ts_ns": record.exch_ts_ns,
        "raw": {name: str(getattr(raw, name, None)) for name in _RAW_FIELDS},
    }


def build_report(records: Sequence[FubonOrderRecord], markets: Sequence[str]) -> dict[str, Any]:
    """The printed report: counts by state and by raw status code, then one row per order."""
    by_state = Counter(str(record.state) for record in records)
    return {
        "mode": "read-only",
        "markets": list(markets),
        "total": len(records),
        "listed_as_open_or_unknown": sum(1 for record in records if record.state is not OrderState.CLOSED),
        "by_state": {str(state): by_state.get(str(state), 0) for state in OrderState},
        "status_codes_seen": dict(sorted(Counter(str(record.status_code) for record in records).items())),
        "orders": [_record_row(record) for record in records],
    }


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only Fubon open-order listing probe (TEST environment only).")
    parser.add_argument(
        "--markets",
        default=",".join(OPEN_ORDER_MARKETS),
        help="comma separated futopt markets to query (default: all four)",
    )
    parser.add_argument("--out", default=None, help="also write the JSON report to this path")
    return parser.parse_args(argv)


def _default_facade() -> Any:
    if facade_module.FubonSDK is None:
        raise ProbeRefusedError("fubon_neo is not installed (run with: uv run --extra fubon)")
    return FubonClientFacade(symbols_path=None, broker_config=_BROKER_CONFIG)


def main(argv: Sequence[str] | None = None, facade_factory: Callable[[], Any] | None = None) -> int:
    args = _parse_args(argv)
    markets = tuple(name.strip() for name in str(args.markets).split(",") if name.strip())
    try:
        validate_probe_target()
        facade = (facade_factory or _default_facade)()
    except ProbeRefusedError as exc:
        log.error("fubon_open_orders_probe_refused", reason=str(exc))
        return EXIT_REFUSED
    try:
        if not facade.login():
            log.error("fubon_open_orders_probe_refused", reason="login failed (see the fubon_login_failed log line)")
            return EXIT_REFUSED
        try:
            records = facade.list_orders(markets)
        except Exception as exc:
            log.error("fubon_open_orders_probe_list_failed", error_type=type(exc).__name__, error=str(exc)[:200])
            return EXIT_LIST_FAILED
    finally:
        facade.close(logout=True)
    text = json.dumps(build_report(records, markets), indent=2, default=str)
    sys.stdout.write(text + "\n")
    if args.out:
        Path(args.out).write_text(text + "\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
