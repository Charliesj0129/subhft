from __future__ import annotations

import argparse
import json
import os
import warnings
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hft_platform.alpha._validation_profile import ValidationProfile, load_profile
from hft_platform.alpha.evidence import GovernedRunRefused, RunMode, require_governed
from hft_platform.alpha.paths import repo_path, repo_root
from hft_platform.alpha.promotion import PromotionConfig, PromotionResult, promote_alpha, record_gate_c_kill
from hft_platform.alpha.provenance import git_state
from hft_platform.alpha.validation import ValidationConfig, run_alpha_validation
from research.backtest.gate_c_runtime import build_gate_c_runtime
from hft_platform.cli_args.research_pipeline import (
    DEFAULT_ALLOWED_DATA_ROOTS,
    DEFAULT_EXPERIMENTS_DIR,
    DEFAULT_OUT_DIR,
    add_common_research_pipeline_args,
)
from hft_platform.cli_args.research_pipeline import (
    GOVERNED_DEFAULT_VALIDATION_PROFILE as _GOVERNED_DEFAULT_VALIDATION_PROFILE,
)
from hft_platform.cli_args.research_pipeline import (
    STANDARD_VALIDATION_PROFILE as _STANDARD_VALIDATION_PROFILE,
)
from hft_platform.cli_args.research_pipeline import (
    VM_UL6_STRICT_V2_VALIDATION_PROFILE as _VM_UL6_STRICT_V2_VALIDATION_PROFILE,
)
from hft_platform.cli_args.research_pipeline import (
    VM_UL6_STRICT_VALIDATION_PROFILE as _VM_UL6_STRICT_VALIDATION_PROFILE,
)
from hft_platform.cli_args.research_pipeline import (
    VM_UL6_VALIDATION_PROFILE as _VM_UL6_VALIDATION_PROFILE,
)
from research import factory

# Stage 2 (2026-05-28): the legacy in-code overrides dict
# ``_VM_UL6_PROFILE_OVERRIDES`` and ``_PROFILE_BASELINE_DEFAULTS`` were removed.
# Their values now live in ``config/research/profiles/vm_ul6_strict.yaml`` under
# the ``pipeline_overrides:`` / ``pipeline_baseline_defaults:`` keys and are
# loaded by ``hft_platform.alpha._validation_profile.load_profile``.
# See /home/charlie/.claude/plans/swift-meandering-avalanche.md Stage 2.

# Relative to the repo root, not the cwd (see ``hft_platform.alpha.paths``).
_PROFILE_YAML_DIR = Path("config/research/profiles")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True))


@dataclass(frozen=True)
class PipelineRunReport:
    alpha_id: str
    owner: str
    mode: str
    promotable: bool
    started_at: str
    finished_at: str
    passed: bool
    audit_report: str
    validation_report: str
    promotion_report: str | None
    index_report: str
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_factory_audit(audit_out: Path, *, data_paths: list[str] | None, allow_audit_warnings: bool) -> int:
    """Read-only preflight: the factory audit, failing on warnings unless they are allowed."""
    return factory.cmd_audit(
        SimpleNamespace(
            out=str(audit_out),
            fail_on_warning=not allow_audit_warnings,
            data=list(data_paths or []),
        )
    )


def _run_factory_index(out_path: Path) -> int:
    return factory.cmd_index(SimpleNamespace(out=str(out_path)))


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, tuple):
        left = list(left)
    if isinstance(right, tuple):
        right = list(right)
    return left == right


def _resolve_profile_token(token: str, *, notes: list[str]) -> str | None:
    """Normalize a ``--validation-profile`` token to a YAML stem, or None for standard.

    ``vm_ul6`` is accepted as a deprecation-warned alias for ``vm_ul6_strict``
    (Stage 2 unification, 2026-05-28).
    """
    raw = token.strip().lower()
    if raw == _STANDARD_VALIDATION_PROFILE:
        return None
    if raw == _VM_UL6_VALIDATION_PROFILE:
        msg = (
            "validation_profile='vm_ul6' is a legacy alias for 'vm_ul6_strict'; "
            "update callers to use 'vm_ul6_strict' (the alias will be removed in a "
            "future release)."
        )
        warnings.warn(msg, DeprecationWarning, stacklevel=3)
        notes.append(msg)
        return _VM_UL6_STRICT_VALIDATION_PROFILE
    if raw in (_VM_UL6_STRICT_VALIDATION_PROFILE, _VM_UL6_STRICT_V2_VALIDATION_PROFILE):
        return raw
    raise ValueError(f"Unknown validation_profile: {raw}")


