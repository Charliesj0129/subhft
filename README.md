# HFT Platform

台灣市場（TAIFEX 期貨／選擇權、TWSE）的事件驅動高頻交易平台：Shioaji／Fubon 雙券商、
ClickHouse、Prometheus 與 Python 熱路徑。這個 repo 涉及真實資金，也有一個受治理的
研究計畫（`research/`）：研究產出不會直接啟用實盤，必須經過 Gate、Canary、Shadow。

> 實盤引擎目前凍結在 `r47_tmf_v1`（loop_v1 L11），見
> [docs/loop_v1_stabilization_charter.md](docs/loop_v1_stabilization_charter.md)。

## 架構

```
Exchange -> BrokerFacade(Shioaji|Fubon) -> Normalizer -> LOBEngine -> FeatureEngine
  -> RingBufferBus -> StrategyRunner -> RiskEngine -> GatewayService -> OrderAdapter -> BrokerFacade
                                   \-> RecorderService -> WAL / ClickHouse
```

完整資料流與契約鏈（`OrderIntent -> RiskDecision -> OrderCommand -> FillEvent -> PositionDelta`）
在 [docs/architecture/pipeline-chains.md](docs/architecture/pipeline-chains.md)；模組索引在
[docs/modules/README.md](docs/modules/README.md)。

## 快速啟動（本機模擬）

```bash
uv sync --dev                 # 安裝依賴
cp .env.example .env          # 本機環境檔（不要提交，不要貼出內容）
uv run hft config build --list config/symbols.list --output config/symbols.yaml
uv run hft run sim            # 模擬模式
curl -fsS http://localhost:9090/metrics | head
```

`hft` 不在 PATH 時用 `uv run hft ...`。本機完整堆疊（ClickHouse、Redis、Prometheus…）用
`make start` / `make stop` / `make logs`。

**實盤與正式機**：`HFT_ORDER_MODE=live` 是真錢；正式機（THESHOW）的部署程序與本機完全不同
（不可 `git pull`、不可 `up -d`、不可 `docker compose restart`），一律照
[docs/runbooks/deployment.md](docs/runbooks/deployment.md) 並逐批取得人工核准。券商：預設
Shioaji；Fubon 設 `HFT_BROKER=fubon` 與 `HFT_FUBON_*`。

## 常用命令

`make help` 列出全部目標；以下是最常用的。

| 目的 | 命令 |
|------|------|
| 安裝開發環境 | `make dev` |
| 測試 | `make test`、`make test-all`、`make test-file FILE=...`、`make coverage` |
| 品質 | `make lint`、`make typecheck`、`make discipline`、`make dependency-boundary` |
| 合併前 | `make check`、`make ci`、`make pr-ready`（`ci` 加上 CI 在 PR 上額外跑的全部 make 目標；本機無法執行的會印 SKIPPED） |
| 運維檢查 | `make pre-market-check`、`make post-market-check`、`make recorder-status` |
| 效能 | `make benchmark`、`make hotpath-profile`、`make benchmark-compare` |
| 演練 | `make drill-ck-down`、`make drill-wal-pressure`、`make drill-recon-mismatch` |
| 研究 | `make research ALPHA=<id> OWNER=<you> DATA='<path>'`、`make research-scaffold ALPHA=<id>` |
| Agent 規則與 hooks 檢查 | `make harness-check` |

測試規範：新程式碼 ≥80% 覆蓋率、熱路徑 ≥90%（全域門檻 70%）；命名 `test_<behavior>_<scenario>`；
每個測試都要有 `assert`；不用固定 sleep。開發流程見 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 研究 Pipeline

```
generators -> Gate A -> B -> C -> D -> E -> canary -> shadow -> Live（registry 凍結）
```

研究流程只有一份手冊：[docs/runbooks/alpha-development-workflow.md](docs/runbooks/alpha-development-workflow.md)，
內含判定詞彙、Gate A–F 與門檻（依驗證 profile 宣告，Gate F 可標記 NOT_APPLICABLE）、證據根與工廠操作。入口：`make research ALPHA=<id> OWNER=<you> DATA='<path>'`。

## 設定與環境變數

設定依序覆蓋：`config/base/main.yaml` → `config/env/<mode>/main.yaml` → `config/settings.py`（本機）→
`HFT_*` 環境變數 → CLI。完整環境變數表（有檢查腳本守護）：
[docs/operations/env-vars-reference.md](docs/operations/env-vars-reference.md)。金鑰只放 `.env` 或環境變數，
不進程式碼、日誌、命令列參數或提交。

## 文件地圖

| 類別 | 文件 |
|------|------|
| 新手入門 | [docs/guides/getting-started.md](docs/guides/getting-started.md) |
| CLI／設定／策略／特徵 | [cli-reference](docs/guides/cli-reference.md)、[config-reference](docs/guides/config-reference.md)、[strategy-guide](docs/guides/strategy-guide.md)、[feature-guide](docs/guides/feature-guide.md) |
| 架構與模組 | [pipeline-chains](docs/architecture/pipeline-chains.md)、[模組索引](docs/modules/README.md) |
| 部署（正式機） | [docs/runbooks/deployment.md](docs/runbooks/deployment.md) |
| 從零建置堆疊 | [docs/operations/deployment.md](docs/operations/deployment.md) |
| 變更管理 | [docs/operations/change-control.md](docs/operations/change-control.md) |
| Runbooks／排錯 | [docs/runbooks/README.md](docs/runbooks/README.md)、[troubleshooting](docs/operations/troubleshooting.md) |
| 研究 | [研究手冊](docs/runbooks/alpha-development-workflow.md)、[research/README.md](research/README.md) |
| 產物與保存期限 | [docs/outputs_and_artifacts.md](docs/outputs_and_artifacts.md) |
| 路線圖 | [ROADMAP.md](ROADMAP.md) |
| 文件總索引 | [docs/README.md](docs/README.md) |

## 目錄

| 目錄 | 內容 |
|------|------|
| `src/hft_platform/` | 正式產品 |
| `config/`、`ops/`、`docker/` | 設定、監控、主機與映像檔 |
| `tests/` | 測試與固定資料 |
| `research/` | 離線研究，不會被實盤引擎載入 |
| `scripts/` | CI 檢查與運維工具，目錄見 [scripts/README.md](scripts/README.md) |
| `docs/` | 文件 |
| `agent_bench/` | 量測 AI agent 規則是否有效的工具 |

AI agent 的規則只有一份：[AGENTS.md](AGENTS.md)（`CLAUDE.md` 匯入它）。`.claude/` 的 hooks 會實際擋下紅線操作。

## 授權

[Apache License 2.0](LICENSE)。
