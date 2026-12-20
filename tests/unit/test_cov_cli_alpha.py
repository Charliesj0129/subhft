"""Coverage tests for hft_platform.cli._alpha: import guards, profile and scorecard pre-flight, output files."""

from __future__ import annotations

import json
import sys
import types
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hft_platform.cli import _alpha


def _module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _block_import(monkeypatch, name: str) -> None:
    monkeypatch.setitem(sys.modules, name, None)


class _ProfileLoader:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.loaded: list[Path] = []
        self.result: object = SimpleNamespace(name="vm_strict", is_strict=True)
        self.error: Exception | None = None

    def load_profile(self, path: Path):
        self.loaded.append(path)
        if self.error is not None:
            raise self.error
        return self.result

    def repo_path_or_relative(self, relative: str) -> Path:
        return self.tmp_path / relative


@pytest.fixture()
def profile_loader(tmp_path, monkeypatch):
    loader = _ProfileLoader(tmp_path)
    monkeypatch.setitem(
        sys.modules,
        "hft_platform.alpha._validation_profile",
        _module("hft_platform.alpha._validation_profile", load_profile=loader.load_profile),
    )
    monkeypatch.setitem(
        sys.modules,
        "hft_platform.alpha.paths",
        _module("hft_platform.alpha.paths", repo_path_or_relative=loader.repo_path_or_relative),
    )
    monkeypatch.chdir(tmp_path)
    return loader


def test_profile_loader_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha._validation_profile")

    with pytest.raises(SystemExit) as exc:
        _alpha._load_strict_validation_profile("strict")

    assert exc.value.code == 1
    assert capsys.readouterr().err.startswith("Failed to import validation profile loader: ")


def test_profile_name_is_resolved_inside_the_profiles_directory_when_it_exists(profile_loader, tmp_path):
    directory = tmp_path / "config" / "research" / "profiles"
    directory.mkdir(parents=True)
    (directory / "strict_v2.yaml").write_text("x")

    profile = _alpha._load_strict_validation_profile("strict_v2")

    assert profile is profile_loader.result
    assert profile_loader.loaded == [directory / "strict_v2.yaml"]


def test_an_existing_relative_path_is_used_as_given(profile_loader, tmp_path):
    (tmp_path / "mine.yaml").write_text("x")

    _alpha._load_strict_validation_profile("mine.yaml")

    assert profile_loader.loaded == [Path("mine.yaml")]


def test_an_absolute_path_is_used_as_given(profile_loader, tmp_path):
    absolute = tmp_path / "elsewhere" / "p.yaml"

    _alpha._load_strict_validation_profile(str(absolute))

    assert profile_loader.loaded == [absolute]


def test_an_unknown_profile_name_falls_through_to_the_loader_and_reports_not_found(profile_loader, capsys):
    profile_loader.error = FileNotFoundError("no such profile")

    with pytest.raises(SystemExit) as exc:
        _alpha._load_strict_validation_profile("ghost")

    assert exc.value.code == 2
    assert profile_loader.loaded == [Path("ghost")]
    assert capsys.readouterr().err == "[hft alpha validate] profile not found: no such profile\n"


def test_a_profile_that_fails_to_load_exits_two(profile_loader, capsys):
    profile_loader.error = ValueError("bad yaml")

    with pytest.raises(SystemExit) as exc:
        _alpha._load_strict_validation_profile("broken")

    assert exc.value.code == 2
    assert capsys.readouterr().err == "[hft alpha validate] profile load failed: bad yaml\n"


@pytest.mark.parametrize(
    ("profile", "label"),
    [
        (SimpleNamespace(name="loose_v1", is_strict=False), "loose_v1"),
        (SimpleNamespace(), "unnamed"),
    ],
)
def test_a_non_strict_profile_is_refused(profile_loader, capsys, profile, label):
    profile_loader.result = profile

    with pytest.raises(SystemExit) as exc:
        _alpha._load_strict_validation_profile("unnamed")

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert f"profile '{label}' is not strict; refusing to run." in err


def _scorecard(tmp_path, payload) -> str:
    path = tmp_path / "scorecard.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return str(path)


def test_scorecard_guard_ignores_a_missing_argument_and_a_missing_file(tmp_path):
    assert _alpha._refuse_screen_or_synthetic_scorecard(None) is None
    assert _alpha._refuse_screen_or_synthetic_scorecard(str(tmp_path / "absent.json")) is None


def test_scorecard_guard_reports_an_unreadable_scorecard_but_does_not_exit(tmp_path, capsys):
    path = _scorecard(tmp_path, "{not json")

    assert _alpha._refuse_screen_or_synthetic_scorecard(path) is None

    assert capsys.readouterr().err.startswith(f"[hft alpha promote] failed to read scorecard {path}: ")


def test_scorecard_guard_refuses_a_screen_only_artifact(tmp_path, capsys):
    path = _scorecard(tmp_path, {"screen_only": True, "equity_source": "real"})

    with pytest.raises(SystemExit) as exc:
        _alpha._refuse_screen_or_synthetic_scorecard(path)

    assert exc.value.code == 2
    assert "cannot_promote_screen_artifact" in capsys.readouterr().err


