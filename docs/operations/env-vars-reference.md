# HFT Platform 環境變數參考

本文件整理所有 `HFT_*` 環境變數，依子系統分組說明預設值、用途與調整建議。

## 1. 總覽 — 優先級鏈

設定值依以下順序合併（後者覆蓋前者）：

```
Base YAML (config/base/main.yaml)
  → Env YAML (config/env/{mode}/main.yaml)
    → optional local settings.py overrides
      → 環境變數 (HFT_*, CLICKHOUSE_*, REDIS_*, ...)
        → CLI 參數 (--mode, --symbols, ...)
```

環境變數始終優先於 YAML 設定；重啟後生效。

---

## 2. 核心執行環境

| 變數 | 預設值 | 用途 |
|---|---|---|
| `HFT_MODE` | `sim` | 執行模式：`sim` / `live` / `replay` |
| `HFT_SYMBOLS` | — | 逗號分隔的交易標的清單（覆蓋 YAML） |
| `HFT_STRICT_PRICE_MODE` | `0` | `1` = 拒絕 float 型別價格（強制 int 精度） |
| `HFT_QUOTE_VERSION` | `auto` | Quote 協議版本：`auto` / `v0` / `v1` |
| `HFT_QUOTE_VERSION_STRICT` | `0` | `1` = 禁止 watchdog 自動降版至 v0 |
| `HFT_MD_RECORD_DIRECT` | `1` | `0` = 所有 BidAsk/Tick 經由 bus 錄製（非直接路徑） |
| `HFT_RECORDER_DROP_ON_FULL` | `1` | `0` = recorder queue 滿時等待（背壓）；`1` = 丟棄 |
| `HFT_INTENT_RECORDER_ENABLED` | `0` | `1` = 啟用 OrderIntent 錄製至 `hft.order_intents`（Slice C replay-parity gate 證據來源） |
| `HFT_KILL_LEDGER_ENABLED` | `1` | `1` 時 `promote_alpha()` 會在 Gate-C 拋例外或 Gate-D 拒絕時寫入 `audit.alpha_kill_ledger`；設 `0` 可關閉自動寫入（除錯 / operator dry-run） |
| `HFT_ALPHA_KILL_LEDGER_PATH` | `research/alphas/_kill_ledger.jsonl` | 覆寫離線 kill-ledger jsonl sink 路徑（測試用；生產環境不應設定） |
| `HFT_BUS_BATCH_SIZE` | `0` | >1 時使用 batch consumer，減少事件迴圈喚醒次數 |
| `HFT_BUS_RELEASE_CONSUMED` | `1` | `1` = `RingBufferBus` 每 `HFT_BUS_RELEASE_EVERY` 次 publish，把所有已註冊 consumer 都讀過的 ring slot 設為 `None`，讓 refcount 立即釋放事件（否則 65,536 格 ring 會把已消費事件留在 GC 老世代，拉長 gen2 暫停）。釋放以 consumer 名稱的 pin 為準：沒有任何 pin 時不釋放；consumer 的 generator 關閉（崩潰）後 pin 仍保留，重啟的同名 consumer 不會漏掉事件（死掉的 consumer 與舊行為一樣讓 ring 保留事件），永久退場的 consumer 需呼叫 `bus.forget_consumer(name)` 才會移除 pin；尚未啟動的 consumer 可先呼叫 `bus.reserve_consumer(name, start_seq)` 預留 pin（已有 pin 時不移動它、回傳 `False`；釋放關閉時為 no-op）——`HFT_MD_RECORD_DIRECT=0` 時系統會在 market data 開始發布前為 `recorder_bridge` 預留 `-1`，否則它在 await 之後才加入，會被 strategy runner 推進的釋放超車而遺失啟動事件；預留後從未啟動的 consumer 會像舊 ring 一樣擋住釋放，需 `forget_consumer`。`0` / `false` / `no` / `off` = 完全關閉（維持舊行為：ring 保留最近 `size` 筆）。`start_cursor` 落在已釋放範圍的 consumer：同名 consumer 自己的 pin 已涵蓋被釋放的範圍（崩潰重啟）時，靜默從 `released_upto` 續讀（記錄 `bus_consumer_rejoined_after_release`，不發 `GapEvent`、不計 overflow）；從未出現過的名稱（遲到加入）會收到 `GapEvent` 並只計入 gap 指標（不計 overflow / HALT）。ring 被覆寫造成的 overflow 計法不變；公開唯讀屬性 `bus.released_upto` 為已釋放的最高 seq（`-1` = 尚未釋放） |
| `HFT_BUS_RELEASE_EVERY` | `256` | 釋放已消費 slot 的間隔（以 publish 次數計，下限 1）；僅在 `HFT_BUS_RELEASE_CONSUMED` 開啟時有效。釋放在該次 publish 的 wakeup（`_notify`）之後才執行，不會延遲觸發它的事件 |
| `HFT_BUS_RELEASE_MAX_SLOTS` | `2 × HFT_BUS_RELEASE_EVERY`（預設 `512`） | 單次釋放最多清除的 slot 數（下限 2）。consumer 一次追上 k 筆 backlog 時，不會在單次 publish 內同步釋放 k 筆（k = 60,000 約 13 ms），而是每次最多清除此數量，剩餘部分在下一次 publish 繼續（`released_upto` 只推進到實際已清除處），backlog 清完後恢復每 `HFT_BUS_RELEASE_EVERY` 次一次的節奏；backlog 最多 `size` 筆，單筆 publish 時最多 `ceil(size / (max_slots - 1))` 次 publish 內排空（批次 publish 一次檢查一次，每批最多清除此數量）。單次釋放耗時約與此值成正比（512 實測約 100-200 µs，最差單次 0.46 ms）；僅在 `HFT_BUS_RELEASE_CONSUMED` 開啟時有效 |
| `HFT_BROKER` | `shioaji` | Broker 後端選擇：`shioaji` / `fubon` |
| `HFT_SDK_STDOUT` | `devnull` | `python -m hft_platform.main` 與 `hft run`（含 `python -m hft_platform run`，即 Dockerfile CMD）啟動時把 fd 1 指向 `/dev/null`（`hft run --mode replay` 不經此路徑）。Shioaji 原生核心會把 session 事件（內含登入身分證字號）直接印到 stdout，繞過 structlog 的遮蔽；engine 自己的 log 走 stderr。`inherit` = 保留 stdout（只在本機除錯用）；其他值一律當 `devnull` |
| `SYMBOLS_CONFIG` | `config/symbols.yaml` | 交易標的設定檔路徑 |
| `HFT_UNIVERSE_LAST_GOOD_PATH` | `data/universe_last_good.yaml` | 最後一次驗證通過的 universe 快照（含各代碼交割日）；開機 roll 失敗時以它開機而非 `config/symbols.yaml`。指向 canonical 檔時改寫為 `<stem>.last_good.yaml`（見 `docs/runbooks/README.md#contracts-and-symbols`） |

---

