"""A governed maker run, sealed, then reproduced end to end (ADR-009).

The unit tests pin each piece with fakes on both sides of every seam. This file runs the
whole chain with only the outside world faked:

    run_alpha_validation (governed) -> run_gate_c maker lane -> build_run_stamp -> seal
    -> verdict ledger -> reproduce.reproduce -> rebuild_config -> run_alpha_validation
    (``reproduces`` set, ``maker_days`` pinned) -> compare -> ledger/reproductions.jsonl

Real: ``run_alpha_validation``, ``run_gate_c``, ``build_run_stamp``, ``EvidenceWriter``,
``reproduce.reproduce`` / ``rebuild_config`` / ``load_run`` / ``verify_all``, the status
derivation, the research ``compute_scorecard``, the cost profile and latency profile files,
and the read provenance (``WindowRead.provenance`` hashes the rows with ``rows_sha256``, so a
changed row changes the hash the way it does in production).

Faked: the ClickHouse source (a dict of trading day -> rows), the maker engine (its daily PnL
is a pure function of the rows ``load_day`` returned), the git state (one fixed clean commit),
alpha discovery, Gates A and B, and where ``reproduce`` finds a profile by name (a YAML file
in the test's directory, read by the real ``load_profile``).

No ClickHouse is available to the unit environment, so this is the closest evidence that the
chain works.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import sys
import types
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hft_platform.alpha import provenance, validation
from hft_platform.alpha._validation_profile import ValidationProfile, load_profile
from hft_platform.alpha._validation_types import GateReport, ValidationConfig, ValidationResult
from hft_platform.alpha.evidence import EVIDENCE_ROOT_ENV, EvidenceWriter, RunMode, is_sealed
from hft_platform.alpha.gate_c_runtime import GateCMakerRuntime, GateCRuntime
from hft_platform.alpha.status import derive_status
from hft_platform.alpha.validation import run_alpha_validation
from hft_platform.contracts.alpha import AlphaStatus
from research.backtest.cost_models import load_cost_profile
from research.backtest.fill_models import QueueDepletionFill
from research.backtest.gate_c_runtime import build_gate_c_runtime
from research.backtest.maker_engine import LatencyProfile
from research.backtest.types import BacktestResult
from research.data_pipeline.dedup import DedupStats
from research.data_pipeline.reader import WindowRead
from research.registry import reproduce as reproduce_module
from research.registry.reproduce import ReproduceError, load_run, reproduce, verify_all

_ALPHA_ID = "maker_e2e"
_INSTRUMENT = "TMFC6"
_LATENCY_PROFILE = "r47_maker_shioaji_p95_v2026-04-24_measured"
_PROFILE_NAME = "e2e_loose"
_COMMIT = "c0ffee0000000000000000000000000000000001"
_OTHER_COMMIT = "deadbeef00000000000000000000000000000002"

_SCALE = 1_000_000  # ClickHouse raw price scale (x1,000,000); the maker lane's source hands rows in it
_REF = 20_000 * _SCALE
_DAYS = ("2026-03-16", "2026-03-17", "2026-03-18", "2026-03-19")
_NEW_DAY = "2026-03-20"

_PROFILE_YAML = """\
name: e2e_loose
is_strict: false
thresholds:
  maker:
    sharpe_is_min: 0.5
blocking_sub_gates: []
"""


# --- the faked outside world ----------------------------------------------------------------------


def _day_start_ns(day: str) -> int:
    return int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.UTC).timestamp()) * 1_000_000_000


def _day_rows(day: str) -> tuple[tuple[Any, ...], ...]:
    """Four trades of ``day``: ``("Tick", exch_ts_ns, price_x1e6, volume)``, priced above the reference."""
    start = _day_start_ns(day)
    shift = int(day[-2:])
    return tuple(("Tick", start + (k + 1) * 1_000_000_000, _REF + (shift + k) * _SCALE, 1 + k % 2) for k in range(4))


class _World:
    """The database and the engine's habits: what the source holds and what the engine does with it."""

    def __init__(self) -> None:
        self.table: dict[str, tuple[tuple[Any, ...], ...]] = {day: _day_rows(day) for day in _DAYS}
        self.engine_runs = 0
        self.counter_dependent = False  # True: the engine's PnL depends on how many times it has run
        self.context_rows_in = 0  # dedup statistic over the context days; not part of the window's rows
        self.loaded: list[tuple[int, str]] = []  # (engine run number, trading day) of every day read