def _load_pipeline_profile(profile_stem: str) -> ValidationProfile:
    """Locate ``config/research/profiles/<stem>.yaml`` and load it."""
    path = repo_path(_PROFILE_YAML_DIR) / f"{profile_stem}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"validation profile YAML not found: {path} (expected under {_PROFILE_YAML_DIR}/)")
    return load_profile(path)


def _apply_validation_profile(
    args: argparse.Namespace, *, strict_mode: bool, notes: list[str]
) -> ValidationProfile | None:
    """Resolve --validation-profile, apply pipeline overrides, and return the loaded profile.

    Returns ``None`` for the ``standard`` token (no overrides applied, no
    profile object plumbed into Gate D).
    """
    requested = getattr(args, "validation_profile", None)
    if requested is None:
        requested = _GOVERNED_DEFAULT_VALIDATION_PROFILE if strict_mode else _STANDARD_VALIDATION_PROFILE
    raw_profile = str(requested)
    profile_stem = _resolve_profile_token(raw_profile, notes=notes)
    if profile_stem is None:
        if strict_mode:
            # standard is exploratory: it has no blocking sub-gates, so a
            # governed run under it could reach promotion unmeasured.
            raise ValueError(
                "strict (governed) runs need a strict validation profile; "
                f"'{_STANDARD_VALIDATION_PROFILE}' is exploratory only (use triage mode)"
            )
        return None

    profile = _load_pipeline_profile(profile_stem)
    overrides = profile.pipeline_overrides
    baselines = profile.pipeline_baseline_defaults

    applied: list[str] = []
    for key, target in overrides.items():
        if not hasattr(args, key):
            continue
        baseline = baselines.get(key)
        current = getattr(args, key)
        if baseline is not None and not _values_equal(current, baseline):
            # User explicitly overrode the baseline default — respect that.
            continue
        setattr(args, key, target)
        applied.append(key)

    if not strict_mode:
        notes.append(
            f"validation_profile={profile.name} requested in triage mode; output remains non-promotable by policy."
        )

    if applied:
        notes.append(f"Applied validation profile {profile.name} overrides: " + ", ".join(sorted(applied)))
    else:
        notes.append(
            f"validation_profile={profile.name} requested; no default-value fields were available to override."
        )
    return profile


def _fill_path_defaults(args: argparse.Namespace) -> Path:
    """Resolve the project root and fill unset path args from it; returns the root.

    Defaults hang off the repo root rather than the cwd, so the same command run
    from two directories reads and writes the same files.
    """
    root = Path(args.project_root).resolve() if args.project_root else repo_root()
    args.project_root = str(root)
    if args.out_dir is None:
        args.out_dir = str(root / DEFAULT_OUT_DIR)
    if args.experiments_dir is None:
        args.experiments_dir = str(root / DEFAULT_EXPERIMENTS_DIR)
    if args.allowed_data_roots is None:
        args.allowed_data_roots = [str(root / rel) for rel in DEFAULT_ALLOWED_DATA_ROOTS]
    return root