## 3. 服務監督（Supervisor）

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_TASK_RESTART_BACKOFF_S` | `1.0` | 服務崩潰後初始重啟等待（秒） | 降低以加快恢復（最小 0.1） |
| `HFT_TASK_RESTART_BACKOFF_MAX_S` | `30.0` | 重啟等待上限（秒） | 不建議超過 60s |
| `HFT_SUPERVISOR_QUEUE_LOG_EVERY_S` | `30.0` | queue 深度日誌記錄頻率 | 除錯時縮短至 5s |
| `HFT_MTM_INCOMPLETE_REPEAT_TICKS` | `3600` | mark-to-market 無法定價時，重覆提醒之間的 supervisor tick 數（1 Hz，故預設為每小時一次）；進入、標的變動、恢復三個邊緣一律立即記錄 | `0` = 只記錄邊緣，不重覆提醒 |
| `HFT_GC_DISABLE_TRADING` | `0` | `1` = 啟動服務後停用自動 GC，改由 supervisor 明確回收；離開 run 時重新啟用 | 保持預設可使用 Python 自動 GC；手動模式仍保留完整 gen2 回收 |
| `HFT_GC_GEN0_PERIODIC` | `1` | 手動 GC 模式下啟用年輕代回收；`0` 不會停用 gen2 回收 | 關閉會累積更多年輕物件，增加完整回收成本 |
| `HFT_GC_GEN0_INTERVAL_TICKS` | `1` | 年輕代回收間隔，最小 1 個 supervisor tick | 舊預設 10 會批次掃描更多物件；每 tick 回收可降低年輕代停頓 |
| `HFT_GC_GEN2_INTERVAL_TICKS` | `3600` | 完整回收間隔，最小 60 個 supervisor tick；同 tick 到期時只執行 gen2 | 保留 24/7 舊循環參照回收；完整掃描仍可能造成長停頓 |

GC 間隔以 supervisor 完成的 tick 計數（目標 1 Hz），不是硬性牆鐘期限。
每次明確回收的耗時記錄於 `pipeline_latency_ns{stage="gc_gen0"}` 或
`pipeline_latency_ns{stage="gc_gen2"}`，標籤在 supervisor 進入迴圈前建立；
每次另記錄 `gc_gen0_periodic` / `gc_gen2_periodic` 日誌（一般為 debug，
超過 5 ms 或回收超過 100 個物件為 info）。GC 在事件迴圈同步執行並持有 GIL，
因此 executor 無法消除停頓。沒有使用 `gc.freeze()`：它會凍結所有已追蹤物件，
包含仍會變動的啟動期圖形，讓之後失去根參照的凍結循環無法被 gen2 回收；
週期性解凍會恢復完整掃描成本，再凍結則可能納入更多執行期循環。

`scripts/latency/gc_schedule_bench.py` 可在獨立程序比較一小時模擬政策。
每 tick gen0 的效益限於年輕代停頓；完整 gen2 的最長停頓仍須依實際 heap 驗證，
不能由較低的年輕代 p99 推論。gen1 掃描會把存活物件晉升至 gen2，不能取代完整回收。
若實測顯示大量舊循環累積，可用既有 `HFT_GC_GEN2_INTERVAL_TICKS=60` 縮短回收間隔；
這會從每小時約 1 次完整停頓增加至約 60 次，不能保證降低由存活圖形主導的停頓。

**Runbook 參考**: [runbooks](../runbooks/README.md)

---

## 4. Redis Session 管理

用於多執行個體下的 feed session 排他控制。

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_RUNTIME_ROLE` | `engine` | 執行角色：`engine` / `maintenance` / `monitor` / `wal_loader` | 非交易節點設為 `monitor` 或 `wal_loader` |
| `HFT_REDIS_HOST` | `redis` | Redis 主機名稱（優先於 `REDIS_HOST`） | 生產環境設為實際 Redis 地址 |
| `HFT_REDIS_PORT` | `6379` | Redis 埠號（優先於 `REDIS_PORT`） | — |
| `HFT_REDIS_PASSWORD` | — | Redis 密碼（優先於 `REDIS_PASSWORD`） | 使用 secret manager |
| `HFT_FEED_SESSION_OWNER_KEY` | `feed:session:owner` | Redis key 名稱（session lease） | 多叢集隔離時設不同前綴 |
| `HFT_FEED_SESSION_OWNER_TTL_S` | `300` | Session lease TTL（秒）；最小 30s | 縮短以加速故障切換偵測 |
| `HFT_RUNTIME_INSTANCE_ID` | `{HOSTNAME}:{PID}` | 執行個體唯一識別（自動生成） | 多主機部署時手動設為固定值 |
| `HFT_FEED_SESSION_PREFLIGHT_TIMEOUT_S` | `0.5` | Preflight Redis 連線逾時（秒） | 低延遲網路可縮短至 0.2s |
| `HFT_FEED_SESSION_STALE_TAKEOVER_TTL_S` | `0` | >0 時，TTL 低於此值的 stale lease 可被清除並接管 | 0 = 停用（安全預設） |
| `HFT_IMAGE` | `hft-platform:latest` | docker-compose 使用的 hft-engine image tag（`docker-compose.yml:13`） | 部署特定版本時設為 image:tag；rollback 時 `unset` 回 latest |

**Runbook 參考**: [runbooks](../runbooks/README.md)

---

## 5. Queue 容量

所有 queue 容量最小值為 1024；設定值低於最小值時自動套用最小值。重啟後生效。

| 變數 | 預設值 | Queue 用途 | 調整建議 |
|---|---|---|---|
| `HFT_RAW_QUEUE_SIZE` | `65536` | 市場資料攝取（feed → normalizer） | 高頻多標的時可增至 131072 |
| `HFT_RAW_EXEC_QUEUE_SIZE` | `8192` | 執行回報事件（Shioaji → router） | 一般不需調整 |
| `HFT_RISK_QUEUE_SIZE` | `4096` | 風控引擎 / Gateway intent | 高 OPS 策略時可增至 8192 |
| `HFT_ORDER_QUEUE_SIZE` | `2048` | 下單派送 | 一般不需調整 |
| `HFT_RECORDER_QUEUE_SIZE` | `16384` | 持久化（WAL/ClickHouse） | WAL-first 模式可縮小至 4096 |

**告警**: `queue_depth[raw]` 持續 >90% 容量 → 消費者落後，考慮增大或優化消費者。

**Runbook 參考**: [runbooks](../runbooks/README.md)

---

## 6. ClickHouse / WAL-Loader

### 6.1 ClickHouse 連線

| 變數 | 預設值 | 用途 |
|---|---|---|
| `HFT_CLICKHOUSE_ENABLED` | `1` | `0` = 停用 ClickHouse 寫入（僅 WAL）；`1` = 啟用 |
| `HFT_CLICKHOUSE_HOST` | `clickhouse` | ClickHouse 主機（亦接受 `CLICKHOUSE_HOST`） |
| `HFT_CLICKHOUSE_PORT` | `8123` | ClickHouse HTTP 埠（`clickhouse-connect` 預設）；native protocol 走 `9000`（亦接受 `CLICKHOUSE_PORT`） |
| `HFT_CLICKHOUSE_USER` | `default` | 用戶名（亦接受 `CLICKHOUSE_USERNAME`, `CLICKHOUSE_USER`） |
| `HFT_CLICKHOUSE_PASSWORD` | — | 密碼（亦接受 `CLICKHOUSE_PASSWORD`） |

