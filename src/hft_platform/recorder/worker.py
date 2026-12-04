import asyncio
import os
from datetime import date

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.recorder.batcher import Batcher, GlobalMemoryGuard
from hft_platform.recorder.health import PipelineHealthTracker
from hft_platform.recorder.mode import RecorderMode, get_recorder_mode
from hft_platform.recorder.writer import DataWriter
from hft_platform.utils import jsonfast

logger = get_logger("recorder")


_EPOCH = date(1970, 1, 1)


def _to_date(value: object) -> date:
    """Convert a string or date-like value to datetime.date for ClickHouse."""
    if isinstance(value, date):
        return value
    if value and isinstance(value, str) and value != "1970-01-01":
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return _EPOCH


# ── CC-5: Schema extractors ──────────────────────────────────────────────

MARKET_DATA_COLUMNS = [
    "symbol",
    "exchange",
    "type",
    "exch_ts",
    "ingest_ts",
    "price_scaled",
    "volume",
    "bids_price",
    "bids_vol",
    "asks_price",
    "asks_vol",
    "seq_no",
    "trade_direction",
    # Multi-instrument fields (added 2026-03-30)
    "instrument_type",
    "underlying",
    "strike_scaled",
    "option_right",
    "expiry",
]

# L7 (loop_v1): canonical 7-column audit chain appended to ORDER_COLUMNS and
# FILL_COLUMNS. These are the audit columns added by migrations
# 20260505_001_add_audit_columns_to_orders.sql and
# 20260505_002_add_audit_columns_to_fills.sql. Order MUST stay stable — the
# dual-write filter in recorder/writer.py strips this exact suffix when the
# destination table has not yet had the L7 migrations applied.
L7_AUDIT_COLUMNS: tuple[str, ...] = (
    "trace_id",
    "feature_snapshot_id",
    "risk_decision_id",
    "strategy_version",
    "config_hash",
    "git_sha",
    "data_session_id",
)

ORDER_COLUMNS = [
    "order_id",
    "client_order_id",
    "strategy_id",
    "symbol",
    "side",
    "price_scaled",
    "qty",
    "status",
    "ingest_ts",
    "latency_us",
    "instrument_type",
    "oc_type",
    *L7_AUDIT_COLUMNS,
]

FILL_COLUMNS = [
    "ts_exchange",
    "ts_local",
    "client_order_id",
    "broker_order_id",
    "fill_id",
    "strategy_id",
    "symbol",
    "side",
    "qty",
    "price_scaled",
    "fee_scaled",
    "tax_scaled",
    "decision_price",
    "arrival_price",
    "source",
    "instrument_type",
    "oc_type",
    *L7_AUDIT_COLUMNS,
]

PNL_SNAPSHOT_COLUMNS = [
    "snapshot_ts",
    "account_id",
    "strategy_id",
    "symbol",
    "net_qty",
    "avg_price_scaled",
    "realized_pnl_scaled",
    "fees_scaled",
    "total_pnl_scaled",
    "peak_equity_scaled",
    "drawdown_pct",
]

# L8 (loop_v1): canonical per-order explanation topic (opt-in).
# Aligned with ``hft.order_explanations`` (migration 20260505_003).
# Each value position MUST match _EXTRACTOR_COLUMNS["explanations"].
EXPLANATION_COLUMNS = [
    "trace_id",
    "client_order_id",
    "loop_id",
    "strategy_id",
    "strategy_version",
    "config_hash",
    "git_sha",
    "data_session_id",
    "symbol",
    "feature_snapshot",
    "strategy_decision",
    "risk_decision",
    "order",
    "fills",
    "cancels",
    "pnl_after",
    "lifecycle_status",
    "ts_emit",
]


# Slice C task 3: opt-in OrderIntent recorder topic (HFT_INTENT_RECORDER_ENABLED).
# Aligned with the ``hft.order_intents`` table created by migration
# ``20260504_001_create_order_intents.sql``. Each value position MUST match the
# column ordering registered in ``_EXTRACTOR_COLUMNS["intents"]``.
INTENT_COLUMNS = [
    "intent_id",
    "strategy_id",
    "symbol",
    "intent_type",
    "side",
    "price_scaled",
    "qty",
    "tif",
    "target_order_id",
    "timestamp_ns",
    "source_ts_ns",
    "decision_price",
    "price_type",
    "trace_id",
    "idempotency_key",
    "ttl_ns",
    "reason",
    "ingest_ts",
]


def _extract_market_data_values(row) -> list | None:
    """Fast extractor for market_data events — bypasses generic serialize()."""
    try:
        if isinstance(row, dict):
            get = row.get
            return [
                get("symbol"),
                get("exchange", get("exch", "TSE")),
                get("type", ""),
                get("exch_ts", get("ts")),
                get("ingest_ts", get("recv_ts")),
                get("price_scaled"),
                get("volume", get("total_volume", 0)),
                get("bids_price"),
                get("bids_vol"),
                get("asks_price"),
                get("asks_vol"),
                get("seq_no", get("seq", 0)),
                get("trade_direction", 0),
                # Multi-instrument fields (added 2026-03-30)
                get("instrument_type", ""),
                get("underlying", ""),
                int(get("strike_scaled", 0)),
                get("option_right", ""),
                _to_date(get("expiry", "1970-01-01")),
            ]
        return [
            getattr(row, "symbol", None),
            getattr(row, "exchange", None) or getattr(row, "exch", None) or "TSE",
            getattr(row, "type", None) or "",
            getattr(row, "exch_ts", None) or getattr(row, "ts", None),
            getattr(row, "ingest_ts", None) or getattr(row, "recv_ts", None),
            getattr(row, "price_scaled", None),
            getattr(row, "volume", None) or getattr(row, "total_volume", None) or 0,
            getattr(row, "bids_price", None),
            getattr(row, "bids_vol", None),
            getattr(row, "asks_price", None),
            getattr(row, "asks_vol", None),
            getattr(row, "seq_no", None) or getattr(row, "seq", None) or 0,
            getattr(row, "trade_direction", 0),
            # Multi-instrument fields (added 2026-03-30)
            getattr(row, "instrument_type", ""),
            getattr(row, "underlying", ""),
            int(getattr(row, "strike_scaled", 0)),
            getattr(row, "option_right", ""),
            _to_date(getattr(row, "expiry", "1970-01-01")),
        ]
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return None