class _Source:
    """A ``ClickHouseSource`` stand-in: its read provenance is the real ``WindowRead.provenance()``."""

    _host, _port = "fake", 0

    def __init__(self, world: _World) -> None:
        self._world = world
        self._reads: list[dict[str, Any]] = []

    @property
    def reads(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._reads)

    def health_check(self) -> None:
        return None

    def available_dates(self, symbol: str) -> list[str]:
        return sorted(self._world.table)

    def load_day(self, symbol: str, date: str) -> tuple[tuple[Any, ...], ...]:
        rows = self._world.table[date]
        self._world.loaded.append((self._world.engine_runs, date))
        start = _day_start_ns(date)
        read = WindowRead(
            symbol=symbol,
            start_ns=start,
            end_ns=start + 86_400 * 1_000_000_000,
            rows=rows,
            rows_fetched=len(rows),
            session_filtered=0,
            tick_dedup=DedupStats(rows_in=len(rows) + self._world.context_rows_in, rows_out=len(rows)),
            bidask_removed=0,
        )
        self._reads.append(read.provenance())
        return rows


def _make_engine(world: _World) -> type:
    class _Engine:
        """A ``MakerEngine`` stand-in: a day's PnL is a pure function of the rows ``load_day`` returned."""

        def __init__(
            self, fill_model: Any, cost_model: Any, ck_source: _Source, latency_profile: Any | None = None
        ) -> None:
            self._fill_model = fill_model
            self._cost_model = cost_model
            self._source = ck_source

        def run(
            self, strategy: Any, instrument: str, dates: list[str] | None = None, pipeline_mode: str = "strict"
        ) -> BacktestResult:
            world.engine_runs += 1
            drift = 0.25 * (world.engine_runs - 1) if world.counter_dependent else 0.0
            daily: list[dict[str, Any]] = []
            for date in dates if dates is not None else self._source.available_dates(instrument):
                rows = self._source.load_day(instrument, date)
                gross = sum(int(row[3]) * (int(row[2]) - _REF) for row in rows) // _SCALE
                net = float(self._cost_model.apply(gross + drift, len(rows)))
                daily.append({"date": date, "pnl_pts": round(net, 2), "gross_pts": gross, "fills": len(rows)})
            equity = np.cumsum([0.0, *(d["pnl_pts"] for d in daily)])
            returns = np.diff(equity)
            sharpe = (
                float(returns.mean() / returns.std() * np.sqrt(252)) if len(returns) > 1 and returns.std() > 0 else 0.0
            )
            drawdown = max(
                float((peak - value) / max(abs(peak), 1e-9))
                for peak, value in zip(np.maximum.accumulate(equity), equity)
            )
            total_fills = sum(d["fills"] for d in daily)
            winning = sum(1 for d in daily if d["pnl_pts"] > 0)
            return BacktestResult(
                signals=np.array([]),
                equity_curve=equity,
                positions=np.array([]),
                sharpe_is=sharpe,
                sharpe_oos=0.0,
                ic_series=np.array([]),
                ic_mean=0.0,
                ic_std=0.0,
                ic_tstat=0.0,
                ic_pvalue=1.0,
                ic_halflife=0,
                sortino=0.0,
                cvar_5pct=0.0,
                turnover=0.0,
                max_drawdown=drawdown,
                regime_metrics={},
                capacity_estimate=0.0,
                run_id=uuid.uuid4().hex[:12],
                config_hash="",
                latency_profile={},
                engine_type="maker",
                fill_model=self._fill_model.label,
                cost_model=self._cost_model.label,
                instrument=instrument,
                pipeline_mode=pipeline_mode,
                maker_scorecard={
                    "total_pnl_pts": round(float(equity[-1]), 2),
                    "total_fills": total_fills,
                    "pnl_per_fill": round(float(equity[-1]) / total_fills, 4) if total_fills else 0.0,
                    "winning_days": winning,
                    "winning_day_pct": round(winning / len(daily) * 100, 1) if daily else 0,
                    "n_days": len(daily),
                },
                per_spread_breakdown={},
                daily_pnl=daily,
            )

    return _Engine


