# ClickHouse 增量備份設計（THESHOW）

狀態：設計已依指示修訂，機制已在隔離容器驗證；尚未實作進正式程式，未部署。

## 1. 現況（唯讀量測，2026-12-12）

- 現行每日 `BACKUP DATABASE hft` 是完整快照，每份約 42 GiB（12/10：25,665 檔、41.86 GiB；其中 `hft.market_data` 41.59 GiB）。
- 清理條件為 `age_days > RETAIN_DAYS`，實際保留 2 份。

## 2. 指示（2026-12-12）

- 只有 **基準（baseline）** 是完整備份，其後全部是增量。
- 基準為「完整運行的第一天」，日期待確認。
- 備份只需涵蓋一個月內的資料。

## 3. 機制（已在隔離容器驗證）

測試：ClickHouse 25.12.3 容器（與 THESHOW 同版本），合成資料，不連 `hft`。

1. `BACKUP DATABASE t TO File('/backups/full')`：3M 列 → 24 MB
2. 新增 1M 列 → `BACKUP ... SETTINGS base_backup = File('/backups/full')` → inc1 96 KB
3. 新增 1M 列 → `BACKUP ... SETTINGS base_backup = File('/backups/inc1')` → inc2 118 KB
4. `RESTORE DATABASE t AS t_restored FROM File('/backups/inc2')` → 5,000,000 列、總和 2,499,997,500,000，與來源相同。

結論：增量只含新增分區，還原需要整條鏈（inc2 → inc1 → full）。

**未驗證**：真實行情每日增量大小（估計約 1 GiB/日，依 202612 分區推算）；ClickHouse 合併（merge）造成的 part 重寫對增量大小的影響；THESHOW 上的 TTL 刪除對鏈的影響。

## 4. 矛盾點（需你決定）

「全部增量」與「只保留一個月」在鏈式模型下互相衝突：

- 增量依賴整條鏈，基準不能刪，而且 inc_N 依賴 inc_{N-1}。
- 因此即使只要一個月，舊增量也無法單獨刪除；鏈只會越來越長。
- 若要真的把保留期限在一個月，只有兩種辦法：
  - (a) 每月重設基準（相當於每月一次完整備份），與「只有第一天完整」衝突。
  - (b) 改用「只備份近 30 天分區」（`BACKUP TABLE ... PARTITIONS`），需要另外驗證。

## 5. 空間與清理規則

- 基準約 42 GiB 且會隨行情累積變大；它本身就是最大的成本。
- 清理必須整條鏈一起判斷，不能用 `age_days` 單獨刪目錄（會刪到基準而讓之後所有增量失效）。
- 現行 cron 的清理邏輯會在下次執行時刪掉舊目錄，**在改成鏈感知清理之前不可啟用增量排程**。

## 6. 實作範圍（需批准後）

1. `src/hft_platform/ops/backup.py`：增量模式，base 記錄於 manifest。
2. 清理改為鏈感知。
3. 單元測試（mock）加上隔離容器的整合測試。
4. 正式機：crontab 變更與第一個基準的建立，需你明確批准。

## 7. 需要你確認

1. 「完整運行的第一天」是哪一天？
2. 對「全部增量」與「一個月」的矛盾，選 (a)、(b) 或保留整條鏈不設期限？
