"""Coverage tests for hft_platform.cli._run: cmd_run guards, replay dispatch, check export and wizard."""

from __future__ import annotations

import datetime
import json
import sys
import types
from argparse import Namespace

import pytest

from hft_platform.cli import _run


class _RunEnv:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.settings: dict = {"mode": "sim", "prometheus_port": 9191}
        self.load_calls: list[dict] = []
        self.warnings: list[tuple] = []
        self.replay_code = 0
        self.run_error: BaseException | None = None
        self.systems: list[object] = []


def _args(**overrides) -> Namespace:
    values = {
        "mode": None,
        "mode_flag": None,
        "symbols": None,
        "strategy": None,
        "strategy_module": None,
        "strategy_class": None,
        "loop_id": None,
        "session": None,
        "fixture": None,
        "allow_pre_recorder": False,
    }
    values.update(overrides)
    return Namespace(**values)


@pytest.fixture()
def run_env(monkeypatch):
    env = _RunEnv()

    def fake_load_settings(overrides=None):
        env.load_calls.append(dict(overrides or {}))
        return env.settings, {}

    class FakeSystem:
        def __init__(self, settings) -> None:
            env.events.append(("system_built", settings))
            env.systems.append(self)

        async def run(self) -> None:
            env.events.append(("system_run",))
            if env.run_error is not None:
                raise env.run_error

    def fake_asyncio_run(coro):
        env.events.append(("asyncio_run",))
        try:
            if env.run_error is not None:
                raise env.run_error
        finally:
            coro.close()

    metrics_mod = types.ModuleType("hft_platform.observability.metrics")
    metrics_mod.MetricsRegistry = types.SimpleNamespace(get=lambda: env.events.append(("registry_get",)))
    server_mod = types.ModuleType("hft_platform.observability.metrics_server")
    server_mod.start_resilient_metrics_server = lambda port: env.events.append(("metrics_server", port))
    sdk_mod = types.ModuleType("hft_platform.utils.sdk_stdout")
    sdk_mod.isolate_sdk_stdout = lambda: env.events.append(("isolate_stdout",))
    main_mod = types.ModuleType("hft_platform.main")
    main_mod.HFTSystem = FakeSystem
    replay_mod = types.ModuleType("hft_platform.replay.cli_runner")

    def fake_replay(settings, *, session_date, fixture_path, allow_pre_recorder):
        env.events.append(("replay", settings, session_date, fixture_path, allow_pre_recorder))
        return env.replay_code

    replay_mod.run_replay_session = fake_replay
    for name, module in {
        "hft_platform.observability.metrics": metrics_mod,
        "hft_platform.observability.metrics_server": server_mod,
        "hft_platform.utils.sdk_stdout": sdk_mod,
        "hft_platform.main": main_mod,
        "hft_platform.replay.cli_runner": replay_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    class RecordingLogger:
        def warning(self, message, **fields) -> None:
            env.warnings.append((message, fields))

    monkeypatch.setattr(_run, "load_settings", fake_load_settings)
    monkeypatch.setattr(
        _run, "summarize_settings", lambda s, downgraded_mode: f"mode={s.get('mode')} down={downgraded_mode}"
    )
    monkeypatch.setattr(_run, "detect_live_credentials", lambda: False)
    monkeypatch.setattr(_run, "logger", RecordingLogger())
    monkeypatch.setattr(_run.asyncio, "run", fake_asyncio_run)
    monkeypatch.setenv("HFT_RUNTIME_ROLE", "engine")
    monkeypatch.setenv("HFT_MODE", "sim")
    return env


def test_engine_run_starts_metrics_then_isolates_stdout_before_building_the_system(run_env, capsys):
    _run.cmd_run(_args())

    names = [event[0] for event in run_env.events]
    assert names == ["registry_get", "metrics_server", "isolate_stdout", "system_built", "asyncio_run"]
    assert ("metrics_server", 9191) in run_env.events
    assert run_env.events[3] == ("system_built", run_env.settings)
    assert capsys.readouterr().out == "[hft run] mode=sim down=None\nPrometheus metrics started on :9191\n"
    assert run_env.warnings == []


def test_run_overrides_carry_the_mode_and_symbols(run_env):
    _run.cmd_run(_args(mode="sim", symbols=["2330"]))

    assert run_env.load_calls == [{"mode": "sim", "symbols": ["2330"]}]


@pytest.mark.parametrize("role", ["feed-client", " Recorder "])
def test_non_engine_runtime_role_logs_a_warning_with_the_normalised_role(run_env, monkeypatch, role):
    monkeypatch.setenv("HFT_RUNTIME_ROLE", role)

    _run.cmd_run(_args())

    assert len(run_env.warnings) == 1
    message, fields = run_env.warnings[0]
    assert message.startswith("hft run invoked with non-engine runtime role")
    assert fields == {"runtime_role": role.strip().lower().replace("-", "_")}


def test_loop_and_strategy_together_are_refused_before_loading_settings(run_env, capsys):
    with pytest.raises(SystemExit) as exc:
        _run.cmd_run(_args(loop_id="r47_tmf_v1", strategy="simple_mm"))

    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "--loop and --strategy are mutually exclusive" in captured.err
    assert run_env.load_calls == []
    assert run_env.events == []


def test_loop_id_is_passed_to_the_settings_loader(run_env):
    _run.cmd_run(_args(loop_id="r47_tmf_v1"))

    assert run_env.load_calls == [{"mode": "sim", "loop_id": "r47_tmf_v1"}]


def test_strategy_override_defaults_module_and_class(run_env):
    _run.cmd_run(_args(strategy="mm1"))

    assert run_env.load_calls == [
        {
            "mode": "sim",
            "strategy": {
                "id": "mm1",
                "module": "hft_platform.strategies.simple_mm",
                "class": "SimpleMarketMaker",
                "params": {},
            },
        }
    ]


def test_live_without_credentials_downgrades_to_sim_and_prints_a_hint(run_env, capsys):
    run_env.settings = {"mode": "live"}

    _run.cmd_run(_args(mode="live"))

    out = capsys.readouterr().out
    assert run_env.settings["mode"] == "sim"
    assert out.splitlines()[0] == "[hft run] mode=sim down=sim"
    assert "Hint: set SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY to enable live." in out
    assert run_env.warnings == [("No Shioaji credentials found, downgrading to sim mode", {})]
    assert ("system_built", run_env.settings) in run_env.events


def test_keyboard_interrupt_while_running_prints_a_shutdown_notice(run_env, capsys):
    run_env.run_error = KeyboardInterrupt()

    _run.cmd_run(_args())

    captured = capsys.readouterr()
    assert captured.err == "Interrupted, shutting down...\n"
    assert "Prometheus metrics started on :9191" in captured.out


@pytest.mark.parametrize(
    ("session", "fixture"),
    [(None, "fixture.jsonl"), ("2026-01-02", None), (None, None)],
)
def test_replay_requires_both_session_and_fixture(run_env, capsys, session, fixture):
    run_env.settings = {"mode": "replay"}

    with pytest.raises(SystemExit) as exc:
        _run.cmd_run(_args(mode="replay", session=session, fixture=fixture))

    assert exc.value.code == 2
    assert "--mode replay requires --session YYYY-MM-DD and --fixture PATH." in capsys.readouterr().err
    assert run_env.events == []


def test_replay_rejects_a_malformed_session_date(run_env, capsys):
    run_env.settings = {"mode": "replay"}

    with pytest.raises(SystemExit) as exc:
        _run.cmd_run(_args(mode="replay", session="02/01/2026", fixture="fixture.jsonl"))

    assert exc.value.code == 2
    assert "--session must be YYYY-MM-DD (got '02/01/2026')." in capsys.readouterr().err
    assert run_env.events == []


def test_replay_exits_with_the_session_runner_return_code(run_env):
    run_env.settings = {"mode": "replay"}
    run_env.replay_code = 5

    with pytest.raises(SystemExit) as exc:
        _run.cmd_run(_args(mode="replay", session="2026-01-02", fixture="fixture.jsonl", allow_pre_recorder=True))

    assert exc.value.code == 5
    assert run_env.events == [("replay", run_env.settings, datetime.date(2026, 1, 2), "fixture.jsonl", True)]


@pytest.mark.parametrize(
    ("env_mode", "expected"),
    [("real", "live"), ("LIVE", "live"), ("replay", "replay"), ("bogus", "sim"), (" sim ", "sim")],
)
def test_default_mode_follows_hft_mode(monkeypatch, env_mode, expected):
    monkeypatch.setenv("HFT_MODE", env_mode)

    assert _run._resolve_default_mode() == expected


@pytest.fixture()
def check_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_run, "load_settings", lambda: ({"symbols": ["2330"], "strategy": {"id": "s1"}}, {}))
    return tmp_path


def test_check_without_export_prints_valid_and_writes_nothing(check_env, capsys):
    _run.cmd_check(Namespace(export=None))

    assert capsys.readouterr().out == "Configuration is valid.\n"
    assert not (check_env / "config").exists()


def test_check_export_yaml_falls_back_to_json_when_yaml_is_unavailable(check_env, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "yaml", None)

    _run.cmd_check(Namespace(export="yaml"))

    out_path = check_env / "config" / "exported_settings.yaml"
    assert json.loads(out_path.read_text()) == {"symbols": ["2330"], "strategy": {"id": "s1"}}
    assert capsys.readouterr().out == (
        "Configuration is valid.\nExported effective settings to config/exported_settings.yaml\n"
    )


def test_wizard_delegates_to_the_config_wizard(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr("hft_platform.config.wizard.run_wizard", lambda: calls.append(True))

    assert _run.cmd_wizard(Namespace()) is None

    assert calls == [True]