def _extract_order_values(row) -> list | None:
    """Fast extractor for order events — aligned with mapper.py and CH hft.orders schema.

    L7: appends 7 audit columns (trace_id, feature_snapshot_id, risk_decision_id,
    strategy_version, config_hash, git_sha, data_session_id), defaulting to ''
    when the producer has not populated them. Defaults are safe because the L7
    ALTER migrations declare ``DEFAULT ''`` on each column.
    """
    try:
        if isinstance(row, dict):
            get = row.get
            return [
                get("order_id"),
                get("client_order_id", ""),
                get("strategy_id"),
                get("symbol"),
                get("side", get("action", "")),
                get("price_scaled"),
                get("qty", get("quantity", 0)),
                get("status", ""),
                get("ingest_ts", get("recv_ts")),
                get("latency_us", 0),
                get("instrument_type", ""),
                get("oc_type", ""),
                # L7 audit columns
                get("trace_id", ""),
                get("feature_snapshot_id", ""),
                get("risk_decision_id", ""),
                get("strategy_version", ""),
                get("config_hash", ""),
                get("git_sha", ""),
                get("data_session_id", ""),
            ]
        return [
            getattr(row, "order_id", None),
            getattr(row, "client_order_id", ""),
            getattr(row, "strategy_id", None),
            getattr(row, "symbol", None),
            getattr(row, "side", None) or getattr(row, "action", None) or "",
            getattr(row, "price_scaled", None),
            getattr(row, "qty", None) or getattr(row, "quantity", None) or 0,
            getattr(row, "status", None) or "",
            getattr(row, "ingest_ts", None) or getattr(row, "recv_ts", None),
            getattr(row, "latency_us", 0),
            getattr(row, "instrument_type", ""),
            getattr(row, "oc_type", ""),
            # L7 audit columns
            getattr(row, "trace_id", "") or "",
            getattr(row, "feature_snapshot_id", "") or "",
            getattr(row, "risk_decision_id", "") or "",
            getattr(row, "strategy_version", "") or "",
            getattr(row, "config_hash", "") or "",
            getattr(row, "git_sha", "") or "",
            getattr(row, "data_session_id", "") or "",
        ]
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return None


def _getattr_scaled(obj: object, field: str) -> int | None:
    """Return the plain field value from obj, falling back to <field>_scaled.

    FillEvent uses plain names (price, fee, tax); dict/legacy rows may use
    price_scaled, fee_scaled, tax_scaled.  Try plain name first so that live
    FillEvent objects are read correctly, then try the _scaled variant.
    """
    val = getattr(obj, field, None)
    if val is not None:
        return val
    return getattr(obj, f"{field}_scaled", None)


def _extract_fill_values(row) -> list | None:
    """Fast extractor for fill events — aligned with mapper.py and CH hft.fills schema.

    L7: appends 7 audit columns (trace_id, feature_snapshot_id, risk_decision_id,
    strategy_version, config_hash, git_sha, data_session_id), defaulting to ''
    when the producer has not populated them. ``trace_id`` on FillEvent is
    populated by L8's router lookup; until then this stays empty.
    """
    try:
        if isinstance(row, dict):
            get = row.get
            return [
                get("ts_exchange", get("match_ts", get("exch_ts", get("ts")))),
                get("ts_local", get("ingest_ts", get("recv_ts"))),
                get("client_order_id", ""),
                get("broker_order_id", get("order_id", "")),
                get("fill_id", get("trade_id", "")),
                get("strategy_id", ""),
                get("symbol"),
                get("side", get("action", "")),
                get("qty", get("quantity", 0)),
                get("price_scaled"),
                get("fee_scaled", 0),
                get("tax_scaled", 0),
                get("decision_price", 0),
                get("arrival_price", 0),
                get("source", ""),
                get("instrument_type", ""),
                get("oc_type", ""),
                # L7 audit columns
                get("trace_id", ""),
                get("feature_snapshot_id", ""),
                get("risk_decision_id", ""),
                get("strategy_version", ""),
                get("config_hash", ""),
                get("git_sha", ""),
                get("data_session_id", ""),
            ]
        return [
            getattr(row, "ts_exchange", None)
            or getattr(row, "match_ts", None)
            or getattr(row, "exch_ts", None)
            or getattr(row, "ts", None),
            getattr(row, "ts_local", None) or getattr(row, "ingest_ts", None) or getattr(row, "recv_ts", None),
            getattr(row, "client_order_id", ""),
            getattr(row, "broker_order_id", None) or getattr(row, "order_id", None) or "",
            getattr(row, "fill_id", None) or getattr(row, "trade_id", None) or "",
            getattr(row, "strategy_id", "") or "",
            getattr(row, "symbol", None),
            getattr(row, "side", None) or getattr(row, "action", None) or "",
            getattr(row, "qty", None) or getattr(row, "quantity", None) or 0,
            _getattr_scaled(row, "price"),
            _getattr_scaled(row, "fee"),
            _getattr_scaled(row, "tax"),
            getattr(row, "decision_price", 0),
            getattr(row, "arrival_price", 0),
            getattr(row, "source", ""),
            getattr(row, "instrument_type", ""),
            getattr(row, "oc_type", ""),
            # L7 audit columns
            getattr(row, "trace_id", "") or "",
            getattr(row, "feature_snapshot_id", "") or "",
            getattr(row, "risk_decision_id", "") or "",
            getattr(row, "strategy_version", "") or "",
            getattr(row, "config_hash", "") or "",
            getattr(row, "git_sha", "") or "",
            getattr(row, "data_session_id", "") or "",
        ]
    except Exception as _exc:  # noqa: BLE001
        return None