class _Strategy:
    def on_tick(self, tick: Any) -> list:
        return []

    def on_fill(self, side: str, price: int, mid_price: float) -> None:
        return None


def _runtime(world: _World) -> GateCRuntime:
    """The research Gate C runtime (real scorecard), with the maker lane's source and engine swapped for fakes."""
    maker = GateCMakerRuntime(
        load_cost_profile=load_cost_profile,
        queue_depletion_fill=QueueDepletionFill,
        clickhouse_source=lambda: _Source(world),
        latency_profile=LatencyProfile,
        maker_engine=_make_engine(world),
    )
    return dataclasses.replace(build_gate_c_runtime(), load_maker_runtime=lambda: maker)


class _Git:
    """The checkout's git state: one clean commit, unless a test moves it."""

    def __init__(self) -> None:
        self.commit: str | None = _COMMIT
        self.dirty: bool | None = False

    def __call__(self, root: Path) -> tuple[str | None, bool | None]:
        return self.commit, self.dirty


def _snapshot(root: Path) -> dict[str, str]:
    """Every file under ``root`` with its sha256: what a refusal must leave exactly as it was."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@dataclasses.dataclass
class _Lab:
    root: Path  # the evidence root
    project: Path
    world: _World
    git: _Git
    profile: ValidationProfile
    runner_calls: list[ValidationConfig]

    @property
    def writer(self) -> EvidenceWriter:
        return EvidenceWriter(self.root)

    def config(self, **overrides: Any) -> ValidationConfig:
        fields: dict[str, Any] = {
            "alpha_id": _ALPHA_ID,
            "data_paths": [],
            "project_root": str(self.project),
            "experiments_dir": str(self.root),
            "run_mode": "governed",
            "profile": self.profile,
        }
        fields.update(overrides)
        return ValidationConfig(**fields)

    def run(self, **overrides: Any) -> ValidationResult:
        """A governed run through the real ``run_alpha_validation``."""
        return run_alpha_validation(self.config(**overrides), gate_c_runtime=_runtime(self.world))

    def runner(self, config: ValidationConfig) -> ValidationResult:
        """What ``reproduce`` calls to rerun: the same real function, a fresh runtime over today's table."""
        self.runner_calls.append(config)
        return run_alpha_validation(config, gate_c_runtime=_runtime(self.world))

    def reproduce(self, run_id: str, *, git: Callable[[Path], Any] | None = None) -> dict[str, Any]:
        return reproduce(run_id, root=self.root, project_root=self.project, runner=self.runner, git=git or self.git)

    def verdicts(self) -> list[dict[str, Any]]:
        return list(self.writer.read_verdicts())

    def reproductions(self) -> list[dict[str, Any]]:
        return list(self.writer.read_reproductions())

    def meta(self, run_id: str) -> dict[str, Any]:
        return json.loads((self.root / "runs" / run_id / "meta.json").read_text(encoding="utf-8"))

    def manifest(self, run_id: str) -> dict[str, Any]:
        return json.loads((self.root / "runs" / run_id / "manifest.json").read_text(encoding="utf-8"))

    def stamp(self, run_id: str) -> dict[str, Any]:
        return self.meta(run_id)["run_stamp"]


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Lab:
    root = tmp_path / "evidence"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(root))
    monkeypatch.setattr(sys, "path", list(sys.path))  # run_alpha_validation puts the project root on sys.path

    git = _Git()
    monkeypatch.setattr(validation, "git_state", git)
    monkeypatch.setattr(provenance, "git_state", git)

    alpha = types.SimpleNamespace(
        manifest=types.SimpleNamespace(
            alpha_id=_ALPHA_ID, strategy_type="maker", instrument=_INSTRUMENT, latency_profile=_LATENCY_PROFILE
        ),
        create_maker_strategy=_Strategy,
    )
    registry = types.SimpleNamespace(discover=lambda _path: {_ALPHA_ID: alpha})
    monkeypatch.setattr("hft_platform.alpha.discovery.AlphaDiscoveryRegistry", lambda: registry)
    monkeypatch.setattr(validation, "run_gate_a", lambda *_a, **_k: GateReport(gate="Gate A", passed=True, details={}))
    monkeypatch.setattr(validation, "run_gate_b", lambda **_k: GateReport(gate="Gate B", passed=True, details={}))

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / f"{_PROFILE_NAME}.yaml").write_text(_PROFILE_YAML, encoding="utf-8")
    monkeypatch.setattr(reproduce_module, "_default_load_profile", lambda name: load_profile(profiles / f"{name}.yaml"))

    return _Lab(
        root=root,
        project=project,
        world=_World(),
        git=git,
        profile=load_profile(profiles / f"{_PROFILE_NAME}.yaml"),
        runner_calls=[],
    )


