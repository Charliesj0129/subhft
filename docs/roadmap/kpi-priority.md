# KPI 優先順序：安全 > 品質 > alpha 研究 > 性能

狀態：`未達` 已確認未達；`未量測` 沒有量測值；`僅本機` kernel 或本機達標但 production 未接線；`待券商`／`待CI` 需要外部條件。
來源：p0-integration 計分表（`51f479e8f`）、`ROADMAP.md` v4.0（2026-11-29）、記憶檔。production 狀態以 THESHOW 實測為準。

## 一、安全（下單、風控、資金、部署）

| KPI | 目標 | 現況 | 狀態 |
|---|---|---|---|
| 重複實際下單 | 0 | 快照不具崩潰安全性，缺失或截斷的快照可能漏掉 key | 未達 |
| 未授權訂單 | 0 | 沒有完整授權稽核 | 未達 |
| 訂單狀態錯誤轉移 | 0 | 本機模型通過，runtime 未證明 | 未達 |
| 未知狀態下違規新增曝險 | 0 | TTL 釋放會讓未知單失去預留曝險 | 未達 |
| 違規訂單漏放（風控） | 0 | 計分表未達 | 未達 |
| 未確認訂單曝險納入 | 100% | 2026-12-01 記憶：pending 讀取器未接線，限價 1 仍放行 2 張未成交買單 | 未達 |
| 最壞成交曝險計算 | 100% | 計分表未達 | 未達 |
| Fail-closed 正確率 | 100% | 計分表未達 | 未達 |
| HALT 後違規新增曝險 | 0 | 日損 HALT 震盪已修，一般情況未量測 | 未達 |
| 安全撤單指令遺失 | 0 | 計分表未達 | 未達 |
| 未授權自動解除安全限制 | 0 | 計分表未達 | 未達 |
| 未授權風控設定變更 | 0 | 計分表未達 | 未達 |
| 價格及數量精度錯誤 | 0 | 日損門檻 10 倍錯誤已修；總數未量測 | 未達 |
| 成交永久遺失／重複成交入帳／DLQ 永久遺失 | 0 | DLQ 重試曾丟已解析成交；遺失筆數未量測 | 未達 |
| 關鍵交易資料永久遺失／靜默毀損 | 0 | `hft.fills` 曾空 4 個月；WAL 指標未被抓取 | 未達 |
| 錯誤自動修正部位 | 0 | 2026-09 實測 R47 真部位被刪，PR #473 已修，未重驗 | 未達 |
| Broker 未知狀態誤判為空倉 | 0 | 計分表未達 | 未達 |
| 關鍵告警漏報 | 0 | SLO 規則沒載入，永遠不會觸發 | 未達 |
| 未授權生產部署 | 0 | `deploy.yml` 只剩手動觸發，production environment 無保護規則 | 僅本機 |
| 未處理 Critical 漏洞 | 0 | 2026-10-03 稽核，之後未重掃 | 未量測 |
| 40A–40D（Feature Leakage、RL 越界、單腿曝險、跨商品曝險） | 0 | 全部未量測 | 未量測 |

## 二、品質（工程正確性、測試、可觀測、資料可靠度）

- **會計**：部位會計正確率 100%、已實現損益差異 0、多策略隔離 100%、任意事件點可重建會計 100%，全部未達。
- **資料契約**：Schema Contract 100%、序列化正確率 100%、不合法事件流入下游 0、價格精度錯誤 0，全部未達。
- **可觀測性**：關鍵事件 Trace 完整率 100%、跨模組因果追蹤 100%，未達。監控規則測試覆蓋率 100% 僅本機。
- **測試**：全域覆蓋率 ≥98%（基線 87.56%，未達）、資金安全關鍵 Branch Coverage 100%、Mutation Score ≥98%、安全關鍵 mutants 殺死率 100%，全部未達。
- **持久化與備份**：WAL Replay 一致率 100%、已承諾事件 RPO 0、磁碟耗盡前預警 72 小時（未達）；備份還原 Hash 一致性僅本機。
- **CI 與建置**：Flaky Rate ≤0.001%、PR 回饋 P95 ≤2 分鐘、Build Provenance 100%（待CI）；Reproducible Build 100%（僅本機或 production 驗證）。
- **對帳**：可證明差異自動修復 100%、開盤前部位驗證 100%（待券商快照）。
- **資料缺陷**：Recall 0 漏報未達（目前 62.5%，15/24）；Precision 未量測（真實資料稽核 OOM）。

## 三、alpha 研究

**可信度（先做）**
- Gate 遵循率 100%：未達。Gate C 回撤分母修正在 `fix/maker-core-drawdown`，未合併；首日虧損盲點待 owner 決定。
- Verdict 誤殺 PASS 0：未達。足量資料下 14.4% 的 PASS 世界被 KILL，修正在本機分支。
- Alpha Provenance 完整率 100%：未達。約 45 個既有結論，A 級為 0。
- 研究結論引用完整率 100%：未達。`docs/TODO.md` 記載 `missing_any=93`；12 個登記 alpha 的 paper_refs 未解析。
- 嚴格 Gate A 通過數：未達。12 個登記 alpha 中 0 個通過。
- Portfolio OOS Sharpe ≥5、衰減偵測 Recall ≥99%、Agent 結論證據 100%：全部未量測。

**產出與經濟性**
- 每日合法獨立候選 200K：未達，沒有每日產出紀錄。
- 每日 Unique Evaluations 100M：未量測每日數。
- 每日完整深度驗證 1,000：未達，受控 Gate C 真實資料 run 為 0。
- Net Edge 保留率 ≥90%：未達。R47 TMFK6 毛利 15.6 NTD/fill，低於費用 21 NTD/fill。
- Fill Rate 相對偏差 ≤5%：未量化，SIM 偏樂觀。
- 同時運行策略容量 1,000：未達，目前只有 R47。

## 四、性能（延遲與吞吐）

- Idempotency Check P99 ≤100 ns：kernel 11.1 ns，僅本機。
- Order Command Build P99 ≤500 ns：kernel 57.6 ns，僅本機。
- Gateway Dispatch P99 ≤1 μs：僅本機 harness。
- Callback Normalization P99 ≤1 μs：未達。
- Risk Evaluation P99 ≤1 μs：未量到 P99；舊 CI 平均 13.96 μs。
- Feature Update P99 ≤1 μs：未量到 P99；舊 CI 平均 30.5 μs。
- Normalization P99 ≤200 ns、BBO Update P99 ≤200 ns：未量到 P99。
- Tick-to-order P99 ≤1 μs：端到端未量測；每事件 CPU 約 589 μs。
- Pending Slot 釋放 P99 ≤100 μs：未量測。
- Broker 下單 P99 ≤100 ms：未達，2026-09-14 實測 946.7 ms。
- 行情吞吐 10M/s：未達，單進程約 1.6k ev/s。memory 目標為 11.5k ev/s，需先確認正式目標。
- Recorder／WAL Replay 吞吐 10M/s、Risk decision ≥10M/s、Position Update P99 ≤500 ns：僅本機。
- Backtest 100M/s、ClickHouse 寫入 10M/s：未量測。
