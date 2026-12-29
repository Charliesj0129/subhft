# ROADMAP — TAIFEX 深度量化平台 2 年成長路線圖

> **願景**：個人散戶 × 單機部署，專注 TAIFEX 一個市場做到極致 — 100+ 策略、極低延遲、全自動化 24/7 無人值守運維。
>
> Rust 已於 2026-11-23 移除（記憶：rust_core_removed_and_ruleset_check_dropped_2026_11_23）；本路線圖沒有 Rust 工作項。
>
> **量化基準**：`docs/roadmap/metrics-spec-t3.md`（SUBHFT T3 Extreme：P0–P6 共 40 個工作單元、462 項原始指標）。規格是規劃目標，不是實測；§0 保留歷史基準。P0 的逐項證據見 [單元 01](docs/roadmap/p0/unit-01.md) 至 [單元 10](docs/roadmap/p0/unit-10.md)，每列分開記錄本機與正式路徑的狀態。
>
> **P0 驗收**　`make p0-evidence-check` 核對 118 個原始目標、證據表與命令引用的檔案。它只統計已記錄的結果。另以 `make harness-check` 重跑關鍵回歸與因果追蹤探針，`make ci` 執行完整單元測試和覆蓋率檢查。現有的生產欄 `MET` 僅涵蓋單元 05 的 Python 部位容量測試，未驗證部署。
>
> **起步 LOC（舊指標）**：2026-04 起步，核心代碼 ~95K 行（Python 88K + Rust 7.5K，Rust 已於 2026-11-23 移除），測試 175K 行，研究 176K 行，總計 ~67.6 萬行。
> 2026-10-10 重新量測見〈LOC 成長曲線〉。
>
> **目標**：2028-04 達到 ~250 萬行級別完整系統，涵蓋 Alpha 工廠、智慧執行、自治運維三大支柱。LOC 只是規模的粗略代理，
> 不是進度指標；進度以各 Phase 里程碑的實際結果為準。
>
> 版本：v4.0 | 更新日期：2026-11-29（基準改為 T3 規格；Phase 1 結算沿用 2026-10-10；30 天任務為提案，待 Charlie 確認）
> 整理（2026-11-29）：Phase 2 自 2026-10 起進行中；§6 的 30 天任務截止日（10-22、11-09）已過，各條執行結果未核對，待 Charlie 更新或改寫。

---

## 0. 量化基準（T3 Extreme）

本路線圖的基準是 `docs/roadmap/metrics-spec-t3.md` 的工作單元（規格自述 40 個；逐條列為 43 列：11–12 是 Shioaji、Fubon 分別驗收的兩個單元，40 拆為 40A–40D）；規格是規劃目標，不是實測，投資績效屬研究願景，外部 Broker 延遲受券商與網路限制。下表每個單元只列一個代表指標（取與資金安全或延遲最相關者），目標值照抄規格。「目前基準」只收有來源的數字，沒有證據就寫未量測，不猜。狀態詞：**已量測**＝有量測值，註明來源；**部分**＝只量到一部分，或缺陷已修但現況未量測；**未量測**＝沒有證據；**已知缺陷**＝已知且未修，引用記憶條目。記憶條目可能過期，引用時附日期；repo 側核對基於本機 `8b161b128`（落後 origin/main 58 個 commit，2026-11-29）。

