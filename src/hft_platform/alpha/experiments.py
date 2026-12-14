"""Alpha experiment tracking — log runs, compare metrics, load signal/equity arrays.

Each run is stored as a directory under ``base_dir/runs/<run_id>/`` containing:
  - ``meta.json``:             ExperimentRun metadata
  - ``scorecard.json``:        gate-C scorecard payload
  - ``backtest_report.json``:  full backtest report dict
  - ``signals.npy`` (opt):     signal array (float64)
  - ``equity.npy``   (opt):    equity-curve array (float64)
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
from structlog import get_logger

from hft_platform.alpha.paths import repo_path
from hft_platform.alpha.provenance import build_run_stamp
from hft_platform.core import timebase

logger = get_logger("alpha.experiments")

DEFAULT_PAPER_SESSION_MINUTES = 60
LEGACY_ZERO_DURATION_FALLBACK_SECONDS = DEFAULT_PAPER_SESSION_MINUTES * 60
EDGE_METRIC_NAME = "mean_net_edge_pts_per_trade"
RESEARCH_DECISION_STATUSES = frozenset(
    {
        "keep",
        "failed",
        "kill",
        "promising",
        "needs_more_sample",
        "inconclusive",
        "invalid",
        "blocked_by_parity",
        "blocked_by_risk",
        "blocked_by_audit",
    }
)
GATE_C_SAMPLE_TRIAGE_STATUSES = frozenset(
    {
        "sample_promising",
        "sample_needs_more_sample",
        "sample_inconclusive",
    }
)
GATE_C_FAILURE_DECISION_BY_NAME = {
    "replay_parity": "blocked_by_parity",
    "monthly_distribution": "blocked_by_risk",
    "trade_concentration": "blocked_by_risk",
    "max_drawdown": "blocked_by_risk",
    "data_ul": "blocked_by_audit",
    "spec_provenance": "blocked_by_audit",
    "cost_model": "blocked_by_audit",
    "cost_uncertainty": "blocked_by_audit",
    "edge_metric_semantics": "blocked_by_audit",
    "inventory_mtm": "blocked_by_audit",
}
GATE_C_FAILURE_DECISION_PRECEDENCE = (
    "blocked_by_audit",
    "blocked_by_parity",
    "blocked_by_risk",
    "failed",
)


@dataclass(frozen=True)
class ExperimentRun:
    run_id: str
    alpha_id: str
    config_hash: str
    timestamp: str
    data_paths: tuple[str, ...]
    metrics: dict[str, float]
    gate_status: dict[str, bool]
    scorecard_path: str
    backtest_report_path: str
    signals_path: str | None = None
    equity_path: str | None = None
    research_decision: dict[str, Any] = field(default_factory=dict)
    # RunStamp (``alpha.provenance``); empty for runs logged before it existed.
    run_stamp: dict[str, Any] = field(default_factory=dict)

    @property
    def reproduces(self) -> str | None:
        """The sealed run this one repeats (ADR-009), from the config its stamp recorded; None for a run of its own."""
        invocation = self.run_stamp.get("invocation")
        config = invocation.get("config") if isinstance(invocation, dict) else None
        link = config.get("reproduces") if isinstance(config, dict) else None
        return str(link) if link else None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PaperTradeSession:
    alpha_id: str
    session_id: str
    started_at: str
    ended_at: str
    duration_seconds: int
    trading_day: str
    fills: int
    pnl_bps: float
    drift_alerts: int
    execution_reject_rate: float
    notes: str = ""
    session_duration_minutes: int | None = None  # convenience; None for legacy JSON
    # P95 reject rate over the session window.
    # Per CLAUDE.md latency realism policy, Gate E uses P95 when present.
    # None for legacy sessions that did not record this field.
    reject_rate_p95: float | None = None
    # Market regime observed during this session (e.g. "trending", "mean_reverting",
    # "volatile", "low_vol").  Gate E warns when sessions don't span ≥2 regimes.
    # None for legacy sessions that did not record this field.
    regime: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ExperimentTracker:
    def __init__(self, base_dir: str | Path | None = None):
        # The default is anchored at the repo root; an explicit path is used as given.
        self.base_dir = Path(base_dir) if base_dir is not None else repo_path("research/experiments")
        self.runs_dir = self.base_dir / "runs"
        self.comparisons_dir = self.base_dir / "comparisons"
        self.paper_trade_dir = self.base_dir / "paper_trade"

    def log_run(
        self,
        *,
        run_id: str,
        alpha_id: str,
        config_hash: str,
        data_paths: list[str],
        metrics: dict[str, float],
        gate_status: dict[str, bool],
        scorecard_payload: dict[str, Any],
        backtest_report_payload: dict[str, Any],
        research_decision: dict[str, Any] | None = None,
        signals: np.ndarray | None = None,
        equity: np.ndarray | None = None,
        run_stamp: dict[str, Any] | None = None,
    ) -> Path:
        """Write one run's artifacts and its ``meta.json``.

        ``run_stamp`` defaults to a RunStamp built here from ``data_paths`` and
        ``config_hash``; callers that know the validation profile pass their own.
        A run sealed by ``alpha.evidence.EvidenceWriter`` is never rewritten.
        """
        run_dir = self.runs_dir / run_id
        if (run_dir / "manifest.json").exists():
            raise FileExistsError(f"{run_dir} is sealed evidence; log the rerun under a new run_id")
        run_dir.mkdir(parents=True, exist_ok=True)
        scorecard_payload, backtest_report_payload = _stamp_edge_metric_semantics(
            scorecard_payload,
            backtest_report_payload,
        )

        scorecard_path = run_dir / "scorecard.json"
        backtest_report_path = run_dir / "backtest_report.json"
        scorecard_path.write_text(json.dumps(scorecard_payload, indent=2, sort_keys=True))
        backtest_report_path.write_text(json.dumps(backtest_report_payload, indent=2, sort_keys=True))

        signals_path: Path | None = None
        equity_path: Path | None = None
        if signals is not None:
            signals_path = run_dir / "signals.npy"
            np.save(signals_path, np.asarray(signals, dtype=np.float64))
        if equity is not None:
            equity_path = run_dir / "equity.npy"
            np.save(equity_path, np.asarray(equity, dtype=np.float64))

        effective_research_decision = research_decision
        if effective_research_decision is None:
            effective_research_decision = _derive_research_decision(backtest_report_payload)
        effective_research_decision = _guard_keep_requires_validated_edge(
            effective_research_decision,
            backtest_report_payload,
        )
        meta = ExperimentRun(
            run_id=run_id,
            alpha_id=alpha_id,
            config_hash=config_hash,
            timestamp=datetime.fromtimestamp(timebase.now_s(), tz=UTC).isoformat(),
            data_paths=tuple(str(p) for p in data_paths),
            metrics=dict(metrics),
            gate_status=dict(gate_status),
            scorecard_path=str(scorecard_path),
            backtest_report_path=str(backtest_report_path),
            signals_path=(str(signals_path) if signals_path else None),
            equity_path=(str(equity_path) if equity_path else None),
            research_decision=_normalize_research_decision(effective_research_decision),
            run_stamp=(
                dict(run_stamp)
                if run_stamp is not None
                else build_run_stamp(data_paths=[str(p) for p in data_paths], config_hash=config_hash)
            ),
        )
        meta_path = run_dir / "meta.json"
        meta_path.write_text(json.dumps(meta.to_dict(), indent=2, sort_keys=True))
        return meta_path

    def list_runs(self, alpha_id: str | None = None, *, include_reruns: bool = False) -> list[ExperimentRun]:
        """The logged runs, newest first.

        A rerun (ADR-009) repeats a sealed run to check it; it is not new
        evidence and carries no verdict event, so it is left out unless
        ``include_reruns`` is set. Everything that picks "the alpha's latest
        run" (promotion, the correlation pool, paper-trade selection) must
        not land on one.
        """
        rows: list[ExperimentRun] = []
        for meta_path in sorted(self.runs_dir.glob("*/meta.json")):
            try:
                payload = json.loads(meta_path.read_text())
                row = _from_dict(payload)
            except (OSError, TypeError, ValueError, KeyError) as exc:
                logger.warning("experiments.list_runs: skipping corrupt meta", path=str(meta_path), error=str(exc))
                continue
            if alpha_id and row.alpha_id != alpha_id:
                continue
            if row.reproduces and not include_reruns:
                continue
            rows.append(row)
        rows.sort(key=lambda item: item.timestamp, reverse=True)
        return rows

    def compare(self, run_ids: list[str]) -> list[dict[str, Any]]:
        target = set(run_ids)
        out: list[dict[str, Any]] = []
        for row in self.list_runs(include_reruns=True):
            if row.run_id not in target:
                continue
            item = {
                "run_id": row.run_id,
                "alpha_id": row.alpha_id,
                "config_hash": row.config_hash,
                "timestamp": row.timestamp,
                **row.metrics,
            }
            item.update(_edge_metric_semantics_compare_fields(row))
            item.update(_research_decision_compare_fields(row))
            out.append(item)
        return sorted(out, key=lambda item: run_ids.index(item["run_id"])) if out else []

    def best_by_metric(
        self,
        metric: str,
        n: int = 10,
        alpha_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self.list_runs(alpha_id=alpha_id)
        scored: list[dict[str, Any]] = []
        for row in rows:
            value = row.metrics.get(metric)
            if value is None:
                continue
            edge_fields = _edge_metric_semantics_compare_fields(row) if metric == EDGE_METRIC_NAME else {}
            if metric == EDGE_METRIC_NAME and edge_fields.get("edge_metric_semantics_status") != "complete":
                continue
            item = {
                "run_id": row.run_id,
                "alpha_id": row.alpha_id,
                "metric": metric,
                "value": float(value),
                "timestamp": row.timestamp,
                "config_hash": row.config_hash,
            }
            item.update(edge_fields)
            scored.append(item)
        scored.sort(key=lambda item: item["value"], reverse=True)
        return scored[: max(1, n)]

    def latest_signals_by_alpha(self) -> dict[str, np.ndarray]:
        latest: dict[str, ExperimentRun] = {}
        for row in self.list_runs():
            if row.alpha_id in latest:
                continue
            latest[row.alpha_id] = row

        signals: dict[str, np.ndarray] = {}
        for alpha_id, row in latest.items():
            if not row.signals_path:
                continue
            arr = _load_numpy(row.signals_path)
            if arr is None:
                continue
            signals[alpha_id] = np.asarray(arr, dtype=np.float64)
        return signals

    def latest_equity_by_alpha(self) -> dict[str, np.ndarray]:
        latest: dict[str, ExperimentRun] = {}
        for row in self.list_runs():
            if row.alpha_id in latest:
                continue
            latest[row.alpha_id] = row

        equities: dict[str, np.ndarray] = {}
        for alpha_id, row in latest.items():
            if not row.equity_path:
                continue
            arr = _load_numpy(row.equity_path)
            if arr is None:
                continue
            equities[alpha_id] = np.asarray(arr, dtype=np.float64)
        return equities

    def proxy_returns(self) -> np.ndarray | None:
        equities = self.latest_equity_by_alpha()
        if not equities:
            return None

        rows: list[np.ndarray] = []
        for eq in equities.values():
            arr = np.asarray(eq, dtype=np.float64)
            if arr.size < 2:
                continue
            prev = arr[:-1]
            delta = np.diff(arr)
            ret = np.divide(delta, prev, out=np.zeros_like(delta), where=np.abs(prev) > 1e-12)
            rows.append(np.nan_to_num(ret, nan=0.0, posinf=0.0, neginf=0.0))

        if not rows:
            return None

        min_len = min(row.size for row in rows)
        if min_len < 2:
            return None
        data = np.vstack([row[:min_len] for row in rows])
        proxy = np.nanmedian(data, axis=0)
        return np.asarray(proxy, dtype=np.float64)

    def log_paper_trade_session(
        self,
        *,
        alpha_id: str,
        started_at: str | None = None,
        ended_at: str | None = None,
        trading_day: str | None = None,
        fills: int = 0,
        pnl_bps: float = 0.0,
        drift_alerts: int = 0,
        execution_reject_rate: float = 0.0,
        notes: str = "",
        session_id: str | None = None,
        reject_rate_p95: float | None = None,
        regime: str | None = None,
    ) -> Path:
        start_dt, end_dt = _resolve_session_window(
            started_at=started_at,
            ended_at=ended_at,
            default_minutes=DEFAULT_PAPER_SESSION_MINUTES,
        )
        start = start_dt.isoformat()
        end = end_dt.isoformat()
        duration_seconds = _session_duration_seconds(start, end)
        day = str(trading_day or _trading_day_from_iso(start))
        sid = str(session_id or uuid4().hex[:8])
        _dur_s = max(0, int(duration_seconds))
        session = PaperTradeSession(
            alpha_id=str(alpha_id),
            session_id=sid,
            started_at=start,
            ended_at=end,
            duration_seconds=_dur_s,
            trading_day=day,
            fills=max(0, int(fills)),
            pnl_bps=float(pnl_bps),
            drift_alerts=max(0, int(drift_alerts)),
            execution_reject_rate=max(0.0, float(execution_reject_rate)),
            notes=str(notes or ""),
            session_duration_minutes=_dur_s // 60,
            reject_rate_p95=max(0.0, float(reject_rate_p95)) if reject_rate_p95 is not None else None,
            regime=str(regime) if regime else None,
        )

        out_dir = self.paper_trade_dir / str(alpha_id) / "sessions"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{day}_{sid}.json"
        out_path.write_text(json.dumps(session.to_dict(), indent=2, sort_keys=True))
        return out_path

    def list_paper_trade_sessions(self, alpha_id: str) -> list[PaperTradeSession]:
        base = self.paper_trade_dir / str(alpha_id) / "sessions"
        if not base.exists():
            return []
        rows: list[PaperTradeSession] = []
        for path in sorted(base.glob("*.json")):
            try:
                payload = json.loads(path.read_text())
                row = _paper_session_from_dict(payload, alpha_id=alpha_id)
            except (OSError, ValueError, KeyError) as exc:
                logger.warning(
                    "experiments.list_paper_trade_sessions: skipping corrupt session",
                    path=str(path),
                    error=str(exc),
                )
                continue
            rows.append(row)
        rows.sort(key=lambda item: (item.trading_day, item.started_at))
        return rows

    def summarize_paper_trade(self, alpha_id: str) -> dict[str, Any]:
        sessions = self.list_paper_trade_sessions(alpha_id)
        if not sessions:
            return {
                "alpha_id": str(alpha_id),
                "session_count": 0,
                "distinct_trading_days": 0,
                "calendar_span_days": 0,
                "total_fills": 0,
                "drift_alerts_total": 0,
                "execution_reject_rate_mean": 0.0,
                "execution_reject_rate_p95": None,
                "mean_daily_pnl_bps": 0.0,
                "worst_daily_pnl_bps": 0.0,
                "total_session_duration_seconds": 0,
                "mean_session_duration_seconds": 0.0,
                "min_session_duration_seconds": 0,
                "max_session_duration_seconds": 0,
                "invalid_session_duration_count": 0,
                "first_trading_day": None,
                "last_trading_day": None,
                "regimes_covered": [],
            }

        day_pnl: dict[str, float] = {}
        total_fills = 0
        total_alerts = 0
        reject_rates: list[float] = []
        reject_rates_p95: list[float] = []
        durations: list[int] = []
        invalid_duration_count = 0
        days: set[str] = set()
        regimes_covered: set[str] = set()
        for row in sessions:
            days.add(row.trading_day)
            day_pnl[row.trading_day] = day_pnl.get(row.trading_day, 0.0) + float(row.pnl_bps)
            total_fills += int(row.fills)
            total_alerts += int(row.drift_alerts)
            reject_rates.append(float(row.execution_reject_rate))
            if row.reject_rate_p95 is not None:
                reject_rates_p95.append(float(row.reject_rate_p95))
            duration = max(0, int(row.duration_seconds))
            durations.append(duration)
            if duration <= 0:
                invalid_duration_count += 1
            if row.regime:
                regimes_covered.add(str(row.regime))

        sorted_days = sorted(days)
        day0 = _parse_day(sorted_days[0])
        dayn = _parse_day(sorted_days[-1])
        span_days = 0
        if day0 is not None and dayn is not None:
            span_days = int((dayn - day0).days + 1)

        daily_pnls = np.asarray(list(day_pnl.values()), dtype=np.float64)
        return {
            "alpha_id": str(alpha_id),
            "session_count": int(len(sessions)),
            "distinct_trading_days": int(len(days)),
            "calendar_span_days": int(span_days),
            "total_fills": int(total_fills),
            "drift_alerts_total": int(total_alerts),
            "execution_reject_rate_mean": float(np.mean(reject_rates)) if reject_rates else 0.0,
            "execution_reject_rate_p95": (float(np.percentile(reject_rates_p95, 95)) if reject_rates_p95 else None),
            "mean_daily_pnl_bps": float(np.mean(daily_pnls)) if daily_pnls.size else 0.0,
            "worst_daily_pnl_bps": float(np.min(daily_pnls)) if daily_pnls.size else 0.0,
            "total_session_duration_seconds": int(sum(durations)),
            "mean_session_duration_seconds": float(np.mean(durations)) if durations else 0.0,
            "min_session_duration_seconds": int(min(durations)) if durations else 0,
            "max_session_duration_seconds": int(max(durations)) if durations else 0,
            "invalid_session_duration_count": int(invalid_duration_count),
            "first_trading_day": sorted_days[0],
            "last_trading_day": sorted_days[-1],
            # Regime diversity (Q2 governance): sorted list of distinct regimes observed.
            "regimes_covered": sorted(regimes_covered),
        }


def _from_dict(payload: dict[str, Any]) -> ExperimentRun:
    return ExperimentRun(
        run_id=str(payload["run_id"]),
        alpha_id=str(payload["alpha_id"]),
        config_hash=str(payload.get("config_hash", "")),
        timestamp=str(payload.get("timestamp", "")),
        data_paths=tuple(payload.get("data_paths", ())),
        metrics={str(k): float(v) for k, v in dict(payload.get("metrics", {})).items()},
        gate_status={str(k): bool(v) for k, v in dict(payload.get("gate_status", {})).items()},
        scorecard_path=str(payload.get("scorecard_path", "")),
        backtest_report_path=str(payload.get("backtest_report_path", "")),
        signals_path=str(payload["signals_path"]) if payload.get("signals_path") else None,
        equity_path=str(payload["equity_path"]) if payload.get("equity_path") else None,
        research_decision=_normalize_research_decision(payload.get("research_decision")),
        run_stamp=dict(payload.get("run_stamp") or {}),
    )


def _normalize_research_decision(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise TypeError("research_decision must be a mapping")

    decision = dict(payload)
    status = str(decision.get("status", "")).strip()
    if not status:
        return {}
    if status not in RESEARCH_DECISION_STATUSES:
        raise ValueError(f"research_decision.status must be one of {sorted(RESEARCH_DECISION_STATUSES)}")

    reason = str(decision.get("reason", "")).strip()
    if not reason:
        raise ValueError("research_decision.reason must be non-empty")

    evidence_raw = decision.get("evidence", ())
    if evidence_raw is None:
        evidence_raw = ()
    if isinstance(evidence_raw, str):
        evidence_raw = (evidence_raw,)
    if not isinstance(evidence_raw, list | tuple):
        raise TypeError("research_decision.evidence must be a string or list of strings")

    decision["status"] = status
    decision["reason"] = reason
    decision["evidence"] = [str(item) for item in evidence_raw if str(item)]
    if decision.get("decided_by") is not None:
        decision["decided_by"] = str(decision["decided_by"])
    return decision


def _guard_keep_requires_validated_edge(
    decision: dict[str, Any] | None,
    backtest_report_payload: Any,
) -> dict[str, Any] | None:
    """Enforce goal §3: a ``keep`` may not stand on an unvalidated edge.

    Applies to both explicit and auto-derived decisions. When the (already
    stamped) report carries an ``edge_per_round_trip`` metric whose semantics
    label is not validated — e.g. a non-strict profile let ``inventory_mtm`` or
    ``single_day_dominance`` fail as advisory while blocking gates passed — the
    keep is downgraded to ``blocked_by_audit`` so an unvalidated edge can never
    be silently retained. Non-edge alphas and validated edges pass through
    unchanged.
    """
    if not isinstance(decision, dict):
        return decision
    if str(decision.get("status", "")).strip() != "keep":
        return decision
    if not _has_edge_round_trip_metric(backtest_report_payload):
        return decision

    validated, failing_gates = _edge_metric_semantics_validation(backtest_report_payload)
    if validated:
        return decision

    suffix = "|".join(failing_gates) if failing_gates else "unstamped"
    evidence = _dedupe_nonempty([*failing_gates, *(str(e) for e in decision.get("evidence", ()) or ())])
    return {
        "status": "blocked_by_audit",
        "reason": f"edge_metric_unvalidated:{suffix}",
        "evidence": evidence,
        "decided_by": "edge_validation_guard",
    }


def derive_research_decision_from_gate_c_report(backtest_report_payload: Any) -> dict[str, Any]:
    """Derive the same replayable research decision ``log_run`` would store."""
    decision = _derive_research_decision(backtest_report_payload)
    guarded = _guard_keep_requires_validated_edge(decision, backtest_report_payload)
    return _normalize_research_decision(guarded)


def _derive_research_decision(backtest_report_payload: Any) -> dict[str, Any]:
    blocking = _gate_c_blocking_payload(backtest_report_payload)
    if blocking is None:
        return {}

    triage_status = str(blocking.get("triage_status", "")).strip()
    evidence = _gate_c_blocking_evidence(blocking)
    stored = _stored_verdict(blocking)
    if stored is not None:
        return _decision_from_verdict(stored, triage_status, evidence)
    if triage_status in GATE_C_SAMPLE_TRIAGE_STATUSES:
        status = triage_status.removeprefix("sample_")
        return {
            "status": status,
            "reason": f"gate_c_{triage_status}",
            "evidence": evidence,
            "decided_by": "gate_c",
        }

    if triage_status == "passed" or blocking.get("passed") is True:
        return {
            "status": "keep",
            "reason": "gate_c_blocking_passed",
            "evidence": evidence,
            "decided_by": "gate_c",
        }

    if triage_status == "killed" or blocking.get("passed") is False:
        failure_names = _gate_c_blocking_names(blocking)
        status = _gate_c_failure_status(failure_names)
        return {
            "status": status,
            "reason": _gate_c_failure_reason(status, failure_names),
            "evidence": evidence or failure_names,
            "decided_by": "gate_c",
        }

    return {}


def _stored_verdict(blocking: dict[str, Any]) -> str | None:
    verdict = blocking.get("verdict")
    if isinstance(verdict, dict) and verdict.get("verdict"):
        return str(verdict["verdict"])
    return None


def _decision_from_verdict(verdict: str, triage_status: str, evidence: list[str]) -> dict[str, Any]:
    """Research decision for the verdict Gate C already stored (no re-derivation)."""
    from hft_platform.alpha.outcomes import Verdict

    resolved = Verdict(verdict)
    if resolved is Verdict.PASS:
        return {"status": "keep", "reason": "gate_c_verdict_pass", "evidence": evidence, "decided_by": "gate_c"}
    if resolved is Verdict.KILL:
        status = _gate_c_failure_status(evidence)
        return {
            "status": status,
            "reason": _gate_c_failure_reason(status, evidence),
            "evidence": evidence,
            "decided_by": "gate_c",
        }
    if resolved is Verdict.INVALID:
        return {
            "status": "invalid",
            "reason": "gate_c_verdict_invalid",
            "evidence": evidence,
            "decided_by": "gate_c",
        }
    status = triage_status.removeprefix("sample_") if triage_status in GATE_C_SAMPLE_TRIAGE_STATUSES else ""
    if resolved is Verdict.NEEDS_MORE_DAYS:
        status = status if status in ("promising", "needs_more_sample") else "needs_more_sample"
    else:
        status = "inconclusive"
    return {
        "status": status,
        "reason": f"gate_c_verdict_{resolved.value.lower().replace('-', '_')}",
        "evidence": evidence,
        "decided_by": "gate_c",
    }


def _gate_c_blocking_payload(backtest_report_payload: Any) -> dict[str, Any] | None:
    if not isinstance(backtest_report_payload, dict):
        return None
    details = backtest_report_payload.get("details")
    if isinstance(details, dict) and isinstance(details.get("sub_gates_blocking"), dict):
        return details["sub_gates_blocking"]
    blocking = backtest_report_payload.get("sub_gates_blocking")
    return blocking if isinstance(blocking, dict) else None


def _gate_c_blocking_evidence(blocking: dict[str, Any]) -> list[str]:
    evidence: list[str] = []
    for raw in blocking.get("triage_reasons", ()) or ():
        evidence.append(str(raw))
    for name in _gate_c_blocking_names(blocking):
        evidence.append(name)
    return _dedupe_nonempty(evidence)


def _gate_c_blocking_names(blocking: dict[str, Any]) -> list[str]:
    """Names of the blocking gates that did not pass.

    ``blocking["names"]`` lists every blocking gate the run evaluated, passing
    ones included, so it must not feed failure evidence or status.
    """
    names: list[str] = []
    failing = blocking.get("failing", ())
    if isinstance(failing, list | tuple):
        for entry in failing:
            if isinstance(entry, dict):
                names.append(str(entry.get("name", "")))
            else:
                names.append(str(entry))
    return _dedupe_nonempty(names)


def _gate_c_failure_status(failure_names: list[str]) -> str:
    statuses = {_gate_c_failure_status_for_name(name) for name in failure_names}
    if not statuses:
        statuses = {"failed"}
    for status in GATE_C_FAILURE_DECISION_PRECEDENCE:
        if status in statuses:
            return status
    return "failed"


def _gate_c_failure_status_for_name(name: str) -> str:
    normalized = str(name).strip().lower().removeprefix("gate_c.")
    if normalized.endswith(":missing"):
        return "blocked_by_audit"
    return GATE_C_FAILURE_DECISION_BY_NAME.get(normalized, "failed")


def _gate_c_failure_reason(status: str, failure_names: list[str]) -> str:
    suffix = "|".join(failure_names) if failure_names else "unknown"
    if status == "blocked_by_audit":
        return f"gate_c_audit_blocker:{suffix}"
    if status == "blocked_by_parity":
        return f"gate_c_parity_blocker:{suffix}"
    if status == "blocked_by_risk":
        return f"gate_c_risk_blocker:{suffix}"
    return f"gate_c_blocking_failed:{suffix}"


def _dedupe_nonempty(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _research_decision_compare_fields(row: ExperimentRun) -> dict[str, Any]:
    decision = row.research_decision
    if not decision:
        return {}
    return {
        "research_decision_status": decision["status"],
        "research_decision_reason": decision["reason"],
        "research_decision_evidence": list(decision.get("evidence", ())),
        "research_decision": dict(decision),
    }


def _load_numpy(path_str: str) -> np.ndarray | None:
    path = Path(path_str)
    if not path.exists():
        return None
    try:
        arr = np.load(path, allow_pickle=False)
    except (OSError, ValueError) as exc:
        logger.warning("experiments._load_numpy: failed to load", path=str(path), error=str(exc))
        return None
    return np.asarray(arr, dtype=np.float64)


def _stamp_edge_metric_semantics(
    scorecard_payload: dict[str, Any],
    backtest_report_payload: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    scorecard = dict(scorecard_payload)
    report = dict(backtest_report_payload)
    if not _has_edge_round_trip_metric(report):
        return scorecard, report

    from hft_platform.contracts.alpha import (
        EDGE_METRIC_SOURCE_GATE,
        EDGE_METRIC_SUPPORTING_GATES,
        edge_metric_semantics,
    )

    gate_passed = _collect_sub_gate_pass_status(report)
    supporting_gates_status: dict[str, str] = {}
    for gate in (EDGE_METRIC_SOURCE_GATE, *EDGE_METRIC_SUPPORTING_GATES):
        observed = gate_passed.get(gate)
        if observed is None:
            supporting_gates_status[gate] = "absent"
        else:
            supporting_gates_status[gate] = "pass" if observed else "fail"
    validated = all(status == "pass" for status in supporting_gates_status.values())

    semantics = edge_metric_semantics(
        supporting_gates_status=supporting_gates_status,
        validated=validated,
    )
    scorecard["edge_metric_semantics"] = semantics

    details = report.get("details")
    if isinstance(details, dict):
        details_out = dict(details)
        details_out["edge_metric_semantics"] = semantics
        report["details"] = details_out
    else:
        report["edge_metric_semantics"] = semantics
    return scorecard, report


def _edge_metric_semantics_compare_fields(row: ExperimentRun) -> dict[str, Any]:
    report = _load_json_object(row.backtest_report_path)
    if not _has_edge_round_trip_metric(report):
        return {}

    scorecard = _load_json_object(row.scorecard_path)
    missing: list[str] = []
    if not _has_edge_metric_semantics(scorecard):
        missing.append("scorecard.edge_metric_semantics")
    if not _has_edge_metric_semantics(report):
        missing.append("report.edge_metric_semantics")

    if missing:
        return {
            "edge_metric_semantics_status": "legacy_missing",
            "edge_metric_semantics_missing": missing,
        }

    validated, failing_gates = _edge_metric_semantics_validation(scorecard)
    if not validated:
        return {
            "edge_metric_semantics_status": "gates_unvalidated",
            "edge_metric_semantics_failing_gates": failing_gates,
        }
    return {"edge_metric_semantics_status": "complete"}


def _load_json_object(path_str: str) -> dict[str, Any] | None:
    if not path_str:
        return None
    try:
        payload = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _has_edge_round_trip_metric(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("name") == "edge_per_round_trip":
            metrics = value.get("metrics")
            return isinstance(metrics, dict) and EDGE_METRIC_NAME in metrics
        return any(_has_edge_round_trip_metric(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_has_edge_round_trip_metric(v) for v in value)
    return False


def _has_edge_metric_semantics(value: Any) -> bool:
    return _find_edge_metric_semantics(value) is not None


def _find_edge_metric_semantics(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        semantics = value.get("edge_metric_semantics")
        if isinstance(semantics, dict) and (
            semantics.get("schema") == "edge_metric_semantics.v1"
            and semantics.get("metric") == EDGE_METRIC_NAME
            and semantics.get("source_gate") == "edge_per_round_trip"
        ):
            return semantics
        for v in value.values():
            found = _find_edge_metric_semantics(v)
            if found is not None:
                return found
        return None
    if isinstance(value, list | tuple):
        for v in value:
            found = _find_edge_metric_semantics(v)
            if found is not None:
                return found
    return None


def _edge_metric_semantics_validation(value: Any) -> tuple[bool, list[str]]:
    """Return ``(validated, failing_gates)`` from a stamped semantics label.

    A label is trustworthy only when it carries ``validated is True`` *and* its
    ``supporting_gates_status`` shows every gate as ``"pass"``. Legacy labels
    stamped before evidence was recorded (no ``validated`` key) are treated as
    unvalidated — an un-evidenced claim is not proof.
    """
    semantics = _find_edge_metric_semantics(value)
    if semantics is None:
        return False, []
    status_map = semantics.get("supporting_gates_status")
    failing: list[str] = []
    if isinstance(status_map, dict):
        failing = sorted(str(gate) for gate, status in status_map.items() if str(status) != "pass")
    return semantics.get("validated") is True, failing


def _collect_sub_gate_pass_status(value: Any) -> dict[str, bool]:
    """Map ``{sub_gate_name: passed}`` across a report's ``sub_gates_*`` entries.

    Walks the whole payload so it is robust to advisory vs blocking nesting.
    Only entries carrying both a string ``name`` and a boolean ``passed`` count,
    so the Gate-C root ``{"passed": True}`` (no ``name``) is ignored.
    """
    out: dict[str, bool] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            name = node.get("name")
            passed = node.get("passed")
            if isinstance(name, str) and isinstance(passed, bool):
                out[name] = passed
            for v in node.values():
                _walk(v)
        elif isinstance(node, list | tuple):
            for v in node:
                _walk(v)

    _walk(value)
    return out


def _paper_session_from_dict(payload: dict[str, Any], *, alpha_id: str) -> PaperTradeSession:
    alpha = str(payload.get("alpha_id") or alpha_id)
    started_at = str(payload.get("started_at", ""))
    ended_at = str(payload.get("ended_at", ""))
    duration_seconds = payload.get("duration_seconds")
    if duration_seconds is None:
        duration = _session_duration_seconds(started_at, ended_at, strict=False)
        if duration <= 0 and _is_legacy_zero_duration_session(payload, started_at=started_at, ended_at=ended_at):
            duration = LEGACY_ZERO_DURATION_FALLBACK_SECONDS
    else:
        try:
            duration = int(duration_seconds)
        except (TypeError, ValueError):
            duration = _session_duration_seconds(started_at, ended_at, strict=False)
    _dur_s = max(0, int(duration))
    raw_minutes = payload.get("session_duration_minutes")
    if raw_minutes is not None:
        try:
            session_duration_minutes: int | None = int(raw_minutes)
        except (TypeError, ValueError):
            session_duration_minutes = _dur_s // 60
    else:
        session_duration_minutes = _dur_s // 60
    return PaperTradeSession(
        alpha_id=alpha,
        session_id=str(payload.get("session_id", "")),
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=_dur_s,
        trading_day=str(payload.get("trading_day", "")),
        fills=int(payload.get("fills", 0)),
        pnl_bps=float(payload.get("pnl_bps", 0.0)),
        drift_alerts=int(payload.get("drift_alerts", 0)),
        execution_reject_rate=float(payload.get("execution_reject_rate", 0.0)),
        notes=str(payload.get("notes", "")),
        session_duration_minutes=session_duration_minutes,
        reject_rate_p95=(float(payload["reject_rate_p95"]) if payload.get("reject_rate_p95") is not None else None),
        regime=str(payload["regime"]) if payload.get("regime") else None,
    )


def _parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _trading_day_from_iso(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return datetime.fromtimestamp(timebase.now_s(), tz=UTC).date().isoformat()


def _coerce_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _resolve_session_window(
    *,
    started_at: str | None,
    ended_at: str | None,
    default_minutes: int,
) -> tuple[datetime, datetime]:
    default_delta = timedelta(minutes=max(1, int(default_minutes)))
    now = datetime.fromtimestamp(timebase.now_s(), tz=UTC)

    start = _parse_iso_timestamp(started_at) if started_at else None
    end = _parse_iso_timestamp(ended_at) if ended_at else None
    if started_at and start is None:
        raise ValueError(f"invalid_started_at: {started_at}")
    if ended_at and end is None:
        raise ValueError(f"invalid_ended_at: {ended_at}")
    if start is not None:
        start = _coerce_utc(start)
    if end is not None:
        end = _coerce_utc(end)

    if start is not None and end is not None:
        if end < start:
            raise ValueError(f"invalid_session_window: ended_at ({ended_at}) is earlier than started_at ({started_at})")
        if end == start:
            end = start + default_delta
        return start, end

    if start is not None:
        end = now if now > start else (start + default_delta)
        if end <= start:
            end = start + default_delta
        return start, end

    if end is not None:
        start = end - default_delta
        return start, end

    end = now
    start = end - default_delta
    return start, end


def _is_legacy_zero_duration_session(payload: dict[str, Any], *, started_at: str, ended_at: str) -> bool:
    if payload.get("duration_seconds") is not None:
        return False
    if payload.get("session_duration_minutes") is not None:
        return False
    start = _parse_iso_timestamp(started_at)
    end = _parse_iso_timestamp(ended_at)
    if start is None or end is None:
        return False
    return _coerce_utc(start) == _coerce_utc(end)


def _session_duration_seconds(started_at: str, ended_at: str, *, strict: bool = True) -> int:
    start = _parse_iso_timestamp(started_at)
    end = _parse_iso_timestamp(ended_at)
    if start is None:
        if strict:
            raise ValueError(f"invalid_started_at: {started_at}")
        return 0
    if end is None:
        if strict:
            raise ValueError(f"invalid_ended_at: {ended_at}")
        return 0
    duration = int((end - start).total_seconds())
    if duration < 0:
        if strict:
            raise ValueError(f"invalid_session_window: ended_at ({ended_at}) is earlier than started_at ({started_at})")
        return 0
    return duration


def _parse_iso_timestamp(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def gc_experiment_runs(
    *,
    base_dir: str | Path = "research/experiments",
    older_than_days: int = 90,
    apply: bool = False,
    promotions_dir: str = "config/strategy_promotions",
) -> dict[str, Any]:
    """Garbage-collect old experiment run artifacts."""
    import shutil

    tracker = ExperimentTracker(base_dir=base_dir)
    runs = tracker.list_runs(include_reruns=True)
    cutoff = datetime.fromtimestamp(timebase.now_s(), tz=UTC) - timedelta(days=max(0, int(older_than_days)))

    promoted_run_ids: set[str] = set()
    promo_path = Path(promotions_dir)
    if promo_path.exists():
        import yaml

        for yaml_file in promo_path.rglob("*.yaml"):
            try:
                payload = yaml.safe_load(yaml_file.read_text())
                if isinstance(payload, dict):
                    rid = payload.get("run_id")
                    if rid:
                        promoted_run_ids.add(str(rid))
            except Exception as _exc:  # noqa: BLE001
                continue

    candidates: list[dict[str, Any]] = []
    preserved: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    total_freed: int = 0

    for run in runs:
        run_dir = Path(base_dir) / "runs" / run.run_id
        if not run_dir.exists():
            continue
        try:
            run_ts = datetime.fromisoformat(run.timestamp.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        if run_ts >= cutoff:
            continue

        gate_c_passed = bool(run.gate_status.get("gate_c", False))
        is_promoted = run.run_id in promoted_run_ids
        if gate_c_passed or is_promoted:
            preserved.append(
                {
                    "run_id": run.run_id,
                    "alpha_id": run.alpha_id,
                    "reason": "gate_c_passed" if gate_c_passed else "promoted",
                    "timestamp": run.timestamp,
                }
            )
            continue

        dir_size = sum(f.stat().st_size for f in run_dir.rglob("*") if f.is_file())
        entry = {
            "run_id": run.run_id,
            "alpha_id": run.alpha_id,
            "timestamp": run.timestamp,
            "size_bytes": dir_size,
        }
        candidates.append(entry)
        if apply:
            try:
                shutil.rmtree(run_dir)
                deleted.append(entry)
                total_freed += dir_size
            except OSError as exc:
                logger.warning("gc_experiment_runs: delete failed", run_id=run.run_id, error=str(exc))

    return {
        "older_than_days": older_than_days,
        "applied": apply,
        "candidates": len(candidates),
        "preserved": len(preserved),
        "deleted": len(deleted),
        "freed_bytes": total_freed,
        "freed_mb": round(total_freed / (1024 * 1024), 2),
        "candidate_runs": candidates,
        "preserved_runs": preserved,
        "deleted_runs": deleted if apply else [],
    }
