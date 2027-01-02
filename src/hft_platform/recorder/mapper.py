from __future__ import annotations

import os
from datetime import date
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

import numpy as np

from hft_platform.contracts.execution import FillEvent, OrderEvent
from hft_platform.core.pricing import PriceCodec, SymbolMetadataPriceScaleProvider
from hft_platform.events import BidAskEvent, TickEvent
from hft_platform.feed_adapter.normalizer import SymbolMetadata

if TYPE_CHECKING:
    pass

_EPOCH = date(1970, 1, 1)

# ClickHouse scale factor for price_scaled columns (1_000_000 = 6 decimal places)
CLICKHOUSE_PRICE_SCALE = 1_000_000


def _parse_date(value: Any) -> date:
    """Convert a string or date-like value to datetime.date for ClickHouse Date columns."""
    if isinstance(value, date):
        return value
    if value and isinstance(value, str) and value != "1970-01-01":
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return _EPOCH


def _instrument_fields(symbol: str, metadata: SymbolMetadata) -> dict[str, Any]:
    """Extract instrument metadata fields for ClickHouse record."""
    try:
        profile = metadata.registry.get(symbol)
        return {
            "instrument_type": profile.instrument_type.value,
            "underlying": profile.underlying,
            "strike_scaled": profile.strike_scaled or 0,
            "option_right": profile.option_right.value if profile.option_right else "",
            "expiry": profile.expiry if isinstance(profile.expiry, date) else _parse_date(profile.expiry),
        }
    except (KeyError, AttributeError):
        return {
            "instrument_type": "",
            "underlying": "",
            "strike_scaled": 0,
            "option_right": "",
            "expiry": _EPOCH,
        }


def _to_scaled_int(value: int | float) -> int:
    """Convert a float/int price to scaled Int64 for ClickHouse storage."""
    return int(round(float(value) * CLICKHOUSE_PRICE_SCALE))


def _to_ch_price_scaled(
    symbol: str,
    value: int | float,
    metadata: SymbolMetadata,
    price_codec: PriceCodec | None,
) -> int:
    """Convert internal/native price directly to CH scaled price when possible."""
    if isinstance(value, bool):
        return _to_scaled_int(float(value))
    if isinstance(value, (int, np.integer)):
        try:
            scale = int(metadata.price_scale(symbol))
        except Exception as _exc:  # noqa: BLE001
            scale = 0
        if scale > 0:
            # Internal normalized events often carry scaled ints; convert directly.
            return int(round((int(value) * CLICKHOUSE_PRICE_SCALE) / scale))
    descaled = _descale(symbol, value, metadata, price_codec)
    return _to_scaled_int(descaled)


def _descale(symbol: str, value: int | float, metadata: SymbolMetadata, price_codec: PriceCodec | None) -> float:
    if price_codec:
        try:
            return price_codec.descale(symbol, int(value))
        except Exception as _exc:  # noqa: BLE001
            return float(value)
    scale = metadata.price_scale(symbol)
    if not scale:
        return float(value)
    return float(value) / float(scale)


def _book_to_arrays_scaled(
    levels: Any,
    metadata: SymbolMetadata,
    symbol: str,
    price_codec: PriceCodec | None,
) -> tuple[list[int], list[int]]:
    """Convert order book levels to scaled Int64 arrays for ClickHouse."""
    prices: list[int] = []
    vols: list[int] = []
    if levels is None:
        return prices, vols

    if type(levels) is np.ndarray and levels.ndim == 2 and levels.shape[1] == 2 and levels.dtype == np.int64:
        for i in range(len(levels)):
            price, vol = levels.item(i, 0), levels.item(i, 1)
            prices.append(_to_ch_price_scaled(symbol, price, metadata, price_codec))
            vols.append(vol)
        return prices, vols

    for row in levels:
        if isinstance(row, dict):
            price = row.get("price")
            vol = row.get("volume", 0)
        else:
            price = row[0] if len(row) > 0 else None
            vol = row[1] if len(row) > 1 else 0
        if price is None:
            continue
        # Descale from internal format, then scale to ClickHouse format
        prices.append(_to_ch_price_scaled(symbol, price, metadata, price_codec))
        vols.append(int(vol or 0))

    return prices, vols