@pytest.fixture
def original(lab: _Lab) -> types.SimpleNamespace:
    """One governed maker run over the four trading days, sealed, with the world as it was."""
    result = lab.run()
    assert result.run_id, result.gate_c.details
    assert result.gate_c.details["verdict"]["verdict"] == "PASS", result.gate_c.details["verdict"]
    return types.SimpleNamespace(run_id=result.run_id, result=result, verdicts=lab.verdicts())


def _paths(event: Mapping[str, Any]) -> list[str]:
    return [str(difference["path"]) for difference in event["differences"]]


# --- 1. the unchanged world ---------------------------------------------------------------------


def test_original_governed_maker_run_is_sealed_with_everything_a_rerun_needs(lab: _Lab, original) -> None:
    stamp = lab.stamp(original.run_id)
    assert is_sealed(lab.root / "runs" / original.run_id)
    assert list(lab.world.table) == list(_DAYS)
    assert stamp["invocation"]["engine"]["days"] == list(_DAYS)
    assert stamp["invocation"]["config"]["run_mode"] == "governed"
    assert stamp["invocation"]["config"]["profile"]["name"] == _PROFILE_NAME
    assert stamp["git_commit"] == _COMMIT
    assert stamp["git_dirty"] is False
    assert stamp["data_reads"]["rows_hashed"] is True
    assert stamp["data_reads"]["n_reads"] == len(_DAYS)
    assert [event["stage"] for event in original.verdicts] == ["gate_a", "gate_b", "gate_c"]
    assert derive_status(original.verdicts) is AlphaStatus.GATE_C


def test_reproduce_of_an_unchanged_world_is_reproduced_with_one_event_and_a_linked_rerun(lab: _Lab, original) -> None:
    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "REPRODUCED"
    assert event["inputs_changed"] == []
    assert event["inputs_unrecorded"] == []
    assert event["n_compared"] > 0
    assert event["n_differences"] == 0
    assert event["differences"] == []
    assert event["original_run_id"] == original.run_id
    assert event["original_verdict"] == event["rerun_verdict"] == "PASS"

    assert lab.reproductions() == [json.loads(json.dumps(event))]
    rerun_id = event["rerun_run_id"]
    assert rerun_id != original.run_id
    assert lab.manifest(rerun_id)["reproduces"] == original.run_id
    assert "reproduces" not in lab.manifest(original.run_id)
    assert (
        lab.stamp(rerun_id)["invocation"]["engine"]["days"]
        == lab.stamp(original.run_id)["invocation"]["engine"]["days"]
    )
    assert len(lab.runner_calls) == 1
    assert lab.runner_calls[0].reproduces == original.run_id
    assert lab.runner_calls[0].run_mode == "governed"
    assert lab.runner_calls[0].maker_days == _DAYS


def test_reproduce_seals_the_rerun_and_the_validation_directories_with_the_link(lab: _Lab, original) -> None:
    event = lab.reproduce(original.run_id)

    links = [
        json.loads(path.read_text(encoding="utf-8")).get("reproduces")
        for path in sorted(lab.root.glob(f"validations/{_ALPHA_ID}/*/manifest.json"))
    ]
    assert sorted(links, key=str) == sorted([None, original.run_id], key=str)
    assert is_sealed(lab.root / "runs" / event["rerun_run_id"])
    assert load_run(lab.root, event["rerun_run_id"]).alpha_id == _ALPHA_ID


# --- 2. a rerun is not new evidence: no verdict event, no status change ------------------------------


def test_reproduce_leaves_the_verdict_ledger_and_the_derived_status_as_they_were(lab: _Lab, original) -> None:
    before_bytes = lab.writer.ledger_path.read_bytes()

    lab.reproduce(original.run_id)

    assert lab.verdicts() == original.verdicts
    assert lab.writer.ledger_path.read_bytes() == before_bytes
    assert derive_status(lab.verdicts()) is AlphaStatus.GATE_C