| 單元 | 代表指標（目標） | 目前基準 | 狀態 | 證據 |
|------|------------------|----------|------|------|
| 01 | 關鍵告警漏報（0） | THESHOW 只載入 `rules.yaml`，兩條 SLO 告警讀不到 `slo:*` 序列，不可能觸發（2026-11-09，之後未重新核對）；module-level counter 在 `/metrics` 缺席（2026-10-22）；執行類告警 #751 部署後 2→0（2026-11-28） | 已知缺陷 | 記憶：theshow_slo_alerts_dead_and_order_slo_noisy_2026_11_09；記憶：module_level_prometheus_metrics_are_unregistered_at_startup（2026-10-22）；記憶：deploy_alerts_751_and_cleanup_2026_11_28 |
| 02 | 價格及數量精度錯誤（0） | 已修一例：日損門檻換算多除一次 point_value，設定 500 NTD 卻在 50 NTD 觸發（2026-08-21；PR #440 已部署，並在正式機容器內驗證）；總錯誤數未量測 | 部分 | 記憶：daily_loss_limits_are_enforced_10x_too_tight（2026-08-21） |
| 03 | 終態確認後 Pending Slot 釋放 P99（≤100 μs） | 未量測延遲。相近缺陷：閘道 `ExposureStore` 的預留曝險在成交／撤單路徑沒有釋放呼叫（本機樹 `8b161b128` grep，2026-11-29：只剩閘道自身預送失敗分支與 TTL 迴圈），限制預設 0 故潛伏；THESHOW 自 2026-11-19 `ORDER_MODE=disabled`，無實單送出 | 已知缺陷 | 記憶：gateway_exposure_is_never_released_on_fill_or_cancel（2026-10-15）；記憶：theshow_quote_only_paper_since_2026_11_19 |
| 04 | 成交永久遺失（0） | DLQ 重試曾把已解析成交當重複丟掉（記憶標 OPEN，2026-10-17）；repo 已於 `6e49aa9c2`（2026-10-23）改為套用部位後才登記 dedup key，記憶已過期；遺失筆數未量測，THESHOW `hft.fills` 最後一列為 2026-11-19 | 部分 | 記憶：a_retry_dedups_against_the_registration_its_own_failure_made（2026-10-17）；repo：`src/hft_platform/execution/router.py`、`tests/unit/test_position_truth.py` |
| 05 | Position Accounting 正確率（100%） | 2026-08-23 找到成交 dedup checkpoint 的 3 個缺陷（事件迴圈 fsync、節流丟寫、牆鐘節流），皆導致重啟後重複計入部位；PR #446 已修（`flush_fill_dedup` 在本機樹存在）；正確率未量測 | 部分 | 記憶：fill_dedup_checkpoint_three_defects（2026-08-23） |
| 06 | 錯誤自動修正部位（0） | 2026-09-02／03 實測 `reconciliation_auto_corrected_total{symbol="TMFI6"}` 6→19，每次刪掉 R47 的真實部位（PR #473 已修）；該指標在本機樹 `config/` 內沒有告警規則（grep，2026-11-29）。2026-12-26 本機：部位與券商不一致時保留兩邊帳本並維持 HALT，不再自動改用券商部位；只有身分完整、歸屬單一策略且能解釋全部差異的券商成交才補入（Shioaji 開機時），120 組隨機歷程與獨立帳本一致。未連真實券商，正式環境未量測 | 部分 | 記憶：reconciliation_deleted_the_platforms_own_positions（2026-09-03）；[單元 06](docs/roadmap/p0/unit-06.md)（2026-12-25）；`tests/unit/test_position_conflict.py`、`tests/unit/test_proven_repair.py` |
| 07 | Risk Evaluation P99（≤1 μs） | 未量測 P99；perf gate 的 `risk_run_approve_us_per_intent` 平均 13.96 μs（CI runner，2026-07-26；平均值，非 P99）。2026-12-25 本機：核心決策 `risk_decide_new` P99 143–208 ns（三次、各 100 萬筆、綁單一 CPU 的共用主機），只含核心決策，不含 Python 風控路徑；最後幾個 commit 之後未重測，正式環境未量測 | 部分 | 記憶：darwin_perf_gate_single_sample_flaky（2026-07-26）；[單元 07](docs/roadmap/p0/unit-07.md)（2026-12-25） |
| 08 | HALT 後違規新增曝險（0） | 2026-08-21 日損 HALT 震盪 12 個循環內，`hft.orders`／`hft.fills` 皆 0 列（SIM 模式；PR #440 已修震盪）；策略 quarantine 自 2026-09-01 起重啟後還原（PR #460，`strategy_quarantines_restored` 在本機樹存在）；一般情形未量測。2026-12-26 本機模擬券商：逐一測試每條送單路徑，HALT 後沒有增加曝險的單送出；10,405 個 HALT 原因經 SIGKILL 後全數還原。斷電、真實券商與正式環境未測 | 部分 | 記憶：stormguard_halt_oscillates_and_burns_the_restart_budget（2026-08-21）；記憶：a_restart_is_an_unauthenticated_rearm（2026-08-25）；記憶：telegram_stop_is_dead_on_both_ends（2026-10-16，已過期：`d99479fba`，2026-10-24，`/stop` 改寫 kill switch）；[單元 08](docs/roadmap/p0/unit-08.md)（2026-12-26）；`tests/unit/test_order_exit_invariants.py` |
| 09 | 關鍵交易資料永久遺失（0） | `hft.fills` 曾空 4 個月（已以 migration `20260821_001` 恢復欄位）；wal-loader 指標從未被 Prometheus 抓取，WAL Insert failed 比率無證據（2026-10-10）；永久遺失筆數未量測 | 部分 | ROADMAP Phase 1 結算 #2、#5 |
| 10 | 未授權生產部署（0） | `deploy.yml` 只剩 `workflow_dispatch`（PR #410，2026-08-10；本機樹已核對），但 production environment 仍無保護規則（2026-08-10）。2026-10-03 稽核：prod 依賴 12 個不重複 advisory、zizmor 5 high（稽核未給嚴重度分級，之後未重掃）。perf gate 單樣本不穩已修，flaky 率、mutation score 未量測；覆蓋率底線 整體 70%／新程式 80%／熱路徑 90%（AGENTS.md），實測未量測（`outputs/` 無覆蓋率報告） | 部分 | 記憶：production_deploy_gate_is_a_comment_not_a_rule（2026-08-10）；記憶：security_audit_open_findings_2026_10_03；記憶：darwin_perf_gate_single_sample_flaky（2026-08-21）；記憶：a_mutation_harness_can_reuse_the_previous_mutants_pyc（2026-10-17） |
| 11 | 合約換月映射正確率（100%） | 2026-09-16 換月未重新綁定，R47 停單約 3 天（#510 之後修復）；2026-10-21 換月驗證為 §6 任務 3，結果未核對；外部 Broker 延遲挑戰目標（Submit Activation P99 ≤100 ms 等）未量測 | 部分 | ROADMAP Phase 1 結算 #3；§6 任務 3 |
| 12 | Broker Interface Contract 通過率（100%） | main 上富邦 adapter 與官方 futopt API 不一致（callback 名稱對不上，facade 仍用 stub；2026-11-20）；PR #735（`feat/fubon-neo-250`）HOLD：測試環境 `OrderAdapter` place／cancel 7/7 通過，未合併、未部署；通過率未量測；正式機使用 Shioaji | 已知缺陷 | 記憶：fubon_adapter_rewrite_todo_2026_11_20；記憶：fubon_neo_250_branch_test_env_verified_2026_11_23 |
| 13 | 持續行情吞吐量（10M/s） | 單進程實測可持續約 1.6k ev/s，繁忙秒負載 1,812 ev/s（THESHOW，2026-11-09～20）；設計目標 ~11.5k ev/s；bench 中只有 Python 3.14t × 4 workers 撐住 11,500 ev/s（每組一次，僅看方向）；60 交易日 burn-in 門檻 2026-10-10 未達成 | 已量測 | 記憶：md_capacity_target_2026_11_23；記憶：md_ab_bench_matrix_2026_11_24；ROADMAP Phase 1 結算 #4 |
| 14 | Normalization P99（≤200 ns） | 未量測 P99；normalize 階段均值 136→64 μs（2026-11-24 部署前後，夜盤，THESHOW 唯讀 2026-11-28）；`normalize_bidask` 占 busy 25%（py-spy 2026-11-24） | 部分 | 記憶：loop_stall_step_at_rust_removal_deploy_2026_11_24；記憶：theshow_pyspy_profile_2026_11_24 |
| 15 | BBO Update P99（≤200 ns） | 未量測 P99；`lob_only` 階段均值 20→42 μs（統計計算移入 Python LOB，2026-11-24 部署前後） | 部分 | 記憶：loop_stall_step_at_rust_removal_deploy_2026_11_24 |
| 16 | 重大資料缺陷漏報（0） | 2026-11-29 基線：已知缺陷注入 Recall 15/24（62.5%；樣本內上限），6 類缺陷無任何檢查（小時內缺口、選擇權 metadata 空白、strike 縮放、期貨單邊 BidAsk、合約月份缺口、`ohlcv_1m_state` 未重建）；真實資料上稽核跑不完：深度查詢的 `LIKE 'TXO%'` 未跳脫，clickhouse_connect 綁定時 `ValueError`（`93ac8e03f`，2026-10-06 起），跳脫後仍於單日 OOM（本機 CH 上限 9.31 GiB，閒置追蹤 4.15 GiB；4 次中 3 次），故 Precision 未量測；CH 掃描約 6.7M 列/s（`query_log`：1,558,035,958 列／231.4 s 查詢時間），離線 dedup 0.78M 列/s（單執行緒合成 1M 列）；最新報告 2026-08-23，無排程、不分商品；`hft.market_data` 3 次實體修補皆無機器可讀標記；+8h 修正的 8 個 FREEZE 快照列數與現行 partition 逐一相同（還原未實測） | 已知缺陷 | 本機量測 2026-11-29（CH 25.12.3，資料 2026-01-21～11-06，1,530,064,576 列）；`research/data_pipeline/quality.py:1426`；記憶：feed_duplicate_delivery_2026（2026-10-06） |
| 17 | 相同資料重建 Hash 一致性（100%） | 2026-11-16 真實資料探針：同一 run 於兩個行程、5 個固定日（3,388,809 列）比對 906 欄 0 差異，`rows_sha256` 相同；僅 maker lane，在本機分支 `feat/evidence-reproduce`（記憶未記載合併）；Provenance 完整率未量測 | 部分 | 記憶：research_capability_program_2026_11_14（含 2026-11-16 更新） |
| 18 | Feature Update P99（≤1 μs） | 未量測 P99；perf gate 的 `feature_engine_lob_update_us_per_event` 平均 30.5 μs（CI runner，2026-07-26）；`process_lob_update` 占 busy 10%（py-spy 2026-11-24） | 部分 | 記憶：darwin_perf_gate_single_sample_flaky（2026-07-26）；記憶：theshow_pyspy_profile_2026_11_24 |
| 19 | 固定輸入回放一致率（100%） | 未量測 | 未量測 | — |
| 20 | Tick-level Backtest 吞吐量（100M/s） | 未量測吞吐；MakerEngine `run_rolled` 約 23 s／交易日，單次 run 峰值記憶體數 GB（記憶記載 3–8 GB）；9 個並行曾兩度使開發機 WSL 當機（2026-11-07／08） | 部分 | 記憶：local_backtest_runs_need_memory_caps（2026-11-08） |
| 21 | Broker 延遲 P99 預測相對誤差（≤10%） | StormGuard 門檻以 2026-04-24 探測（P99 185.4 ms）校準；2026-09-14 實測 `api_place_order` P99 946.7 ms（5.1×），門檻過期；#532 後的 1500／2500 ms 是否合適未量測 | 部分 | 記憶：order_rtt_breaker_calibration_went_stale（2026-09-14） |
| 22 | Underpowered 結果錯誤判定 KILL（0） | judge OC benchmark v1（合成世界，maker lane，2026-11-14）：足量資料即 PASS 的世界被 KILL 14.4%（60 天時 40%），未達預登記目標；`derive_verdict` 把每個 FAIL 視為 powered；120 天 power 97.2%（僅計 Sharpe-8 類）；修正在本機分支（verdict rules v2，ADR-007 Proposed） | 已知缺陷 | 記憶：research_capability_program_2026_11_14 |
| 23 | Alpha Provenance 完整率（100%） | 2026-11-14 盤點：約 45 個既有結論無一達 A 級（sealed + command + commit + data fingerprint）；證據根目錄 0 筆受控 run；`defects.yaml` 僅收 10 筆（約 40 個已知研究錯誤） | 部分 | 記憶：research_capability_program_2026_11_14 |
| 24 | 每日合法獨立候選（200K） | 每日自動產出 ≥5 候選：未達成，無每日產出紀錄（2026-10-10）；單次 72 h 隨機挖礦於 31.8 h 評估 179,449 條表達式（2026-11-26；不是每日合法獨立候選） | 部分 | ROADMAP Phase 1 結算 #1；記憶：factor_mine_72h_run_2026_11_25 |
| 25 | 每日實際 Unique Evaluations（含快速代理評分）（100M） | 未量測每日數；同一次 31.8 h 挖礦 run 的 exit trials 共 41M（2026-11-26）；組合搜尋引擎有兩個已確認缺陷（無法 mutate、遇 reset 不分段） | 部分 | 記憶：factor_mine_72h_run_2026_11_25；ROADMAP Phase 1 結算 #1 |
| 26 | 每日完整深度驗證（1,000） | 受控 Gate C 真實資料 run：無（2026-11-16）；登記的 12 個 alpha（11 maker、1 taker）0 個通過 strict Gate A（paper_refs 未解析）；72 h 挖礦 holdout 已開啟，不可再用（2026-11-26） | 部分 | 記憶：research_capability_program_2026_11_14；記憶：factor_mine_72h_run_2026_11_25 |
| 27 | 研究結論引用完整率（100%） | citation audit 缺漏 `missing_any=93`（2026-04-12 記錄）；12 個登記 alpha 的 paper_refs 全未解析（2026-11-16） | 部分 | 記憶：research_capability_program_2026_11_14 |
| 28 | Promotion Gate 遵循率（100%） | 相關缺陷：Gate C 核心回撤檢查在 main 以「滾動峰值（下限 1e-9）」為分母，誠實 maker 在年化 Sharpe 3／6／10／16 時模擬僅 0.1%／2.6%／17%／52% 能通過；修正在本機分支 `fix/maker-core-drawdown`（ADR-010），未合併；首日虧損盲點待 Charlie 決定；遵循率未量測 | 已知缺陷 | 記憶：gate_c_core_drawdown_divides_by_running_peak（2026-11-16） |
| 29 | 每筆交易 TCA 覆蓋率（100%） | 未達成（2026-10-10）：`hft.fills` 曾空 4 個月、`trace_id` 空白；THESHOW `hft.fills`／`hft.orders` 最後一列為 2026-11-19 | 部分 | ROADMAP Phase 1 結算 #2；記憶：theshow_quote_only_paper_since_2026_11_19 |
| 30 | 回測／實盤 Fill Rate 相對偏差（≤5%） | R47 回測在實測延遲 395／59 ms 下 39 fills／31 天（約 1.3／天），SIM 在 2026-10 約 100–150／天；SIM 不是實盤，成交偏樂觀，偏差未量化 | 部分 | 記憶：r47_fill_level_pnl_decomposition_2026_11_06 |
| 31 | Net Edge 保留率（正 Gross Edge）（≥90%） | R47 TMFK6（SIM，2026-09-02～11-06）毛利 15.6 NTD／fill < 全額費用 21 NTD／fill，毛利不足以支付費用；SIM 成交偏樂觀，不當作 edge 證據 | 部分 | 記憶：r47_fill_level_pnl_decomposition_2026_11_06 |
| 32 | 同時運行策略容量（1,000） | 目前上線策略只有 R47（SIM 下單；2026-10-10）；THESHOW 自 2026-11-19 為 quote-only；容量上限未量測 | 部分 | ROADMAP Phase 1 結算 #2；記憶：theshow_quote_only_paper_since_2026_11_19 |
| 33 | Portfolio OOS Sharpe（研究願景）（≥5） | 未量測 | 未量測 | — |
| 34 | 已知衰減情境偵測 Recall（≥99%） | 未量測 | 未量測 | — |
| 35 | Hot Path Heap Allocation（0） | 本機 harness（`MarketDataService._process_raw`，400 檔，2026-11-28）：每個 bidask 事件的 GC 追蹤年輕物件 4.57→0.08（非配置次數），gc0 14.6→0.13 ms；對應修正（PR #755）已於 2026-11-28 部署，未經 Codex review；部署後 4 分鐘 `gc_gen0` 觀測值皆 ≤1 ms，gen2 與開盤後持續行為待查 | 部分 | 記憶：loop_stall_step_at_rust_removal_deploy_2026_11_24；記憶：md_bidask_deployed_no_codex_2026_11_28 |
| 36 | Tick-to-order P99（≤1 μs） | 未量測（端到端）；normalize_bidask 占 busy 25%（py-spy 2026-11-24）；每事件程序 CPU 約 589 μs，階段直方圖只涵蓋約 31%（2026-11-09～20）；`latest_hotpath_matrix.json`（2026-07-26）無量測值（`p95_us` 皆 0.0，`benchmark_pairs_empty`）；ExecutionLagHigh 屬行情突發擠壓事件迴圈，yield=1（#700）已部署（2026-11-13） | 部分 | 記憶：theshow_pyspy_profile_2026_11_24；記憶：md_capacity_target_2026_11_23；記憶：execution_lag_is_md_burst_starving_the_loop（2026-11-13）；`outputs/roadmap_execution/ws_g/latest_hotpath_matrix.json` |
| 37 | ClickHouse 寫入吞吐量（10M/s） | 未量測 | 未量測 | — |
| 38 | 連續例行無人值守（365 天） | 7 天目標在 2026-10-10 未達成（R47 幻影 `pending_sell` 只能重啟復原；換月未綁定停單約 3 天；每次部署皆人工批次）；目前可證的連續天數未量測 | 部分 | ROADMAP Phase 1 結算 #3 |
| 39 | Agent 結論具備 Evidence（100%） | 未量測 | 未量測 | — |
| 40A | Feature Leakage（0） | 未量測 | 未量測 | — |
| 40B | RL Policy 風控越界（0） | 未量測 | 未量測 | — |
| 40C | 未授權單腿曝險（0） | 未量測 | 未量測 | — |
| 40D | 未納入風控的跨商品曝險（0） | 未量測 | 未量測 | — |

狀態統計（共 43 列）：已量測 1、部分 27、未量測 9、已知缺陷 6。

---