def map_event_to_record(
    event: Any,
    metadata: SymbolMetadata,
    price_codec: PriceCodec | None = None,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    if price_codec is None:
        price_codec = PriceCodec(SymbolMetadataPriceScaleProvider(metadata))

    if isinstance(event, TickEvent):
        symbol = event.symbol
        record: Dict[str, Any] = {
            "symbol": symbol,
            "exchange": metadata.exchange(symbol),
            "type": "Tick",
            "exch_ts": int(event.meta.source_ts),
            "ingest_ts": int(event.meta.local_ts),
            "price_scaled": _to_ch_price_scaled(symbol, event.price, metadata, price_codec),
            "volume": int(event.volume),
            "bids_price": [],
            "bids_vol": [],
            "asks_price": [],
            "asks_vol": [],
            "seq_no": int(event.meta.seq),
            "trade_direction": int(event.trade_direction),
        }
        record.update(_instrument_fields(symbol, metadata))
        return ("market_data", record)

    if isinstance(event, BidAskEvent):
        symbol = event.symbol
        bid_price, bid_vol = _book_to_arrays_scaled(event.bids, metadata, symbol, price_codec)
        ask_price, ask_vol = _book_to_arrays_scaled(event.asks, metadata, symbol, price_codec)
        ba_record: Dict[str, Any] = {
            "symbol": symbol,
            "exchange": metadata.exchange(symbol),
            "type": "Snapshot" if event.is_snapshot else "BidAsk",
            "exch_ts": int(event.meta.source_ts),
            "ingest_ts": int(event.meta.local_ts),
            "price_scaled": 0,
            "volume": 0,
            "bids_price": bid_price,
            "bids_vol": bid_vol,
            "asks_price": ask_price,
            "asks_vol": ask_vol,
            "seq_no": int(event.meta.seq),
        }
        ba_record.update(_instrument_fields(symbol, metadata))
        return ("market_data", ba_record)

    if isinstance(event, OrderEvent):
        symbol = event.symbol
        latency_us = 0
        if event.broker_ts_ns and event.ingest_ts_ns:
            latency_us = max(0, int((event.ingest_ts_ns - event.broker_ts_ns) / 1000))
        status = str(event.status.name if hasattr(event.status, "name") else event.status)
        if event.rejected_operation == "UNRESOLVED":
            status = "UNRESOLVED_REJECTION"
        elif event.rejected_operation:
            status = "CANCEL_REJECTED" if event.rejected_operation == "CANCEL" else "CHANGE_REJECTED"
        order_record: Dict[str, Any] = {
            "order_id": event.order_id,
            "client_order_id": event.client_order_id,
            "strategy_id": event.strategy_id,
            "symbol": symbol,
            "side": str(event.side.name if hasattr(event.side, "name") else event.side),
            "price_scaled": _to_ch_price_scaled(symbol, event.price, metadata, price_codec),
            "qty": int(event.submitted_qty),
            "status": status,
            "ingest_ts": int(event.ingest_ts_ns),
            "latency_us": latency_us,
            "instrument_type": _instrument_fields(symbol, metadata).get("instrument_type", ""),
            "oc_type": "",
        }
        return ("orders", order_record)

    if isinstance(event, FillEvent):
        symbol = event.symbol
        fill_record: Dict[str, Any] = {
            "ts_exchange": int(event.match_ts_ns),
            "ts_local": int(event.ingest_ts_ns),
            "client_order_id": event.client_order_id,
            "broker_order_id": event.order_id,
            "fill_id": event.fill_id,
            "strategy_id": event.strategy_id,
            "symbol": symbol,
            "side": str(event.side.name if hasattr(event.side, "name") else event.side),
            "qty": int(event.qty),
            "price_scaled": _to_ch_price_scaled(symbol, event.price, metadata, price_codec),
            "fee_scaled": int(event.fee),  # NTD x10000 (flat amount, not instrument price)
            "tax_scaled": int(event.tax),  # NTD x10000 (tax portion of fee)
            # TCA divides these against ``price_scaled`` in the same row
            # (tca/analyzer.py: (price_scaled - arrival_price) / price_scaled),
            # so they must carry the SAME scale. ``event.decision_price`` and
            # ``event.arrival_price`` are platform x10000 (contracts/execution.py)
            # while ``price_scaled`` above is converted to ClickHouse x1000000 --
            # writing them raw leaves two scales in one row and makes every
            # exec_cost_bps come out as ~9900 and every delay_cost_bps 100x small.
            "decision_price": _to_ch_price_scaled(symbol, event.decision_price, metadata, price_codec),
            "arrival_price": _to_ch_price_scaled(symbol, event.arrival_price, metadata, price_codec),
            "source": os.getenv("HFT_BROKER", "shioaji"),
            "instrument_type": _instrument_fields(symbol, metadata).get("instrument_type", ""),
            "oc_type": "",
            # L8: ExecutionRouter stamps ``FillEvent.trace_id`` from the
            # originating OrderIntent (router.py: _cmd_trace_id_map) precisely
            # so hft.fills can be joined to hft.order_explanations on
            # (trace_id, client_order_id). Omitting the key here made
            # ``_extract_fill_values`` fall through to its ``get("trace_id","")``
            # default, so the value was computed on every fill and then thrown
            # away at the last step before the insert.
            "trace_id": event.trace_id,
        }
        return ("fills", fill_record)

    return None