def _validate(
    args: argparse.Namespace,
    root: Path,
    *,
    strict_mode: bool,
    skip_gate_b_tests: bool,
    loaded_profile: ValidationProfile | None,
) -> Any:
    return run_alpha_validation(
        ValidationConfig(
            alpha_id=args.alpha_id,
            data_paths=list(args.data),
            is_oos_split=float(args.is_oos_split),
            signal_threshold=float(args.signal_threshold),
            max_position=int(args.max_position),
            min_sharpe_oos=float(args.min_sharpe_oos_gate_c),
            max_abs_drawdown=float(args.max_abs_drawdown_gate_c),
            min_turnover=float(args.min_turnover_gate_c),
            skip_gate_b_tests=skip_gate_b_tests,
            pytest_timeout_s=int(args.pytest_timeout_s),
            project_root=str(root),
            experiments_dir=args.experiments_dir,
            latency_profile_id=str(args.latency_profile_id),
            local_decision_pipeline_latency_us=int(args.local_decision_pipeline_latency_us),
            submit_ack_latency_ms=float(args.submit_ack_latency_ms),
            modify_ack_latency_ms=float(args.modify_ack_latency_ms),
            cancel_ack_latency_ms=float(args.cancel_ack_latency_ms),
            live_uplift_factor=float(args.live_uplift_factor),
            stat_pvalue_threshold=float(args.stat_pvalue_threshold),
            min_stat_tests_pass=int(args.min_stat_tests_pass),
            stat_correction_method=("bh" if strict_mode else "none"),
            min_stat_tests_bh_pass=(1 if strict_mode else int(args.min_stat_tests_pass)),
            enable_walk_forward=bool(strict_mode),
            enable_param_optimization=bool(strict_mode),
            opt_signal_threshold_min=float(args.opt_signal_threshold_min),
            opt_signal_threshold_max=float(args.opt_signal_threshold_max),
            opt_signal_threshold_steps=int(args.opt_signal_threshold_steps),
            opt_objective=str(args.opt_objective),
            opt_max_is_oos_gap=float(args.opt_max_is_oos_gap),
            opt_min_neighbor_objective_ratio=float(args.opt_min_neighbor_objective_ratio),
            opt_min_deflated_sharpe=float(args.opt_min_deflated_sharpe),
            require_paper_refs=bool(strict_mode),
            require_paper_index_link=bool(strict_mode),
            enforce_data_governance=bool(strict_mode),
            require_data_meta=bool(strict_mode),
            allowed_data_roots=tuple(str(x) for x in args.allowed_data_roots),
            required_data_provenance_fields=tuple(str(x) for x in args.required_data_provenance_fields),
            data_ul=int(args.data_ul),
            bootstrap_samples=int(args.bootstrap_samples),
            stress_latency_multiplier=float(args.stress_latency_multiplier),
            stress_fee_multiplier=float(args.stress_fee_multiplier),
            min_stress_sharpe_ratio=float(args.min_stress_sharpe_ratio),
            stress_drawdown_limit_multiplier=float(args.stress_drawdown_limit_multiplier),
            # Gate C blocks on the profile's sub-gates only when it is given
            # the profile; without it they stay advisory.
            profile=loaded_profile,
            run_mode=(RunMode.GOVERNED if strict_mode else RunMode.EXPLORATORY).value,
        ),
        gate_c_runtime=build_gate_c_runtime(),
    )


def _write_stopped_report(
    args: argparse.Namespace, mode: str, started_at: str, notes: list[str], report_path: Path
) -> int:
    """Write the report of a pipeline stopped before validation finished; returns rc 2."""
    final = PipelineRunReport(
        alpha_id=args.alpha_id,
        owner=args.owner,
        mode=mode,
        promotable=False,
        started_at=started_at,
        finished_at=_now_iso(),
        passed=False,
        audit_report="",
        validation_report="",
        promotion_report=None,
        index_report="",
        notes=notes,
    )
    _write_json(report_path, final.to_dict())
    print(f"[research.pipeline] report: {report_path}")
    return 2


def _bind_governed_evidence_root(
    args: argparse.Namespace, root: Path, profile: ValidationProfile | None, explicit_experiments_dir: str | None
) -> None:
    """Point a strict run at the evidence root, or raise ``GovernedRunRefused``.

    Strict runs are governed (ADR-005): clean tree, resolved profile, and their
    runs and verdicts go to ``$HFT_RESEARCH_EVIDENCE_ROOT``, never into the repo.
    """
    commit, dirty = git_state(root)
    evidence = require_governed(git_commit=commit, git_dirty=dirty, profile_name=getattr(profile, "name", None))
    if explicit_experiments_dir is not None and Path(explicit_experiments_dir).resolve() != evidence:
        raise GovernedRunRefused(
            [f"--experiments-dir {explicit_experiments_dir} differs from the evidence root {evidence}"]
        )
    args.experiments_dir = str(evidence)


