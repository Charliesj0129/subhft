# alpha — Alpha Governance Pipeline

> **Package**: `src/hft_platform/alpha/`
> **Runtime Plane**: Research/Operations
> **Files**: 37 direct `.py` (57 recursive, incl. `_sub_gates/`)

## Overview

6-gate alpha governance pipeline: from data validation through paper trading to production canary. Float permitted in this module (offline-only, Alpha Module Float Exception).

## Gate Pipeline

| Gate | Check | Module |
|------|-------|--------|
| **A** | Manifest + data-field + complexity | `validation.py::run_gate_a` |
| **B** | Per-alpha pytest execution | `validation.py::run_gate_b` |
| **C** | Standardized backtest + scorecard | `validation.py::run_gate_c` |
| **D** | Sharpe/drawdown thresholds | `promotion.py::_evaluate_gate_d` |
| **E** | Shadow session + execution quality; paper-trade governance (see below) | `promotion.py::_evaluate_gate_e` |
| **Canary** | Canary monitor; state set NOT VERIFIED | `canary.py` (`CanaryMonitor`) |

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `validation.py` | `run_gate_a`, `run_gate_b`, `run_gate_c` | Gates A-C |
| `promotion.py` | `_evaluate_gate_d`, `_evaluate_gate_e`, `_evaluate_gate_f` | Gates D-F and promotion |
| `canary.py` | `CanaryMonitor`, `CanaryStatus` | Canary monitoring |
| `experiments.py` | `ExperimentTracker`, `ExperimentRun`, `PaperTradeSession` | Experiment and paper-session tracking |
| `pool.py` | `AlphaPool` | Active alpha management |
| `paper_trade_batch.py` | `batch_record_sessions`, `discover_gate_d_candidates` | Paper-trade batch session management (Gate E governance) |
| `screener.py` | `ScreenResult` | Alpha screening |
| `audit.py` | `log_gate_result`, `log_promotion_result` | Gate and promotion audit logging |
| `latency_audit.py` | `LatencyAuditResult` | Execution latency audit |

## Usage

```bash
uv run hft alpha validate <alpha_id>  # Run gates A-C
uv run hft alpha promote <alpha_id>   # Run gates D-E
uv run hft alpha canary <alpha_id>    # Canary monitor for promoted alphas
```

## Paper-Trade Governance (Gate E)

- `make research-record-paper`, `make research-summarize-paper`, `make research-check-paper-governance`
- `research/tools/paper_autofill.py`, `research/tools/paper_trade.py`
- `uv run hft alpha paper-trade-batch`

## Research Artifacts

Located in `research/alphas/<alpha_id>/` (directory exists). The artifact names previously listed here (`manifest.yaml`, `backtest_results/`, `scorecard.json`) are NOT VERIFIED in this pass.

## Float Exception

Per `AGENTS.md` (research governance): float is for offline metrics only, not live accounting. The Precision Law (Law 4) applies to live trading paths. The "Architecture Governance Rule 11" citation is NOT VERIFIED.
