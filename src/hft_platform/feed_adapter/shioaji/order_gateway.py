from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji._compat import resolve_trading_account, to_plain_payload

if TYPE_CHECKING:
    from hft_platform.feed_adapter.shioaji.client import ShioajiClient

logger = get_logger("feed_adapter.order_gateway")


# ``OrderStatus`` values of an order that can still trade.
_OPEN_ORDER_STATUSES = frozenset({"PendingSubmit", "PreSubmitted", "Submitted", "PartFilled"})

_DEAL_STATES = frozenset({"FDEAL", "SDEAL"})


def _trade_status_value(trade: Any) -> str:
    """``trade.status.status`` as its string value ("" when absent)."""
    status = trade.get("status") if isinstance(trade, dict) else getattr(trade, "status", None)
    raw = status.get("status") if isinstance(status, dict) else getattr(status, "status", None)
    value = getattr(raw, "value", raw)
    return "" if value is None else str(value)


def _default_order_timeout_ms() -> int:
    """Default ACK timeout for place / update / cancel.

    ``HFT_SHIOAJI_NONBLOCKING=1`` → return 0 (fire-and-callback).
    Unset / other value → return 5000 (preserve blocking behaviour).

    Env-gated so the non-blocking code path is reachable by default without
    forcing every live deployment onto it. Adapter already handles the
    "Trade without broker_ids yet" case via ``_register_broker_ids`` +
    ``DECISION-007`` deferred terminal logic.
    """
    raw = os.environ.get("HFT_SHIOAJI_NONBLOCKING", "").strip()
    return 0 if raw in {"1", "true", "True", "yes", "on"} else 5000


_CONTRACT_SECURITY_TYPES = {"FUT": "future", "OPT": "option"}


def _contract_product_type(contract: Any) -> str | None:
    """Map a broker contract's ``security_type`` to ``future``/``option``.

    Returns ``None`` for stocks, indices and anything unrecognised, which keeps
    the untyped stock path for them. 1.7.9 exposes ``SecurityType`` members
    whose ``value`` is ``"FUT"``/``"OPT"``; a plain string is accepted too.
    """
    raw = getattr(contract, "security_type", None)
    if raw is None:
        return None
    value = getattr(raw, "value", raw)
    if not isinstance(value, str):
        return None
    return _CONTRACT_SECURITY_TYPES.get(value.strip().upper())