@pytest.mark.parametrize("equity_source", ["synthetic", "  synthetic  "])
def test_scorecard_guard_refuses_synthetic_equity(tmp_path, capsys, equity_source):
    path = _scorecard(tmp_path, {"screen_only": False, "equity_source": equity_source})

    with pytest.raises(SystemExit) as exc:
        _alpha._refuse_screen_or_synthetic_scorecard(path)

    assert exc.value.code == 2
    assert "cannot_promote_synthetic_equity" in capsys.readouterr().err


@pytest.mark.parametrize("payload", [{}, {"equity_source": "real"}, {"equity_source": 5}, {"screen_only": False}])
def test_scorecard_guard_accepts_a_real_equity_scorecard(tmp_path, capsys, payload):
    path = _scorecard(tmp_path, payload)

    assert _alpha._refuse_screen_or_synthetic_scorecard(path) is None

    assert capsys.readouterr().err == ""


class _FakeMonitor:
    instances: list[_FakeMonitor] = []

    def __init__(self, promotions_dir) -> None:
        self.promotions_dir = promotions_dir
        self.evaluated: list[tuple] = []
        self.applied: list[object] = []
        _FakeMonitor.instances.append(self)

    def evaluate(self, alpha_id, live_metrics):
        self.evaluated.append((alpha_id, live_metrics))
        return SimpleNamespace(to_dict=lambda: {"alpha_id": alpha_id, "decision": "hold"})

    def apply_decision(self, status) -> None:
        self.applied.append(status)


@pytest.fixture()
def fake_canary(monkeypatch):
    _FakeMonitor.instances = []
    monkeypatch.setitem(
        sys.modules, "hft_platform.alpha.canary", _module("hft_platform.alpha.canary", CanaryMonitor=_FakeMonitor)
    )
    return _FakeMonitor


def _evaluate_args(**overrides) -> Namespace:
    values = {
        "promotions_dir": "promotions",
        "alpha_id": "alpha_x",
        "slippage_bps": "1.5",
        "dd_contrib": "0.02",
        "error_rate": "0.001",
        "sessions": "6",
        "sharpe_live": None,
        "replay_parity_report": None,
        "apply": False,
        "out": None,
    }
    values.update(overrides)
    return Namespace(**values)


def test_canary_evaluate_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha.canary")

    with pytest.raises(SystemExit) as exc:
        _alpha.cmd_alpha_canary_evaluate(_evaluate_args())

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Failed to import canary monitor: ")


def test_canary_evaluate_forwards_replay_parity_reports_and_sharpe(fake_canary, capsys):
    _alpha.cmd_alpha_canary_evaluate(
        _evaluate_args(sharpe_live="1.25", replay_parity_report=[Path("a.json"), "b.json"])
    )

    (monitor,) = fake_canary.instances
    assert monitor.promotions_dir == "promotions"
    assert monitor.evaluated == [
        (
            "alpha_x",
            {
                "slippage_bps": 1.5,
                "drawdown_contribution": 0.02,
                "execution_error_rate": 0.001,
                "sessions_live": 6,
                "sharpe_live": 1.25,
                "replay_parity_reports": ["a.json", "b.json"],
            },
        )
    ]
    assert json.loads(capsys.readouterr().out) == {"alpha_id": "alpha_x", "decision": "hold"}


def test_canary_evaluate_applies_the_decision_and_writes_the_output_file(fake_canary, tmp_path, capsys):
    out_path = tmp_path / "nested" / "status.json"

    _alpha.cmd_alpha_canary_evaluate(_evaluate_args(apply=True, out=str(out_path)))

    (monitor,) = fake_canary.instances
    assert len(monitor.applied) == 1
    assert "replay_parity_reports" not in monitor.evaluated[0][1]
    expected = {"alpha_id": "alpha_x", "applied": True, "decision": "hold"}
    assert json.loads(out_path.read_text()) == expected
    assert json.loads(capsys.readouterr().out) == expected


class _FakeScheduler:
    instances: list[_FakeScheduler] = []

    def __init__(self, monitor, dry_run) -> None:
        self.monitor = monitor
        self.dry_run = dry_run
        _FakeScheduler.instances.append(self)

    async def evaluate_all(self):
        return [SimpleNamespace(to_dict=lambda: {"alpha_id": "alpha_x", "decision": "promote"})]


def test_canary_auto_evaluate_writes_the_summary_file_when_asked(monkeypatch, fake_canary, tmp_path, capsys):
    _FakeScheduler.instances = []
    monkeypatch.setitem(
        sys.modules,
        "hft_platform.alpha.canary_scheduler",
        _module("hft_platform.alpha.canary_scheduler", CanaryAutoScheduler=_FakeScheduler),
    )
    out_path = tmp_path / "deep" / "auto.json"

    _alpha.cmd_alpha_canary_auto_evaluate(Namespace(promotions_dir="promotions", dry_run=True, out=str(out_path)))

    expected = {"count": 1, "dry_run": True, "results": [{"alpha_id": "alpha_x", "decision": "promote"}]}
    assert json.loads(out_path.read_text()) == expected
    assert json.loads(capsys.readouterr().out) == expected
    (scheduler,) = _FakeScheduler.instances
    assert scheduler.dry_run is True
    assert scheduler.monitor is fake_canary.instances[0]