def test_reproduce_does_not_move_an_alpha_that_a_later_stage_event_lifted_above_gate_c(lab: _Lab, original) -> None:
    lab.writer.append_verdict(
        {"alpha_id": _ALPHA_ID, "stage": "gate_d", "passed": True, "run_id": original.run_id}, mode=RunMode.GOVERNED
    )
    before = lab.verdicts()
    assert derive_status(before) is AlphaStatus.GATE_D  # the precondition: the alpha stands above Gate C

    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "REPRODUCED"
    assert lab.verdicts() == before
    assert derive_status(lab.verdicts()) is AlphaStatus.GATE_D


# --- 3. the source gains a trading day -----------------------------------------------------------------


def test_reproduce_reads_only_the_originals_days_when_the_source_has_gained_a_day(lab: _Lab, original) -> None:
    lab.world.table[_NEW_DAY] = _day_rows(_NEW_DAY)
    runs_before = lab.world.engine_runs

    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "REPRODUCED"
    assert event["inputs_changed"] == []
    assert event["n_differences"] == 0
    rerun_days = [day for run, day in lab.world.loaded if run > runs_before]
    assert rerun_days == list(_DAYS)
    assert _NEW_DAY not in rerun_days
    assert lab.stamp(event["rerun_run_id"])["invocation"]["engine"]["days"] == list(_DAYS)
    assert lab.stamp(event["rerun_run_id"])["data_reads"]["n_reads"] == len(_DAYS)


# --- 4. one row of one day changes -----------------------------------------------------------------------


def _with_row_changed(
    rows: tuple[tuple[Any, ...], ...], index: int, field: int, value: Any
) -> tuple[tuple[Any, ...], ...]:
    edited = list(rows)
    row = list(edited[index])
    row[field] = value
    edited[index] = tuple(row)
    return tuple(edited)


@pytest.mark.parametrize(
    ("field", "value", "results_differ"),
    [
        pytest.param(1, 1, False, id="timestamp_the_engine_ignores"),
        pytest.param(2, _REF + 40 * _SCALE, True, id="price_the_engine_uses"),
    ],
)
def test_reproduce_reports_inputs_changed_when_one_row_of_one_original_day_changes(
    lab: _Lab, original, field: int, value: Any, results_differ: bool
) -> None:
    day = _DAYS[1]
    lab.world.table[day] = _with_row_changed(lab.world.table[day], 2, field, value)

    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "INPUTS_CHANGED"
    assert event["inputs_changed"] == ["data"]
    assert (event["n_differences"] > 0) is results_differ
    assert lab.verdicts() == original.verdicts
    assert len(lab.reproductions()) == 1


def test_reproduce_event_carries_both_verdicts_when_the_changed_row_changes_the_verdict(lab: _Lab, original) -> None:
    day = _DAYS[0]
    lab.world.table[day] = tuple(
        ("Tick", row[1], _REF - 50 * _SCALE, row[3]) for row in lab.world.table[day]
    )  # the whole day trades far below the reference: a losing day

    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "INPUTS_CHANGED"
    assert event["inputs_changed"] == ["data"]
    assert event["original_verdict"] == "PASS"
    assert event["rerun_verdict"] not in (None, "PASS")
    assert lab.verdicts() == original.verdicts


def test_reproduce_still_reports_reproduced_when_only_the_context_dedup_statistics_differ(lab: _Lab, original) -> None:
    # ``data_reads.sha256`` covers dedup counts over the context days, so it moves although the rows do not;
    # the data identity is the content digest over the windows and their row hashes.
    lab.world.context_rows_in = 7

    event = lab.reproduce(original.run_id)

    first, second = lab.stamp(original.run_id)["data_reads"], lab.stamp(event["rerun_run_id"])["data_reads"]
    assert first["sha256"] != second["sha256"]
    assert first["content_sha256"] == second["content_sha256"]
    assert event["outcome"] == "REPRODUCED"
    assert event["inputs_changed"] == []


# --- 5. the same rows, an engine that is not deterministic ---------------------------------------------------