class OrderGateway:
    """Dedicated order entry/cancel gateway."""

    __slots__ = ("_client",)

    def __init__(self, client: "ShioajiClient") -> None:
        self._client = client

    @staticmethod
    def _async_kwargs(timeout: int | None, cb: Any | None) -> dict[str, Any]:
        """Build kwargs for non-blocking API calls.

        ``timeout=None`` → defer to :func:`_default_order_timeout_ms`
        (controlled by ``HFT_SHIOAJI_NONBLOCKING`` env var).
        ``timeout=0`` → pass ``timeout=0`` (and optional ``cb``) to Shioaji
        SDK for fire-and-callback mode (12x faster caller return per
        Shioaji ADVANCED.md).
        Any other value → empty dict so the SDK's own blocking default is
        preserved (current production behaviour).
        """
        if timeout is None:
            timeout = _default_order_timeout_ms()
        if timeout != 0:
            return {}
        kw: dict[str, Any] = {"timeout": 0}
        if cb is not None:
            kw["cb"] = cb
        return kw

    @staticmethod
    def _sdk() -> Any | None:
        # Keep test patching backward compatible by reading SDK handle
        # from shioaji_client module-level symbol.
        try:
            from hft_platform.feed_adapter import shioaji_client as client_module

            return getattr(client_module, "sj", None)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return None

    def place_order(
        self,
        contract_code: str,
        exchange: str,
        action: str,
        price: float,
        qty: int,
        order_type: str,
        tif: str,
        custom_field: str | None = None,
        product_type: str | None = None,
        order_cond: str | None = None,
        order_lot: str | None = None,
        oc_type: str | None = None,
        account: Any | None = None,
        price_type: str | None = None,
        timeout: int | None = None,
        cb: Any | None = None,
    ) -> Any:
        sdk = self._sdk()
        if not self._client.api:
            logger.warning("Shioaji SDK missing; mock place_order invoked.")
            return {"seq_no": f"sim-{int(timebase.now_s() * 1000)}"}
        if sdk is None:
            raise RuntimeError("Shioaji SDK unavailable")
        if not self._client.contracts_ready:
            raise RuntimeError("Contracts not loaded — cannot place order")

        contract = self._client._get_contract(exchange, contract_code, product_type=product_type, allow_synthetic=False)
        if not contract:
            raise ValueError(f"Contract {contract_code} not found")
        act = sdk.constant.Action.Buy if action == "Buy" else sdk.constant.Action.Sell

        if not product_type:
            # The untyped branch below builds a stock-priced ``sj.Order``; on a
            # futures/options contract the SDK rejects it with "FuturesPriceType
            # must be FuturesPriceType enum or string" on every order
            # (2026-11-09). Let the broker's contract say what it is.
            product_type = _contract_product_type(contract)
            if product_type:
                logger.warning(
                    "order_product_type_from_contract",
                    symbol=contract_code,
                    product_type=product_type,
                )

        if product_type:
            return self._place_order_typed(
                contract=contract,
                action=act,
                price=price,
                qty=qty,
                exchange=exchange,
                product_type=product_type,
                tif=tif,
                order_type=order_type,
                price_type=price_type,
                order_cond=order_cond,
                order_lot=order_lot,
                oc_type=oc_type,
                account=account,
                custom_field=custom_field,
                timeout=timeout,
                cb=cb,
            )

        pt = sdk.constant.StockPriceType.LMT
        ot = sdk.constant.OrderType.ROD
        if tif == "IOC":
            ot = sdk.constant.OrderType.IOC
        elif tif == "FOK":
            ot = sdk.constant.OrderType.FOK
        order = sdk.Order(
            price=price,
            quantity=qty,
            action=act,
            price_type=pt,
            order_type=ot,
            custom_field=custom_field,
        )
        start_ns = time.perf_counter_ns()
        try:
            result = self._client.api.place_order(contract, order, **self._async_kwargs(timeout, cb))
            self._client._record_api_latency("place_order", start_ns, ok=True)
            return result
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._client._record_api_latency("place_order", start_ns, ok=False)
            raise

    def _place_order_typed(
        self,
        *,
        contract: Any,
        action: Any,
        price: float,
        qty: int,
        exchange: str,
        product_type: str,
        tif: str,
        order_type: str,
        price_type: str | None,
        order_cond: str | None,
        order_lot: str | None,
        oc_type: str | None,
        account: Any | None,
        custom_field: str | None,
        timeout: int | None = None,
        cb: Any | None = None,
    ) -> Any:
        sdk = self._sdk()
        if sdk is None:
            raise RuntimeError("Shioaji SDK unavailable")
        prod = str(product_type or "").strip().lower()
        if not prod:
            prod = "stock" if str(exchange).upper() in {"TSE", "OTC", "OES"} else "future"
        resolved_account = self._resolve_account(prod, account)
        fallback_cls = getattr(sdk, "Order", None)
        if fallback_cls is None:
            raise RuntimeError("Shioaji Order class unavailable")

        if prod in {"stock", "stk"}:
            pt = self._map_stock_price_type(price_type)
            ot = self._map_stock_order_type(tif or order_type)
            cond = self._map_stock_order_cond(order_cond)
            lot = self._map_stock_order_lot(order_lot)
            order_cls = getattr(getattr(sdk, "order", None), "StockOrder", None) or fallback_cls
            if resolved_account is None and order_cls is not fallback_cls:
                order_cls = fallback_cls
            if order_cls is fallback_cls:
                order = order_cls(
                    price=price,
                    quantity=qty,
                    action=action,
                    price_type=pt,
                    order_type=ot,
                    custom_field=custom_field,
                )
            else:
                order = order_cls(
                    price=price,
                    quantity=qty,
                    action=action,
                    price_type=pt,
                    order_type=ot,
                    order_cond=cond,
                    order_lot=lot,
                    account=resolved_account,
                    custom_field=custom_field,
                )
        else:
            pt = self._map_futures_price_type(price_type)
            ot = self._map_futures_order_type(tif or order_type)
            oc = self._map_futures_oc_type(oc_type)
            order_cls = getattr(getattr(sdk, "order", None), "FuturesOrder", None) or fallback_cls
            if resolved_account is None and order_cls is not fallback_cls:
                order_cls = fallback_cls
            if order_cls is fallback_cls:
                order = order_cls(
                    price=price,
                    quantity=qty,
                    action=action,
                    price_type=pt,
                    order_type=ot,
                    custom_field=custom_field,
                )
            else:
                order = order_cls(
                    price=price,
                    quantity=qty,
                    action=action,
                    price_type=pt,
                    order_type=ot,
                    octype=oc,
                    account=resolved_account,
                    custom_field=custom_field,
                )

        start_ns = time.perf_counter_ns()
        try:
            result = self._client.api.place_order(contract, order, **self._async_kwargs(timeout, cb))
            self._client._record_api_latency("place_order", start_ns, ok=True)
            return result
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._client._record_api_latency("place_order", start_ns, ok=False)
            raise

    def _resolve_account(self, product_type: str, account: Any | None) -> Any | None:
        api = self._client.api
        if account is not None:
            if isinstance(account, str):
                if account == "stock":
                    return resolve_trading_account(api, "stock_account")
                if account in {"futopt", "future", "option"}:
                    return resolve_trading_account(api, "futopt_account")
            return account
        if not api:
            return None
        if product_type in {"stock", "stk"}:
            return resolve_trading_account(api, "stock_account")
        if product_type in {"future", "futures", "option", "options"}:
            return resolve_trading_account(api, "futopt_account")
        return None

    def _map_stock_price_type(self, price_type: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        key = str(price_type or "LMT").upper()
        return getattr(sdk.constant.StockPriceType, key, sdk.constant.StockPriceType.LMT)

    def _map_stock_order_type(self, order_type: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        key = str(order_type or "ROD").upper()
        return getattr(sdk.constant.OrderType, key, sdk.constant.OrderType.ROD)

    def _map_stock_order_cond(self, order_cond: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        if not order_cond:
            return sdk.constant.StockOrderCond.Cash
        key = str(order_cond).strip().lower().replace("_", "").replace("-", "")
        mapping = {
            "cash": "Cash",
            "margin": "MarginTrading",
            "margintrading": "MarginTrading",
            "short": "ShortSelling",
            "shortselling": "ShortSelling",
        }
        name = mapping.get(key, "Cash")
        return getattr(sdk.constant.StockOrderCond, name, sdk.constant.StockOrderCond.Cash)

    def _map_stock_order_lot(self, order_lot: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        if not order_lot:
            return sdk.constant.StockOrderLot.Common
        key = str(order_lot).strip().lower().replace("_", "").replace("-", "")
        mapping = {
            "common": "Common",
            "fixing": "Fixing",
            "odd": "Odd",
            "intradayodd": "IntradayOdd",
        }
        name = mapping.get(key, "Common")
        return getattr(sdk.constant.StockOrderLot, name, sdk.constant.StockOrderLot.Common)

    def _map_futures_price_type(self, price_type: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        key = str(price_type or "LMT").upper()
        return getattr(sdk.constant.FuturesPriceType, key, sdk.constant.FuturesPriceType.LMT)

    def _map_futures_order_type(self, order_type: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        key = str(order_type or "ROD").upper()
        fut_type = getattr(sdk.constant, "FuturesOrderType", None)
        if fut_type:
            return getattr(fut_type, key, fut_type.ROD)
        return getattr(sdk.constant.OrderType, key, sdk.constant.OrderType.ROD)

    def _map_futures_oc_type(self, oc_type: str | None) -> Any:
        sdk = self._sdk()
        if not sdk:
            return None
        if not oc_type:
            return sdk.constant.FuturesOCType.Auto
        key = str(oc_type).strip().lower().replace("_", "").replace("-", "")
        mapping = {
            "auto": "Auto",
            "new": "New",
            "open": "New",
            "close": "Cover",
            "cover": "Cover",
            "daytrade": "DayTrade",
        }
        name = mapping.get(key)
        if name is None:
            raise ValueError(f"Unsupported futures oc_type {oc_type!r}")
        return getattr(sdk.constant.FuturesOCType, name)

    def warm_session(self) -> bool:
        """Probe the order connection so its transport session is established.

        The order facade sends nothing between the close and the next open, so
        its Solace session lapses and the first ``place_order`` of the day pays
        a handshake the SDK will not wait out (THESHOW 2026-09-16: 27 s of
        ``SubCode(SessionNotEstablished)`` against a 30 ms retry budget). One
        cheap authenticated read is enough to start it.

        ``usage`` is deliberately not routed through
        ``AccountGateway.get_usage``: that path serves a cached value, and a
        cache hit is exactly the case where no request crosses the session.

        Returns True only when the broker answered. Never raises, never places,
        amends, or cancels anything -- a failed warm-up leaves the order path
        exactly as it was.
        """
        client = self._client
        api = client.api
        if api is None:
            logger.debug("order_session_warm_skipped", reason="no_api")
            return False
        if not client.logged_in:
            logger.debug("order_session_warm_skipped", reason="not_logged_in")
            return False
        if not hasattr(api, "usage"):
            logger.debug("order_session_warm_skipped", reason="usage_unsupported")
            return False
        start_ns = time.perf_counter_ns()
        try:
            api.usage()
            client._record_api_latency("warm_session", start_ns, ok=True)
            return True
        except Exception as exc:  # noqa: BLE001 — broker SDK; the caller retries
            client._record_api_latency("warm_session", start_ns, ok=False)
            logger.warning("order_session_warm_probe_failed", error=str(exc))
            return False

    def list_open_orders(self, timeout_ms: int = 10000) -> list[Any]:
        """Return the broker's working orders (Submitted / PartFilled / pending).

        ``update_status`` pulls every account's order state from the broker
        first, so an order whose ``place_order`` call timed out on this side
        (no Trade ever came back) is listed too. Raises on any failure: an
        empty list means the broker confirmed there are no working orders,
        and callers release order slots on that answer.
        """
        api = self._client.api
        if not api:
            return []  # mock mode: there is no broker that could hold an order
        if not hasattr(api, "update_status") or not hasattr(api, "list_trades"):
            raise RuntimeError("Shioaji API missing update_status/list_trades")
        accounts = [
            acct
            for acct in (
                resolve_trading_account(api, "futopt_account"),
                resolve_trading_account(api, "stock_account"),
            )
            if acct is not None
        ]
        if not accounts:
            raise RuntimeError("no trading account resolved for update_status")
        start_ns = time.perf_counter_ns()
        try:
            for acct in accounts:
                api.update_status(acct, timeout=timeout_ms)
            trades = list(api.list_trades())
        except Exception:
            self._client._record_api_latency("list_open_orders", start_ns, ok=False)
            raise
        self._client._record_api_latency("list_open_orders", start_ns, ok=True)
        return [t for t in trades if _trade_status_value(t) in _OPEN_ORDER_STATUSES]

    def list_fill_records(self, timeout_ms: int = 10000) -> list[Any]:
        """The broker's deal records, one plain dict per deal, futures and stock accounts.

        ``order_deal_records`` returns ``(OrderState, event)`` pairs for orders
        and deals alike; only the deal states (``FDEAL`` / ``SDEAL``) are kept.
        Their keys are those of the live deal callback. Raises on any failure:
        an empty list means the broker confirmed there are none. Simulation mode
        answers without a query, as the account queries do.
        """
        api = self._client.api
        if not api or self._client.mode == "simulation":
            logger.info("fill_records_skipped", reason="simulation")
            return []
        if not hasattr(api, "order_deal_records"):
            raise RuntimeError("Shioaji API missing order_deal_records")
        resolved = (resolve_trading_account(api, name) for name in ("futopt_account", "stock_account"))
        accounts = [account for account in resolved if account is not None]
        if not accounts:
            raise RuntimeError("no trading account resolved for order_deal_records")
        start_ns = time.perf_counter_ns()
        try:
            records = [pair for account in accounts for pair in api.order_deal_records(account, timeout=timeout_ms)]
        except Exception:
            self._client._record_api_latency("list_fill_records", start_ns, ok=False)
            raise
        self._client._record_api_latency("list_fill_records", start_ns, ok=True)
        return [
            to_plain_payload(event) for state, event in records if str(getattr(state, "value", state)) in _DEAL_STATES
        ]

    def cancel_order(
        self,
        trade: Any,
        timeout: int | None = None,
        cb: Any | None = None,
    ) -> Any:
        if not self._client.api:
            logger.warning("Shioaji SDK missing; mock cancel_order invoked.")
            return None
        if not hasattr(self._client.api, "cancel_order"):
            raise RuntimeError("Shioaji API missing cancel_order")
        start_ns = time.perf_counter_ns()
        try:
            result = self._client.api.cancel_order(trade, **self._async_kwargs(timeout, cb))
            self._client._record_api_latency("cancel_order", start_ns, ok=True)
            return result
        except Exception as exc:
            self._client._record_api_latency("cancel_order", start_ns, ok=False)
            logger.error("cancel_order failed", error=str(exc))
            raise

    def update_order(
        self,
        trade: Any,
        price: float | None = None,
        qty: int | None = None,
        timeout: int | None = None,
        cb: Any | None = None,
    ) -> Any:
        if not self._client.api:
            logger.warning("Shioaji SDK missing; mock update_order invoked.")
            return None
        async_kw = self._async_kwargs(timeout, cb)
        if price is not None:
            if hasattr(self._client.api, "update_order"):
                start_ns = time.perf_counter_ns()
                try:
                    result = self._client.api.update_order(trade=trade, price=price, **async_kw)
                    self._client._record_api_latency("update_order", start_ns, ok=True)
                    return result
                except Exception as exc:
                    self._client._record_api_latency("update_order", start_ns, ok=False)
                    logger.error("update_order(price) failed", error=str(exc))
                    raise
            if hasattr(self._client.api, "update_price"):
                start_ns = time.perf_counter_ns()
                try:
                    result = self._client.api.update_price(trade=trade, price=price, **async_kw)
                    self._client._record_api_latency("update_price", start_ns, ok=True)
                    return result
                except Exception as exc:
                    self._client._record_api_latency("update_price", start_ns, ok=False)
                    logger.error("update_price failed", error=str(exc))
                    raise
            raise RuntimeError("Shioaji API missing update_order/update_price")
        if qty is not None:
            if hasattr(self._client.api, "update_order"):
                start_ns = time.perf_counter_ns()
                try:
                    result = self._client.api.update_order(trade=trade, qty=qty, **async_kw)
                    self._client._record_api_latency("update_order", start_ns, ok=True)
                    return result
                except Exception as exc:
                    self._client._record_api_latency("update_order", start_ns, ok=False)
                    logger.error("update_order(qty) failed", error=str(exc))
                    raise
            if hasattr(self._client.api, "update_qty"):
                start_ns = time.perf_counter_ns()
                try:
                    result = self._client.api.update_qty(trade=trade, quantity=qty, **async_kw)
                    self._client._record_api_latency("update_qty", start_ns, ok=True)
                    return result
                except Exception as exc:
                    self._client._record_api_latency("update_qty", start_ns, ok=False)
                    logger.error("update_qty failed", error=str(exc))
                    raise
            raise RuntimeError("Shioaji API missing update_order/update_qty")
        return None