def _promote(
    args: argparse.Namespace,
    root: Path,
    *,
    strict_mode: bool,
    force_promote: bool,
    loaded_profile: ValidationProfile | None,
    scorecard_path: str | None,
) -> PromotionResult:
    """Gates D-F for a validated alpha; a strict run promotes as governed."""
    config = PromotionConfig(
        alpha_id=args.alpha_id,
        owner=args.owner,
        project_root=str(root),
        experiments_dir=str(args.experiments_dir),
        scorecard_path=scorecard_path,
        shadow_sessions=int(args.shadow_sessions),
        min_shadow_sessions=int(args.min_shadow_sessions),
        drift_alerts=int(args.drift_alerts),
        execution_reject_rate=float(args.execution_reject_rate),
        max_execution_reject_rate=float(args.max_execution_reject_rate),
        require_paper_trade_governance=bool(strict_mode),
        paper_trade_summary_path=(str(args.paper_trade_summary) if args.paper_trade_summary else None),
        replay_parity_report_paths=tuple(str(p) for p in (getattr(args, "replay_parity_report", None) or [])),
        replay_strategy_id=(getattr(args, "replay_strategy_id", None) or None),
        replay_strategy=(getattr(args, "replay_strategy", None) or None),
        min_paper_trade_calendar_days=int(args.min_paper_trade_calendar_days),
        min_paper_trade_trading_days=int(args.min_paper_trade_trading_days),
        min_paper_trade_session_minutes=int(args.min_paper_trade_session_minutes),
        min_sharpe_oos=float(args.min_sharpe_oos_gate_d),
        max_abs_drawdown=float(args.max_abs_drawdown_gate_d),
        max_turnover=float(args.max_turnover_gate_d),
        max_correlation=float(args.max_correlation_gate_d),
        enable_rust_readiness_gate=bool(strict_mode),
        rust_module_name=(str(args.rust_module_name) if args.rust_module_name else None),
        rust_parity_test_path=str(args.rust_parity_test_path),
        rust_parity_timeout_s=int(args.rust_parity_timeout_s),
        enforce_rust_benchmark_gate=bool(args.enforce_rust_benchmark_gate),
        rust_benchmark_cmd=str(args.rust_benchmark_cmd),
        canary_weight=(float(args.canary_weight) if args.canary_weight is not None else None),
        force=force_promote,
        write_promotion_config=strict_mode,
        validation_profile=loaded_profile,
        run_mode=(RunMode.GOVERNED if strict_mode else RunMode.EXPLORATORY).value,
    )
    return promote_alpha(config)