def _extract_pnl_snapshot_values(row) -> list | None:
    """Fast extractor for PnL snapshot events."""
    try:
        if isinstance(row, dict):
            get = row.get
            return [
                get("snapshot_ts"),
                get("account_id"),
                get("strategy_id"),
                get("symbol"),
                get("net_qty"),
                get("avg_price_scaled"),
                get("realized_pnl_scaled"),
                get("fees_scaled"),
                get("total_pnl_scaled"),
                get("peak_equity_scaled"),
                get("drawdown_pct"),
            ]
        return None
    except Exception:
        return None


# Positional layout of the typed-intent fast-path frame built by
# ``StrategyRunner._make_intent`` (``strategy/runner.py:891-910``) and decoded
# by ``gateway.channel.typed_frame_to_view``. Duplicated here because the
# recorder must not import the gateway; ``tests/unit/
# test_intent_recorder_typed_tuple.py`` fails if the two ever drift apart.
_TYPED_FRAME_TAG = "typed_intent_v1"
_TYPED_FRAME_MIN_LEN = 17  # legacy frames stop at decision_price (index 16)


def _enum_name(enum_cls, value) -> str:
    """Render a fast-path enum int as the ``String`` column ClickHouse expects."""
    try:
        return enum_cls(int(value)).name
    except (ValueError, TypeError):
        return str(value)


def _extract_typed_intent_values(frame: tuple, ingest_ts: int) -> list | None:
    """Extract recorder values from a typed-intent tuple.

    The fast path (``HFT_TYPED_INTENT_CHANNEL``, default on) carries intents as
    tuples, not ``OrderIntent`` objects, and ``getattr`` on a tuple silently
    yields the default for every field — the row would be written with
    intent_id 0, empty strategy_id/symbol/side and price 0.
    ``contracts/strategy.py:132-135`` warns about precisely this pattern.
    """
    if len(frame) < _TYPED_FRAME_MIN_LEN:
        return None
    from hft_platform.contracts.strategy import TIF, IntentType, Side  # noqa: PLC0415 — keeps import-time cheap

    try:
        return [
            int(frame[1]),
            str(frame[2]),
            str(frame[3]),
            _enum_name(IntentType, frame[4]),
            _enum_name(Side, frame[5]),
            int(frame[6]),  # scaled int x10000
            int(frame[7]),
            _enum_name(TIF, frame[8]),
            str(frame[9] or ""),
            int(frame[10]),
            int(frame[11]),
            int(frame[16]),  # decision_price
            str(frame[17]) if len(frame) > 17 and frame[17] else "LMT",
            str(frame[13] or ""),
            str(frame[14] or ""),
            int(frame[15]),
            str(frame[12] or ""),
            int(ingest_ts),
        ]
    except (TypeError, ValueError, IndexError) as exc:
        logger.debug("typed_intent_extract_failed", error=str(exc))
        return None


def _extract_intent_values(row) -> list | None:
    """Slice C task 3 — extractor for the opt-in ``intents`` topic.

    Accepts the envelope format produced by ``StrategyRunner`` after a
    successful risk submit: ``{"intent": OrderIntent | typed frame,
    "ingest_ts": int_ns}``.

    Returns a list of values ordered identically to ``INTENT_COLUMNS`` so the
    ``Batcher`` columnar buffer can pack rows without further reflection. Enum
    fields (``intent_type``, ``side``, ``tif``) are emitted as their ``.name``
    string for ClickHouse ``String`` columns. ``target_order_id`` of ``None``
    is normalized to the empty string. A row that cannot be extracted is
    dropped rather than written short — the buffer is columnar, so a
    wrong-length row misaligns every column in the batch, not just its own.
    """
    if row is None:
        return None
    intent = row.get("intent") if isinstance(row, dict) else row
    if intent is None:
        return None
    if isinstance(intent, tuple):
        if not intent or intent[0] != _TYPED_FRAME_TAG:
            return None
        return _extract_typed_intent_values(intent, int(row.get("ingest_ts", 0)) if isinstance(row, dict) else 0)
    try:
        return [
            int(getattr(intent, "intent_id", 0)),
            str(getattr(intent, "strategy_id", "")),
            str(getattr(intent, "symbol", "")),
            getattr(getattr(intent, "intent_type", None), "name", str(getattr(intent, "intent_type", ""))),
            getattr(getattr(intent, "side", None), "name", str(getattr(intent, "side", ""))),
            int(getattr(intent, "price", 0)),  # scaled int x10000
            int(getattr(intent, "qty", 0)),
            getattr(getattr(intent, "tif", None), "name", str(getattr(intent, "tif", ""))),
            str(getattr(intent, "target_order_id", "") or ""),
            int(getattr(intent, "timestamp_ns", 0)),
            int(getattr(intent, "source_ts_ns", 0)),
            int(getattr(intent, "decision_price", 0)),
            str(getattr(intent, "price_type", "LMT") or "LMT"),
            str(getattr(intent, "trace_id", "") or ""),
            str(getattr(intent, "idempotency_key", "") or ""),
            int(getattr(intent, "ttl_ns", 0)),
            str(getattr(intent, "reason", "") or ""),
            int(row.get("ingest_ts", 0) if isinstance(row, dict) else 0),
        ]
    except Exception as exc:  # noqa: BLE001
        logger.debug("operation_fallback", error=str(exc))
        return None


