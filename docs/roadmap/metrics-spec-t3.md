# SUBHFT 最終量化指標規格（T3 Extreme）

> 來源：Charlie 於 2026-11-29 提供的規格文字，逐字保留（僅去除開頭空行）。
> 性質：**規劃目標，非已實測結果**。投資績效屬研究願景；外部 Broker 延遲受券商與網路限制。
> K=千、M=百萬、B=十億；延遲上限與容量下限依指標語義解讀。
> 各單元目前基準與證據見 [ROADMAP.md §0](../../ROADMAP.md)。

SUBHFT 最終量化指標規格（T3 Extreme）
僅列最終 T3（Extreme）規格與量化目標。共 40 個工作單元、462 項原始指標，另列 5 項外部 Broker 延遲挑戰目標。均為規劃目標，非已實測結果；投資績效屬研究願景，外部延遲受券商及網路限制。K=千、M=百萬、B=十億；延遲上限與容量下限依指標語義解讀。

P0 — 資金安全與系統正確性
01. Observability / Metrics
量化指標    最終目標
關鍵業務 Metric 覆蓋率    100%
Metric 實際採集成功率    ≥99.9999%
關鍵事件 Trace 完整率    100%
非關鍵事件 Trace 完整率    ≥99.999%
Critical 故障偵測 P99    ≤100 ms
告警誤報率    ≤0.01%
關鍵告警漏報    0
Metric 記錄效能額外負擔    ≤0.1%
跨模組因果關係追蹤率    100%
歷史事故自動重建率    100%
監控規則測試覆蓋率    100%
無生產者或無採集來源的關鍵 Metric    0
02. Contracts / Events
量化指標    最終目標
Schema Contract Test 通過率    100%
序列化／反序列化正確率    100%
價格及數量精度錯誤    0
不合法事件流入下游    0
Schema Fuzz Testing 累計案例    10^9
Event Encoding P99    ≤100 ns
Event Decoding P99    ≤100 ns
相容版本契約驗證率    100%
熱路徑資料拷貝次數    0
事件時間戳語義一致性    100%
03. Order Adapter / Gateway
量化指標    最終目標
Order Lifecycle 模擬驗證    10^9
Timeout Fault Injection    10^8
Cancel / Fill Race 測試    10^8
重複實際下單    0
未授權訂單    0
訂單狀態錯誤轉移    0
未知訂單狀態下違規新增曝險    0
Idempotency Check P99    ≤100 ns
Order Command Build P99    ≤500 ns
本地 Gateway Dispatch P99    ≤1 μs
終態確認後 Pending Slot 釋放 P99    ≤100 μs
未解決 Phantom Order（核對窗口結束）    0
訂單生命週期因果追蹤率    100%
Broker Rate Limit 違規    0
04. Execution Router / Fill Processing
量化指標    最終目標
成交永久遺失    0
重複成交入帳    0
Fill Identity 正確率    100%
Callback Normalization P99    ≤1 μs
Fill-to-Position Update P99    ≤2 μs
模擬 Execution Event 吞吐量    ≥1M/s
重複 Callback 注入測試    10^9
Out-of-order Callback 測試    10^8
可解析孤兒成交最終解析率    100%
無法歸屬成交偵測率    100%
DLQ 永久遺失    0
已持久化成交 Crash Recovery    100%
05. Position Store / Accounting
量化指標    最終目標
Position Accounting 正確率    100%
Realized PnL 計算差額（宣告捨入後）    0
手續費及交易稅帳務差額    0
Position Update P99    ≤500 ns
Portfolio Exposure Update P99    ≤5 μs
Mark-to-market Update P99    ≤10 μs
多策略部位隔離正確率    100%
同時維護策略帳戶容量    10,000
任意事件時點帳務重建率    100%
Checkpoint Recovery P99    ≤100 ms
帳務隨機事件序列測試    10^9
06. Reconciliation Engine
量化指標    最終目標
可比較快照對帳一致率    100%
未解決 Position Drift（核對窗口結束）    0 lots
未解決資金差異    0 NTD
收到可信快照後 Drift 偵測 P99    ≤1 ms
本地 Reduce-only 生效 P99    ≤10 μs
錯誤自動修正部位    0
Broker State Unknown 誤判為空倉    0
可證明差異自動修復成功率    100%
開盤前部位驗證率    100%
收盤後交易帳本驗證率    100%
07. Risk Engine
量化指標    最終目標
Risk Evaluation P50    ≤100 ns
Risk Evaluation P99    ≤1 μs
Risk Evaluation P99.99    ≤5 μs
模擬風控決策吞吐量    ≥10M/s
違規訂單漏放    0
合法訂單誤判率    ≤0.0001%
Risk Rule Combination Tests    10^9
未確認訂單曝險納入率    100%
最壞成交情境曝險計算率    100%
Fail-closed 正確率    100%
未授權風控設定修改    0
即時風險情境計算    100K/s
Monte Carlo Risk Simulation    10M/s
08. StormGuard / Kill Switch
量化指標    最終目標
本地 HALT 狀態生效 P99    ≤10 μs
HALT 後違規新增曝險    0
Safety State Transition 覆蓋率    100%
安全撤單指令遺失    0
Reduce-only 規則錯誤    0
Risk State Fault Injection    10^8
Kill Switch 競態測試    10^9
HALT 原因可追溯率    100%
重啟後 HALT 持久化恢復率    100%
未授權自動解除安全限制    0
09. Recorder / WAL
量化指標    最終目標
關鍵交易資料永久遺失    0
WAL Replay 資料一致率    100%
WAL Recovery 重複入帳    0
Recorder 吞吐量    10M/s
WAL Replay 吞吐量    10M/s
WAL fsync P99    ≤500 μs
DB 故障緩衝能力    30 天
Replay 速率／正常寫入速率    ≥20×
靜默資料毀損    0
已承諾持久化事件 RPO    0
Crash Recovery Tests    10^7
磁碟空間耗盡前預警    72 h
備份還原 Hash 一致性    100%
10. CI / Deployment / Security
量化指標    最終目標
全域 Test Coverage    ≥98%
資金安全關鍵 Branch Coverage    100%
Mutation Testing Score    ≥98%
安全關鍵可殺死 Mutants 通過率    100%
Flaky Test Rate    ≤0.001%
效能 Regression 容忍度    ≤1%
PR 關鍵測試回饋 P95    ≤2 min
Build Artifact Provenance    100%
Reproducible Build    100%
未授權生產部署    0
生產環境失控設定漂移    0
未處理 Critical 漏洞    0
標準部署回滾時間    ≤10 s
P1 — Broker、行情與資料基礎
11–12. Shioaji / Fubon Broker Integration（分別驗收）
量化指標    最終目標
Broker Interface Contract 通過率    100%
支援操作行為測試場景    10,000
Broker Error Mapping 正確率    100%
Order ID / Fill ID 映射率    100%
SDK Wrapper Overhead P99    ≤5 μs
Callback Ingress P99    ≤2 μs
Callback Normalization P99    ≤1 μs
非預期技術性拒單率    ≤0.0001%
Broker 登入成功率    ≥99.999%
Broker 斷線偵測目標    ≤100 ms
已知可復原故障重連成功率    ≥99.99%
訂閱恢復後狀態驗證率    100%
Session Limit 違規    0
合約換月映射正確率    100%
無效憑證下錯誤啟動交易    0
SDK 升級核心契約相容率    100%
Broker 故障錄製與回放場景    10,000
Broker 狀態未知時重複送單    0
外部 Broker 延遲挑戰目標（非本地可控）
量化指標    最終目標
Shioaji Submit Activation P50    ≤20 ms
Shioaji Submit Activation P95    ≤50 ms
Shioaji Submit Activation P99    ≤100 ms
Shioaji Cancel API Return P95    ≤10 ms
Shioaji Cancel API Return P99    ≤20 ms
13. Market Data Service
量化指標    最終目標
持續行情吞吐量    10M/s
100 ms Burst 處理能力（等效速率）    50M/s
行情完整率    ≥99.99999%
本地 Queue Overflow    0
未識別 Sequence Gap    0
Callback-to-Bus P99    ≤2 μs
Quote Staleness 超門檻後偵測延遲    ≤1 ms
模擬同時訂閱商品容量    10,000
活躍合約訂閱覆蓋率    100%
過期合約訂閱    0
交易日行情資料可用率    ≥99.9999%
滿載 Burn-in    720 h
14. Normalizer
量化指標    最終目標
Tick 欄位解析正確率    100%
BidAsk 欄位解析正確率    100%
價格縮放正確率    100%
Normalization P99    ≤200 ns
Normalization 吞吐量    10M/s
Schema Drift 偵測率    100%
無效數值污染下游    0
Historical / Live Schema Parity    100%
隨機 Payload Fuzz Cases    10^9
15. LOB Engine
量化指標    最終目標
LOB Reconstruction 正確率    100%
BBO Update P99    ≤200 ns
LOB Update 吞吐量    10M/s
Best Bid / Ask 正確率    100%
Book Reset 後狀態一致性    100%
Crossed Book 異常偵測率    100%
無效價格深度進入 Feature    0
L1–L5 已取得資料重建率    100%
L10+ 擴展能力    ≥10 檔（以合法可取得來源為限）
LOB State Transition Tests    10^9
16. Data Quality Engine
量化指標    最終目標
已知資料缺陷偵測 Recall    100%
資料異常偵測 Precision    ≥99.99%
重大資料缺陷漏報    0
即時資料品質檢查延遲 P99    ≤1 ms
歷史資料品質掃描吞吐量    10M/s
缺陷分類與測試情境數    10,000
自動品質報告覆蓋商品比例    100%
未標記的資料修補    0
原始資料可恢復率    100%
17. Research Data Pipeline
量化指標    最終目標
資料 Provenance 完整率    100%
Dataset Hash 驗證率    100%
Dataset Version 可追溯率    100%
時段切分正確率    100%
合約換月／連續序列正確率    100%
研究資料匯出吞吐量    50M/s
新交易日研究資料就緒時間    ≤30 s
Dataset Cache Hit Rate    ≥99.9%
相同資料重建 Hash 一致性    100%
未來資訊洩漏事件    0
18. Feature Engine
量化指標    最終目標
Feature Update P99    ≤1 μs
單一 Feature Kernel P99    ≤50 ns
Feature 計算吞吐量    100M/s
Governed Feature Library 容量    20,000
每月新增有效特徵候選    1,000
Research / Live Feature Parity    100%
Feature Version 相容率    100%
重複 Feature 計算削減率    ≥99%
未處理 NaN / Inf    0
過期特徵觸發錯誤決策    0
熱路徑 Kernel Allocation    0
Feature Dependency Graph 完整率    100%
19. Deterministic Replay
量化指標    最終目標
固定輸入回放一致率    100%
Risk Decision Parity    100%
Order Intent Parity    100%
Position Accounting Parity    100%
Replay 吞吐量    100M/s
累計回放驗證事件    10^12
Divergence 自動定位率    100%
Divergence 首次差異定位時間    ≤1 s
任意 Checkpoint 狀態重建    100%
相同邏輯事件序不同排程結果一致率    100%
P2 — Alpha Factory 研究工業化
20. Backtest Engine
量化指標    最終目標
Tick-level Backtest 吞吐量    100M/s
批次向量化 Screening 吞吐量    1B/s
單核心效能提升（固定基準）    100×
平行運算效率（固定 16 核）    ≥95%
每日參數搜尋試驗    1M
Backtest Cache Hit Rate    ≥99%
相同輸入回測一致性    100%
回測成本模型納入率    100%
撮合模型契約測試    10^8
Look-ahead Bias    0
未宣告 Synthetic Equity    0
每日完整回測失敗率    ≤0.01%
21. Cost / Latency Calibration
量化指標    最終目標
交易成本模型覆蓋率    100%
Broker Operation 分類覆蓋率    100%
Broker 延遲 P95 預測相對誤差    ≤5%
Broker 延遲 P99 預測相對誤差    ≤10%
Slippage 預測 MAE    ≤0.2 tick
Fee / Tax 計算一致性    100%
成本模型校準頻率    每交易日
Latency Stress Profiles    1,000
Cost Sensitivity Scenarios    1,000
未經校準模型進入正式 Promotion    0
22. Statistical Validation
量化指標    最終目標
FDR 控制目標    ≤0.1%
Statistical Power（預設效應量）    ≥95%
Probability of Backtest Overfitting    ≤1%
Purged Walk-forward 有效 Folds    20
Bootstrap Resamples    100K
獨立樣本外交易日（依策略）    ≥250
獨立樣本外交易數（依策略）    ≥20,000
參數鄰域壓力組合    1,000
成本壓力測試    5×
延遲壓力測試    5×
缺失資料錯誤判定 PASS    0
Underpowered 結果錯誤判定 KILL    0
全搜尋試驗計數完整率    100%
23. Alpha Registry / Evidence
量化指標    最終目標
Alpha Registry 容量    100M
每日 Evidence Ingestion    1M
Alpha Provenance 完整率    100%
Evidence Hash Verification    100%
Registry Lookup P99    ≤1 ms
歷史裁決可追溯率    100%
跨版本失效研究辨識率    100%
缺陷修復後 Stale Run 辨識時間    ≤1 s
未經授權修改研究證據    0
正式研究證據遺失    0
24. Alpha Candidate Generator
量化指標    最終目標
每日原始公式生成    1M
每日合法獨立候選    200K
每日統計 Screening    100K
每日成本感知快速回測    10K
每日文獻驅動假說    100
候選 Schema 合法率    ≥99.99%
已知公式精確去重率    100%
近似重複因子辨識 Recall    ≥99.9%
候選生成失敗率    ≤0.01%
新因子家族探索／月    100
已證偽同條件假說重複研究    0
25. Combinatorial Search / Genetic Programming
量化指標    最終目標
可表達搜尋空間    10^12
每日實際 Unique Evaluations（含快速代理評分）    100M
每次 GP Search Population    100K
Evolution Generations    10,000
合法 Mutation 比例    ≥99.99%
合法 Crossover 比例    ≥99.99%
Semantic Duplicate Detection    ≥99.9%
重複運算節省率    ≥99%
搜尋結果 Seed 可重現性    100%
搜尋階段 OOS Holdout 洩漏    0
相對 Random Search 的有效發現效率    ≥10×
26. Research Pipeline / Alpha Factory
量化指標    最終目標
每日完整深度驗證    1,000
30 日平均研究任務完成率    ≥99.9%
新假說至初步結果 P95    ≤60 s
新假說至完整驗證 P95（資料已就緒）    ≤15 min
研究自動化率    100%
運算任務排隊 P95    ≤30 s
Research Worker 利用率    ≥95%
Worker 故障後自動續跑成功率    100%
研究資源造成 Production SLO 違規    0
單位完整驗證運算成本改善    100×
Evidence 完整寫入率    100%
每日研究報告產出率    100%
27. Alpha Knowledge Base
量化指標    最終目標
文獻及研究知識索引容量    1M
每日文獻解析能力    2,000
研究結論引用完整率    100%
已知失敗原因分類覆蓋率    100%
相似失敗假說搜尋 Recall@10    ≥99%
知識查詢 P99    ≤100 ms
結論與 Evidence 一致率    100%
新研究自動連結既有知識    ≥99.9%
未標記失效或過時研究    0
28. Shadow / Canary / Promotion
量化指標    最終目標
同時運行 Shadow 策略容量    1,000
Canary 監控覆蓋率    100%
Promotion Gate 遵循率    100%
Shadow Decision Parity    ≥99.99%
重大策略異常偵測 P99    ≤100 ms
Canary Rollback 本地生效    ≤10 ms
未授權實盤晉升    0
缺乏 Evidence 的晉升    0
實盤版本與研究版本一致率    100%
策略隔離故障外溢    0
P3 — 智慧執行與交易獲利
29. TCA Engine
量化指標    最終目標
每筆交易 TCA 覆蓋率    100%
Implementation Shortfall 歸因率    100%
PnL Attribution 殘差（固定基準）    ≤0.01%
Taker Slippage P50    ≤0.2 tick
Taker Slippage P95    ≤1 tick
手續費與 Broker 報表一致率    100%
交易稅計算正確率    100%
即時 TCA 更新延遲 P99    ≤10 ms
收盤後完整報告產出（資料就緒後）    ≤10 s
異常交易成本自動定位率    ≥99.9%
TCA 成本分解項目容量    20+
30. Fill Probability / Queue Position Model
量化指標    最終目標
Fill Probability Model AUROC    ≥0.90
Brier Skill Score（相對基準）    ≥0.5
Expected Calibration Error    ≤2%
回測／實盤 Fill Rate 相對偏差    ≤5%
Time-to-fill 預測誤差改善    ≥75%
Queue Model Inference P99    ≤1 μs
模型歷史驗證訂單數    1M
Market Regime Calibration 覆蓋容量    50
Queue Model 更新頻率    每交易日
Fill Model Drift 自動偵測率    ≥99.9%
31. Execution Optimizer
量化指標    最終目標
Execution Decision P99    ≤1 μs
Implementation Shortfall 改善（相對基準）    ≥50%
Adverse Selection 降低（相對基準）    ≥50%
無效 Cancel / Replace 減少率    ≥80%
Net Edge 保留率（正 Gross Edge）    ≥90%
Execution Policy 測試情境    10,000
Broker Rate Limit 安全遵循    100%
未授權交易頻率提升    0
執行決策 Explainability    100%
32. Strategy Runner
量化指標    最終目標
同時運行策略容量    1,000
單策略 Decision P99    ≤1 μs
Strategy Evaluation 吞吐量    10M/s
Signal-to-Intent P99    ≤2 μs
Strategy Exception 隔離率    100%
策略事件遺失    0
非法跨策略部位存取    0
Feature Shared Cache 命中率    ≥99.9%
策略狀態重建一致性    100%
連續 Soak Test    90 天
33. Portfolio Optimizer
量化指標    最終目標
Alpha Portfolio 管理容量    1,000
Covariance Matrix 更新    ≤100 ms
Portfolio Optimization P99    ≤500 ms
Alpha 平均絕對相關性目標    ≤0.1
Portfolio OOS Sharpe（研究願景）    ≥5
Portfolio Sortino（研究願景）    ≥8
Calmar Ratio（研究願景）    ≥10
Maximum Drawdown（研究願景）    ≤2%
Portfolio Profit Factor（研究願景）    ≥3
單一 Alpha 風險貢獻上限（依可行性）    5%
Portfolio Capacity Stress Scenarios    1,000
組合風險限制違規    0
34. Alpha Decay Monitor
量化指標    最終目標
同時監控 Alpha 容量    10,000
統計監控更新頻率    1 min
明顯 Edge Decay 偵測目標    ≤30 min
已知衰減情境偵測 Recall    ≥99%
錯誤衰減告警率    ≤0.1%
Regime Shift 自動分類準確率    ≥95%
失效策略隔離流程完整率    100%
未經授權策略重新啟用    0
Alpha 衰減原因歸因率    ≥99%
P4 — 極限效能與運算基礎設施
35. Core / EventBus / IPC
量化指標    最終目標
RingBuffer Publish P99    ≤50 ns
RingBuffer Consume P99    ≤50 ns
單生產者單消費者吞吐量    100M/s
多消費者 EventBus 吞吐量    50M/s
跨核心 IPC P99    ≤200 ns
Hot Path Heap Allocation    0
Hot Path Blocking I/O    0
Hot Path Lock Contention    0
Data Copy 次數    0
Bus Overflow    0
未偵測 Consumer Gap    0
36. Hot Path End-to-end Latency
量化指標    最終目標
Tick-to-order P50    ≤500 ns
Tick-to-order P95    ≤800 ns
Tick-to-order P99    ≤1 μs
Tick-to-order P99.9    ≤3 μs
Tick-to-order P99.99    ≤5 μs
Tick-to-order P99.999    ≤10 μs
P99／P50 Jitter Ratio    ≤2
交易時段 Hot Path GC Pause    0
滿載 P99 惡化幅度    ≤1%
效能回歸容忍度    ≤1%
37. Parallel Computing / Storage
量化指標    最終目標
ClickHouse 寫入吞吐量    10M/s
歷史資料掃描吞吐量    10 GB/s
跨 Worker 資料傳輸效率    ≥95%
歷史資料容量規模    1 PB
常用研究查詢 P95    ≤100 ms
平行 Worker 數量    256
Worker 排程額外負擔    ≤0.1%
CPU 平行化效率    ≥95%
研究資料 Cache Hit Rate    ≥99.9%
研究運算對實盤 P99 影響    ≤0.1%
30 天非預期記憶體增長    0
P5 — 自治營運與自主研究工程
38. Autonomous SRE / Operations
量化指標    最終目標
平台可控服務可用率    ≥99.9999%
連續例行無人值守    365 天
MTTD    ≤100 ms
標準本地故障 MTTR    ≤1 s
可恢復故障自愈率    ≥99.99%
故障根因分類準確率    ≥99.9%
自動修復誤動作率    ≤0.01%
Chaos Scenario Library    10,000
每日自動健康檢查容量    10,000
故障注入回歸驗證    每次變更（隔離環境）
人工例行維護    0
P0 資金安全事故    0
自動重啟造成部位不一致    0
未授權自動解除 HALT    0
容量預測時間跨度    90 天
磁碟容量預測誤差    ≤5%
Runbook 自動化覆蓋率    ≥99.9%
39. Autonomous AI Research & Engineering
量化指標    最終目標
每日自主研究任務    1,000
每日自主工程實驗    100
每日自動效能實驗    1,000
平行研究 Agent 數量    100
Agent 任務可驗證完成率    ≥99.9%
Agent 結論具備 Evidence    100%
Agent Code Review 有效缺陷 Recall    ≥99%
Agent Code Review Precision    ≥98%
自動產生測試的 Mutation Score    ≥98%
已知無效研究重複執行率    ≤0.1%
Agent 任務失敗後續跑成功率    ≥99.9%
每季單位研究成本改善目標    ≥30%
錯誤 Evidence 進入正式 Registry    0
Agent 未授權修改 Production    0
Agent 未授權修改風控參數    0
P6 — 下一代量化平台
40A. Machine Learning Alpha
量化指標    最終目標
每日 ML Model Trials    10K
模型線上 Inference P99    ≤1 μs
ML Factor Registry 容量    10,000
Feature Leakage    0
Training Reproducibility（宣告容差）    100%
訓練至 Shadow 部署準備時間    ≤30 min
Model Drift 偵測 Recall    ≥99%
Dataset / Model Version 追溯    100%
40B. Reinforcement Learning Market Making
量化指標    最終目標
模擬訓練 Transition 數    10^10
Simulator 吞吐量    10M/s
Policy Inference P99    ≤1 μs
Unseen Market Stress Scenarios    10,000
相對傳統策略風險調整淨利改善（願景）    ≥50%
Reward Hacking 已知案例漏檢    0
RL Policy 風控越界    0
40C. Options / Greeks Engine
量化指標    最終目標
Greeks 計算吞吐量    10M/s
單合約 Greeks P99    ≤100 ns
同時監控選擇權合約容量    10,000
Volatility Surface 更新    ≤10 ms
Implied Volatility 數值誤差    ≤10^-6
Multi-leg Order Safety Tests    10^9
Greeks Exposure 違規    0
未授權單腿曝險    0
40D. Cross-instrument / Multi-market
量化指標    最終目標
同時建模商品關係    1,000
Cross-instrument 時間對齊誤差    ≤10 μs
Cross-instrument Feature P99    ≤1 μs
同時管理交易組合容量    5,000
Hedge Ratio 更新延遲    ≤10 ms
跨商品交易狀態追溯率    100%
未納入風控的跨商品曝險    0
