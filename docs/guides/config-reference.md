# Configuration Reference

本文件整理目前程式碼實際使用的設定來源與主要環境變數。

## 1. 設定優先序（由低到高）
1. `config/base/main.yaml`
2. `config/env/<mode>/main.yaml`（`HFT_MODE`）
3. `config/env/<env>/main.yaml`（`HFT_ENV`）
4. `config/settings.py`（本機覆蓋）
5. 環境變數（`HFT_*` / `SHIOAJI_*`）
6. CLI 參數

實作：`src/hft_platform/config/loader.py`

## 2. 主要設定檔
- `config/base/main.yaml`
- `config/env/sim/main.yaml`
- `config/env/live/main.yaml`
- `config/env/dev|staging|prod/main.yaml`
- `config/symbols.list`（來源）
- `config/symbols.yaml`（產物）
- `config/contracts.json`（合約快取）
- `config/live/strategies.yaml`（`StrategyRunner` 預設路徑，可用 `HFT_STRATEGY_CONFIG` 覆蓋）、`config/strategies.yaml`
- `config/base/strategy_limits.yaml`
- `config/base/order_adapter.yaml`
- `config/risk.yaml`
- `config/feature_profiles.yaml`

## 3. 核心環境變數

### 3.1 模式與入口
- `HFT_MODE=sim|live|replay`
- `HFT_ENV=dev|staging|prod`
- `HFT_BROKER=shioaji|fubon`（預設 `shioaji`，選擇 broker 後端）
- `HFT_SYMBOLS=2330,2317`
- `SYMBOLS_CONFIG=config/symbols.yaml`
- `HFT_PROM_PORT=9090`
- `HFT_PROM_ADDR=0.0.0.0`

### 3.2 Shioaji / 帳密 / CA
- `SHIOAJI_API_KEY`
- `SHIOAJI_SECRET_KEY`
- `SHIOAJI_PERSON_ID`
- `SHIOAJI_ACCOUNT`（可選；只當 session lock 檔名的 label，填不敏感的名稱，不要填真實帳號）
- `SHIOAJI_CA_PATH` / `CA_CERT_PATH`
- `SHIOAJI_CA_PASSWORD` / `CA_PASSWORD`
- `SHIOAJI_ACTIVATE_CA=1` 或 `HFT_ACTIVATE_CA=1`

### 3.2a Fubon / 帳密
- `HFT_FUBON_CERT_PATH`（API 憑證檔路徑）
- `HFT_FUBON_ACCOUNT`（交易帳號）
- `HFT_FUBON_PASSWORD`（帳號密碼，建議使用 secret manager）

### 3.3 Quote / Feed 健康
- `HFT_QUOTE_VERSION=auto|v0|v1`
- `HFT_QUOTE_VERSION_STRICT=0|1`
- `HFT_QUOTE_WATCHDOG_S`
- `HFT_QUOTE_NO_DATA_S`
- `HFT_QUOTE_FORCE_RELOGIN_S`
- `HFT_QUOTE_FLAP_WINDOW_S`
- `HFT_QUOTE_FLAP_THRESHOLD`
- `HFT_QUOTE_FLAP_COOLDOWN_S`
- `HFT_RECONNECT_DAYS`
- `HFT_RECONNECT_HOURS`
- `HFT_RECONNECT_HOURS_2`
- `HFT_RECONNECT_TZ`

### 3.4 Feed/Normalizer
- `HFT_EVENT_MODE=tuple|event`
- `HFT_MD_SYNTHETIC_SIDE=1|0`
- `HFT_MD_SYNTHETIC_TICKS=<n>`
- `HFT_TS_MAX_LAG_S`
- `HFT_TS_MAX_FUTURE_S`
- `HFT_TS_SKEW_LOG_COOLDOWN_S`

### 3.5 Queue 與系統容量
- `HFT_RAW_QUEUE_SIZE`
- `HFT_RAW_EXEC_QUEUE_SIZE`
- `HFT_RISK_QUEUE_SIZE`
- `HFT_ORDER_QUEUE_SIZE`
- `HFT_RECORDER_QUEUE_SIZE`
- `HFT_RECORDER_DROP_ON_FULL=1|0`

### 3.6 Recorder / ClickHouse / WAL
- `HFT_CLICKHOUSE_ENABLED=1|0`
- `HFT_DISABLE_CLICKHOUSE=1`（強制關閉）
- `HFT_CLICKHOUSE_HOST`
- `HFT_CLICKHOUSE_PORT`
- `HFT_CLICKHOUSE_USER`
- `HFT_CLICKHOUSE_PASSWORD`
- `HFT_RECORDER_MODE=direct|wal_first`
- `HFT_WAL_DIR`
- `HFT_WAL_BATCH_MAX_ROWS`
- `HFT_WAL_DISK_MIN_MB`
- `HFT_WAL_DISK_PRESSURE_POLICY=drop|write|halt`（依實作）

