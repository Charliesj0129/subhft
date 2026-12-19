from __future__ import annotations

import json
import sys
import types

import numpy as np
import pytest

from hft_platform.backtest import adapter as adapter_module
from hft_platform.backtest.runner import HftBacktestConfig, HftBacktestRunner, HftBacktestRunResult
from hft_platform.strategy.base import BaseStrategy


class _Demo(BaseStrategy):
    def on_stats(self, event):
        return None


class _RiskEvaluator:
    rejection_count = 3
    rejection_breakdown = {"PRICE_BAND": 2, "MAX_NOTIONAL": 1}


class _FakeAdapter:
    instances: list = []
    equity_ts: list | None = None
    equity: list | None = None
    risk = None
    n_fills = None
    run_error: Exception | None = None
    init_error: Exception | None = None

    def __init__(self, **kwargs):
        if type(self).init_error is not None:
            raise type(self).init_error
        self.kwargs = kwargs
        self.ran = False
        if type(self).equity_ts is not None:
            self.equity_timestamps_ns = np.asarray(type(self).equity_ts, dtype=np.int64)
            self.equity_values = np.asarray(type(self).equity, dtype=np.float64)
        if type(self).risk is not None:
            self._risk_evaluator = type(self).risk
        if type(self).n_fills is not None:
            self.n_fills = type(self).n_fills
        type(self).instances.append(self)

    def run(self):
        if type(self).run_error is not None:
            raise type(self).run_error
        self.ran = True


@pytest.fixture
def fake_adapter(monkeypatch):
    class Adapter(_FakeAdapter):
        instances: list = []
        equity_ts = None
        equity = None
        risk = None
        n_fills = None
        run_error = None
        init_error = None

    monkeypatch.setattr(adapter_module, "HftBacktestAdapter", Adapter)
    return Adapter


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "day.npz"
    data.write_bytes(b"")
    return tmp_path


@pytest.fixture
def demo_module(monkeypatch):
    module = types.ModuleType("hft_platform.strategies.demo")
    module.Demo = _Demo
    monkeypatch.setitem(sys.modules, "hft_platform.strategies.demo", module)
    return module


def _runner(workdir, **overrides):
    cfg = HftBacktestConfig(data=[str(workdir / "day.npz")], symbols=["TMFA6"], **overrides)
    return HftBacktestRunner(cfg)


def _result_kwargs(**overrides):
    base = dict(
        run_id="r",
        config_hash="h",
        symbol="TMFA6",
        strategy_name="demo",
        pnl=1.5,
        equity_points=3,
        used_synthetic_equity=False,
        report_path=None,
    )
    base.update(overrides)
    return base


def test_a_run_result_needs_a_data_path_under_either_name():
    with pytest.raises(TypeError, match="requires 'data' or 'data_path'"):
        HftBacktestRunResult(**_result_kwargs())

    by_data = HftBacktestRunResult(**_result_kwargs(data="a.npz"))
    by_path = HftBacktestRunResult(**_result_kwargs(data_path="b.npz", data="ignored.npz"))

    assert (by_data.data_path, by_data.data) == ("a.npz", "a.npz")
    assert (by_path.data_path, by_path.data) == ("b.npz", "b.npz")


@pytest.mark.parametrize(
    ("synthetic", "explicit", "expected"),
    [(False, None, "real"), (True, None, "synthetic"), (False, "real_no_trade", "real_no_trade")],
)
def test_the_equity_source_defaults_from_the_synthetic_flag_unless_given(synthetic, explicit, expected):
    result = HftBacktestRunResult(
        **_result_kwargs(data="a.npz", used_synthetic_equity=synthetic, equity_source=explicit)
    )

    assert result.equity_source == expected
    assert result.risk_rejection_breakdown == {}


@pytest.mark.parametrize(
    ("data", "symbols"),
    [([], []), (["a.npz", "b.npz"], []), (["a.npz"], ["TMFA6", "TXFA6"])],
)
def test_an_unsupported_config_runs_nothing(fake_adapter, demo_module, data, symbols):
    runner = HftBacktestRunner(HftBacktestConfig(data=data, symbols=symbols))

    assert runner.run() is None
    assert fake_adapter.instances == []


def test_a_strategy_module_without_a_strategy_class_aborts_the_run(workdir, fake_adapter, monkeypatch):
    module = types.ModuleType("hft_platform.strategies.demo")
    module.BaseStrategy = BaseStrategy
    monkeypatch.setitem(sys.modules, "hft_platform.strategies.demo", module)

    assert _runner(workdir).run() is None
    assert fake_adapter.instances == []


def test_a_missing_strategy_module_aborts_the_run(workdir, fake_adapter, monkeypatch):
    monkeypatch.setitem(sys.modules, "hft_platform.strategies.demo", None)

    assert _runner(workdir).run() is None
    assert fake_adapter.instances == []