def _extract_explanation_values(row) -> list | None:
    """L8 — extractor for the opt-in ``explanations`` topic.

    Accepts an ``OrderExplanation`` instance (from
    ``hft_platform.order.explanation``) or an equivalent dict.

    Returns a list of values ordered identically to ``EXPLANATION_COLUMNS``
    so the ``Batcher`` columnar buffer can pack rows without reflection.
    Dict / list payload fields are JSON-serialized to match the
    ``String CODEC(ZSTD)`` column type in ``hft.order_explanations``.
    """
    if row is None:
        return None

    def _enc(v: object) -> str:
        if v is None:
            return ""
        if isinstance(v, (str, bytes)):
            return v if isinstance(v, str) else v.decode("utf-8", errors="replace")
        try:
            return jsonfast.dumps_str(v)
        except Exception:  # noqa: BLE001
            return str(v)

    try:
        if isinstance(row, dict):
            get = row.get
            return [
                str(get("trace_id", "") or ""),
                str(get("client_order_id", "") or ""),
                str(get("loop_id", "") or ""),
                str(get("strategy_id", "") or ""),
                str(get("strategy_version", "") or ""),
                str(get("config_hash", "") or ""),
                str(get("git_sha", "") or ""),
                str(get("data_session_id", "") or ""),
                str(get("symbol", "") or ""),
                _enc(get("feature_snapshot")),
                _enc(get("strategy_decision")),
                _enc(get("risk_decision")),
                _enc(get("order")),
                _enc(get("fills")),
                _enc(get("cancels")),
                _enc(get("pnl_after")),
                str(get("lifecycle_status", "") or ""),
                int(get("ts_emit", 0) or 0),
            ]
        return [
            str(getattr(row, "trace_id", "") or ""),
            str(getattr(row, "client_order_id", "") or ""),
            str(getattr(row, "loop_id", "") or ""),
            str(getattr(row, "strategy_id", "") or ""),
            str(getattr(row, "strategy_version", "") or ""),
            str(getattr(row, "config_hash", "") or ""),
            str(getattr(row, "git_sha", "") or ""),
            str(getattr(row, "data_session_id", "") or ""),
            str(getattr(row, "symbol", "") or ""),
            _enc(getattr(row, "feature_snapshot", None)),
            _enc(getattr(row, "strategy_decision", None)),
            _enc(getattr(row, "risk_decision", None)),
            _enc(getattr(row, "order", None)),
            _enc(getattr(row, "fills", None)),
            _enc(getattr(row, "cancels", None)),
            _enc(getattr(row, "pnl_after", None)),
            str(getattr(row, "lifecycle_status", "") or ""),
            int(getattr(row, "ts_emit", 0) or 0),
        ]
    except Exception as exc:  # noqa: BLE001
        logger.debug("operation_fallback", error=str(exc))
        return None


def _values_to_dict(columns: list[str], values: list | None):
    if values is None:
        return None
    return dict(zip(columns, values))


def _extract_market_data(row) -> dict | None:
    """Compatibility extractor returning dict for tests/tools."""
    return _values_to_dict(MARKET_DATA_COLUMNS, _extract_market_data_values(row))


def _extract_order(row) -> dict | None:
    """Compatibility extractor returning dict for tests/tools."""
    return _values_to_dict(ORDER_COLUMNS, _extract_order_values(row))


def _extract_fill(row) -> dict | None:
    """Compatibility extractor returning dict for tests/tools."""
    return _values_to_dict(FILL_COLUMNS, _extract_fill_values(row))


# Map of topic -> preordered-values extractor function (CC-5)
_EXTRACTORS = {
    "market_data": _extract_market_data_values,
    "orders": _extract_order_values,
    "fills": _extract_fill_values,
    "pnl_snapshots": _extract_pnl_snapshot_values,
    # Slice C task 3: opt-in intents topic, gated below in RecorderService.__init__
    "intents": _extract_intent_values,
    # L8: opt-in explanations topic, gated below in RecorderService.__init__
    "explanations": _extract_explanation_values,
}

_EXTRACTOR_COLUMNS = {
    "market_data": MARKET_DATA_COLUMNS,
    "orders": ORDER_COLUMNS,
    "fills": FILL_COLUMNS,
    "pnl_snapshots": PNL_SNAPSHOT_COLUMNS,
    "intents": INTENT_COLUMNS,
    "explanations": EXPLANATION_COLUMNS,
}