def test_reproduce_reports_not_reproduced_when_the_engine_result_depends_on_how_often_it_ran(lab: _Lab) -> None:
    lab.world.counter_dependent = True
    original = lab.run()
    assert original.run_id
    before = lab.verdicts()

    event = lab.reproduce(original.run_id)

    assert event["outcome"] == "NOT_REPRODUCED"
    assert event["inputs_changed"] == []
    assert event["n_differences"] > 0
    assert "backtest_report.details.daily_pnl[0].pnl_pts" in _paths(event)
    assert lab.verdicts() == before
    assert [e["outcome"] for e in lab.reproductions()] == ["NOT_REPRODUCED"]


# --- 6. one of the original's days is gone -------------------------------------------------------------------


def test_reproduce_is_refused_when_a_day_the_original_ran_is_gone_from_the_source(lab: _Lab, original) -> None:
    gone = _DAYS[2]
    del lab.world.table[gone]
    runs_before = sorted(path.name for path in (lab.root / "runs").iterdir())

    with pytest.raises(ReproduceError, match="no sealed Gate C run"):
        lab.reproduce(original.run_id)

    assert lab.reproductions() == []
    assert lab.verdicts() == original.verdicts
    assert len(lab.runner_calls) == 1  # the rerun was attempted and came back INVALID, not skipped
    assert sorted(path.name for path in (lab.root / "runs").iterdir()) == runs_before  # no run directory made
    # The refusal is for the right reason: the rerun's own report says which pinned day the source no longer holds.
    reports = [
        json.loads(path.read_text(encoding="utf-8"))["details"]
        for path in sorted(lab.root.glob(f"validations/{_ALPHA_ID}/*/backtest_report.json"))
    ]
    invalid = [details for details in reports if details.get("error") == "pinned_days_missing"]
    assert len(invalid) == 1
    assert invalid[0]["missing"] == [gone]
    assert invalid[0]["verdict"]["verdict"] == "INVALID"


# --- 7. the checkout moved to another commit -----------------------------------------------------------------


def test_reproduce_is_refused_before_any_rerun_when_the_checkout_is_on_another_commit(lab: _Lab, original) -> None:
    before = _snapshot(lab.root)

    with pytest.raises(ReproduceError, match="check that commit out"):
        lab.reproduce(original.run_id, git=lambda _root: (_OTHER_COMMIT, False))

    assert lab.runner_calls == []
    assert _snapshot(lab.root) == before


@pytest.mark.parametrize(
    ("state", "message"),
    [((_COMMIT, True), "uncommitted changes"), ((None, None), "unknown")],
    ids=["dirty_tree", "git_cannot_say"],
)
def test_reproduce_is_refused_before_any_rerun_when_the_tree_is_not_clean_or_not_known(
    lab: _Lab, original, state: tuple[str | None, bool | None], message: str
) -> None:
    before = _snapshot(lab.root)

    with pytest.raises(ReproduceError, match=message):
        lab.reproduce(original.run_id, git=lambda _root: state)

    assert lab.runner_calls == []
    assert _snapshot(lab.root) == before


# --- 8. a rerun cannot itself be reproduced -------------------------------------------------------------------


def test_reproduce_of_a_rerun_is_refused_and_appends_nothing(lab: _Lab, original) -> None:
    rerun_id = lab.reproduce(original.run_id)["rerun_run_id"]
    before = _snapshot(lab.root)

    with pytest.raises(ReproduceError, match="is itself a rerun"):
        lab.reproduce(rerun_id)

    assert _snapshot(lab.root) == before
    assert len(lab.reproductions()) == 1
    assert lab.verdicts() == original.verdicts


# --- 9. the seal ------------------------------------------------------------------------------------------------


def _flip_one_digit(path: Path) -> None:
    data = bytearray(path.read_bytes())
    index = next(i for i, byte in enumerate(data) if chr(byte).isdigit())
    data[index] = ord("0") if data[index] != ord("0") else ord("1")
    path.write_bytes(bytes(data))


def test_verify_all_reports_every_sealed_directory_intact_after_a_reproduction(lab: _Lab, original) -> None:
    event = lab.reproduce(original.run_id)

    report = verify_all(lab.root)

    assert len(report) == 4  # two runs and the two validation directories
    assert f"runs/{original.run_id}" in report
    assert f"runs/{event['rerun_run_id']}" in report
    assert all(changed == [] for changed in report.values()), report
    assert verify_all(lab.root, [original.run_id]) == {f"runs/{original.run_id}": []}