### 6.2 連線重試

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_CONNECT_MAX_RETRIES` | `10` | CH 連線失敗最大重試次數 | 降低以縮短啟動等待 |
| `HFT_CONNECT_BASE_DELAY_S` | `5.0` | 初始重試間隔（秒） | — |
| `HFT_CONNECT_MAX_BACKOFF_S` | `300.0` | 重試最長等待（秒） | 降至 60s 加快恢復偵測 |

### 6.3 插入重試

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_INSERT_MAX_RETRIES` | `3` | INSERT 失敗最大重試次數 | CH 壓力高時降至 1 |
| `HFT_INSERT_BASE_DELAY_S` | `0.5` | INSERT 初始重試間隔（秒） | CH 壓力高時增至 2.0 |
| `HFT_INSERT_MAX_BACKOFF_S` | `5.0` | INSERT 重試最長等待（秒） | CH 壓力高時增至 30.0 |
| `HFT_CH_INSERT_POOL_SIZE` | `8` | CH insert worker pool 大小 | 壓力高但 CPU 足夠時可增大 |
| `HFT_CH_MAX_CONCURRENT_INSERTS` | `6` | 同時進行 insert 的上限 | CH 不穩時先降至 1-2 |
| `HFT_CH_INSERT_CHUNK_ROWS` | `0` | >0 時啟用 chunked insert（每批 row 數） | 大批次回補時可設 256/512 |

