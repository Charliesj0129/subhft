# ClickHouse 增量備份設計（THESHOW）

狀態：設計草稿，未實作、未部署。所有「未驗證」項目須在隔離的 ClickHouse 實測後才能當作事實。

## 1. 現況（唯讀量測，2026-12-12）

- 每日 `BACKUP DATABASE hft` 是完整快照，不是增量。
- 12/10 備份 25,665 檔，41.86 GiB；其中 `hft.market_data` 41.59 GiB（135 個分區），其他表合計 < 0.3 GiB。
- 因此每天的備份大小 ≈ 整個行情表，與當日新增量無關。
- 目前保留 2 份（清理條件為 `age_days > RETAIN_DAYS`，RETAIN_DAYS=1）。

## 2. 目標

- 把每日寫入量（估計約 1 GiB/日，依 202612 分區 2.63 GiB 推算，未驗證）當作備份成本，而不是整表。
- 保留可還原的鏈，還原步驟可重複。

## 3. 方案

每週一份完整備份（base），之後每日增量（incremental）以「前一份成功備份」為 base，形成鏈：

```
FULL(Sun) <- INC(Mon) <- INC(Tue) <- ... <- INC(Sat) <- FULL(next Sun)
```

- 增量語法（ClickHouse `BACKUP ... SETTINGS base_backup = Disk('backup_local', 'daily_YYYYMMDD/')`）：**未驗證**，需在 25.12.3 實測。
- 還原需依鏈依序執行，**未驗證**。

## 4. 保留規則（關鍵，錯了會失去還原能力）

- 基底（base）被刪除後，其後的增量全部無法還原。
- 因此清理只能整條鏈一起刪，且只有在新 FULL 驗證成功之後才可刪舊鏈。
- 不得依 `age_days` 單獨刪目錄（現行 `_cleanup_old_backups` 的邏輯不適用於鏈）。

## 5. 空間風險

- 新 FULL 需要約 42 GiB 空間，且舊鏈在新 FULL 驗證前必須保留。
- 峰值需求 ≈ 舊鏈 + 新 FULL。目前可用空間約 39 GB，**不足以在舊鏈仍存在時建立新 FULL**。
- 因此 FULL 必須在釋放空間後才能開始。
- 起點：可直接以目前的 `daily_20261211`（完整、BACKUP_CREATED）作為第一條鏈的 base，不必重做 FULL。

## 6. 實作範圍（若獲批准）

1. `src/hft_platform/ops/backup.py`：新增模式 `full|incremental`，記錄 base 名稱（可寫入 `manifest.json`）。
2. 清理改為鏈感知：只刪除「已被更新的完整鏈」。
3. 測試：`tests/unit/test_backup_manager.py` 擴充鏈判斷與刪除條件（用 mock 客戶端）。
4. 排程：crontab 變更（每日增量、每週完整）。**屬於正式機變更，需你明確批准。**
5. 還原演練：在隔離的 ClickHouse 容器完成「完整 + 增量」還原並比對列數與摘要。**需先恢復本機 Docker。**

## 7. 未執行／未驗證

- ClickHouse 增量語法與 base 行為：未在任何 ClickHouse 實測。
- 每日增量實際大小：未量測（只有估計值）。
- 還原流程：未測。
- 本機 ClickHouse 目前離線（docker.service inactive），無法做隔離測試。

## 8. 需要的決定

1. 同意採用「每週 FULL + 每日增量」，還是每日增量加上每 N 天 FULL？
2. 第一條鏈是否以 `daily_20261211` 作 base？
3. 恢復本機 Docker 以進行隔離還原測試（需你執行 `! sudo systemctl start docker`）。