### 3.7 Feature Plane
- `HFT_FEATURE_ENGINE_ENABLED=0|1`
- `HFT_FEATURE_ENGINE_BACKEND=python`（Rust 於 2026-11-23 移除，只有 `python`；其他值記錄 `feature_backend_retired` 後仍以 Python 執行）
- `HFT_FEATURE_PROFILES_CONFIG=config/feature_profiles.yaml`
- `HFT_FEATURE_PROFILE_ID=<id>`
- `HFT_FEATURE_ROLLOUT_STATE_PATH=outputs/feature_rollout_state.json`

### 3.8 Diagnostics Trace
- `HFT_DIAG_TRACE_ENABLED=0|1`
- `HFT_DIAG_TRACE_SAMPLE_EVERY`
- `HFT_DIAG_TRACE_DIR=outputs/decision_traces`
- `HFT_DIAG_TRACE_MAX_BYTES`
- `HFT_DIAG_TRACE_CRITICAL_CAPACITY`
- `HFT_FAULT_DETECT_ENABLED=1|0`
- `HFT_FAULT_CHECK_INTERVAL_MS=20`
- `HFT_FAULT_LOOP_STALL_MS=50`
- `HFT_FAULT_EVIDENCE_DIR=outputs/fault_detections` (`off` to disable)
- `HFT_FAULT_WATCHER_ENABLED=0|1`
- `HFT_METRICS_BUFFERED=0|1`

### 3.9 Gateway / CE-M2/HA
- `HFT_GATEWAY_ENABLED`（單節點 shadow 部署建議維持 `0`）
- `HFT_GATEWAY_HA_ENABLED`
- `HFT_GATEWAY_LEADER_LEASE_PATH`
- `HFT_GATEWAY_LEADER_LEASE_REFRESH_S`
- `HFT_GATEWAY_METRICS`
- `HFT_ORDER_MODE=sim|live|disabled`
- `HFT_ORDER_SHADOW_MODE=0|1`

Shadow caveat:
- `HFT_ORDER_MODE=sim` 只代表不送 live broker order。
- `HFT_ORDER_MODE=disabled` 是純行情模式：不建立 broker 下單 session、不啟用 CA，readiness 只要求行情登入與完整訂閱。
- 要讓 `ShadowOrderSink` 攔截並記錄 shadow order，還需要 `HFT_ORDER_SHADOW_MODE=1`。
- 若同時開 `HFT_GATEWAY_ENABLED=1`，intent 會先進 gateway path；目前運行上應先確認 gateway/risk 路徑不會在到達 shadow intercept 前就拒單。

### 3.10 Monitor（Live Signal TUI）
- `HFT_MONITOR_SOURCE=clickhouse|redis|hybrid`（Monitor 資料來源，預設 `clickhouse`）
- `HFT_MONITOR_LIVE_ENABLED=0|1`（`1` = 啟用 Redis live publisher）
- `HFT_MONITOR_REDIS_HOST`（Redis 主機，預設 `localhost`）
- `HFT_MONITOR_REDIS_PORT`（Redis 埠號，預設 `6379`）
- `HFT_MONITOR_REDIS_PASSWORD`（Redis 密碼）
- `HFT_MONITOR_REDIS_MIN_INTERVAL_MS`（每個 symbol 的最小發佈間隔，毫秒，預設 `0` = 不節流）
- `HFT_MONITOR_DATA_SOURCE=ch|shm|auto`（資料源層級，預設 `auto`）

## 4. symbols 工作流
```bash
hft config preview
hft config validate
hft config build --list config/symbols.list --output config/symbols.yaml
hft config sync --list config/symbols.list --output config/symbols.yaml
hft config contracts-status
```

## 5. Docker 常見對應
`docker-compose.yml` 會注入：
- `HFT_MODE`, `HFT_ORDER_MODE`, `HFT_ORDER_NO_CA`
- `SHIOAJI_*`
- `HFT_CLICKHOUSE_HOST=clickhouse`, `HFT_CLICKHOUSE_PORT`
- `HFT_PROM_PORT`

## 6. 設定檢查建議
```bash
uv run hft check --export json
uv run hft config validate
uv run hft config contracts-status
```

## 7. 備註
- `.env` 僅本機使用，不得提交。
- 若要列出完整 env 變數，請以原始碼為準（`rg "os.getenv\(" src/hft_platform`）。