def _sweep_wal_orphan_tmpfiles(wal_dir: str, max_age_s: float = 300.0) -> int:
    """M2 (2026-04-25): one-shot bootstrap-time orphan tmpfile cleanup.

    Scans ``wal_dir`` for files matching ``tmp*.tmp`` (the
    ``tempfile.mkstemp(suffix='.tmp')`` default pattern) older than
    ``max_age_s`` seconds and unlinks them. Returns the number of files
    removed. Bumps ``wal_orphan_tmp_cleaned_total{location="bootstrap_sweep"}``
    once per file so operators can correlate disk-pressure alerts with
    historical orphan accumulation.

    The age guard exists because a peer process (e.g. the WAL loader) may
    legitimately have an in-flight tmp file at this moment — we only touch
    files that were definitely orphaned by a prior crash.
    """
    import glob
    import time

    if not os.path.isdir(wal_dir):
        return 0

    pattern = os.path.join(wal_dir, "tmp*.tmp")
    now = time.time()
    cleaned = 0
    for path in glob.glob(pattern):
        try:
            st = os.stat(path)
        except OSError:
            continue
        age_s = now - st.st_mtime
        if age_s < max_age_s:
            continue
        try:
            os.unlink(path)
            cleaned += 1
            logger.warning(
                "wal_orphan_tmp_cleaned",
                path=path,
                age_s=round(age_s, 1),
                size_bytes=st.st_size,
            )
            try:
                from hft_platform.observability.metrics import MetricsRegistry

                m = MetricsRegistry.get()
                if m is not None:
                    m.wal_orphan_tmp_cleaned_total.labels(location="bootstrap_sweep").inc()
            except Exception as _exc:  # noqa: BLE001
                pass
        except OSError as exc:
            logger.warning("wal_orphan_tmp_unlink_failed", path=path, error=str(exc))
    if cleaned:
        logger.info("wal_orphan_tmp_sweep_complete", cleaned_count=cleaned, wal_dir=wal_dir)
    return cleaned


