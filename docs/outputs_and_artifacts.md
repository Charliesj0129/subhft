# 產物與保存期限

這份文件是「什麼可以進版控、留多久」的唯一規則。`tests/unit/test_repo_hygiene.py` 會檢查可以自動檢查的部分，
`.gitignore` 依同一套分類排列。ClickHouse、Prometheus 和主機日誌的保存期限在
[operations/data-retention-policy.md](operations/data-retention-policy.md)。

## 原則

1. 能少一個檔案就少一個。新檔案要有讀者：程式、測試、CI、部署或另一份文件指向它。
2. 同一份資訊只有一個權威來源，其他地方只放連結。
3. repo 只放正式產品和它的測試、設定、文件。開發過程的草稿、紀錄和輸出留在本機工作區。
4. 每種產物都有下表的保存期限。到期就刪，git 歷史就是備份。
5. 工具要有使用證據（CI、Makefile、排程、輸出或測試）才留下。

## 進版控的產物

| 種類 | 位置 | 保存期限 | 到期後 |
|------|------|----------|--------|
| 正式程式、測試、設定、部署檔 | `src/`、`tests/`、`config/`、compose、`ops/` | 有人用就保留 | 沒有引用就刪 |
| 測試固定資料 | `tests/fixtures/`、`research/experiments/_slice_d_fixtures/`、`research/backtest/q_hat_data/` | 跟著使用它的測試 | 測試刪了就一起刪 |
| 券商 SDK 介面快照 | `tests/golden/shioaji_sdk/` | 目前鎖定的版本，加上 `docs/runbooks/shioaji-release-decisions.yaml` 引用的證據 | 換版本時刪舊快照 |
| 效能基準種子 | `tests/benchmark/.benchmark_baseline.json` | 只留統計值，不留原始樣本；CI 用 `ci-benchmark-baseline` 分支上的滾動基準 | 重跑 `make benchmark-baseline` 覆寫 |
| 已淘汰的 alpha | `research/archive/` | 只留 `manifest.yaml`；沒有 manifest 的列在 `killed_without_manifest.jsonl` | 長期保留，供 `make research-similar-hint` 比對 |
| 研究證據 | `docs/research/evidence/` | 有 manifest 的 `paper_refs`、策略程式或設定引用它就保留 | 沒有引用就刪 |
| 一次性研究程式 | 不進 `main` | 留在功能分支；結論寫進 manifest 或 `docs/research/` | 結論確定後刪分支 |
| 一次性腳本、遷移腳本 | `scripts/` | 執行完就刪 | — |
| P0 路線圖探針 | `scripts/roadmap/` | `docs/roadmap/p0/` 還引用它就保留 | 沒有引用就刪 |
| 事故紀錄、ADR | `docs/incidents/`、`docs/adr/` | 長期保留，不改寫 | — |
| 交易所逐筆行情 | 不進版控，放本機 `research/data/` | — | 測試用產生的假資料；要用真資料的檢查在本機跑，例如 `make q-hat-check` |
| 論文全文、第三方程式 | 不進版控 | — | 只留自己的筆記和 arXiv 編號（`research/knowledge/`） |

單一檔案上限是 1 MB，沒有例外。

## 只留在本機的產物

| 種類 | 位置 | 保存期限 | 清理方式 |
|------|------|----------|----------|
| WAL | `.wal/` | 封存檔 7 天 | `make wal-archive-cleanup` |
| 執行期輸出與診斷 | `outputs/`、`reports/`、`log/`、`logs/` | 90 天 | 手動刪 |
| 研究資料集 | `research/data/` | raw 90 天；processed 跟著 alpha | `scripts/research_data_rotate.sh` |
| 研究執行輸出 | `research/experiments/runs/` | 90 天，metadata 保留 | `make experiment-gc` |
| 工具快取 | `.pytest_cache/`、`.mypy_cache/`、`.uv-cache/` 等 | 隨時可刪 | `make clean` |
| 工作目錄（worktree） | `~/hft_worktrees/<theme>` | 分支合併後 7 天 | `make workspace-gc`（先封存、驗證再刪） |

## 開發流程

- 每個功能一個分支，在自己的 worktree 開發，用 PR 合併；合併後 GitHub 自動刪除遠端分支。
- 草稿、代理人紀錄和實驗輸出放在 `.gitignore` 已涵蓋的位置，不要用 `git add -f`。
- 送 PR 前跑 `make pr-ready`。
