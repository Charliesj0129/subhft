#!/usr/bin/env python3
import os
import re
import time
from typing import Dict, Iterable, List, Tuple

import clickhouse_connect
import requests
from structlog import get_logger

logger = get_logger("monitor.runtime")


def _is_trading_hours_now(product_type: str = "future") -> bool:
    """Return True if current time is within TAIFEX trading hours.

    Falls back to the weekly day and night sessions (Asia/Taipei) when market_calendar is unavailable.
    """
    try:
        import datetime as _dt

        from hft_platform.core.market_calendar import get_calendar

        cal = get_calendar()
        now = _dt.datetime.now(cal._tz)
        return cal.is_trading_hours(now, product_type=product_type)
    except Exception:
        import datetime as _dt

        tz = _dt.timezone(_dt.timedelta(hours=8))
        now = _dt.datetime.now(tz)
        minute = now.hour * 60 + now.minute
        if minute < 5 * 60:
            return 1 <= now.weekday() <= 5
        return now.weekday() < 5 and ((8 * 60 + 45) <= minute <= (13 * 60 + 45) or minute >= 15 * 60)

_FEED_GAP_EXCLUDE_PREFIXES = (
    "TXO",
    "TEO",
    "TFO",
    "XIO",
    "GTO",
    "TGO",
    "G2O",
    "T4O",
    "T5O",
    "T5F",
    "UDF",
    "GTF",
    "BTF",
    "RHF",
    "SPF",
    "UNF",
    "E4F",
    "NYF",
    "EXF",
    "ZEF",
)


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _parse_metrics(text: str) -> Dict[str, List[Tuple[Dict[str, str], float]]]:
    metrics: Dict[str, List[Tuple[Dict[str, str], float]]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or " " not in line:
            continue
        name_labels, value = line.split(" ", 1)
        try:
            val = float(value.strip())
        except Exception:
            continue
        if "{" in name_labels:
            name, labels_str = name_labels.split("{", 1)
            labels_str = labels_str.rstrip("}")
            labels: Dict[str, str] = {}
            if labels_str:
                for part in labels_str.split(","):
                    if "=" not in part:
                        continue
                    k, v = part.split("=", 1)
                    labels[k] = v.strip('"')
            metrics.setdefault(name, []).append((labels, val))
        else:
            metrics.setdefault(name_labels, []).append(({}, val))
    return metrics


def _csv_env(name: str) -> set[str]:
    raw = os.getenv(name, "")
    return {part.strip() for part in raw.split(",") if part.strip()}


_TAIFEX_OPTION_CODE = re.compile(r"[A-Z0-9]{3}\d{4,6}[A-Z]\d")


def _is_core_futures_symbol(symbol: str) -> bool:
    if not symbol or not symbol[0].isalpha() or _TAIFEX_OPTION_CODE.fullmatch(symbol):
        return False
    return not any(symbol.startswith(prefix) for prefix in _FEED_GAP_EXCLUDE_PREFIXES)


def _filtered_feed_gap_values(
    samples: Iterable[Tuple[Dict[str, str], float]],
    allowlist: set[str] | None = None,
) -> list[float]:
    values: list[float] = []
    for labels, value in samples:
        symbol = labels.get("symbol", "")
        if allowlist:
            if symbol in allowlist:
                values.append(value)
            continue
        if _is_core_futures_symbol(symbol):
            values.append(value)
    return values


STORMGUARD_REPEAT_S = 900.0


def _post_webhook(url: str, payload: Dict[str, object]) -> None:
    try:
        requests.post(url, json=payload, timeout=5)
    except Exception as exc:
        logger.warning("Alert webhook failed", error=str(exc))


def _query_scalar(client: clickhouse_connect.driver.Client, sql: str, parameters: Dict[str, object] | None = None):
    result = client.query(sql, parameters=parameters)
    if not result.result_rows:
        return None
    return result.result_rows[0][0]


def main() -> None:  # noqa: C901
    """Check the metrics and ClickHouse every interval.

    A missing StormGuard state is an alert once, not each round: it is first exported on the first transition after a
    start. The rounds after it name it in the log and never say OK.

    STORM and HALT are an alert when the level changes and every STORMGUARD_REPEAT_S while it lasts. The rounds
    between say nothing about it, nor OK: one latched HALT used to be 2,914 of a day's 2,988 error lines.
    """
    interval_s = _float_env("HFT_MONITOR_INTERVAL_S", 10.0)
    metrics_url = os.getenv("HFT_MONITOR_METRICS_URL", "http://localhost:9090/metrics")
    clickhouse_host = os.getenv("HFT_CLICKHOUSE_HOST") or os.getenv("CLICKHOUSE_HOST") or "clickhouse"
    clickhouse_port = _int_env("HFT_CLICKHOUSE_PORT", 8123)
    clickhouse_user = os.getenv("HFT_CLICKHOUSE_USER") or os.getenv("CLICKHOUSE_USER") or "default"
    clickhouse_password = os.getenv("HFT_CLICKHOUSE_PASSWORD") or os.getenv("CLICKHOUSE_PASSWORD")
    future_tol_s = _float_env("HFT_MONITOR_FUTURE_TOLERANCE_S", 60.0)
    feed_gap_warn_s = _float_env("HFT_MONITOR_FEED_GAP_WARN_S", 5.0)
    wal_rate_warn = _float_env("HFT_MONITOR_WAL_RATE_WARN", 1.0)
    ingest_rate_min = _float_env("HFT_MONITOR_INGEST_RATE_MIN", 1.0)
    max_ingest_lag_s = _float_env("HFT_MONITOR_MAX_INGEST_LAG_S", 5.0)
    feed_gap_allowlist = _csv_env("HFT_MONITOR_FEED_GAP_SYMBOLS") or _csv_env("HFT_SYMBOLS") or None
    webhook_url = os.getenv("HFT_MONITOR_ALERT_WEBHOOK", "")
    run_once = os.getenv("HFT_MONITOR_ONCE", "0") in {"1", "true", "yes"}
    skip_off_hours = os.getenv("HFT_MONITOR_SKIP_OFF_HOURS", "1") in {"1", "true", "yes"}
    off_hours_product = os.getenv("HFT_MONITOR_PRODUCT_TYPE", "future")
    off_hours_log_interval_s = _float_env("HFT_MONITOR_OFF_HOURS_LOG_INTERVAL_S", 300.0)
    last_off_hours_log_ts = 0.0
    # Alert types suppressed when outside trading hours (liquidity/ingestion noise).
    # Connectivity / crash alerts (metrics_fetch, clickhouse, future_rows, wal_fallback)
    # remain active 24/7.
    off_hours_suppressed_types = {"feed_gap", "ingest_rate", "ingest_lag"}

    ch_client = clickhouse_connect.get_client(
        host=clickhouse_host,
        port=clickhouse_port,
        username=clickhouse_user,
        password=clickhouse_password,
    )
    storm_missing = False
    storm_told, storm_told_ts = 0.0, 0.0
    last_wal_total: float | None = None
    last_ts = time.time()

    while True:
        now = time.time()
        alerts: List[Dict[str, object]] = []

        # --- Prometheus metrics ---
        try:
            resp = requests.get(metrics_url, timeout=5)
            resp.raise_for_status()
            metrics = _parse_metrics(resp.text)

            storm_vals = [v for _, v in metrics.get("stormguard_mode", [])]
            storm_max = max(storm_vals) if storm_vals else 0.0
            if not storm_vals and not storm_missing:
                alerts.append({"type": "stormguard_missing", "severity": "error"})
            storm_missing = not storm_vals
            if storm_max < 2:
                storm_told = 0.0
            elif storm_max != storm_told or not 0 <= now - storm_told_ts < STORMGUARD_REPEAT_S:
                severity = "error" if storm_max >= 3 else "warning"
                alerts.append({"type": "stormguard", "severity": severity, "value": storm_max})
                storm_told, storm_told_ts = storm_max, now

            wal_total = 0.0
            for _, v in metrics.get("recorder_wal_writes_total", []):
                wal_total += v
            if last_wal_total is not None:
                elapsed = max(1e-6, now - last_ts)
                wal_rate = (wal_total - last_wal_total) / elapsed
                if wal_rate_warn > 0 and wal_rate >= wal_rate_warn:
                    alerts.append(
                        {"type": "wal_fallback", "severity": "warning", "rate_per_s": wal_rate}
                    )
            last_wal_total = wal_total

            feed_gaps = _filtered_feed_gap_values(
                metrics.get("feed_gap_by_symbol_seconds", []),
                allowlist=feed_gap_allowlist,
            )
            if feed_gaps:
                feed_gap_max = max(feed_gaps)
                if feed_gap_max >= feed_gap_warn_s:
                    alerts.append(
                        {"type": "feed_gap", "severity": "warning", "max_s": feed_gap_max}
                    )
        except Exception as exc:
            alerts.append({"type": "metrics_fetch", "severity": "warning", "error": str(exc)})

        # --- ClickHouse checks ---
        try:
            future_ns = int(future_tol_s * 1e9)
            future_rows = _query_scalar(
                ch_client,
                "SELECT count() FROM hft.market_data "
                "WHERE ingest_ts > toUInt64(toUnixTimestamp64Nano(now64())) + %(future_ns)s",
                parameters={"future_ns": future_ns},
            )
            if future_rows and future_rows > 0:
                alerts.append(
                    {"type": "future_rows", "severity": "warning", "count": int(future_rows)}
                )

            max_ingest_ts = _query_scalar(ch_client, "SELECT max(ingest_ts) FROM hft.market_data")
            if max_ingest_ts:
                lag_s = (time.time_ns() - int(max_ingest_ts)) / 1e9
                if max_ingest_lag_s > 0 and lag_s > max_ingest_lag_s:
                    alerts.append(
                        {"type": "ingest_lag", "severity": "warning", "lag_s": lag_s}
                    )

            window_ns = int(interval_s * 1e9)
            recent = _query_scalar(
                ch_client,
                "SELECT count() FROM hft.market_data "
                "WHERE ingest_ts >= toUInt64(toUnixTimestamp64Nano(now64())) - %(window)s",
                parameters={"window": window_ns},
            )
            if recent is not None:
                rate = float(recent) / max(1.0, interval_s)
                if ingest_rate_min > 0 and rate < ingest_rate_min:
                    alerts.append({"type": "ingest_rate", "severity": "warning", "rate": rate})
        except Exception as exc:
            alerts.append({"type": "clickhouse", "severity": "warning", "error": str(exc)})

        # --- Filter off-hours liquidity/ingestion alerts ---
        in_trading = _is_trading_hours_now(off_hours_product) if skip_off_hours else True
        if not in_trading:
            suppressed = [a for a in alerts if a.get("type") in off_hours_suppressed_types]
            alerts = [a for a in alerts if a.get("type") not in off_hours_suppressed_types]
            if suppressed and (now - last_off_hours_log_ts) >= off_hours_log_interval_s:
                logger.info(
                    "Runtime monitor off-hours alerts suppressed",
                    count=len(suppressed),
                    types=sorted({str(a.get("type")) for a in suppressed}),
                )
                last_off_hours_log_ts = now

        # --- Emit + optional webhook ---
        if alerts:
            for alert in alerts:
                logger.warning("Runtime monitor alert", **alert)
            if webhook_url:
                _post_webhook(webhook_url, {"alerts": alerts, "ts": time.time()})
        elif storm_missing:
            logger.warning("Runtime monitor: StormGuard state still missing")
        elif not storm_told:
            logger.info("Runtime monitor OK")

        last_ts = now
        if run_once:
            break
        time.sleep(interval_s)


if __name__ == "__main__":
    main()
