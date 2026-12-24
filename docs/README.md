# Documentation

New here: start with [Getting Started](guides/getting-started.md).

## Guides

| Doc | Description |
|-----|-------------|
| [Getting Started](guides/getting-started.md) | Step-by-step setup |
| [CLI Reference](guides/cli-reference.md) | `hft` commands and examples |
| [Config Reference](guides/config-reference.md) | Configuration files and keys |
| [Strategy Guide](guides/strategy-guide.md) | Strategy development |
| [Feature Guide](guides/feature-guide.md) | FeatureEngine flow and module behavior |
| [Feed Adapter](guides/feed-adapter.md) | Feed adapter internals |
| [HFTBacktest Integration](guides/hftbacktest-integration.md) | Backtest workflow |
| [Naming Conventions](guides/naming-conventions.md) | File, code and metric names |

## Architecture

| Doc | Description |
|-----|-------------|
| [Pipeline Chains](architecture/pipeline-chains.md) | End-to-end data flow, hop by hop |
| [Module Index](modules/README.md) | One document per package under `src/hft_platform/` |
| [Feature Engine Spec](architecture/feature-engine-lob-research-unification-spec.md) | Feature engine unification |
| [Shioaji Resilience](architecture/shioaji-client-resilience-decoupling-plan.md) | Shioaji client resilience and decoupling |
| [Latency Baseline](architecture/latency-baseline-shioaji-sim-vs-system.md) | Broker and system latency baseline |
| [Broad-except Inventory](architecture/hot-path-broad-except-inventory.md) | Why each hot-path broad `except` exists |
| [Custom Maker Backtest](architecture/why-custom-maker-backtest.md) | Why the maker backtest is our own |
| [Cluster Backlog](architecture/cluster-evolution-backlog.md) | Gateway and WAL separation milestones |
| [ADRs](adr/README.md) | Architecture decision records |

## Operations

| Doc | Description |
|-----|-------------|
| [Production Deployment](runbooks/deployment.md) | The only way to change the production host |
| [Stack From Scratch](operations/deployment.md) | Local and Docker deployment |
| [Runbooks](runbooks/README.md) | Incident response and routine procedures |
| [Env Vars Reference](operations/env-vars-reference.md) | Every `HFT_*` variable |
| [Observability](operations/observability.md) | Metrics and alerts |
| [Troubleshooting](operations/troubleshooting.md) | Common issues and fixes |
| [Change Control](operations/change-control.md) | Change approval process |
| [Cron Setup](operations/cron-setup-remote.md) | Host cron templates |
| [Data Retention](operations/data-retention-policy.md) | ClickHouse, Prometheus and log retention |
| [Risk Register](operations/long-term-risk-register.md) | Long-term operational risks |

## Research

| Doc | Description |
|-----|-------------|
| [Alpha Handbook](runbooks/alpha-development-workflow.md) | Lifecycle, verdicts, Gates A-F |
| [Research Notes](research/README.md) | Specs, evaluation contracts and kept evidence |

## Project

| Doc | Description |
|-----|-------------|
| [Artifacts and Retention](outputs_and_artifacts.md) | What may be tracked, where it lives and for how long |
| [ROADMAP](../ROADMAP.md) | Unattended-operation roadmap and gates |
| [Roadmap Evidence](roadmap/kpi-priority.md) | KPI priorities; P0 unit evidence is in `roadmap/p0/` |
| [Agent Harness](agent-harness/ablation-2026-12-09.md) | Measured effect of the agent rules and hooks |
| [Loop_v1 Charter](loop_v1_stabilization_charter.md) and [Log](loop_v1_stabilization_log.md) | Stabilization freeze |
| [Incidents](incidents/README.md) | Dated post-incident records; not rewritten |