**Runbook 參考**: [recorder-and-disk](../runbooks/README.md#recorder-and-disk)

### 6.4 WAL Loader 運作

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_WAL_POLL_INTERVAL_S` | `1.0` | WAL 目錄輪詢間隔（秒） | 降至 0.5s 加速追回堆積 |
| `HFT_WAL_RETENTION_DAYS` | `7` | WAL 檔案自動清理天數 | 磁碟空間不足時縮短 |
| `HFT_WAL_SIZE_WARNING_MB` | `100` | WAL 目錄大小告警閾值（MB） | 磁碟小時縮小至 50 |
| `HFT_WAL_SIZE_CRITICAL_MB` | `500` | WAL 目錄大小緊急閾值（MB） | 磁碟小時縮小至 200 |
| `HFT_WAL_LOADER_CONCURRENCY` | `4` | 並行 WAL 檔案處理數 | SSD 環境可增至 8 |
| `HFT_WAL_DEDUP_ENABLED` | `0` | `1` = 啟用 replay 去重護欄 | 僅在 replay 重複問題時啟用 |
| `HFT_WAL_STRICT_ORDER` | `0` | `1` = 強制時序排序寫入 | 啟用後吞吐量降低 |
| `HFT_WAL_USE_MANIFEST` | `1` | `0` = 停用 manifest 追蹤 | 不建議停用 |
| `HFT_WAL_MANIFEST_PATH` | `<wal_dir>/manifest.txt` | manifest 檔位置 | **設到 `.wal/` 之外**（例：`/app/.state/wal_manifest.txt`）。預設放在 `.wal/` 根目錄，而 §6.6 的磁碟壓力監測會把 manifest 自身的體積算成 WAL 壓力 — 2026-07-24 假 HALT 事故的成因 |
| `HFT_LOADER_ASYNC` | `1` | `0` = 同步模式（除錯用） | — |
| `HFT_WAL_BATCH_MAX_ROWS` | `5000` | WAL replay 每批 rows 上限（writer path） | 小資源主機可下調 |

### 6.5 保留與清理

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_ARCHIVE_RETENTION_DAYS` | `14` | WAL archive 保留天數 | 磁碟不足時縮短至 7 |
| `HFT_DLQ_RETENTION_DAYS` | `7` | Dead Letter Queue 保留天數 | — |
| `HFT_DLQ_ARCHIVE_PATH` | — | DLQ 長期存檔路徑（選填） | — |
| `HFT_CORRUPT_RETENTION_DAYS` | `30` | 損壞檔案保留天數 | — |
| `HFT_TS_MAX_FUTURE_S` | `5` | 時間戳未來偏移容許（秒）；超過則拒絕 | — |

**Runbook 參考**: [recorder-and-disk](../runbooks/README.md#recorder-and-disk)

### 6.6 WAL 磁碟壓力保護

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_WAL_DISK_MIN_MB` | `500` | WAL 可用磁碟低於此值時觸發壓力保護 | 緊急排障可暫降至 100 |
| `HFT_WAL_DISK_PRESSURE_POLICY` | `drop` | `drop`=拒寫保護資料安全；`warn`=只告警 | 生產建議維持 `drop` |
| `HFT_WAL_WARN_MB` | `100` | `DiskPressureMonitor` WARN 閾值：`.wal/` 根目錄（maxdepth 1）總量（MB） | — |
| `HFT_WAL_CRITICAL_MB` | `300` | 同上，CRITICAL 閾值 | — |
| `HFT_WAL_HALT_MB` | `500` | 同上，HALT 閾值。**達到即開始丟棄 rows**，並 latch `recorder_data_loss` → PLATFORM_REDUCE_ONLY（非自動復原） | 除非確知磁碟更大，否則不要調高來「消除告警」——那等於拿掉資料保護 |

> **不要和 §6.4 的 `HFT_WAL_SIZE_WARNING_MB` / `HFT_WAL_SIZE_CRITICAL_MB` 搞混。**
> 名稱幾乎一樣，消費者卻不同：`HFT_WAL_SIZE_*` 由 wal-loader（`recorder/loader.py`）
> 用於 backlog 告警；本節這三個由引擎的 `DiskPressureMonitor`
> （`recorder/disk_monitor.py`）使用，是唯一會真的**丟行情資料**的那組。調錯那組
> 不會有任何效果，而且問題會照舊發生。

**Runbook 參考**: [recorder-and-disk](../runbooks/README.md#recorder-and-disk)

### 6.7 ClickHouse system log 容量取樣

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_CH_PARTS_SAMPLE_INTERVAL_S` | `300` | 兩次 `system.parts` 取樣的最短間隔（秒）。取樣由 ClickHouse heartbeat 執行緒（`clickhouse-heartbeat`）在 `SELECT 1` 成功後執行，把 `system.trace_log` / `text_log` / `part_log` / `query_log` 的 active parts 磁碟位元組寫入 `clickhouse_table_parts_bytes{database,table}`（沒有 row 的表記 0），供 `ClickHouseSystemLogSizeCritical` 使用。取樣失敗只記一筆 warning 並保留上次的值，不影響連線健康判斷、不觸發重連 | `0` = 每次 heartbeat 都取樣；調大可減少 `system.parts` 查詢（查詢期間持有 heartbeat 鎖，會與 insert 互斥） |

**Runbook 參考**: [recorder-and-disk](../runbooks/README.md#recorder-and-disk)

---

## 7. 行情（Quote）適配器

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_QUOTE_NO_DATA_S` | `10` | 無 quote 資料判定為 stall 的閾值（秒） | 低流動性標的可放寬至 30s |
| `HFT_QUOTE_WATCHDOG_S` | `5` | watchdog 輪詢間隔（秒） | 縮短至 2s 加快偵測 |
| `HFT_QUOTE_CB_RETRY_S` | `5` | quote callback 重試間隔（秒） | — |
| `HFT_QUOTE_VERSION` | `auto` | Quote 協議版本（同 Section 2） | 已記錄於 Section 2 |
| `HFT_QUOTE_VERSION_STRICT` | `0` | 禁止 watchdog 自動降版（同 Section 2） | — |
| `HFT_API_MAX_INFLIGHT` | `16` | 下單 API 同時 in-flight 上限 | API 延遲升高時下調 |
| `HFT_API_QUEUE_MAX` | `1024` | 下單 API 佇列上限 | 佇列爆滿時排查風控/下單耗時 |
| `HFT_CONTRACT_REFRESH_S` | `86400` | 合約定期刷新的週期（秒）：每個 facade 每隔這麼久重新讀取一次合約。期貨日盤和夜盤進行中不做排程更新，收盤後一分鐘內一定做一次；失敗的 pass 改走 5、10、20、40 分鐘的退避重試，不必等滿一個週期。`hft ops contracts-status` 也以它作為合約狀態檔的過期門檻（未設時用 `--stale-after-s`） | 一般不需調整；見 [contracts-and-symbols](../runbooks/README.md#contracts-and-symbols) |
| `HFT_CONTRACT_REFRESH_RESUBSCRIBE_POLICY` | `diff` | contract refresh 後重訂閱策略：`none`/`diff`/`all` | 預設 `diff` 確保 rollover 日自動轉訂新月合約；遇 broker 回傳異常合約清單（runbook Mode 2）時臨時改 `none` |
| `HFT_QUOTE_CONNECTIONS` | `1` | Quote 連線池的 facade 數量；符號宇宙依此切分成各自的 shard | 生產（THESHOW）為 `4`。每個 facade 有自己的 session-refresh 執行緒與 watchdog，所以此值同時決定下列 §7.1 各旋鈕要序列化幾個登入 |
| `HFT_FACADE_RECONNECT_PRE_OPEN_LEAD_S` | `900` | facade 重連的開盤前提前量（秒）。已登出的 facade 在「盤中，或 `lead` 秒後即開盤」時才允許復原（`QuoteConnectionPool.reconnect_allowed`）；預設值對應 08:45 開盤前的 08:30 | 行事曆無法回答時一律放行（fail-open）。換月日的合約換月（universe roll）也在這個窗口前後被採用，見 [SymbolsYamlRegeneration](../runbooks/README.md#contracts-and-symbols) |
| `HFT_SYMBOLS_RUNTIME_SNAPSHOT` | `data/live_with_options.yaml` | 連線池 universe roll 寫出的執行期快照路徑（輸出檔）。從不寫入 `config/symbols.yaml`；若與輸入檔相同，會改用預設路徑或 `<輸入檔名>.runtime.yaml` 旁檔，兩者都撞名才拋 `RuntimeError` | 只有要把快照放到別處時才設；不要指向 `SYMBOLS_CONFIG` 所指的輸入檔 |

### 7.1 Session Refresh / 重新登入（Shioaji）

適用於每個 quote facade 各自的 session-refresh 執行緒。**會登入 broker**，所以這些
旋鈕直接決定會不會踩到 `code: 451, Too Many Connections`。

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_SESSION_REFRESH_JITTER_FRAC` | `0.15` | 每個 facade 的檢查睡眠乘上 ±此比例，避免多個 facade 永遠同相醒來 | 設 `0` 會讓各 facade 回到鎖步，就是 2026-07-24 451 風暴的成因 |
| `HFT_SESSION_REFRESH_STAGGER_S` | `5.0` | 全行程登入槽（login slot）強制的連續登入最小間隔（秒） | 觀測到的實際登入延遲約 2 s；調到低於該值等於取消序列化保護 |
| `HFT_SESSION_REFRESH_STAGGER_TIMEOUT_S` | `120.0` | 取不到登入槽的等待上限（秒）。逾時後仍照常 refresh，並累加 `shioaji_login_slot_timeouts_total` | 刻意設計成 fail-open：過期的 session 比一次 451 更糟，而 451 重試路徑已能處理 |
| `HFT_SESSION_RELOGIN_POLL_S` | `60` | facade 處於登出狀態時，重新登入的輪詢間隔（秒） | 檢查間隔本身是寫死的 3600 s；此旋鈕存在的理由，是讓已登出的 facade 不必等滿一小時才嘗試第一次復原 |
| `HFT_SESSION_RELOGIN_BACKOFF_S` | `60` | 重新登入失敗後的起始退避（秒），每次失敗加倍，上限為 3600 s 的檢查間隔 | 每次嘗試都會經過同一個登入槽，因此縮短此值不會造成登入風暴 |

**Runbook 參考**: [feed-and-broker-sessions](../runbooks/README.md#feed-and-broker-sessions)

**Runbook 參考**: [feed-and-broker-sessions](../runbooks/README.md#feed-and-broker-sessions), [runbooks](../runbooks/README.md), [contracts-and-symbols](../runbooks/README.md#contracts-and-symbols)

---

## 8. Gateway & Feature Engine

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_GATEWAY_ENABLED` | `0` | `1` = 啟用 CE-M2 Order/Risk Gateway（多節點路由） | 單節點部署保持 `0` |
| `HFT_PENDING_LEDGER` | `enforce` | 共用 pending-exposure admission（`risk/admission.py` 的 `SharedAdmission`），gateway on/off 兩條路徑用同一物件。`off` = 不建立 admission，組裝與先前完全相同；`enforce` = （預設）每筆 NEW 在進入 `order_queue` 或 `OrderAdapter.execute` 前原子保留 pending 數量（反向在途單不互抵、HALT 時只允許不跨過 0 的減倉、DLQ 重送時排除自身保留量重新驗證），並停用 gateway `ExposureStore` 的依年齡釋放（`HFT_EXPOSURE_ORDER_TTL_S` 失效）。帳號於每次 admission 由 `get_default_account_id()` 取得，空值即拒單；其他值在開機時拒絕啟動 | 僅開機讀取。`enforce` 會在送出 NEW 前等待預留紀錄落盤，異常時拒絕新增委託。成交套用與終態證據決定釋放時機。重啟仍需對帳，詳見[預留帳本](../modules/pending-exposure-ledger.md) |
| `HFT_TRADING_ACCOUNTS` | 空值 | 逗號分隔的交易帳號清單（與 settings `trading_accounts` 合併）。`HFT_PENDING_LEDGER=enforce` 時超過一個不同帳號即拒絕啟動 | 單帳號部署可不設 |
| `HFT_GATEWAY_HA_ENABLED` | `0` | `1` = 啟用 active/standby leader lease gating | 單節點維持 `0` |
| `HFT_GATEWAY_LEADER_LEASE_PATH` | `.state/gateway_leader.lock` | Gateway leader lease 檔案路徑 | 主備需共享同一路徑 |
| `HFT_GATEWAY_LEADER_LEASE_REFRESH_S` | `0.5` | Leader lease heartbeat 週期（秒） | 小於 0.5 可加速切換但增加 I/O |
| `HFT_FEATURE_ENGINE_ENABLED` | `1` | `1` = 啟用 Feature Engine（v3 預設 27 個 LOB 特徵）；`0` = 停用 | 預設 on；停用請設 `HFT_FEATURE_ENGINE_ENABLED=0` |
| `HFT_FEATURE_ENGINE_BACKEND` | `python` | FeatureEngine 核心後端。Rust 內核已移除，僅支援 `python`；設其他值只會記錄 `feature_backend_retired` 警告，仍以 `python` 執行 | 不需設定 |
| `HFT_FEATURE_ENGINE_EMIT_EVENTS` | `1` | `0` = 停用 FeatureUpdateEvent 發送 | 僅在診斷性能時暫停 |
| `HFT_FEATURE_PROFILE_ID` | — | 指定 Feature Profile ID | — |
| `HFT_FEATURE_SHADOW_PARITY` | `0` | `1` = 啟用 primary/shadow parity 比對 | rollout 必開 |
| `HFT_FEATURE_SHADOW_BACKEND` | 空值 | 明確設為 `python` 可啟用 Python shadow | 用於檢查 shadow 路徑接線 |
| `HFT_FEATURE_SHADOW_SAMPLE_EVERY` | `64` | 每 N 筆做一次 shadow parity | 高流量時可調大 |
| `HFT_FEATURE_SHADOW_WARN_EVERY` | `100` | 每 N 次 mismatch 輸出告警 | 減少 log 噪音 |
| `HFT_FEATURE_SHADOW_ABS_TOL` | `0` | parity 絕對容忍誤差 | 特徵差異調查時調整 |
| `HFT_FEATURE_METRICS_SAMPLE_EVERY` | `policy-dependent` | feature metrics 採樣週期（minimal=16, balanced=4, debug=1） | debug 可設 1 |
| `HFT_FEATURE_LATENCY_SAMPLE_EVERY` | `policy-dependent` | feature latency 採樣週期（minimal=16, balanced=4, debug=1） | debug 可設 1 |
| `HFT_ORDER_MODE` | `sim` | 下單模式：`sim` / `live` / `disabled`；`disabled` 為純行情且不建立下單 session | `live` 仍受 `HFT_MODE` 與 `HFT_LIVE_CONFIRM` 雙重鎖保護 |
| `HFT_ORDER_SHADOW_MODE` | `0` | `1` = 啟用 ShadowOrderSink，攔截 NEW/CANCEL/AMEND 並記錄 shadow order | shadow rollout 必須設 `1`；`HFT_ORDER_MODE=sim` 單獨不足以保證 shadow persistence |
| `HFT_ORDER_SIMULATION` | — | `1` = 模擬模式（舊版相容） | 優先使用 `HFT_ORDER_MODE` |
| `HFT_ORDER_NO_CA` | `0` | `1` = 停用 CA 認證（sim 環境） | — |

**Runbook 參考**: [runtime](../runbooks/README.md#runtime)

Shadow deployment note:
- 單節點 old-computer shadow 部署建議 `HFT_GATEWAY_ENABLED=0`。
- 若 `HFT_GATEWAY_ENABLED=1`，intent 會先經 `GatewayService`；目前 code path 可能在 gateway/risk/reduce-only 之前就被拒絕，且不一定會經過 `OrderAdapter.execute()` 的 shadow intercept。
- futures shadow 部署前務必確認風控 price cap (`max_price_cap`) 與實際合約價格量級相容，否則會出現大量 `PRICE_EXCEEDS_CAP` 拒單。

### 8.1 Platform Reduce-Only / Manual Re-Arm

以下條件會讓平台進入 `PLATFORM_REDUCE_ONLY`，阻止新的 opening orders：

- `feed_reconnect_unhealthy`
- `feed_reconnect_pending`
- `feed_reconnect_flapping`
- `queue_depth_exceeded`
- `rss_unhealthy`
- `redis_unhealthy`
- `wal_backlog_unhealthy`
- `clickhouse_unhealthy`

關鍵觀測指標：
- `platform_reduce_only_active`
- `manual_rearm_required{scope="platform"}`
- `autonomy_transitions_total{scope="platform",...}`

自動恢復（Auto-Recovery）：

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_PLATFORM_AUTO_RECOVERY_ENABLED` | `1` | `1` = feed 相關 reduce-only 觸發清除後自動恢復 | 保守環境可設 `0` 維持純手動 |
| `HFT_PLATFORM_AUTO_RECOVERY_COOLDOWN_S` | `60` | 所有觸發條件清除後等待秒數，確認穩定才恢復 | 過短可能造成 flapping |
| `HFT_RECORDER_DATA_LOSS_BOOT_GRACE_S` | `60` | 開機後此秒數內暫不 latch `recorder_data_loss`（2026-06-18 boot-latch 事故：開機瞬態 DATA_LOSS 誤觸永久 reduce-only/HALT） | `0` = 停用（回到立即 latch）；真實 data loss 超過窗口仍會 latch |
| `HFT_MANUAL_LATCH_DIR` | `.state/manual_latches` | 需人工解除的 latch（`daily_loss`、`daily_loss_unknown`、`reconciliation_mismatch`）各存成一個 JSON 檔，另有 `audit.jsonl`；見 `docs/runbooks/README.md#halt-and-re-arm` | 必須指向重啟後仍保留的路徑，否則 latch 會隨容器消失 |
| `HFT_HALT_CAUSE_DIR` | `.state/halt_causes` | 每個未解除的 HALT 原因各存成一個 JSON 檔，另有 `audit.jsonl`；重啟後全部恢復（`risk/halt_causes.py`） | 必須指向重啟後仍保留的路徑，否則 HALT 原因會隨容器消失 |
| `HFT_STORMGUARD_HALT_COOLDOWN_S` | `60` | HALT 原因最後一次觸發後，開始計算健康檢查前（以及 HALT 降級前）的冷卻秒數 | 過短可能造成 flapping |
| `HFT_HALT_AUTO_RELEASE_HEALTHY_TICKS` | `10` | 可自動解除的 HALT 原因在冷卻後需連續幾次健康檢查（約每秒一次）；非正整數用預設值 | 見 `docs/runbooks/README.md#halt-and-re-arm` |
| `HFT_AUTO_RECOVERY_ENABLED` | `1` | 未設定或 `1` = 啟用 HALT/order outcome 的自動恢復協調器（`execution/auto_recovery.py`，`HFT_ORDER_MODE=disabled` 時不啟動）；`0`/`false`/`no`/`off` = 回到舊的人工 latch | 見 `docs/runbooks/README.md#halt-and-re-arm` |
| `HFT_AUTO_RECOVERY_QUIESCENCE_MS` | `2000` | 自動恢復前要求的靜默窗口（ms），最小 `100`；格式錯或過小會記 `auto_recovery_config_invalid` 並用預設值 | 應高於實測 submit-ack P99（約 700 ms） |
| `HFT_AUTO_RECOVERY_BACKOFF_MAX_MS` | `60000` | 自動恢復重試的最大退避（ms），最小 `1000` | 見 `docs/runbooks/README.md#halt-and-re-arm` |
| `HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_S` | `600` | Active-symbol-aware feed-gap 觸發 `feed_reconnect_unhealthy` 的秒數門檻；2026-04 由 120s 提升為 600s，配合 800 標的訂閱宇宙與 illiquid 期權容忍度 | 視訂閱集流動性調整；過低易在 night session 誤觸發 |
| `HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_ROOTS` | `TXF,MXF,TMF` | 只有這些商品根（各月份）的 latched 期貨會計入上面那個 feed gap。2026-10-30 EXFK6 在行情正常時靜默 600 s，觸發全平台 reduce-only；EXF 在 10/05–10/30 有 9 次單獨盤中靜默 ≥ 300 s，而 TXF/MXF/TMF 的長空窗都是同時發生（真斷線） | 逗號分隔、不分大小寫；空白或空字串 = 預設值（不會變成「全部」）。策略交易其他商品根時要把它加進來 |

重點：
- `platform_reduce_only_active=1` 時，shadow 策略即使仍在產生 intents，也可能沒有任何 new order 能往下游流動。
- Shadow mode (`HFT_ORDER_SHADOW_MODE=1`) 繞過 reduce-only gate — shadow orders 無金融風險，不受 reduce-only 限制。
- 自動恢復僅適用於 feed 相關觸發（`feed_reconnect_unhealthy`, `feed_gap_exceeded`）。若有非 feed 觸發（如 reconciliation drift），自動恢復會被阻擋。
- `manual_rearm_required=1` 表示依賴問題解除後仍需人工 re-arm（除非自動恢復已啟用且所有觸發條件已清除）。

---

## 9. 可觀測性

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_EXPOSURE_MAX_SYMBOLS` | `10000` | ExposureStore 最大標的數（記憶體基數上限） | 標的少時可縮小至 1000 |
| `HFT_EXPOSURE_MAX_ORDERS` | `10000` | ExposureStore 具名訂單預留數上限 | 滿載時拒絕新增具名預留；未知訂單不依 TTL 釋放 |
| `HFT_RECORDER_MODE` | `direct` | `wal_first` = WAL-only 寫入路徑（CE-M3） | 生產環境建議 `wal_first` |
| `HFT_TS_TZ` | `Asia/Taipei` | 時區假設（無時區時間戳解析） | 跨區部署務必顯式設定 |
| `HFT_RECONNECT_TZ` | `Asia/Taipei` | reconnect 時段判斷時區 | 與 `HFT_TS_TZ` 保持一致 |
| `HFT_RECONNECT_DAYS` | `mon,tue,wed,thu,fri` | 自動重連啟用日（逗號分隔星期縮寫） | 週末 / 假日設空字串停用 |
| `HFT_RECONNECT_HOURS` | `08:30-13:35` | 交易時段自動重連窗口 | 開盤前/收盤後不觸發 |
| `HFT_RECONNECT_HOURS_2` | — | 第二交易時段窗口（期貨夜盤等） | 無需時可留空 |
| `HFT_RECONNECT_COOLDOWN` | `60` | 重連冷卻秒數 | 避免頻繁重連 |
| `HFT_RECONNECT_BACKOFF_S` | `5` | 初始重連退避延遲（秒） | 指數退避起始值 |
| `HFT_RECONNECT_BACKOFF_MAX_S` | `120` | 最大重連退避延遲（秒） | 封頂避免過長等待 |
| `HFT_LOGIN_CONNLIMIT_RETRIES` | `2` | broker 連線數上限（451）拒絕登入時的退避重試次數；0 = 停用（立即 fail-closed） | 重啟競態（session 未釋放）的耐受度；見 2026-06-21/22 failed-attempts |
| `HFT_LOGIN_CONNLIMIT_BACKOFF_S` | `75` | 每次 451 退避重試前等待秒數（等 broker 釋放前一 session 的槽位） | 需大於 broker session 釋放窗口（約 60s） |
| `HFT_QUOTE_FLAP_THRESHOLD` | `5` | 報價閃爍偵測：窗口內最大閃爍次數 | 超過則暫停訂閱 |
| `HFT_QUOTE_FLAP_WINDOW_S` | `60` | 報價閃爍偵測窗口（秒） | 配合 threshold |
| `HFT_QUOTE_FLAP_COOLDOWN_S` | `300` | 報價閃爍冷卻（秒） | 冷卻後自動重新訂閱 |

> `HFT_QUOTE_FLAP_*` 系列變數共同控制報價閃爍偵測行為。
| `HFT_STORMGUARD_FEED_GAP_HALT_S` | `30` | 行情斷流觸發 HALT 門檻（秒） | 超過此值進入 HALT |
| `HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES` | 空 | 已停用：設定會被忽略，並記錄 `halt_exempt_strategies_ignored` | 不要設定 |
| `HFT_KILL_SWITCH_PATH` | `.state/kill_switch` | kill switch 開關檔路徑；檔案不見就等於解除，而且沒有稽核紀錄 | 各服務須一致 |
| `HFT_METRICS_PREFIX` | 空 | 加在 Prometheus 指標名稱前的前綴 | 設定後告警規則須同步 |
| `HFT_STORMGUARD_ORDER_RTT_STORM_COUNT` | `3` | 幾筆下單 RTT ≥ `order_rtt_storm_us` 才進 STORM（只能減倉） | 1 = 舊的單筆規則 |
| `HFT_STORMGUARD_ORDER_RTT_STORM_WINDOW_S` | `60` | 上述幾筆須落在幾秒內 | 配合 count |
| `HFT_STORMGUARD_ORDER_RTT_STORM_DWELL_S` | `300` | 最後一筆慢單後要安靜幾秒 STORM 才結束 | 越長擺盪越少、停報價越久 |
| `HFT_RECON_LATCH_RELEASE_AFTER_CLEAN` | `2` | 經人工確認後，連續幾次乾淨對帳才解除 `reconciliation_mismatch` latch | 至少 1 |
| `HFT_DIAG_TRACE_ENABLED` | `0` | `1` = 啟用背景決策 trace，關鍵事件不取樣 | 僅事故期間啟用 |
| `HFT_DIAG_TRACE_SAMPLE_EVERY` | `100` | 每 N 筆非關鍵事件記錄一筆 | 流量大時可提高 |
| `HFT_DIAG_TRACE_BUFFER_CAPACITY` | `8192` | 背景決策 trace 緩衝筆數，下限 1，無法解析的值使用預設值 | 滿載時丟棄新事件，累計於 `trace_buffer_dropped_total` |
| `HFT_DIAG_TRACE_CRITICAL_CAPACITY` | `65536` | 關鍵 trace 專用佇列筆數，下限 1，無法解析的值使用預設值 | 滿載時丟棄新事件，累計於 `trace_critical_records_lost_total` |
| `HFT_FAULT_DETECT_ENABLED` | `1` | 程序內關鍵故障偵測（`observability/fault_detector.py`），只觀測、記錄與告警 | `0` = 停用 |
| `HFT_FAULT_CHECK_INTERVAL_MS` | `20` | 偵測間隔（毫秒，1 至 60000） | 越大負擔越小、偵測越慢 |
| `HFT_FAULT_LOOP_STALL_MS` | `50` | event loop 多久沒有回應算停頓（毫秒，1 至 60000） | 加上偵測間隔須低於 100 ms |
| `HFT_FAULT_EVIDENCE_DIR` | `outputs/fault_detections` | 每次偵測到故障就在這裡的當日 `YYYYMMDD.jsonl` 加一行，重啟後仍留著；單檔 10 MB 為上限 | 空字串、`0` 或 `off` = 不寫檔 |
| `HFT_FAULT_WATCHER_ENABLED` | `0` | `1` = 另啟一個只讀心跳的子程序（`observability/stall_watcher.py`），GIL 被佔住時也能在停頓期間寫入 `HFT_FAULT_EVIDENCE_DIR` 與 stderr；門檻同 `HFT_FAULT_LOOP_STALL_MS` | `0` = 停頓結束後才由程序內偵測回報 |
| `HFT_METRICS_BUFFERED` | `0` | `1` = 熱路徑指標改用免鎖寫入（`observability/buffered_metrics.py`），匯出的名稱、標籤與數值不變 | 無 GIL 的直譯器或 multiprocess 模式會自動維持原本實作 |
| `HFT_ALPHA_AUDIT_ENABLED` | `0` | `1` = 啟用 Alpha 審計模式：gate 與 promotion 稽核列寫入 ClickHouse `audit.*` | `0` = 不寫 |
| `HFT_FRONT_MONTH_WATCH_S` | `60` | 近月一致性檢查間隔（秒）：行情是否訂到交易所規則的近月、各策略是否在近月；輸出 `front_month_*` gauge（`ops/front_month_watch.py`） | `0` = 停用（`FrontMonthWatchStalled` 會告警） |

**Runbook 參考**: [runbooks](../runbooks/README.md), [runtime](../runbooks/README.md#runtime)

---

## 10. Broker 選擇與 Fubon 帳密

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_BROKER` | `shioaji` | Broker 後端：`shioaji` / `fubon` | 切換 broker 需重啟 |
| `HFT_FUBON_CERT_PATH` | — | Fubon API 憑證檔路徑 | 使用 Fubon 時必填 |
| `HFT_FUBON_ACCOUNT` | — | Fubon 交易帳號 | 使用 Fubon 時必填 |
| `HFT_FUBON_PASSWORD` | — | Fubon 帳號密碼 | 使用 secret manager |

---

## 11. Monitor（Live Signal TUI）

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_MONITOR_SOURCE` | `clickhouse` | Monitor 資料來源：`clickhouse` / `redis` / `hybrid` | hybrid 模式結合即時與歷史 |
| `HFT_MONITOR_LIVE_ENABLED` | `0` | `1` = 啟用 Redis live publisher（在 MarketDataService 中） | 需 Redis 可用 |
| `HFT_MONITOR_REDIS_HOST` | `localhost` | Monitor Redis 主機 | — |
| `HFT_MONITOR_REDIS_PORT` | `6379` | Monitor Redis 埠號 | — |
| `HFT_MONITOR_REDIS_MIN_INTERVAL_MS` | `0` | 每個 symbol 的最小發佈間隔（毫秒），`0` = 不節流；非整數時記 warning 並視為 `0` | 節流會讓 Redis ring 變短，`latest` 可能停在最後一個被接受的 tick |
| `HFT_MONITOR_REDIS_PASSWORD` | — | Monitor Redis 密碼 | 使用 secret manager |
| `HFT_MONITOR_DATA_SOURCE` | `auto` | 資料源層級：`ch` / `shm` / `auto` | `auto` 自動偵測 SHM 可用性 |

---

## 12. 部署

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_ENGINE_IMAGE` | `hft-engine:latest` | Docker image for hft-engine（含 tag/SHA） | 部署時指定已知穩定版本 |
| `HFT_GIT_SHA` | `unknown` | 建置時由 `Dockerfile` 烘進 image 的 commit SHA；標示的是**image**，不是實際執行的原始碼（production 的 `src/` 是 bind mount）。用於 `hft_build_info` metric、config snapshot 與部署驗證 | 由建置流程設定，不要手動覆寫；要確認實際跑的程式碼請看 `code_identity` 的 `running_code_sha` |
| `HFT_HALT_AUTO_FLATTEN` | `0` | `1`／`true`／`yes`／`on` = 啟用 HALT 自動平倉；預設關閉（`risk/halt_flattener.py`） | 事故排查時確認未啟用；程式不讀 `HFT_AUTO_FLATTEN_DISABLED` |
| `HFT_LIVE_CONFIRM` | `0` | `1` = 確認 live 模式啟動（防止誤操作） | 生產環境設 `1` |
| `HFT_SESSION_GOVERNOR_ENABLED` | `0` | `1` = 啟用 session governor 自動管理 | 多帳號場景使用 |
| `HFT_SHUTDOWN_GRACE_TIMEOUT_S` | `90` | 收到 SIGTERM 後，`hft_platform.main` 等待 `HFTSystem.stop_async` 完成的秒數（`src/hft_platform/main.py`）；逾時只記 `stop_async_timeout_on_shutdown` 後離開 | 調高時，`docker-compose.yml` 的 `hft-engine.stop_grace_period`（預設 `100s`）要同步調高並維持高出 5 秒以上，否則 Docker 會在關機流程中途 SIGKILL |
| `HFT_RECORDER_SHUTDOWN_TIMEOUT_S` | `60` | recorder 關機時 drain 與 flush 的秒數上限（`recorder/worker.py`）；`HFTSystem.stop_async` 等 recorder 任務時再多給 5 秒（`services/system.py`） | 加 5 秒後必須小於 `HFT_SHUTDOWN_GRACE_TIMEOUT_S`，否則會被外層預算截斷；`tests/unit/test_compose_engine_stop_grace_period.py` 檢查預設值 |

---

## 13. Position Checkpoint & Startup Recovery

### 13.1 Checkpoint 檔案

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_CHECKPOINT_ENABLED` | `1` | `1` = 啟用週期性 position checkpoint 持久化 | 維持 `1`；崩潰恢復必要 |
| `HFT_CHECKPOINT_PATH` | `.runtime/position_checkpoint.json` | Position checkpoint 檔案路徑 | Docker volume mount |
| `HFT_POSITION_CHECKPOINT_PATH` | — | 備用 checkpoint 路徑（優先於 `HFT_CHECKPOINT_PATH`） | 向後相容 |

### 13.2 啟動 Reconciliation

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_AUTO_RECOVERY_ENABLED` | `1` | 啟動時由復原協調器維持 HALT，待委託和部位核對完成才解除啟動限制 | `0`、`false`、`no` 或 `off` 改走人工解除流程，見[重啟復原](../runbooks/README.md#halt-and-re-arm) |
| `HFT_AUTO_RECOVERY_QUIESCENCE_MS` | `2000` | 兩次一致且無未結委託的快照至少須相隔的毫秒數 | 下限 100 ms |
| `HFT_AUTO_RECOVERY_POLL_MS` | `1000` | 復原期間查詢快照的間隔（毫秒） | 下限 10 ms，上限為快照靜止窗口 |
| `HFT_AUTO_RECOVERY_MAX_WAIT_MS` | `30000` | 單次復原等待快照穩定的時限（毫秒） | 至少 1000 ms，且不得小於快照靜止窗口的兩倍 |
| `HFT_AUTO_RECOVERY_BACKOFF_MAX_MS` | `60000` | 復原失敗後的重試間隔上限（毫秒） | 從 1000 ms 起逐次加倍，設定下限 1000 ms |
| `HFT_AUTO_RECOVERY_QUERY_TIMEOUT_MS` | `25000` | 復原時單次查詢的逾時上限（毫秒）；需大於 Shioaji `list_open_orders` 最慢情況（兩個帳戶各 10 s） | 下限 1000 ms |
| `HFT_STARTUP_RECON_ENABLED` | `1` | `1` = 啟動時與 broker 對帳，差異超過閾值則拒啟 | 維持 `1`；停用僅限 sim |
| `HFT_STARTUP_RECON_QTY_THRESHOLD` | `10` | 股票部位差異容忍上限（股） | 高頻策略可調低 |
| `HFT_STARTUP_RECON_FUTURES_QTY_THRESHOLD` | `2` | 期貨部位差異容忍上限（口） | 1 口策略可調至 `1` |

---

## 14. ClickHouse Data & Backup

### 14.1 資料根目錄

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_CH_DATA_ROOT` | `/var/lib/clickhouse` | ClickHouse 資料根目錄 | Docker volume mount 路徑 |

### 14.2 自動備份

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_BACKUP_ENABLED` | `0` | `1` = 啟用每日自動備份（`backup` service） | 生產環境設 `1` |
| `HFT_BACKUP_RETAIN_DAYS` | `7` | 每日備份保留天數 | 磁碟不足時縮短至 7-14 |
| `CH_BACKUP_PATH` | `./backups/clickhouse` | 備份 host volume 路徑 | 跨磁碟備份請指向獨立磁區 |

---

## 15. Telegram 通知

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_TELEGRAM_ENABLED` | `0` | `1` = 啟用 Telegram bot 推播（事故 / 平倉 / HALT） | 生產環境設 `1` |
| `HFT_TELEGRAM_BOT_TOKEN` | — | BotFather 取得的 token | 使用 secret manager；勿硬編 |
| `HFT_TELEGRAM_CHAT_ID` | — | 接收訊息的 chat id（可由 `getUpdates` 查得） | 群組 chat id 為負數 |
| `HFT_REPORT_SYMBOLS` | `TXFR1` | bot 日報與 `/report` 的商品清單（逗號分隔；`bot/app.py:93`） | compose 的 `hft-bot` 以相同預設傳入 |
| `HFT_REPORT_ENABLED` | `0` | 只管 CLI（`python -m hft_platform.reports`）：非 `1` 時，沒有 `--dry-run`／`--debug` 就不執行（`pipeline.py:300`） | bot 的 `/report` 與排程推播不讀它 |
| `HFT_LLM_ENABLED` | `0` | `1` = 把日報 dossier 送到 OpenRouter（`pipeline.py:178`）；其他值不送任何資料 | 外送內容清單見 `docs/modules/reports.md` 的「LLM egress」 |
| `HFT_LLM_API_KEY` | — | OpenRouter 金鑰（`llm_client.py:52`）；缺少時每次 LLM 呼叫都 raise，報告退回規則版 | 敏感；使用 secret manager |
| `HFT_LLM_MODEL` | 空字串 | OpenRouter 模型 id（`pipeline.py:183`、`llm_reasoner.py:210`） | — |

---

## 16. 認證 & Broker 帳密（敏感）

> ⚠️ 以下為敏感憑證，務必透過 secret manager 注入；切勿提交到 git。

| 變數 | 預設值 | 用途 |
|---|---|---|
| `SHIOAJI_API_KEY` | — | Shioaji REST API key |
| `SHIOAJI_SECRET_KEY` | — | Shioaji REST secret key |
| `SHIOAJI_PERSON_ID` | — | 證券身份證字號（部分 API 必填） |
| `SHIOAJI_ACTIVATE_CA` | `0` | `1` = 啟動 CA 憑證（live 期貨/選擇權必須） |
| `CA_CERT_PATH` | — | CA 憑證檔路徑（如 `./certs/Sinopac.pfx`） |
| `CA_PASSWORD` | — | CA 憑證密碼 |

**Runbook 參考**: [live-trading](../runbooks/README.md#live-trading)

---

## 17. Maker Realism / Backtest 校準（Slice B）

Slice B 引入 Maker 策略 backtest 的殘餘部位 MtM、佇列校準、成本不確定性 gate 與嚴格延遲 audit；以下兩個變數為 operator 介面的覆寫。

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_MAKER_MARK_METHOD` | `last_mid` | `MakerEngine` 對日終未 FIFO 殘餘部位的 mark 方法；Slice B `_compute_residual_mtm` 使用。允許值：`last_mid` / `worse_of_mid_last_trade` | 標準 equity-curve 慣例使用 `last_mid`；最後一筆 trade 與 mid 偏離大時改用 `worse_of_mid_last_trade` 取保守估計 |
| `HFT_QUEUE_CALIBRATION_TABLE_PATH` | `research/backtest/q_hat_data/<HFT_SYMBOLS_PRIMARY>_q_hat.parquet` | `QueueDepletionFill` 用於 `queue_fraction` 查找的校準 `QHatTable` parquet 路徑；未設置時走 `0.5` 常數 fallback | 校準窗口變更（regime shift / 換約）或非預設標的 mix 跑 backtest 時覆寫 |

**Runbook 參考**: [research-gates](../runbooks/README.md#research-gates)

---

## 18. Research 證據根（ADR-005）

兩個根目錄都必須是絕對路徑、位於 repo 之外；呼叫時才讀取。實作：`src/hft_platform/alpha/evidence.py`。

| 變數 | 預設值 | 用途 | 調整建議 |
|---|---|---|---|
| `HFT_RESEARCH_EVIDENCE_ROOT` | 無（governed run 必填）；exploratory 讀取時為 `~/hft_research_evidence` | strict（governed）research run 的輸出根：`runs/<run_id>/`、`validations/`，每個目錄以 `manifest.json` 封存，判定事件追加到 `ledger/verdicts.jsonl` | 指向私有 git repo；未設定、相對路徑或位於 repo 內時 strict run 以 rc 2 停止 |
| `HFT_RESEARCH_DATA_ROOT` | `~/hft_research_data` | research 資料集根目錄（不進 git） | 同上，必須位於 repo 之外 |
| `HFT_RESEARCH_ALLOW_TRIAGE` | `0` | 設為 `1` 才允許 `research.pipeline triage` / `hft alpha pipeline triage`（略過 gate 的除錯模式，輸出永遠不可 promote）；實作：`research/pipeline.py`、`research/registry/alpha_cli.py` | 只在本機除錯時臨時設定，不寫入任何 env 檔 |
| `HFT_RESEARCH_MAKER_PATH` | `python` | maker 回測的計算路徑：`python`（逐列讀取＋Python 迴圈）、`columnar`（欄式讀取＋Python 迴圈）、`compiled`（欄式讀取＋編譯迴圈，無對應 kernel 的策略自動退回 Python 迴圈）；三者結果與讀取證據逐位元相同；實作：`research/backtest/maker_engine.py` | 其他值直接報錯 |

---

## 快速參考：故障對照表

| 症狀 | 優先檢查 | Runbook |
|---|---|---|
| Feed 停滯 | `HFT_QUOTE_NO_DATA_S`, `HFT_QUOTE_VERSION` | [feed-and-broker-sessions](../runbooks/README.md#feed-and-broker-sessions) |
| Redis 衝突 | `HFT_FEED_SESSION_OWNER_TTL_S`, `HFT_RUNTIME_INSTANCE_ID` | [runbooks](../runbooks/README.md) |
| WAL 磁碟滿 | `HFT_ARCHIVE_RETENTION_DAYS`, `HFT_WAL_SIZE_CRITICAL_MB` | [recorder-and-disk](../runbooks/README.md#recorder-and-disk) |
| CH INSERT 失敗 | `HFT_INSERT_MAX_RETRIES`, `HFT_INSERT_BASE_DELAY_S` | [recorder-and-disk](../runbooks/README.md#recorder-and-disk) |
| Queue 爆滿 | `HFT_RAW_QUEUE_SIZE`, `HFT_RECORDER_QUEUE_SIZE` | [runbooks](../runbooks/README.md) |
| Supervisor 重啟風暴 | `HFT_TASK_RESTART_BACKOFF_MAX_S` | [runbooks](../runbooks/README.md) |
| Quote schema 不符 | `HFT_QUOTE_VERSION`, `HFT_QUOTE_VERSION_STRICT` | [runbooks](../runbooks/README.md) |