def test_a_successful_run_reports_pnl_from_the_equity_curve_and_the_adapter_inputs(workdir, fake_adapter, demo_module):
    fake_adapter.equity_ts = [1, 2, 3]
    fake_adapter.equity = [1000.0, 1010.0, 1025.0]
    fake_adapter.n_fills = 4
    runner = _runner(workdir, latency_entry=250, latency_resp=120, fee_maker=0.1, fee_taker=0.2, seed=9)

    result = runner.run()

    (adapter,) = fake_adapter.instances
    assert adapter.ran is True
    assert adapter.kwargs["asset_symbol"] == "TMFA6"
    assert adapter.kwargs["latency_us"] == 250
    assert (adapter.kwargs["maker_fee"], adapter.kwargs["taker_fee"], adapter.kwargs["seed"]) == (0.1, 0.2, 9)
    assert isinstance(runner.strategy_instance, _Demo)
    assert (result.pnl, result.equity_points) == (25.0, 3)
    assert (result.used_synthetic_equity, result.report_path) == (True, None)
    assert result.equity_source == "synthetic"
    assert result.risk_rejection_count == 0
    assert result.data_path == str(workdir / "day.npz")


def test_risk_rejections_from_the_adapter_are_carried_into_the_result(workdir, fake_adapter, demo_module):
    fake_adapter.equity_ts = [1, 2]
    fake_adapter.equity = [1.0, 2.0]
    fake_adapter.risk = _RiskEvaluator()

    result = _runner(workdir).run()

    assert result.risk_rejection_count == 3
    assert result.risk_rejection_breakdown == {"PRICE_BAND": 2, "MAX_NOTIONAL": 1}


@pytest.mark.parametrize(
    ("equity", "n_fills", "expected"),
    [
        ([5.0, 5.0, 5.0], 0, "real_no_trade"),
        ([5.0, 5.0, 5.0], 2, "real"),
        ([5.0, 6.0, 5.5], None, "real"),
    ],
)
def test_a_real_equity_report_is_classified_by_its_motion_and_fill_count(
    workdir, fake_adapter, demo_module, monkeypatch, equity, n_fills, expected
):
    fake_adapter.equity_ts = [1, 2, 3]
    fake_adapter.equity = equity
    fake_adapter.n_fills = n_fills
    runner = _runner(workdir, report=True)
    captured = {}

    def fake_report(pnl, equity_t=None, equity_v=None):
        captured.update(pnl=pnl, equity_t=equity_t, equity_v=equity_v)
        return "reports/demo.html", False

    monkeypatch.setattr(runner, "_generate_report", fake_report)

    result = runner.run()

    assert result.equity_source == expected
    assert result.used_synthetic_equity is False
    assert result.report_path == "reports/demo.html"
    assert captured["pnl"] == equity[-1] - equity[0]
    assert captured["equity_t"].tolist() == [1, 2, 3]
    assert captured["equity_v"].tolist() == equity


def test_a_report_without_real_equity_is_requested_without_a_curve_and_marked_synthetic(
    workdir, fake_adapter, demo_module, monkeypatch
):
    runner = _runner(workdir, report=True)
    calls = []

    def fake_report(*args):
        calls.append(args)
        return "reports/demo.html", True

    monkeypatch.setattr(runner, "_generate_report", fake_report)

    result = runner.run()

    assert calls == [(0.0,)]
    assert (result.equity_points, result.pnl, result.equity_source) == (0, 0.0, "synthetic")


def test_strict_equity_refuses_to_synthesize_a_missing_curve(workdir, fake_adapter, demo_module):
    runner = _runner(workdir, strict_equity=True, record_out=str(workdir / "out" / "summary.json"))

    assert runner.run() is None
    assert not (workdir / "out").exists()


def test_strict_equity_accepts_a_real_curve(workdir, fake_adapter, demo_module):
    fake_adapter.equity_ts = [1, 2]
    fake_adapter.equity = [1.0, 3.0]

    result = _runner(workdir, strict_equity=True).run()

    assert result.pnl == 2.0


@pytest.mark.parametrize(
    "error", [ImportError("no hftbacktest"), RuntimeError("engine blew up")], ids=["import", "runtime"]
)
@pytest.mark.parametrize("phase", ["init", "run"])
def test_adapter_failures_end_the_run_without_a_result(workdir, fake_adapter, demo_module, error, phase):
    if phase == "init":
        fake_adapter.init_error = error
    else:
        fake_adapter.run_error = error
    runner = _runner(workdir, record_out=str(workdir / "summary.json"))

    assert runner.run() is None
    assert not (workdir / "summary.json").exists()


def test_the_run_summary_is_written_as_sorted_json_with_its_parent_directories(workdir, fake_adapter, demo_module):
    fake_adapter.equity_ts = [1, 2]
    fake_adapter.equity = [10.0, 14.0]
    out = workdir / "nested" / "dir" / "summary.json"

    result = _runner(workdir, record_out=str(out)).run()

    written = json.loads(out.read_text())
    assert written["run_id"] == result.run_id
    assert written["pnl"] == 4.0
    assert written["symbol"] == "TMFA6"
    assert list(written) == sorted(written)


def test_no_summary_is_written_without_an_output_path(workdir, fake_adapter, demo_module):
    fake_adapter.equity_ts = [1, 2]
    fake_adapter.equity = [10.0, 14.0]

    _runner(workdir).run()

    assert sorted(path.name for path in workdir.iterdir()) == ["day.npz"]


