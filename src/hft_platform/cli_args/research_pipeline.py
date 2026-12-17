"""Argument contract shared by the platform and research pipeline CLIs."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

STANDARD_VALIDATION_PROFILE = "standard"
VM_UL6_VALIDATION_PROFILE = "vm_ul6"
VM_UL6_STRICT_VALIDATION_PROFILE = "vm_ul6_strict"
VM_UL6_STRICT_V2_VALIDATION_PROFILE = "vm_ul6_strict_v2"
# Governed (strict-mode) runs use this profile unless one is named.
GOVERNED_DEFAULT_VALIDATION_PROFILE = VM_UL6_STRICT_V2_VALIDATION_PROFILE
# Relative to --project-root.
DEFAULT_OUT_DIR = "outputs/research_pipeline"
DEFAULT_EXPERIMENTS_DIR = "research/experiments"
DEFAULT_ALLOWED_DATA_ROOTS: tuple[str, ...] = (
    "research/data/raw",
    "research/data/interim",
    "research/data/processed",
    "research/data/hbt_multiproduct",
)


def add_common_research_pipeline_args(
    cmd: argparse.ArgumentParser,
    *,
    strict: bool,
    handler: Callable[[argparse.Namespace], Any],
) -> None:
    """Register the canonical research-pipeline arguments and handler."""
    cmd.add_argument(
        "--validation-profile",
        choices=(
            STANDARD_VALIDATION_PROFILE,
            VM_UL6_STRICT_V2_VALIDATION_PROFILE,
            VM_UL6_STRICT_VALIDATION_PROFILE,
            VM_UL6_VALIDATION_PROFILE,
        ),
        default=None,
        help=(
            "Validation profile, loaded from config/research/profiles/<name>.yaml. "
            "Default: vm_ul6_strict_v2 for governed (strict) runs, standard (exploratory, "
            "never promotable) otherwise. A strict run refuses standard. vm_ul6_strict is "
            "the frozen v1 profile; vm_ul6 is a deprecated alias for it."
        ),
    )
    cmd.add_argument("--alpha-id", required=True, help="Alpha id under research/alphas/<alpha_id>")
    cmd.add_argument("--owner", required=True, help="Promotion owner")
    cmd.add_argument("--data", nargs="+", required=True, help="Input data paths for Gate A-C validation")
    # Path defaults are None and filled from the repo root by research.pipeline,
    # so a run behaves the same whatever the cwd. Paths given here are used as given.
    cmd.add_argument("--project-root", default=None, help="Project root path (default: the repo root)")
    cmd.add_argument(
        "--out-dir",
        default=None,
        help="Output directory for pipeline reports (default: <project-root>/outputs/research_pipeline)",
    )
    cmd.add_argument(
        "--experiments-dir",
        default=None,
        help="Experiment base directory (default: <project-root>/research/experiments)",
    )

    cmd.add_argument("--is-oos-split", type=float, default=0.7)
    cmd.add_argument("--signal-threshold", type=float, default=0.3)
    cmd.add_argument("--max-position", type=int, default=5)
    cmd.add_argument("--min-sharpe-oos-gate-c", type=float, default=0.0)
    cmd.add_argument("--max-abs-drawdown-gate-c", type=float, default=0.3)
    cmd.add_argument("--min-turnover-gate-c", type=float, default=1e-6)
    cmd.add_argument("--pytest-timeout-s", type=int, default=300)

    cmd.add_argument("--latency-profile-id", default="sim_p95_v2026-02-26")
    cmd.add_argument("--local-decision-pipeline-latency-us", type=int, default=250)
    cmd.add_argument("--submit-ack-latency-ms", type=float, default=36.0)
    cmd.add_argument("--modify-ack-latency-ms", type=float, default=43.0)
    cmd.add_argument("--cancel-ack-latency-ms", type=float, default=47.0)
    cmd.add_argument("--live-uplift-factor", type=float, default=1.5)
    cmd.add_argument("--stat-pvalue-threshold", type=float, default=0.1)
    cmd.add_argument("--min-stat-tests-pass", type=int, default=2)
    cmd.add_argument("--bootstrap-samples", type=int, default=1000)
    cmd.add_argument("--opt-signal-threshold-min", type=float, default=0.05)
    cmd.add_argument("--opt-signal-threshold-max", type=float, default=0.6)
    cmd.add_argument("--opt-signal-threshold-steps", type=int, default=8)
    cmd.add_argument("--opt-objective", default="risk_adjusted")
    cmd.add_argument("--opt-max-is-oos-gap", type=float, default=1.0)
    cmd.add_argument("--opt-min-neighbor-objective-ratio", type=float, default=0.6)
    cmd.add_argument("--opt-min-deflated-sharpe", type=float, default=-0.1)
    cmd.add_argument(
        "--allowed-data-roots",
        nargs="+",
        default=None,
        help=(
            "Allowed dataset roots for strict data governance "
            f"(default: {', '.join(DEFAULT_ALLOWED_DATA_ROOTS)} under <project-root>)."
        ),
    )
    cmd.add_argument(
        "--required-data-provenance-fields",
        nargs="*",
        default=[],
        help=(
            "Optional metadata keys required in each dataset sidecar when data governance is enforced "
            "(example: source generator seed created_at)."
        ),
    )
    cmd.add_argument(
        "--data-ul",
        type=int,
        default=2,
        help="Minimum metadata validation tier (VM-UL1..VM-UL6) used by Gate A data governance checks.",
    )
    cmd.add_argument("--stress-latency-multiplier", type=float, default=1.5)
    cmd.add_argument("--stress-fee-multiplier", type=float, default=1.5)
    cmd.add_argument("--min-stress-sharpe-ratio", type=float, default=0.5)
    cmd.add_argument("--stress-drawdown-limit-multiplier", type=float, default=1.25)

    cmd.add_argument("--shadow-sessions", type=int, default=0)
    cmd.add_argument("--min-shadow-sessions", type=int, default=5)
    cmd.add_argument("--drift-alerts", type=int, default=0)
    cmd.add_argument("--execution-reject-rate", type=float, default=0.0)
    cmd.add_argument("--max-execution-reject-rate", type=float, default=0.01)
    cmd.add_argument(
        "--paper-trade-summary",
        default=None,
        help="Optional JSON summary path for paper-trade governance (Gate E strict mode).",
    )
    cmd.add_argument(
        "--replay-parity-report",
        action="append",
        default=[],
        help="report.json from `hft run --mode replay` over a shadow session (repeatable; Gate E, ADR-003).",
    )
    cmd.add_argument("--replay-strategy-id", default=None, help="Runtime strategy id the replay reports name.")
    cmd.add_argument("--replay-strategy", default=None, help="Runtime strategy module:Class the reports replayed.")
    cmd.add_argument("--min-paper-trade-calendar-days", type=int, default=7)
    cmd.add_argument("--min-paper-trade-trading-days", type=int, default=5)
    cmd.add_argument("--min-paper-trade-session-minutes", type=int, default=30)
    cmd.add_argument("--min-sharpe-oos-gate-d", type=float, default=1.0)
    cmd.add_argument("--max-abs-drawdown-gate-d", type=float, default=0.2)
    cmd.add_argument("--max-turnover-gate-d", type=float, default=2.0)
    cmd.add_argument("--max-correlation-gate-d", type=float, default=0.7)
    cmd.add_argument("--canary-weight", type=float, default=None)
    cmd.add_argument(
        "--rust-module-name",
        default=None,
        help="Optional rust module override used by Gate F readiness check.",
    )
    cmd.add_argument(
        "--rust-parity-test-path",
        default="",
        help="Ignored: project Rust support was removed; kept so existing commands still parse.",
    )
    cmd.add_argument("--rust-parity-timeout-s", type=int, default=180)
    cmd.add_argument(
        "--enforce-rust-benchmark-gate",
        action="store_true",
        help="Enable benchmark regression command in Gate F.",
    )
    cmd.add_argument(
        "--rust-benchmark-cmd",
        default=(
            "uv run python tests/benchmark/perf_regression_gate.py "
            "--baseline tests/benchmark/.benchmark_baseline.json "
            "--current benchmark.json "
            "--threshold 0.10"
        ),
    )

    if strict:
        cmd.add_argument(
            "--validate-only",
            action="store_true",
            help=(
                "Stop after validation: Gates A-C run governed and are sealed, and this run's promotion step "
                "never runs. The sealed result stays in the evidence root, where a later `hft alpha promote` "
                "can still act on a PASS. A KILL verdict is still recorded."
            ),
        )
    if not strict:
        cmd.add_argument("--skip-gate-b-tests", action="store_true")
        cmd.add_argument("--no-promote", action="store_true", help="Stop after validation and skip promotion.")
        cmd.add_argument("--force-promote", action="store_true")
        cmd.add_argument(
            "--allow-audit-warnings",
            action="store_true",
            help="Do not fail pipeline when audit has warnings.",
        )
        cmd.add_argument(
            "--allow-gate-fail",
            action="store_true",
            help="Return 0 even when validation/promotion gates fail.",
        )

    cmd.set_defaults(func=handler)