class RecorderService:
    _wal_retry_unhealthy = False

    def __init__(self, queue: asyncio.Queue, _clickhouse_client=None):
        self.queue = queue
        self.running = False
        # H10: single-path shutdown guard. Set once run()'s finally has
        # drained+flushed so the synchronous fallback (_sync_drain_recorder)
        # does not race on the same writer/batchers.
        self._shutdown_drained = False
        # Health attributes for health endpoint probes
        self.healthy: bool = True
        self.last_write_ok: int = 0  # nanosecond timestamp of last successful write
        self._direct_wal_failure = False

        # CE3-01: Recorder mode
        self._mode = get_recorder_mode()
        self._wal_first_writer = None  # set in run() when mode=wal_first

        # EC-5: Health tracker
        self.health_tracker = PipelineHealthTracker()

        # EC-1: Global memory guard
        self.memory_guard = GlobalMemoryGuard.get()
        self.memory_guard.set_health_tracker(self.health_tracker)

        # Init Writer
        self.writer = DataWriter()
        self.writer.set_health_tracker(self.health_tracker)

        # CC-5: Schema extractors enabled flag
        extract_enabled = os.getenv("HFT_BATCHER_SCHEMA_EXTRACT", "1").lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

        self.batchers = {
            "market_data": Batcher(
                "hft.market_data",
                writer=self.writer,
                extractor=_EXTRACTORS.get("market_data") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("market_data") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "orders": Batcher(
                "hft.orders",
                writer=self.writer,
                extractor=_EXTRACTORS.get("orders") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("orders") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "risk_log": Batcher(
                "hft.logs",
                writer=self.writer,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "fills": Batcher(
                "hft.fills",
                writer=self.writer,
                extractor=_EXTRACTORS.get("fills") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("fills") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "backtest_runs": Batcher(
                "hft.backtest_runs",
                writer=self.writer,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "latency_spans": Batcher(
                "hft.latency_spans",
                writer=self.writer,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
            "pnl_snapshots": Batcher(
                "hft.pnl_snapshots",
                writer=self.writer,
                extractor=_EXTRACTORS.get("pnl_snapshots") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("pnl_snapshots") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            ),
        }

        # Slice C task 3: opt-in OrderIntent recorder topic. Default disabled
        # so the existing 7-batcher layout is preserved unless an operator
        # explicitly turns the producer on.
        intent_enabled = os.getenv("HFT_INTENT_RECORDER_ENABLED", "0").lower() in {"1", "true", "yes", "on"}
        if intent_enabled:
            self.batchers["intents"] = Batcher(
                "hft.order_intents",
                writer=self.writer,
                extractor=_EXTRACTORS.get("intents") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("intents") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            )

        # L8 (loop_v1): opt-in canonical-explanation recorder topic. Default
        # disabled; auto-enabled when ``HFT_LOOP_ID`` is set (loop runs always
        # produce explanations) or when the operator opts in via
        # ``HFT_EXPLANATION_RECORDER_ENABLED=1``. Stays out of the existing
        # 7-batcher layout otherwise.
        explanation_explicit = os.getenv("HFT_EXPLANATION_RECORDER_ENABLED", "0").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        explanation_auto = bool(os.getenv("HFT_LOOP_ID", "").strip())
        if explanation_explicit or explanation_auto:
            self.batchers["explanations"] = Batcher(
                "hft.order_explanations",
                writer=self.writer,
                extractor=_EXTRACTORS.get("explanations") if extract_enabled else None,
                extractor_columns=_EXTRACTOR_COLUMNS.get("explanations") if extract_enabled else None,
                memory_guard=self.memory_guard,
                health_tracker=self.health_tracker,
            )

        # Register all batchers with memory guard
        for batcher in self.batchers.values():
            self.memory_guard.register(batcher)

        # Counter for events routed to an unknown topic (P-03)
        self._unknown_topic_drops: int = 0
        # Counter for unexpected processing errors in the main loop
        self._process_errors: int = 0

    async def recover_wal(self):
        """Replay any unprocesed WAL files to ClickHouse on startup."""
        import os
        import warnings

        ch_enabled = str(os.getenv("HFT_CLICKHOUSE_ENABLED", "")).lower() in ("1", "true", "yes", "on")
        _disable_ch = os.getenv("HFT_DISABLE_CLICKHOUSE")
        if _disable_ch:
            warnings.warn(
                "HFT_DISABLE_CLICKHOUSE is deprecated, use HFT_CLICKHOUSE_ENABLED=0 instead",
                DeprecationWarning,
                stacklevel=2,
            )
            logger.warning("Deprecated env var HFT_DISABLE_CLICKHOUSE used; migrate to HFT_CLICKHOUSE_ENABLED=0")
        if self._mode == RecorderMode.WAL_FIRST or _disable_ch or not ch_enabled:
            logger.info("Skipping WAL Recovery (ClickHouse disabled or wal_first mode)", mode=self._mode.value)
            return

        try:
            from hft_platform.recorder.loader import WALLoaderService

            # We use default config for now, assuming env vars set
            loader = WALLoaderService()
            # ``self.metrics`` is only assigned by ``_init_run_common``, which
            # runs from ``run``/``run_async`` -- neither of which this recovery
            # path calls. Left unset, every ``if svc.metrics:`` guard inside the
            # loader is dead, so a boot-time replay that dead-letters rows does
            # so without touching dlq_size_total. The engine registry is scraped,
            # so wiring it here makes the recovery pass observable.
            try:
                from hft_platform.observability.metrics import MetricsRegistry

                loader.metrics = MetricsRegistry.get()
            except Exception as exc:  # noqa: BLE001
                logger.warning("wal_recovery_metrics_unavailable", error=str(exc))
            await asyncio.to_thread(loader.connect)
            if loader.ch_client:
                logger.info("Starting WAL Recovery...")
                # Run in thread to avoid blocking loop if heavy
                await asyncio.to_thread(loader.process_files)
                logger.info("WAL Recovery Complete")
            else:
                logger.warning("Skipping WAL Recovery (No ClickHouse Connection)")
        except Exception as e:
            logger.error("WAL Recovery Failed", error=str(e))

    async def run(self):
        self.running = True
        logger.info("Recorder started", mode=self._mode.value)

        # M2 (2026-04-25): one-shot orphan tmpfile sweep at recorder bootstrap.
        # Production evidence: 8 ``tmp*.tmp`` files aged 5–13 days in
        # ``/app/.wal/``, indicating prior runs crashed between mkstemp and
        # rename. The per-call ``finally:`` cleanup added in this commit
        # prevents NEW orphans, but legacy orphans persist on disk. This
        # sweep removes any tmp*.tmp older than 5 minutes (so we don't
        # disturb in-flight writes from any peer process).
        try:
            _sweep_wal_orphan_tmpfiles(os.getenv("HFT_WAL_DIR", ".wal"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("wal_orphan_tmp_sweep_failed", error=str(exc))

        # CE3-01: set wal_mode metric
        try:
            from hft_platform.observability.metrics import MetricsRegistry

            _reg = MetricsRegistry.get()
            _reg.wal_mode.set(1 if self._mode == RecorderMode.WAL_FIRST else 0)
            # R2 (2026-04-24): in wal_first mode the engine does NOT open a
            # direct ClickHouse connection — DataWriter.connect_async() is
            # gated below by `self._mode != RecorderMode.WAL_FIRST`, so the
            # gauge that DataWriter normally owns stays at its default 0 and
            # permanently triggers ClickHouseConnectionDown. Mark healthy here
            # since WAL-loader is the component responsible for CH ingestion
            # in this mode. In direct-CH mode we leave the gauge alone and
            # let DataWriter.connect_async() report actual connect health.
            if self._mode == RecorderMode.WAL_FIRST:
                _reg.clickhouse_connection_health.set(1)
        except Exception as exc:
            logger.debug("operation_failed", error=str(exc))

        # CE3-02: init WAL-first writer when in wal_first mode
        if self._mode == RecorderMode.WAL_FIRST:
            from hft_platform.recorder.disk_monitor import DiskPressureMonitor
            from hft_platform.recorder.wal import WALBatchWriter
            from hft_platform.recorder.wal_first import WALFirstWriter

            _wal_dir = os.getenv("HFT_WAL_DIR", ".wal")
            _disk_monitor = DiskPressureMonitor(wal_dir=_wal_dir)
            _disk_monitor.start()
            _batch_writer = WALBatchWriter(wal_dir=_wal_dir)
            _batch_writer._timer_failure_callback = lambda: self._record_shutdown_wal_failure(retained=True)
            _loop = asyncio.get_running_loop()
            _batch_writer._timer_success_callback = lambda ts: _loop.call_soon_threadsafe(
                self._record_wal_timer_success, ts
            )
            self._wal_first_writer = WALFirstWriter(_batch_writer, _disk_monitor)

        if self._mode != RecorderMode.WAL_FIRST:
            loop = asyncio.get_running_loop()
            self.writer._wal_failure_callback = self._record_direct_wal_failure
            self.writer._wal_success_callback = lambda ts: loop.call_soon_threadsafe(
                self._record_direct_wal_success, ts
            )
            await self.writer.connect_async()

        # Attempt recovery
        await self.recover_wal()

        # Start flush ticker
        flush_task = asyncio.create_task(self._flush_loop())

        try:
            while self.running:
                item = await self.queue.get()
                topic: object = None
                try:
                    topic = item.get("topic") if isinstance(item, dict) else None
                    data = item.get("data") if isinstance(item, dict) else None

                    if topic is None:
                        logger.warning(
                            "recorder_invalid_item",
                            item_type=type(item).__name__,
                        )
                        continue

                    # CE3-02: route to WAL-first writer or batcher depending on mode
                    if self._mode == RecorderMode.WAL_FIRST and self._wal_first_writer is not None:
                        if isinstance(data, dict):
                            rows = [data]
                        elif isinstance(data, list):
                            rows = data
                        else:
                            rows = [data]
                        ok = await self._wal_first_writer.write(topic, rows)
                        from hft_platform.recorder.wal import WAL_BUFFERED, WAL_RETAINED

                        if ok is WAL_RETAINED:
                            self._record_shutdown_wal_failure(retained=True)
                        elif ok is WAL_BUFFERED:
                            pass
                        elif ok:
                            self.last_write_ok = timebase.now_ns()
                            self._restore_health_after_wal_retry()
                        else:
                            self.healthy = False
                            self._wal_retry_unhealthy = False
                            self.health_tracker.record_event("data_loss")
                            try:
                                from hft_platform.observability.metrics import MetricsRegistry

                                MetricsRegistry.get().recorder_failures_total.inc()
                            except Exception as exc:
                                logger.debug("operation_failed", error=str(exc))
                    elif topic in self.batchers:
                        await self.batchers[topic].add(data)
                        wal_batch = getattr(self.writer, "_wal_batch_writer", None)
                        pending = getattr(wal_batch, "_buffer_rows", 0)
                        inflight = getattr(wal_batch, "_inflight_rows", 0)
                        wal_pending = (isinstance(pending, int) and pending > 0) or (
                            isinstance(inflight, int) and inflight > 0
                        )
                        if not self._direct_wal_failure and not wal_pending:
                            self.last_write_ok = timebase.now_ns()
                    else:
                        self._unknown_topic_drops += 1
                        try:
                            MetricsRegistry.get().recorder_exec_drops_total.labels(topic="unknown").inc()
                        except Exception:  # noqa: BLE001
                            pass
                        logger.warning(
                            "recorder_unknown_topic_dropped",
                            topic=topic,
                            total_drops=self._unknown_topic_drops,
                        )

                except asyncio.CancelledError:
                    raise  # Must propagate for shutdown
                except Exception as exc:
                    self._process_errors += 1
                    self.healthy = False
                    self._wal_retry_unhealthy = False
                    try:
                        from hft_platform.observability.metrics import MetricsRegistry

                        m = MetricsRegistry.get()
                        if m and hasattr(m, "recorder_process_errors_total"):
                            m.recorder_process_errors_total.inc()
                    except Exception:
                        pass
                    logger.error(
                        "recorder_process_error",
                        topic=topic,
                        error=str(exc),
                        error_type=type(exc).__name__,
                        total_errors=self._process_errors,
                    )
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            pass
        finally:
            self.running = False
            flush_task.cancel()
            # Drain remaining queue items before flushing batchers
            await self._drain_queue_into_batchers()
            _shutdown_timeout_s = float(os.getenv("HFT_RECORDER_SHUTDOWN_TIMEOUT_S", "60"))
            try:
                await asyncio.wait_for(self._shutdown_flush(), timeout=_shutdown_timeout_s)
            except asyncio.TimeoutError:
                logger.error(
                    "recorder_shutdown_flush_timeout",
                    timeout_s=_shutdown_timeout_s,
                    batchers=len(self.batchers),
                )
            except asyncio.CancelledError:
                logger.warning("recorder_shutdown_flush_cancelled")
            # H10: mark single-path shutdown complete so the sync fallback
            # (_sync_drain_recorder) skips re-entry on the same writer.
            self._shutdown_drained = True
            logger.info("Recorder stopped")

    async def _drain_queue_into_batchers(self) -> int:
        """Drain remaining queue items into batchers/WAL.  Returns count drained.

        Safe to call from any event loop — uses only get_nowait() for the queue
        and async batcher.add() / WAL writer for processing.
        """
        drained = 0
        while not self.queue.empty():
            try:
                item = self.queue.get_nowait()
                try:
                    topic = item.get("topic") if isinstance(item, dict) else None
                    data = item.get("data") if isinstance(item, dict) else None
                    if topic is None:
                        self.queue.task_done()
                        continue
                    if self._mode == RecorderMode.WAL_FIRST and self._wal_first_writer is not None:
                        rows = [data] if not isinstance(data, list) else data
                        from hft_platform.recorder.wal import WAL_RETAINED

                        result = await self._wal_first_writer.write(topic, rows)
                        if result is WAL_RETAINED:
                            drained += 1
                            self._record_shutdown_wal_failure(retained=True)
                        elif result:
                            drained += 1
                        else:
                            self._record_shutdown_wal_failure()
                            logger.error("recorder_shutdown_wal_write_failed", topic=topic)
                    elif topic in self.batchers:
                        await self.batchers[topic].add(data)
                        drained += 1
                except Exception as exc:  # noqa: BLE001
                    if self._mode == RecorderMode.WAL_FIRST and self._wal_first_writer is not None:
                        self._record_shutdown_wal_failure()
                    logger.error(
                        "recorder_shutdown_drain_item_error",
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                self.queue.task_done()
            except asyncio.QueueEmpty:
                break
        if drained:
            logger.info("recorder_shutdown_drained", items=drained)
        return drained

    def _mark_wal_retry_unhealthy(self) -> None:
        if self.healthy:
            self._wal_retry_unhealthy = True
        self.healthy = False

    def _restore_health_after_wal_retry(self) -> None:
        """Healthy again once the retried rows are on disk, unless something else failed too."""
        if self._wal_retry_unhealthy:
            self._wal_retry_unhealthy = False
            self.healthy = True

    def _record_shutdown_wal_failure(self, *, retained: bool = False) -> None:
        if retained:
            self._mark_wal_retry_unhealthy()
        else:
            self.healthy = False
            self._wal_retry_unhealthy = False
        self.health_tracker.record_event("wal_failure" if retained else "data_loss")
        try:
            from hft_platform.observability.metrics import MetricsRegistry

            MetricsRegistry.get().recorder_failures_total.inc()
        except Exception as exc:
            logger.debug("operation_failed", error=str(exc))

    def _record_direct_wal_failure(self) -> None:
        self._mark_wal_retry_unhealthy()
        self._direct_wal_failure = True

    def _record_direct_wal_success(self, written_at: int) -> None:
        batch = self.writer._wal_batch_writer
        if batch is not None and not batch._admission_stopped:
            self._direct_wal_failure = False
            self.last_write_ok = max(self.last_write_ok, written_at)
            self._restore_health_after_wal_retry()

    def _record_wal_timer_success(self, written_at: int) -> None:
        batch = self._wal_first_writer._wal
        if not batch._admission_stopped:
            self.last_write_ok = max(self.last_write_ok, written_at)
            self._restore_health_after_wal_retry()

    async def _shutdown_flush(self) -> None:
        """Flush all batchers and shut down writer. Called during graceful shutdown.

        P1 fix: each batcher gets its own bounded timeout
        (``HFT_RECORDER_BATCHER_FLUSH_TIMEOUT_S``, default 10s) instead of
        relying solely on the caller's 60s outer wait_for. A stuck batcher
        lock / slow CH insert now only delays ITS topic, not the whole
        shutdown. Timed-out batchers are logged as ``skipped`` and the loop
        continues so remaining batchers (esp. ``fills`` / ``orders``, the
        financial-integrity tables) still flush.
        """
        flushed: list[str] = []
        skipped: list[str] = []
        timed_out: list[str] = []
        all_topics = list(self.batchers.keys())
        per_batcher_timeout_s = float(os.getenv("HFT_RECORDER_BATCHER_FLUSH_TIMEOUT_S", "10"))

        try:
            for topic, batcher in self.batchers.items():
                try:
                    await asyncio.wait_for(batcher.force_flush(), timeout=per_batcher_timeout_s)
                    flushed.append(topic)
                except asyncio.TimeoutError:
                    timed_out.append(topic)
                    logger.error(
                        "recorder_batcher_flush_timeout",
                        topic=topic,
                        timeout_s=per_batcher_timeout_s,
                        msg="Individual batcher flush timed out; continuing with remaining batchers",
                    )
                except asyncio.CancelledError:
                    skipped.extend(t for t in all_topics if t not in flushed and t not in timed_out and t != topic)
                    skipped.append(topic)
                    raise  # Re-raise to exit the loop
                except Exception as exc:
                    logger.warning("recorder_batcher_flush_error", topic=topic, error=str(exc))
                    flushed.append(topic)  # Attempted, move on
            if timed_out:
                logger.error(
                    "recorder_shutdown_batchers_timed_out",
                    flushed=flushed,
                    timed_out=timed_out,
                    per_batcher_timeout_s=per_batcher_timeout_s,
                )
        except asyncio.CancelledError:
            if skipped:
                logger.error(
                    "recorder_shutdown_batchers_skipped",
                    flushed=flushed,
                    skipped=skipped,
                    timed_out=timed_out,
                    msg="Shutdown timeout — some batchers were not flushed",
                )
            raise  # Must re-raise for wait_for to handle

        # Flush WAL-first writer before shutting down the main writer,
        # otherwise buffered WAL data is silently lost (INFRA-005).
        _wfw = getattr(self, "_wal_first_writer", None)
        if _wfw is not None:
            try:
                wal_flushed = await _wfw.flush()
            except Exception as exc:
                self._record_shutdown_wal_failure()
                logger.warning("wal_first_writer_flush_error_shutdown", error=str(exc))
            else:
                if wal_flushed is False:
                    pending = getattr(getattr(_wfw, "_wal", None), "_buffer_rows", 0)
                    self._record_shutdown_wal_failure(retained=isinstance(pending, int) and pending > 0)
                    logger.error("wal_first_writer_flush_failed_shutdown")
                else:
                    logger.info("WAL-first writer flushed during shutdown")

        try:
            await self.writer.shutdown()
        except Exception as exc:
            logger.warning("recorder_writer_shutdown_error", error=str(exc))

    async def _flush_loop(self):
        while self.running:
            await asyncio.sleep(0.1)  # Check every 100ms
            for b in self.batchers.values():
                await b.check_flush()

    def get_health(self) -> dict:
        """Return pipeline health status (EC-5)."""
        return self.health_tracker.get_health()