class _FakeTracker:
    rows: list[dict] = []

    def __init__(self, base_dir) -> None:
        self.base_dir = base_dir

    def compare(self, run_ids):
        return list(_FakeTracker.rows)


@pytest.fixture()
def fake_tracker(monkeypatch):
    monkeypatch.setattr("hft_platform.alpha.experiments.ExperimentTracker", _FakeTracker)
    return _FakeTracker


def test_ab_compare_prints_numeric_metrics_and_skips_the_rest(fake_tracker, capsys):
    fake_tracker.rows = [
        {"run_id": "a", "alpha_id": "x", "note": "text", "sharpe": 1.5, "dd": 2, "weird": 1},
        {"run_id": "b", "alpha_id": "x", "note": "other", "sharpe": 2.0, "weird": "abc", "only_b": 3},
    ]

    _alpha.cmd_alpha_ab_compare(Namespace(run_id_a="a", run_id_b="b", base_dir="runs"))

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "A/B Comparison: a vs b"
    metric_lines = [line for line in lines if line[:20].strip() in {"sharpe", "dd", "weird", "only_b", "note"}]
    assert metric_lines == [
        f"{'sharpe':<20}{'1.500':<16}{'2.000':<16}{'+0.500':<16}",
        f"{'dd':<20}{'2.000':<16}{'-':<16}{'-':<16}",
        f"{'only_b':<20}{'-':<16}{'3.000':<16}{'-':<16}",
    ]


def test_experiments_list_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha.experiments")

    with pytest.raises(SystemExit) as exc:
        _alpha.cmd_alpha_experiments_list(Namespace(base_dir="runs", alpha_id=None, out=None))

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Failed to import experiment tracker: ")


@pytest.fixture()
def fake_paper_trade(monkeypatch):
    calls: dict[str, dict] = {}

    def discover(**kwargs):
        calls["discover"] = kwargs
        return [{"alpha_id": "a1"}]

    def record(**kwargs):
        calls["record"] = kwargs
        return [{"alpha_id": "a1", "session": 1}]

    monkeypatch.setitem(
        sys.modules,
        "hft_platform.alpha.paper_trade_batch",
        _module(
            "hft_platform.alpha.paper_trade_batch",
            discover_gate_d_candidates=discover,
            batch_record_sessions=record,
        ),
    )
    return calls


def test_paper_trade_discover_writes_the_candidates_file(fake_paper_trade, tmp_path, capsys):
    out_path = tmp_path / "sub" / "candidates.json"

    _alpha.cmd_alpha_paper_trade_batch(
        Namespace(paper_trade_action="discover", experiments_dir="runs", top_n=3, min_sharpe_oos=0.5, out=str(out_path))
    )

    expected = {"candidates": [{"alpha_id": "a1"}], "count": 1}
    assert json.loads(out_path.read_text()) == expected
    assert json.loads(capsys.readouterr().out) == expected
    assert fake_paper_trade["discover"] == {"experiments_dir": "runs", "top_n": 3, "min_sharpe_oos": 0.5}


def test_paper_trade_record_writes_the_sessions_file(fake_paper_trade, tmp_path, capsys):
    out_path = tmp_path / "sub" / "sessions.json"

    _alpha.cmd_alpha_paper_trade_batch(
        Namespace(
            paper_trade_action="record",
            experiments_dir="runs",
            alpha_ids=["a1"],
            sessions_per_alpha=2,
            base_date="2026-01-02",
            seed=7,
            out=str(out_path),
        )
    )

    expected = {"sessions": [{"alpha_id": "a1", "session": 1}], "count": 1}
    assert json.loads(out_path.read_text()) == expected
    assert json.loads(capsys.readouterr().out) == expected
    assert fake_paper_trade["record"] == {
        "alpha_ids": ["a1"],
        "experiments_dir": "runs",
        "sessions_per_alpha": 2,
        "base_date": "2026-01-02",
        "seed": 7,
    }


def test_cheap_screen_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha.screener")

    with pytest.raises(SystemExit) as exc:
        _alpha.cmd_alpha_cheap_screen(Namespace(alpha_id="a1"))

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Failed to import alpha screener: ")


def test_kill_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha.kill_ledger")

    with pytest.raises(SystemExit) as exc:
        _alpha.cmd_alpha_kill(Namespace(alpha_id="a1", reason="dead", gate=None, killed_by=None))

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Failed to import kill ledger: ")


def test_cluster_import_failure_exits_one(monkeypatch, capsys):
    _block_import(monkeypatch, "hft_platform.alpha.cluster")

    with pytest.raises(SystemExit) as exc:
        _alpha.cmd_alpha_cluster(Namespace(threshold=0.7, metric="pearson"))

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Failed to import alpha cluster: ")