def _run_pipeline(args: argparse.Namespace, *, mode: str) -> int:
    """Run the pipeline for one alpha in ``mode`` and return the process exit code.

    ``--validate-only`` (strict only) measures and seals but never promotes. Unlike ``--no-promote`` (triage) it
    does not make the flow "passed" on its own, and it still records a KILL. A validate-only run that reached PASS
    did what it was asked (the factory index step included), so it exits 0; it is still reported as passed=False
    and promotable=False, because the flow stopped before promotion.
    """
    explicit_experiments_dir = args.experiments_dir
    root = _fill_path_defaults(args)
    stamp = _stamp()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    audit_path = out_dir / f"{args.alpha_id}_{stamp}_audit.json"
    validate_path = out_dir / f"{args.alpha_id}_{stamp}_validate.json"
    promote_path = out_dir / f"{args.alpha_id}_{stamp}_promote.json"
    index_path = out_dir / f"{args.alpha_id}_{stamp}_index.json"
    report_path = out_dir / f"{args.alpha_id}_{stamp}_pipeline_report.json"

    strict_mode = mode == "strict"
    started_at = _now_iso()
    notes: list[str] = []

    allow_audit_warnings = bool(getattr(args, "allow_audit_warnings", False)) if not strict_mode else False
    allow_gate_fail = bool(getattr(args, "allow_gate_fail", False)) if not strict_mode else False
    skip_gate_b_tests = bool(getattr(args, "skip_gate_b_tests", False)) if not strict_mode else False
    no_promote = bool(getattr(args, "no_promote", False)) if not strict_mode else False
    force_promote = bool(getattr(args, "force_promote", False)) if not strict_mode else False
    validate_only = bool(getattr(args, "validate_only", False)) if strict_mode else False
    loaded_profile = _apply_validation_profile(args, strict_mode=strict_mode, notes=notes)
    if strict_mode:
        try:
            _bind_governed_evidence_root(args, root, loaded_profile, explicit_experiments_dir)
        except GovernedRunRefused as exc:
            notes.append(f"{exc}; run it in triage mode for an exploratory result.")
            return _write_stopped_report(args, mode, started_at, notes, report_path)

    audit_rc = _run_factory_audit(audit_path, data_paths=list(args.data), allow_audit_warnings=allow_audit_warnings)
    if audit_rc != 0:
        notes.append("Factory audit preflight failed; pipeline stopped before validation.")
        final = PipelineRunReport(
            alpha_id=args.alpha_id,
            owner=args.owner,
            mode=mode,
            promotable=False,
            started_at=started_at,
            finished_at=_now_iso(),
            passed=False,
            audit_report=str(audit_path),
            validation_report="",
            promotion_report=None,
            index_report="",
            notes=notes,
        )
        _write_json(report_path, final.to_dict())
        print(f"[research.pipeline] report: {report_path}")
        return 2

    try:
        validation = _validate(
            args, root, strict_mode=strict_mode, skip_gate_b_tests=skip_gate_b_tests, loaded_profile=loaded_profile
        )
    except GovernedRunRefused as exc:
        notes.append(f"{exc}; nothing was appended to the verdict ledger.")
        return _write_stopped_report(args, mode, started_at, notes, report_path)
    _write_json(validate_path, validation.to_dict())

    promotion_out: str | None = None
    promotion_passed = False
    if no_promote:
        notes.append("Promotion step skipped by --no-promote.")
    elif not validation.passed:
        # Only a PASS verdict enters promotion. Running promote_alpha on a
        # failed validation used to raise on the Gate C check and record a
        # kill for runs that were never measured.
        notes.append("Promotion step skipped: validation did not reach a PASS verdict.")
        # Skipping promotion must not drop a real KILL: record it from the
        # stored Gate C verdict (nothing is written for any other verdict).
        if validation.scorecard_path and record_gate_c_kill(
            alpha_id=args.alpha_id, project_root=root, scorecard_path=validation.scorecard_path
        ):
            notes.append("Gate C verdict is KILL; recorded in the kill ledger.")
    elif validate_only:
        notes.append(
            "Promotion step skipped by --validate-only: this run promotes nothing. "
            "The sealed PASS stays in the evidence root and `hft alpha promote` can still act on it."
        )
    else:
        try:
            promotion = _promote(
                args,
                root,
                strict_mode=strict_mode,
                force_promote=force_promote,
                loaded_profile=loaded_profile,
                scorecard_path=validation.scorecard_path,
            )
        except GovernedRunRefused as exc:
            notes.append(f"{exc}; promotion events were not appended to the verdict ledger.")
            return _write_stopped_report(args, mode, started_at, notes, report_path)
        _write_json(promote_path, promotion.to_dict())
        promotion_out = str(promote_path)
        promotion_passed = bool(promotion.approved)

    index_rc = _run_factory_index(index_path)
    if index_rc != 0:
        notes.append("Factory index failed after validation/promotion.")

    gate_pass = bool(validation.passed) and (promotion_passed or no_promote)
    flow_pass = gate_pass and index_rc == 0
    if not validation.passed:
        notes.append("Validation did not pass Gate A/B/C.")
    if (not no_promote) and (not validate_only) and (not promotion_passed):
        notes.append("Promotion not approved (Gate D/E failed or force not enabled).")

    promotable = strict_mode and flow_pass
    if not strict_mode:
        notes.append("Triage mode result is non-promotable by governance policy.")

    final = PipelineRunReport(
        alpha_id=args.alpha_id,
        owner=args.owner,
        mode=mode,
        promotable=promotable,
        started_at=started_at,
        finished_at=_now_iso(),
        passed=flow_pass,
        audit_report=str(audit_path),
        validation_report=str(validate_path),
        promotion_report=promotion_out,
        index_report=str(index_path),
        notes=notes,
    )
    _write_json(report_path, final.to_dict())
    print(f"[research.pipeline] report: {report_path}")
    print(f"[research.pipeline] mode={mode} passed={flow_pass} promotable={promotable}")

    if flow_pass or allow_gate_fail or (validate_only and bool(validation.passed) and index_rc == 0):
        return 0
    return 2


def cmd_run(args: argparse.Namespace) -> int:
    return _run_pipeline(args, mode="strict")


def cmd_triage(args: argparse.Namespace) -> int:
    if os.environ.get("HFT_RESEARCH_ALLOW_TRIAGE", "0") != "1":
        print(
            "[research.pipeline] triage is disabled by default. "
            "Set HFT_RESEARCH_ALLOW_TRIAGE=1 to acknowledge non-promotable bypass mode."
        )
        return 2
    return _run_pipeline(args, mode="triage")


def _add_common_run_args(cmd: argparse.ArgumentParser, *, strict: bool) -> None:
    add_common_research_pipeline_args(
        cmd,
        strict=strict,
        handler=cmd_run if strict else cmd_triage,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Single standard research workflow entrypoint (one-flow strict mode).")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="Strict SOP: audit preflight -> validate -> promote -> index (non-bypassable)")
    _add_common_run_args(run, strict=True)

    triage = sub.add_parser(
        "triage",
        help="Internal debug mode (requires HFT_RESEARCH_ALLOW_TRIAGE=1); outputs are non-promotable.",
    )
    _add_common_run_args(triage, strict=False)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
