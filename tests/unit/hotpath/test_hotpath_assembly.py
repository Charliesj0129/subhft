"""Hot-path assembly: the hotpath.mode boot switch, lazy build on R47 binding, rebuild on roll, ordered stop."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from hft_platform.contracts.family_resolver import ContractFamilyResolver
from hft_platform.contracts.ref import ContractFamily, FamilyCode, FutureRef, ImmutableContractSnapshot, Product
from hft_platform.hotpath import assembly as asm
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import risk as R
from hft_platform.hotpath.assembly import (
    MODE_ENFORCE,
    MODE_SHADOW,
    SHADOW_DRIVE_TAP,
    HotpathAssembly,
    HotpathBootRefused,
    HotpathConfig,
    HotpathConfigError,
    ShadowDispatcher,
    build_hotpath_assembly,
    check_enforce_guards,
    load_hotpath_config,
)
from hft_platform.hotpath.ring import ring_claim, ring_publish
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.services.bootstrap import SystemBootstrapper
from tests.unit.hotpath._r47_lockstep import clear_engine_env, warm_kernels
from tests.unit.test_system_shutdown import _build_system, _registry

pytestmark = [pytest.mark.timeout(func_only=True)]

TMF_R1 = ContractFamily(Product.FUTURE, "TMF", FamilyCode.R1)
DEC = FutureRef("TMF", date(2026, 12, 16), FamilyCode.R1)
JAN = FutureRef("TMF", date(2027, 1, 20), FamilyCode.R1)
HOTPATH_THREADS = frozenset({"hotpath-kernel", "order-command-consumer", "hotpath-journal-drainer", "hotpath-assembly"})
LIVE_PARAMS = {
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "queue_ema_alpha": 0.05,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "spread_threshold_pts": 5,
    "toxicity_max": 9999,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "stale_quote_max_ticks": 3,
    "quote_cooldown_ms": 1000,
    "max_pos": 1,
}
ENFORCE_ENV = {"HFT_PENDING_LEDGER": "enforce", "HFT_ORDER_MODE": "live"}
ENFORCE_SETTINGS = {"loop_id": "r47_tmf_v1"}


def _strategy() -> SimpleNamespace:
    return SimpleNamespace(strategy_id="R47_MAKER_TMF", contract_families=(TMF_R1,), symbols=set())


def _bind(resolver: ContractFamilyResolver, ref: FutureRef, ns: int) -> None:
    resolver.swap_snapshot(ImmutableContractSnapshot.build(family_map={TMF_R1: ref}, native_hints={}, snapshot_ns=ns))


def _registry_file(tmp_path: Any, params: dict[str, Any]) -> str:
    import yaml

    path = tmp_path / "strategies.yaml"
    entry = {
        "id": "R47_MAKER_TMF",
        "module": "hft_platform.strategies.r47_maker",
        "class": "R47MakerStrategy",
        "enabled": True,
        "contract_families": [{"product": "FUTURE", "root": "TMF", "family": "R1"}],
        "params": params,
    }
    path.write_text(yaml.safe_dump({"strategies": [entry]}))
    return str(path)


def _config(tmp_path: Any, mode: str = MODE_SHADOW, shadow_drive: str = SHADOW_DRIVE_TAP) -> HotpathConfig:
    # These tests exercise the tap drive; the loop drive has its own tests in test_hotpath_shadow_loop_drive.py.
    return HotpathConfig(
        mode=mode,
        drive="thread",
        shadow_drive=shadow_drive,
        journal_ring_dir=str(tmp_path / "ring"),
        journal_segment_dir=str(tmp_path / "segments"),
    )


class Calls:
    def __init__(self) -> None:
        self.log: list[tuple[str, tuple[str, ...]]] = []
        self.engines: list[FakeEngine] = []
        self.consumers: list[FakeConsumer] = []

    def engine(self, symbols: Any, scales: Any, params: Any) -> FakeEngine:
        eng = FakeEngine(self, tuple(symbols), list(scales), dict(params))
        self.engines.append(eng)
        return eng

    def consumer(self, engine: FakeEngine, **kwargs: Any) -> FakeConsumer:
        con = FakeConsumer(self, engine, kwargs)
        self.consumers.append(con)
        return con

    def journal(self, ring_path: str, segment_dir: str, epoch: int) -> FakeJournal:
        return FakeJournal(self, ring_path, segment_dir, epoch)

    def factories(self) -> dict[str, Callable[..., Any]]:
        return {"engine_factory": self.engine, "consumer_factory": self.consumer, "journal_factory": self.journal}


class FakeEngine:
    def __init__(self, calls: Calls, symbols: tuple[str, ...], scales: list[int], params: dict[str, Any]) -> None:
        self.calls = calls
        self.symbols = symbols
        self.scales = scales
        self.params = params
        from hft_platform.hotpath.ring import SpscRing

        self.events = SpscRing(16, L.EVENT_WIDTH)
        self.symbol_ids = {symbol: index for index, symbol in enumerate(symbols)}
        self.ctl = np.zeros(64, dtype=np.int64)
        self.cpu: int | None = None
        self.running = False

    def start(self, cpu: int | None = None) -> None:
        self.cpu = cpu
        self.running = True
        self.calls.log.append(("engine.start", self.symbols))

    def stop(self) -> None:
        self.running = False
        self.calls.log.append(("engine.stop", self.symbols))

    def reanchor_clock(self) -> None:
        return None

    wall = 0
    mono = 0

    def use_manual_clock(self, wall_ns: int, mono_ns: int) -> None:
        self.ctl[R.K_CLOCK_MODE] = 1
        self.set_clock(wall_ns, mono_ns)

    def set_clock(self, wall_ns: int, mono_ns: int) -> None:
        self.wall = wall_ns
        self.mono = mono_ns

    def drain(self, max_events: int = 1 << 30, max_feedback: int = 1 << 30) -> int:
        return 0


class FakeConsumer:
    def __init__(self, calls: Calls, engine: FakeEngine, kwargs: dict[str, Any]) -> None:
        self.calls = calls
        self.symbols = engine.symbols
        self.kwargs = kwargs
        self.running = False

    def start(self) -> None:
        self.running = True
        self.calls.log.append(("consumer.start", self.symbols))

    def stop(self) -> None:
        self.running = False
        self.calls.log.append(("consumer.stop", self.symbols))

    def abort_remaining(self) -> int:
        self.calls.log.append(("consumer.abort_remaining", self.symbols))
        return 0


class FakeJournal:
    def attach_full_flag(self, flag, index):
        flag[index] = 1

    def __init__(self, calls: Calls, ring_path: str, segment_dir: str, epoch: int) -> None:
        self.calls = calls
        self.ring_path = ring_path

    def start(self) -> None:
        self.calls.log.append(("journal.start", ()))

    def close(self, timeout_s: float = 5.0, *, drain: bool = True) -> bool:
        self.calls.log.append(("journal.close", ()))
        return True


def _fake_assembly(
    tmp_path: Any, calls: Calls, mode: str = MODE_SHADOW, scale: int = 10_000, shadow_drive: str = SHADOW_DRIVE_TAP
):
    resolver = ContractFamilyResolver()
    assembly = HotpathAssembly(
        _config(tmp_path, mode, shadow_drive),
        strategy=_strategy(),
        r47_params=LIVE_PARAMS,
        family_resolver=resolver,
        price_scale=lambda _symbol: scale,
        epoch_source=lambda: 7,
        **calls.factories(),
    )
    assembly.attach()
    return assembly, resolver


def _wait_for(predicate: Callable[[], bool], timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


def _live_hotpath_threads() -> set[str]:
    return {t.name for t in threading.enumerate() if t.is_alive() and t.name in HOTPATH_THREADS}


def test_load_config_mode_off_when_file_missing(tmp_path: Any) -> None:
    cfg = load_hotpath_config(tmp_path / "absent.yaml", env={})
    assert cfg.mode == "off"
    assert cfg.kernel_cpu is None and cfg.consumer_cpu is None


def test_load_config_committed_file_is_off() -> None:
    cfg = load_hotpath_config(asm.DEFAULT_CONFIG_PATH, env={})
    assert cfg.mode == "off"
    assert cfg.journal_ring_dir and cfg.journal_segment_dir


def test_load_config_env_override_wins_over_file(tmp_path: Any) -> None:
    path = tmp_path / "hotpath.yaml"
    path.write_text('mode: "off"\nkernel_cpu: 3\nconsumer_cpu: 5\n')
    cfg = load_hotpath_config(path, env={"HFT_HOTPATH_MODE": "Shadow"})
    assert cfg.mode == MODE_SHADOW
    assert (cfg.kernel_cpu, cfg.consumer_cpu) == (3, 5)


@pytest.mark.parametrize(
    ("text", "env"),
    [
        ('mode: "turbo"\n', {}),
        ('mode: "off"\n', {"HFT_HOTPATH_MODE": "live"}),
        ("mode: off\n", {}),
        ('mode: "off"\nkernal_cpu: 2\n', {}),
        ('mode: "off"\nkernel_cpu: -1\n', {}),
    ],
)
def test_unknown_mode_raises_at_boot_bad_value(tmp_path: Any, text: str, env: dict[str, str]) -> None:
    path = tmp_path / "hotpath.yaml"
    path.write_text(text)
    with pytest.raises(HotpathConfigError):
        load_hotpath_config(path, env=env)


def test_unknown_mode_raises_at_boot_through_bootstrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "turbo")
    resolver = MagicMock()
    with pytest.raises(HotpathConfigError, match="turbo"):
        SystemBootstrapper({})._wire_hotpath(MagicMock(), resolver, MagicMock(), MagicMock())
    resolver.add_hook.assert_not_called()


def test_off_builds_nothing_in_wire_hotpath(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "off")
    resolver = MagicMock()
    builder = MagicMock(side_effect=AssertionError("off must not build"))
    with patch.object(asm, "build_hotpath_assembly", builder):
        result = SystemBootstrapper({})._wire_hotpath(MagicMock(), resolver, MagicMock(), MagicMock())
    assert result is None
    builder.assert_not_called()
    assert resolver.mock_calls == []


def test_shadow_builds_with_sharded_md(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
    monkeypatch.setenv("HFT_MD_WORKERS", "2")
    sentinel = object()
    builder = MagicMock(return_value=sentinel)
    with patch.object(asm, "build_hotpath_assembly", builder):
        runner = SimpleNamespace(strategies=[_strategy()])
        result = SystemBootstrapper({})._wire_hotpath(runner, MagicMock(), MagicMock(), MagicMock())
    assert result is sentinel
    builder.assert_called_once()


def test_enforce_with_sharded_md_is_not_refused_for_the_worker_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "enforce")
    monkeypatch.setenv("HFT_MD_WORKERS", "2")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.delenv("HFT_MODE", raising=False)
    builder = MagicMock(side_effect=AssertionError("an unpaired enforce profile must not build"))
    with patch.object(asm, "build_hotpath_assembly", builder):
        runner = SimpleNamespace(strategies=[_strategy()])
        with pytest.raises(HotpathBootRefused) as refused:
            SystemBootstrapper({})._wire_hotpath(runner, MagicMock(), MagicMock(), MagicMock())
    assert "HFT_MODE=sim" in str(refused.value)
    assert "HFT_MD_WORKERS" not in str(refused.value)
    builder.assert_not_called()


def test_shadow_still_builds_when_md_is_not_sharded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
    monkeypatch.setenv("HFT_MD_WORKERS", "0")
    sentinel = object()
    builder = MagicMock(return_value=sentinel)
    with patch.object(asm, "build_hotpath_assembly", builder):
        runner = SimpleNamespace(strategies=[_strategy()])
        result = SystemBootstrapper({})._wire_hotpath(runner, MagicMock(), MagicMock(), MagicMock())
    assert result is sentinel
    builder.assert_called_once()


def test_off_builds_nothing_in_full_bootstrap_build(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import ExitStack

    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.delenv("HFT_HOTPATH_MODE", raising=False)
    monkeypatch.delenv("HFT_PENDING_LEDGER", raising=False)
    monkeypatch.delenv("HFT_GATEWAY_ENABLED", raising=False)
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
    names = (
        "MarketDataService",
        "OrderAdapter",
        "ExecutionGateway",
        "ExecutionRouter",
        "ReconciliationService",
        "StrategyRunner",
        "RecorderService",
        "RingBufferBus",
        "SymbolMetadata",
        "SymbolMetadataPriceScaleProvider",
        "LatencyRecorder",
        "FeatureEngine",
    )
    builder = MagicMock(side_effect=AssertionError("off must not build"))
    before = _live_hotpath_threads()
    with ExitStack() as stack:
        stack.enter_context(patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade"))
        stack.enter_context(patch("hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool"))
        mocks = {name: stack.enter_context(patch(f"hft_platform.services.bootstrap.{name}")) for name in names}
        mocks["MarketDataService"].return_value.committed_view = None
        mocks["SymbolMetadataPriceScaleProvider"].return_value.metadata = mocks["SymbolMetadata"].return_value
        mocks["SymbolMetadata"].return_value.contract_multiplier.return_value = 1
        stack.enter_context(patch.object(asm, "build_hotpath_assembly", builder))
        bootstrapper = SystemBootstrapper({"paths": {"strategy_limits": str(config)}})
        stack.enter_context(patch.object(bootstrapper, "_check_session_ownership", return_value=False))
        registry = bootstrapper.build()
    for coroutine in registry.deferred_tasks:
        coroutine.close()
    resolver = mocks["OrderAdapter"].return_value.set_contract_resolver.call_args.args[0]
    assert bootstrapper.hotpath_assembly is None
    builder.assert_not_called()
    assert isinstance(resolver, ContractFamilyResolver)
    assert resolver._hooks == []
    assert _live_hotpath_threads() == before


@pytest.mark.parametrize(
    ("env", "settings", "ids", "match"),
    [
        (
            {"HFT_PENDING_LEDGER": "off", "HFT_ORDER_MODE": "live"},
            ENFORCE_SETTINGS,
            ["R47_MAKER_TMF"],
            "HFT_PENDING_LEDGER",
        ),
        (
            {"HFT_PENDING_LEDGER": "enforce", "HFT_ORDER_MODE": "disabled"},
            ENFORCE_SETTINGS,
            ["R47_MAKER_TMF"],
            "HFT_ORDER_MODE",
        ),
        (
            {"HFT_PENDING_LEDGER": "enforce", "HFT_ORDER_MODE": "sim"},
            ENFORCE_SETTINGS,
            ["R47_MAKER_TMF"],
            "HFT_MODE=sim",
        ),
        (
            {"HFT_PENDING_LEDGER": "enforce", "HFT_ORDER_MODE": "sim", "HFT_MODE": "real"},
            ENFORCE_SETTINGS,
            ["R47_MAKER_TMF"],
            "HFT_MODE=sim",
        ),
        (ENFORCE_ENV, {}, ["R47_MAKER_TMF"], "loop_id"),
        (ENFORCE_ENV, {"loop_id": "r48_txf_v1"}, ["R47_MAKER_TMF"], "loop_id"),
        (ENFORCE_ENV, ENFORCE_SETTINGS, ["R47_MAKER_TMF", "OTHER"], "live registry"),
    ],
)
def test_enforce_refuses_boot_when_precondition_missing(
    env: dict[str, str], settings: dict[str, Any], ids: list[str], match: str
) -> None:
    with pytest.raises(HotpathBootRefused, match=match):
        check_enforce_guards(settings, ids, env)


def test_enforce_guards_pass_when_every_precondition_holds() -> None:
    assert check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF"], ENFORCE_ENV) is None


SIM_ENFORCE_ENV = {"HFT_PENDING_LEDGER": "enforce", "HFT_ORDER_MODE": "sim", "HFT_MODE": "sim"}


def test_enforce_guards_pass_on_the_simulation_server() -> None:
    client = SimpleNamespace(mode="simulation")
    assert check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF"], SIM_ENFORCE_ENV, order_client=client) is None


def test_sim_enforce_refuses_an_order_client_on_a_real_session() -> None:
    """HFT_MODE=sim is only what the environment claims; the client says which server it logged in to."""
    client = SimpleNamespace(mode="real")
    with pytest.raises(HotpathBootRefused, match="simulation session"):
        check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF"], SIM_ENFORCE_ENV, order_client=client)


@pytest.mark.parametrize("client", [None, SimpleNamespace(), SimpleNamespace(mode=""), SimpleNamespace(mode="paper")])
def test_sim_enforce_refuses_an_order_client_whose_session_is_unknown(client: Any) -> None:
    """Fail closed: only a client that reports the simulation session may carry sim enforce dispatch."""
    with pytest.raises(HotpathBootRefused, match="simulation session"):
        check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF"], SIM_ENFORCE_ENV, order_client=client)


def test_sim_enforce_keeps_every_other_precondition() -> None:
    env = {**SIM_ENFORCE_ENV, "HFT_PENDING_LEDGER": "off"}
    with pytest.raises(HotpathBootRefused, match="HFT_PENDING_LEDGER"):
        check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF"], env)
    with pytest.raises(HotpathBootRefused, match="live registry"):
        check_enforce_guards(ENFORCE_SETTINGS, ["R47_MAKER_TMF", "OTHER"], SIM_ENFORCE_ENV)


def test_enforce_refuses_boot_before_building_when_guard_fails(tmp_path: Any) -> None:
    resolver = MagicMock()
    with pytest.raises(HotpathBootRefused):
        build_hotpath_assembly(
            settings=ENFORCE_SETTINGS,
            strategies=[_strategy()],
            family_resolver=resolver,
            price_scale=lambda _s: 10_000,
            config=_config(tmp_path, MODE_ENFORCE),
            strategies_path=_registry_file(tmp_path, LIVE_PARAMS),
            env={"HFT_PENDING_LEDGER": "off", "HFT_ORDER_MODE": "live"},
        )
    resolver.add_hook.assert_not_called()


def test_enforce_refuses_boot_on_unsupported_r47_config(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_engine_env(monkeypatch)
    with pytest.raises(HotpathBootRefused, match="queue suppression"):
        build_hotpath_assembly(
            settings=ENFORCE_SETTINGS,
            strategies=[_strategy()],
            family_resolver=ContractFamilyResolver(),
            price_scale=lambda _s: 10_000,
            config=_config(tmp_path, MODE_ENFORCE),
            strategies_path=_registry_file(tmp_path, {**LIVE_PARAMS, "queue_cancel_threshold": 0.7}),
            env=ENFORCE_ENV,
        )


def _fallback_count() -> float:
    child = MetricsRegistry.get().startup_warnings_total.labels(component="hotpath")
    return float(child._value.get())


def test_shadow_falls_back_to_off_on_unsupported_r47_config(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_engine_env(monkeypatch)
    resolver = ContractFamilyResolver()
    before = _fallback_count()
    result = build_hotpath_assembly(
        settings={},
        strategies=[_strategy()],
        family_resolver=resolver,
        price_scale=lambda _s: 10_000,
        config=_config(tmp_path, MODE_SHADOW),
        strategies_path=_registry_file(tmp_path, {**LIVE_PARAMS, "queue_cancel_threshold": 0.7}),
        env={},
    )
    assert result is None
    assert resolver._hooks == []
    assert _fallback_count() == before + 1


def test_shadow_assembly_uses_live_registry_params(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_engine_env(monkeypatch)
    calls = Calls()
    resolver = ContractFamilyResolver()
    assembly = build_hotpath_assembly(
        settings={},
        strategies=[_strategy()],
        family_resolver=resolver,
        price_scale=lambda _s: 10_000,
        config=_config(tmp_path, MODE_SHADOW),
        strategies_path=_registry_file(tmp_path, LIVE_PARAMS),
        env={},
        **calls.factories(),
    )
    assert assembly is not None
    _bind(resolver, DEC, 1)
    assembly.reconcile()
    assert calls.engines[0].params == LIVE_PARAMS
    assembly.stop()


def test_engine_built_only_after_symbol_binding(tmp_path: Any) -> None:
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls)
    assembly.reconcile()
    assert calls.engines == []
    assert assembly.stack is None
    _bind(resolver, DEC, 1)
    assert calls.engines == []
    assembly.reconcile()
    assert [e.symbols for e in calls.engines] == [("TMFL6",)]
    assert calls.engines[0].scales == [10_000]
    assert calls.log[:3] == [("journal.start", ()), ("engine.start", ("TMFL6",)), ("consumer.start", ("TMFL6",))]
    assembly.stop()


def test_engine_rebuilt_on_family_rebind(tmp_path: Any) -> None:
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls)
    _bind(resolver, DEC, 1)
    assembly.reconcile()
    calls.log.clear()
    _bind(resolver, JAN, 2)
    assembly.reconcile()
    assert [e.symbols for e in calls.engines] == [("TMFL6",), ("TMFA7",)]
    assert not calls.engines[0].running and not calls.consumers[0].running
    assert calls.engines[1].running and calls.consumers[1].running
    assert calls.log == [
        ("consumer.stop", ("TMFL6",)),
        ("engine.stop", ("TMFL6",)),
        ("consumer.abort_remaining", ("TMFL6",)),
        ("engine.start", ("TMFA7",)),
        ("consumer.start", ("TMFA7",)),
    ]
    assembly.stop()


def test_engine_built_on_assembly_thread_after_hook(tmp_path: Any) -> None:
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls)
    assembly.start()
    try:
        _bind(resolver, DEC, 1)
        assert _wait_for(lambda: assembly.stack is not None)
        _bind(resolver, JAN, 2)
        assert _wait_for(lambda: assembly.stack is not None and assembly.stack.symbols == ("TMFA7",))
    finally:
        assembly.stop()
    assert [e.symbols for e in calls.engines] == [("TMFL6",), ("TMFA7",)]
    assert assembly.alive_threads == []


def test_price_scale_mismatch_builds_nothing(tmp_path: Any) -> None:
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls, scale=100)
    _bind(resolver, DEC, 1)
    assembly.reconcile()
    assert assembly.stack is None
    assert calls.engines == []
    assert assembly.build_failures == 1
    assembly.stop()


def test_stop_order_consumer_kernel_then_journal(tmp_path: Any) -> None:
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls)
    _bind(resolver, DEC, 1)
    assembly.reconcile()
    calls.log.clear()
    assembly.stop()
    assert [name for name, _ in calls.log] == [
        "consumer.stop",
        "engine.stop",
        "consumer.abort_remaining",
        "journal.close",
    ]
    assert assembly.stack is None and assembly.journal is None


@pytest.mark.asyncio
async def test_stop_async_stops_hotpath_before_order_drain_and_broker_logout() -> None:
    order: list[str] = []
    registry = _registry()
    registry.order_adapter.drain_and_cancel = AsyncMock(side_effect=lambda: order.append("drain_and_cancel"))
    system = _build_system(registry)
    system.hotpath_assembly = SimpleNamespace(stop=lambda: order.append("hotpath.stop"))
    original_close = system._close_broker_client

    def close(name: str) -> None:
        order.append(f"logout:{name}")
        original_close(name)

    system._close_broker_client = close
    await system.stop_async()
    assert order.count("hotpath.stop") == 1
    assert order.index("hotpath.stop") < order.index("drain_and_cancel")
    assert order.index("hotpath.stop") < order.index("logout:md_client")
    assert order.index("hotpath.stop") < order.index("logout:order_client")


@pytest.fixture()
def real_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_engine_env(monkeypatch)
    monkeypatch.setenv("HFT_JOURNAL_MLOCK", "warn")
    warm_kernels()


def _real_assembly(tmp_path: Any, client: Any) -> tuple[HotpathAssembly, ContractFamilyResolver]:
    resolver = ContractFamilyResolver()
    assembly = HotpathAssembly(
        _config(tmp_path, MODE_SHADOW),
        strategy=_strategy(),
        r47_params=LIVE_PARAMS,
        family_resolver=resolver,
        price_scale=lambda _s: 10_000,
        order_client=client,
    )
    assembly.attach()
    return assembly, resolver


def _publish_new(engine: Any, cmd_id: int) -> None:
    ring = engine.cmds
    with ring.producer_lock:
        head = int(ring_claim(ring.cursors, ring.mask))
        assert head >= 0
        row = ring.slots[head & ring.mask]
        row[:] = 0
        row[L.CMD_KIND] = L.OP_NEW
        row[L.CMD_SIDE] = L.SIDE_BUY
        row[L.CMD_PRICE] = 23_000 * 10_000
        row[L.CMD_QTY] = 1
        row[L.CMD_CMD_ID] = cmd_id
        ring_publish(ring.cursors, head)


def test_shadow_consumer_never_calls_broker_client(tmp_path: Any, real_env: None) -> None:
    client = MagicMock()
    assembly, resolver = _real_assembly(tmp_path, client)
    try:
        _bind(resolver, DEC, 1)
        assembly.reconcile()
        stack = assembly.stack
        assert stack is not None
        assert isinstance(stack.dispatcher, ShadowDispatcher)
        _publish_new(stack.engine, 11)
        _publish_new(stack.engine, 12)
        assert _wait_for(lambda: stack.consumer.stats()["aborted_not_sent"] == 2)
        assert stack.consumer.stats()["dispatched"] == 0
        assert stack.consumer.stats()["aborted_not_sent"] == 2
        assert stack.aborts.count == 2
    finally:
        assembly.stop()
    assert client.mock_calls == []


def test_shutdown_leaves_no_live_hotpath_threads(tmp_path: Any, real_env: None) -> None:
    before = set(threading.enumerate())
    client = MagicMock()
    assembly, resolver = _real_assembly(tmp_path, client)
    assembly.start()
    _bind(resolver, DEC, 1)
    assert _wait_for(lambda: assembly.stack is not None)
    own = [t for t in threading.enumerate() if t not in before and t.name in HOTPATH_THREADS]
    assert sorted(t.name for t in own) == sorted(HOTPATH_THREADS)
    assembly.stop()
    assert [t.name for t in own if t.is_alive()] == []
    assert assembly.stack is None and assembly.journal is None
    assert client.mock_calls == []


def test_full_journal_blocks_arming_on_initial_build_and_roll(tmp_path):
    from hft_platform.hotpath.control import arm_trading
    from hft_platform.hotpath.risk import K_JOURNAL_FULL, K_TRADING_ENABLED

    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls, MODE_ENFORCE)
    try:
        for index, ref in enumerate((DEC, JAN), start=1):
            _bind(resolver, ref, index)
            assembly.reconcile()
            ctl = assembly.stack.engine.ctl
            assert ctl[K_JOURNAL_FULL] == 1
            assert not arm_trading(ctl, reconciled=True, ledger_enforce=True, fresh_publish=True)
            assert ctl[K_TRADING_ENABLED] == 0
            ctl[K_JOURNAL_FULL] = 0
            assert arm_trading(ctl, reconciled=True, ledger_enforce=True, fresh_publish=True)
    finally:
        assembly.stop()