def test_verify_all_reports_a_changed_report_and_reproduce_refuses_that_run(lab: _Lab, original) -> None:
    _flip_one_digit(lab.root / "runs" / original.run_id / "backtest_report.json")
    before = _snapshot(lab.root)

    report = verify_all(lab.root)

    assert report[f"runs/{original.run_id}"] == ["backtest_report.json"]
    assert [key for key, changed in report.items() if changed] == [f"runs/{original.run_id}"]
    with pytest.raises(ReproduceError, match="no longer matches its manifest: backtest_report.json"):
        lab.reproduce(original.run_id)
    assert lab.runner_calls == []
    assert _snapshot(lab.root) == before
    assert lab.reproductions() == []


# --- 10. an exploratory run is not evidence ----------------------------------------------------------------------


def test_reproduce_of_an_exploratory_run_kept_outside_the_evidence_root_is_refused_as_not_found(
    lab: _Lab, tmp_path: Path
) -> None:
    scratch = tmp_path / "exploratory_experiments"
    result = lab.run(run_mode="exploratory", experiments_dir=str(scratch), profile=None)
    assert result.run_id
    assert (scratch / "runs" / result.run_id / "meta.json").is_file()  # the run exists, outside the evidence root

    with pytest.raises(ReproduceError, match="not found"):
        lab.reproduce(result.run_id)

    assert lab.runner_calls == []
    assert not lab.root.exists()  # nothing was written to the evidence root


def test_reproduce_of_an_exploratory_run_left_inside_the_evidence_root_is_refused_as_not_sealed(lab: _Lab) -> None:
    result = lab.run(run_mode="exploratory", profile=None)  # experiments_dir is the evidence root
    assert result.run_id
    run_directory = lab.root / "runs" / result.run_id
    assert (run_directory / "meta.json").is_file()
    assert not is_sealed(run_directory)
    assert lab.verdicts() == []
    before = _snapshot(lab.root)

    with pytest.raises(ReproduceError, match="is not sealed"):
        lab.reproduce(result.run_id)

    assert lab.runner_calls == []
    assert _snapshot(lab.root) == before
    assert lab.reproductions() == []


# --- 11. a governed maker run must be able to say what it read (ADR-011) ------------------------------------------


def test_governed_maker_run_whose_source_records_no_hashed_reads_is_invalid(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_Source, "reads", property(lambda self: ()))

    result = lab.run()

    details = result.gate_c.details
    assert result.gate_c.passed is False
    assert [(c["name"], c["outcome"]) for c in details["gate_c_checks"]] == [("gate_c.data_reproducible", "error")]
    assert details["error"] == "data_reads_not_hashed"
    assert details["verdict"]["verdict"] == "INVALID"


def test_governed_maker_run_with_a_read_that_carries_no_row_hash_is_invalid(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed = _Source.reads.fget
    assert hashed is not None

    def without_one_hash(self: _Source) -> tuple[dict[str, Any], ...]:
        reads = [dict(read) for read in hashed(self)]
        reads[-1].pop("rows_sha256")
        return tuple(reads)

    monkeypatch.setattr(_Source, "reads", property(without_one_hash))

    details = lab.run().gate_c.details
    assert details["error"] == "data_reads_not_hashed"
    assert details["n_reads"] == len(_DAYS)
    assert details["verdict"]["verdict"] == "INVALID"


def test_exploratory_maker_run_without_data_governance_does_not_need_recorded_reads(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_Source, "reads", property(lambda self: ()))

    result = lab.run(run_mode="exploratory", experiments_dir=str(tmp_path / "scratch"), profile=None)

    assert result.run_id
    assert "data_reads_not_hashed" not in str(result.gate_c.details)


def test_exploratory_maker_run_that_enforces_data_governance_needs_recorded_reads(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_Source, "reads", property(lambda self: ()))

    result = lab.run(
        run_mode="exploratory", experiments_dir=str(tmp_path / "scratch"), profile=None, enforce_data_governance=True
    )

    assert result.gate_c.details["error"] == "data_reads_not_hashed"