def test_the_config_hash_is_stable_for_equal_configs_and_changes_with_any_field(workdir):
    base = _runner(workdir)
    same = _runner(workdir)
    other = _runner(workdir, seed=7)

    assert base._compute_config_hash() == same._compute_config_hash()
    assert base._compute_config_hash() != other._compute_config_hash()
    assert len(base._compute_config_hash()) == 16


def test_the_data_path_falls_back_to_a_dated_symbol_file_when_the_config_has_none():
    runner = HftBacktestRunner(HftBacktestConfig(data=[], symbols=["TXFA6"]))

    assert runner._resolve_data_path() == "data/TXFA6_20241215.npz"


@pytest.mark.parametrize(
    ("entry", "resp", "expected"),
    [(0, 0, 100), (50, 20, 100), (250.9, 120, 250), (10, 400, 400), (None, None, 100)],
)
def test_the_simulated_latency_is_the_largest_configured_value_but_at_least_100_us(entry, resp, expected):
    runner = HftBacktestRunner(HftBacktestConfig(data=["a"], latency_entry=entry, latency_resp=resp))

    assert runner._resolve_latency_us() == expected


def test_missing_data_is_generated_as_a_deterministic_length_mock_file_in_a_new_directory(tmp_path):
    runner = HftBacktestRunner(HftBacktestConfig(data=["x"]))
    target = tmp_path / "fresh" / "mock.npz"

    runner._ensure_data(str(target))

    with np.load(target) as loaded:
        data = loaded["data"]
    assert data.shape == (1000,)
    assert data.dtype.names == ("ev", "exch_ts", "local_ts", "price", "qty")
    assert set(data["ev"].tolist()) == {1}
    assert np.all(np.diff(data["exch_ts"].astype(np.int64)) == 1_000_000)


def test_existing_data_is_left_untouched(tmp_path):
    existing = tmp_path / "keep.npz"
    existing.write_bytes(b"original")

    HftBacktestRunner(HftBacktestConfig(data=["x"]))._ensure_data(str(existing))

    assert existing.read_bytes() == b"original"


@pytest.mark.parametrize("failure", ["write", "no_numpy"])
def test_mock_data_generation_failures_are_contained(tmp_path, monkeypatch, failure):
    target = tmp_path / "mock.npz"
    if failure == "write":

        def broken(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(np, "savez_compressed", broken)
    else:
        monkeypatch.setitem(sys.modules, "numpy", None)

    HftBacktestRunner(HftBacktestConfig(data=["x"]))._ensure_data(str(target))

    assert not target.exists()


class _Reporter:
    created: list = []
    fail = False

    def __init__(self, path):
        self.path = path
        self.stats = None
        self.generated = False
        type(self).created.append(self)

    def compute_stats(self, timestamps, equity):
        if type(self).fail:
            raise RuntimeError("stats exploded")
        self.stats = (timestamps, equity)

    def generate(self):
        self.generated = True


@pytest.fixture
def reporter(monkeypatch):
    class Reporter(_Reporter):
        created: list = []
        fail = False

    from hft_platform.backtest import reporting

    monkeypatch.setattr(reporting, "HTMLReporter", Reporter)
    return Reporter


def test_a_report_with_a_real_curve_uses_the_truncated_samples_and_is_not_synthetic(workdir, reporter):
    runner = _runner(workdir)

    path, synthetic = runner._generate_report(5.0, [1, 2, 3, 4], [10.0, 11.0, 12.0])

    assert (path, synthetic) == ("reports/demo_20241215.html", False)
    (created,) = reporter.created
    timestamps, equity = created.stats
    assert timestamps.tolist() == [1, 2, 3]
    assert equity.tolist() == [10.0, 11.0, 12.0]
    assert created.generated is True
    assert (workdir / "reports").is_dir()


@pytest.mark.parametrize(
    ("equity_t", "equity_v"),
    [(None, None), ([1], [10.0]), ([1, 2], None), ([1, 2], [10.0])],
)
def test_a_report_without_two_real_samples_falls_back_to_a_pinned_synthetic_curve(
    workdir, reporter, equity_t, equity_v
):
    (workdir / "reports").mkdir()
    runner = _runner(workdir)

    path, synthetic = runner._generate_report(250.0, equity_t, equity_v)

    assert (path, synthetic) == ("reports/demo_20241215.html", True)
    timestamps, equity = reporter.created[0].stats
    assert timestamps.size == equity.size == 1000
    assert equity[0] == 1_000_000
    assert equity[-1] == 1_000_250.0
    assert timestamps[0] == 1_600_000_000_000_000_000
    assert timestamps[-1] - timestamps[0] == 3_600_000_000_000


def test_a_report_failure_leaves_an_error_note_and_flags_the_equity_synthetic(workdir, reporter):
    reporter.fail = True
    runner = _runner(workdir)

    path, synthetic = runner._generate_report(1.0, [1, 2], [1.0, 2.0])

    assert (path, synthetic) == (None, True)
    note = (workdir / "reports" / "error_20241215.txt").read_text()
    assert note == "Error generating report: stats exploded"
