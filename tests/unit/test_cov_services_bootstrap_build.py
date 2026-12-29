"""What ``SystemBootstrapper.build`` wires, and what it refuses, when an optional piece is missing or fails.

The service constructors are replaced by mocks, so these tests read the closures ``build`` hands to the market-data
service (post-connect hooks and gates) and to the order adapter, and call them the way the engine would.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest import mock
from unittest.mock import MagicMock

import pytest

from hft_platform.feed_adapter.shioaji.contracts_runtime import StaleInstrumentError
from hft_platform.feed_adapter.shioaji.limits import DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops.session_governor import SessionPhase
from hft_platform.services import bootstrap as bootstrap_module
from hft_platform.services.bootstrap import SystemBootstrapper

_CONSTRUCTORS = (
    "MarketDataService",
    "OrderAdapter",
    "ExecutionGateway",
    "ExecutionRouter",
    "RiskEngine",
    "ReconciliationService",
    "StrategyRunner",
    "RecorderService",
    "RingBufferBus",
    "PositionStore",
    "StormGuard",
    "SymbolMetadata",
    "SymbolMetadataPriceScaleProvider",
    "LatencyRecorder",
    "FeatureEngine",
)

_UNSET_ENV = (
    "HFT_BROKER",
    "HFT_GATEWAY_ENABLED",
    "HFT_STORMGUARD_DRIFT_BURST_ENABLED",
    "HFT_SESSION_GOVERNOR_ENABLED",
    "HFT_AUTONOMY_MONITOR_ENABLED",
    "HFT_DAILY_REPORT_ENABLED",
    "HFT_ORDER_SHADOW_MODE",
    "HFT_POSITION_STUCK_ENABLED",
    "HFT_QUOTE_CONNECTIONS",
)


@pytest.fixture()
def wiring(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
    for name in _UNSET_ENV:
        monkeypatch.delenv(name, raising=False)
    with contextlib.ExitStack() as stack:
        facade = stack.enter_context(mock.patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade"))
        stack.enter_context(mock.patch("hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool"))
        mocks: dict[str, Any] = {"ShioajiClientFacade": facade}
        for name in _CONSTRUCTORS:
            mocks[name] = stack.enter_context(mock.patch(f"hft_platform.services.bootstrap.{name}"))
        market_data = mocks["MarketDataService"].return_value
        market_data.committed_view = None
        market_data._post_connect_hooks = []
        market_data._post_connect_gates = []
        yield mocks


def _build(bootstrapper: SystemBootstrapper | None = None) -> Any:
    bootstrapper = bootstrapper if bootstrapper is not None else SystemBootstrapper({})
    with mock.patch.object(bootstrapper, "_check_session_ownership", return_value=False):
        registry = bootstrapper.build()
    for task in registry.deferred_tasks or ():
        if asyncio.iscoroutine(task):
            task.close()
    return registry


def _hook(wiring: dict[str, Any], name: str) -> Any:
    hooks = wiring["MarketDataService"].return_value._post_connect_hooks
    matches = [h for h in hooks if getattr(h, "__name__", "") == name]
    assert len(matches) == 1, [getattr(h, "__name__", repr(h)) for h in hooks]
    return matches[0]


class _RegistryView:
    def __init__(self, hidden: tuple[str, ...] = (), **overrides: Any) -> None:
        self._real = MetricsRegistry.get()
        self._hidden = hidden
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._hidden:
            raise AttributeError(name)
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._real, name)


class _Counter:
    def __init__(self) -> None:
        self.labelled: list[dict[str, str]] = []

    def labels(self, **labels: str) -> "_Counter":
        self.labelled.append(labels)
        return self

    def inc(self) -> None:
        return None


class TestPooledQuoteClient:
    def test_a_pool_that_cannot_roll_the_universe_still_comes_up(
        self, monkeypatch: pytest.MonkeyPatch, module_log_sink
    ) -> None:
        logs = module_log_sink(bootstrap_module)
        monkeypatch.setenv("HFT_QUOTE_CONNECTIONS", "2")
        monkeypatch.setenv("HFT_ORDER_MODE", "sim")
        pool = MagicMock()
        pool.roll_universe.side_effect = RuntimeError("no calendar")
        with (
            mock.patch(
                "hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool", return_value=pool
            ),
            mock.patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade") as facade,
        ):
            md_client, order_client = SystemBootstrapper({})._build_broker_clients(
                "engine", "symbols.yaml", {}, "shioaji"
            )
        assert md_client is pool
        pool.create_facades.assert_called_once_with()
        assert order_client is facade.return_value
        assert facade.call_args.args[1]["max_subscriptions"] == 2 * DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN
        failed = [e for e in logs if e["event"] == "universe_boot_roll_failed"]
        assert [e["error"] for e in failed] == ["no calendar"]


class TestUniverseListener:
    def test_a_roll_before_boot_is_applied_to_the_pricing_metadata(self, wiring) -> None:
        facade = wiring["ShioajiClientFacade"].return_value
        facade.universe_rolled = True
        facade.symbols = ["TMFL6", "TXFL6"]
        _build()
        overlay = wiring["SymbolMetadata"].return_value.apply_runtime_overlay
        overlay.assert_called_once_with(["TMFL6", "TXFL6"])
        facade.set_universe_listener.assert_called_once_with(overlay)

    def test_an_unrolled_universe_only_registers_the_listener(self, wiring) -> None:
        facade = wiring["ShioajiClientFacade"].return_value
        facade.universe_rolled = False
        _build()
        overlay = wiring["SymbolMetadata"].return_value.apply_runtime_overlay
        overlay.assert_not_called()
        facade.set_universe_listener.assert_called_once_with(overlay)

    def test_a_client_that_cannot_listen_is_left_alone(self, wiring) -> None:
        facade = wiring["ShioajiClientFacade"].return_value
        del facade.set_universe_listener
        _build()
        wiring["SymbolMetadata"].return_value.apply_runtime_overlay.assert_not_called()


def _build_with_profile(monkeypatch: pytest.MonkeyPatch, *, profile: Any, rollout_assignment: Any, metrics: Any) -> Any:
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "1")
    profile_registry = MagicMock()
    profile_registry.get_active_for_set.return_value = profile
    rollout = MagicMock()
    rollout.get.return_value = rollout_assignment
    rollout.resolve_profile_id.return_value = None
    with (
        mock.patch("hft_platform.services.bootstrap.load_feature_profile_registry", return_value=profile_registry),
        mock.patch("hft_platform.services.bootstrap.load_feature_rollout_controller", return_value=rollout),
        mock.patch.object(MetricsRegistry, "get", return_value=metrics),
    ):
        return _build()


class TestFeatureProfileMetricsAreOptional:
    def _profile(self) -> SimpleNamespace:
        return SimpleNamespace(feature_set_id="lob_shared_v3", profile_id="p1", state="active")

    def _assignment(self) -> SimpleNamespace:
        return SimpleNamespace(feature_set_id="lob_shared_v3", state="active", active_profile_id="p1")

    def test_an_active_profile_is_applied_without_either_metric(self, wiring, monkeypatch: pytest.MonkeyPatch) -> None:
        profile = self._profile()
        metrics = _RegistryView(hidden=("feature_profile_activations_total", "feature_profile_rollout_state"))
        registry = _build_with_profile(monkeypatch, profile=profile, rollout_assignment=None, metrics=metrics)
        assert registry.feature_profile is profile
        wiring["FeatureEngine"].return_value.apply_profile.assert_called_once_with(profile)

    def test_the_activation_metric_is_recorded_when_the_rollout_gauge_is_absent(
        self, wiring, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        counter = _Counter()
        metrics = _RegistryView(hidden=("feature_profile_rollout_state",), feature_profile_activations_total=counter)
        registry = _build_with_profile(monkeypatch, profile=self._profile(), rollout_assignment=None, metrics=metrics)
        assert registry.feature_profile is not None
        assert counter.labelled == [{"feature_set": "lob_shared_v3", "profile_id": "p1", "action": "activate"}]

    def test_no_profile_and_no_assignment_records_nothing(self, wiring, monkeypatch: pytest.MonkeyPatch) -> None:
        gauge = MagicMock()
        metrics = _RegistryView(feature_profile_rollout_state=gauge)
        registry = _build_with_profile(monkeypatch, profile=None, rollout_assignment=None, metrics=metrics)
        assert registry.feature_profile is None
        gauge.labels.assert_not_called()
        wiring["FeatureEngine"].return_value.apply_profile.assert_not_called()

    def test_an_assignment_without_a_profile_tolerates_a_missing_rollout_gauge(
        self, wiring, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        metrics = _RegistryView(hidden=("feature_profile_rollout_state",))
        registry = _build_with_profile(
            monkeypatch, profile=None, rollout_assignment=self._assignment(), metrics=metrics
        )
        assert registry.feature_profile is None
        assert registry.feature_rollout_assignment is not None


class TestMidPriceForArrivalStamping:
    def _mid_price_fn(self, wiring) -> Any:
        _build()
        return wiring["OrderAdapter"].call_args.kwargs["mid_price_fn"]

    def test_with_a_committed_view_the_loop_never_reads_the_worker_books(self, wiring) -> None:
        market_data = wiring["MarketDataService"].return_value
        market_data.committed_view = MagicMock()
        market_data.committed_view.get_mid_price_x2.return_value = 758_000_001
        mid = self._mid_price_fn(wiring)
        assert mid("TMFL6") == 379_000_000
        market_data.committed_view.get_mid_price_x2.assert_called_once_with("TMFL6")
        market_data.lob.books.get.assert_not_called()

    def test_without_a_view_the_mid_comes_from_the_local_book(self, wiring) -> None:
        market_data = wiring["MarketDataService"].return_value
        market_data.lob.books.get.return_value = SimpleNamespace(mid_price_x2=758_000_000)
        mid = self._mid_price_fn(wiring)
        assert mid("TMFL6") == 379_000_000
        market_data.lob.books.get.assert_called_once_with("TMFL6")

    def test_an_unknown_symbol_or_an_empty_book_reads_zero(self, wiring) -> None:
        market_data = wiring["MarketDataService"].return_value
        market_data.lob.books.get.side_effect = lambda symbol: (
            SimpleNamespace(mid_price_x2=0) if symbol == "EMPTY" else None
        )
        mid = self._mid_price_fn(wiring)
        assert mid("EMPTY") == 0
        assert mid("MISSING") == 0


class TestFeeCalculatorWiring:
    @staticmethod
    def _without_fee_file():
        real = bootstrap_module.os.path.isfile
        return mock.patch(
            "os.path.isfile",
            side_effect=lambda path, *a, **k: False if "futures.yaml" in str(path) else real(path, *a, **k),
        )

    def test_a_missing_fee_file_is_counted_and_leaves_the_normalizer_without_fees(self, wiring) -> None:
        normalizer = wiring["ExecutionRouter"].return_value.normalizer
        normalizer._fee_calculator = "unset"
        counter = _Counter()
        with (
            self._without_fee_file(),
            mock.patch.object(MetricsRegistry, "get", return_value=_RegistryView(startup_warnings_total=counter)),
        ):
            _build()
        assert counter.labelled == [{"component": "fee_calculator"}]
        assert normalizer._fee_calculator == "unset"

    def test_a_missing_fee_file_with_a_bare_registry_still_boots(self, wiring) -> None:
        normalizer = wiring["ExecutionRouter"].return_value.normalizer
        normalizer._fee_calculator = "unset"
        with (
            self._without_fee_file(),
            mock.patch.object(MetricsRegistry, "get", return_value=_RegistryView(hidden=("startup_warnings_total",))),
        ):
            registry = _build()
        assert registry.exec_service is wiring["ExecutionRouter"].return_value
        assert normalizer._fee_calculator == "unset"

    def test_a_missing_fee_file_with_a_broken_registry_still_boots(self, wiring) -> None:
        normalizer = wiring["ExecutionRouter"].return_value.normalizer
        normalizer._fee_calculator = "unset"
        with self._without_fee_file(), mock.patch.object(MetricsRegistry, "get", side_effect=RuntimeError("down")):
            _build()
        assert normalizer._fee_calculator == "unset"

    def test_a_present_fee_file_is_loaded_into_the_normalizer(self, wiring) -> None:
        normalizer = wiring["ExecutionRouter"].return_value.normalizer
        calculator = object()
        with (
            mock.patch("hft_platform.tca.fee_calculator.FeeCalculator.from_yaml", return_value=calculator),
            mock.patch("os.path.isfile", return_value=True),
        ):
            _build()
        assert normalizer._fee_calculator is calculator


class TestContractResolverWiring:
    def test_the_order_adapter_resolves_through_the_runner_family_resolver(self, wiring) -> None:
        _build()
        resolver = wiring["StrategyRunner"].return_value.set_family_resolver.call_args.args[0]
        wiring["OrderAdapter"].return_value.set_contract_resolver.assert_called_once_with(resolver)

    def test_an_adapter_without_the_hook_still_builds_with_a_runner_resolver(self, wiring) -> None:
        del wiring["OrderAdapter"].return_value.set_contract_resolver
        registry = _build()
        wiring["StrategyRunner"].return_value.set_family_resolver.assert_called_once()
        assert registry.order_adapter is wiring["OrderAdapter"].return_value


class TestHotpathAssemblyBinding:
    def test_an_assembly_is_bound_to_every_service_it_taps(self, wiring) -> None:
        assembly = MagicMock()
        with mock.patch.object(SystemBootstrapper, "_wire_hotpath", return_value=assembly):
            _build()
        market_data = wiring["MarketDataService"].return_value
        assembly.bind_runtime.assert_called_once_with(
            wiring["RiskEngine"].return_value,
            wiring["PositionStore"].return_value,
            wiring["OrderAdapter"].return_value,
        )
        assert market_data.publish_full_events is True
        assert wiring["StrategyRunner"].return_value.hotpath_assembly is assembly
        assert wiring["ExecutionRouter"].return_value.hotpath_assembly is assembly
        wiring["ShioajiClientFacade"].return_value.set_hotpath_ingress.assert_called_once_with(assembly.ingest_callback)

    def test_without_an_assembly_the_services_keep_their_default_publishing(self, wiring) -> None:
        market_data = wiring["MarketDataService"].return_value
        market_data.publish_full_events = False
        wiring["StrategyRunner"].return_value.hotpath_assembly = None
        with mock.patch.object(SystemBootstrapper, "_wire_hotpath", return_value=None):
            registry = _build()
        assert market_data.publish_full_events is False
        assert wiring["StrategyRunner"].return_value.hotpath_assembly is None
        wiring["ShioajiClientFacade"].return_value.set_hotpath_ingress.assert_not_called()
        assert registry.broker_id == "shioaji"


class TestPreflightSymbolConsistency:
    def test_hooks_run_in_the_order_that_lets_liveness_judge_the_settled_binding(self, wiring) -> None:
        _build()
        names = [getattr(h, "__name__", "") for h in wiring["MarketDataService"].return_value._post_connect_hooks]
        assert names[-1] == "_preflight_symbol_consistency"
        assert names.index("_populate_families_from_shioaji") < names.index("_preflight_symbol_consistency")

    def test_a_strategy_bound_to_an_expired_code_is_reported_and_measured_dead(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        facade = wiring["ShioajiClientFacade"].return_value
        facade.subscribed_codes = {"TMFL6"}
        facade.alias_to_actual = {"TMFR1": "TXFL6"}
        wiring["StrategyRunner"].return_value.strategies = [
            SimpleNamespace(strategy_id="live", symbols={"TMFL6"}),
            SimpleNamespace(strategy_id="dead", symbols={"TMFK6"}),
            SimpleNamespace(strategy_id="unbound", symbols=None),
        ]
        values: dict[str, int] = {}
        gauge = SimpleNamespace(
            labels=lambda *, strategy_id: SimpleNamespace(set=lambda v: values.__setitem__(strategy_id, v))
        )
        _build()
        with mock.patch(
            "hft_platform.observability.metrics.get_metrics",
            return_value=SimpleNamespace(strategy_bound_live_symbols=gauge),
        ):
            _hook(wiring, "_preflight_symbol_consistency")()
        assert values == {"live": 1, "dead": 0, "unbound": 0}
        mismatches = [e for e in logs if e["event"] == "preflight_symbol_mismatch"]
        assert [(e["strategy_id"], e["missing_from_feed"], e["live_symbols"]) for e in mismatches] == [
            ("dead", ["TMFK6"], [])
        ]
        assert mismatches[0]["subscribed"] == ["TMFL6", "TXFL6"]
        healthy = [e for e in logs if e["event"] == "preflight_symbol_ok"]
        assert [e["strategy_id"] for e in healthy] == ["live", "unbound"]


class TestShioajiFamilyPopulator:
    def test_the_populator_runs_on_connect_against_the_broker_api(self, wiring) -> None:
        with mock.patch("hft_platform.feed_adapter.shioaji.family_populator.ShioajiFamilyPopulator") as populator_cls:
            registry = _build()
            _hook(wiring, "_populate_families_from_shioaji")()
        populator = populator_cls.return_value
        resolver = wiring["StrategyRunner"].return_value.set_family_resolver.call_args.args[0]
        populator_cls.assert_called_once_with(resolver)
        populator.populate.assert_called_once_with(wiring["ShioajiClientFacade"].return_value.api)
        assert populator.run_roll_clock.return_value in registry.deferred_tasks

    def test_a_populator_failure_is_logged_and_never_aborts_the_connect(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        with mock.patch("hft_platform.feed_adapter.shioaji.family_populator.ShioajiFamilyPopulator") as populator_cls:
            populator_cls.return_value.populate.side_effect = RuntimeError("contract table empty")
            _build()
            assert _hook(wiring, "_populate_families_from_shioaji")() is None
        failed = [e for e in logs if e["event"] == "family_populator_failed"]
        assert [(e["broker"], e["error"]) for e in failed] == [("shioaji", "contract table empty")]


class TestFubonFamilyPopulator:
    @pytest.fixture()
    def fubon(self, wiring, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HFT_BROKER", "fubon")
        with (
            mock.patch("hft_platform.feed_adapter.fubon.facade.FubonClientFacade") as facade,
            mock.patch("hft_platform.feed_adapter.fubon.order_codec.FubonOrderCodec"),
            mock.patch("hft_platform.feed_adapter.fubon.family_populator.populate_resolver_from_fubon") as populate,
        ):
            yield SimpleNamespace(facade=facade, populate=populate)

    def test_the_resolver_is_populated_from_the_fubon_client_on_connect(self, wiring, fubon) -> None:
        _build()
        _hook(wiring, "_populate_families_from_fubon")()
        resolver = wiring["StrategyRunner"].return_value.set_family_resolver.call_args.args[0]
        fubon.populate.assert_called_once_with(resolver, fubon.facade.return_value)

    def test_a_fubon_populator_failure_is_logged_and_never_aborts_the_connect(
        self, wiring, fubon, module_log_sink
    ) -> None:
        logs = module_log_sink(bootstrap_module)
        fubon.populate.side_effect = RuntimeError("no futopt snapshot")
        _build()
        assert _hook(wiring, "_populate_families_from_fubon")() is None
        failed = [e for e in logs if e["event"] == "family_populator_failed"]
        assert [(e["broker"], e["error"]) for e in failed] == [("fubon", "no futopt snapshot")]

    def test_fubon_registers_no_stale_instrument_gate(self, wiring, fubon) -> None:
        _build()
        assert wiring["MarketDataService"].return_value._post_connect_gates == []


class TestStaleInstrumentGate:
    def _gate(self, wiring) -> Any:
        _build()
        gates = wiring["MarketDataService"].return_value._post_connect_gates
        assert [g.__name__ for g in gates] == ["_stale_instrument_gate"]
        return gates[0]

    def test_a_client_that_cannot_look_contracts_up_says_so_instead_of_passing_silently(
        self, wiring, module_log_sink
    ) -> None:
        logs = module_log_sink(bootstrap_module)
        del wiring["ShioajiClientFacade"].return_value._get_contract
        gate = self._gate(wiring)
        assert gate() is None
        unavailable = [e for e in logs if e["event"] == "stale_instrument_gate_unavailable"]
        assert len(unavailable) == 1
        assert unavailable[0]["log_level"] == "error"
        assert unavailable[0]["reason"] == "md_client exposes no _get_contract"

    def test_a_subscribed_contract_past_its_delivery_date_stops_the_boot(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        facade = wiring["ShioajiClientFacade"].return_value
        facade.symbols = [{"code": "TMFK6", "exchange": "FUT", "product_type": "future"}]
        facade._get_contract.return_value = SimpleNamespace(code="TMFK6", delivery_date="2020/01/15")
        gate = self._gate(wiring)
        with pytest.raises(StaleInstrumentError):
            gate()
        facade._get_contract.assert_called_once_with("FUT", "TMFK6", product_type="future", allow_synthetic=False)
        blocked = [e for e in logs if e["event"] == "stale_instrument_subscription_blocked"]
        assert [e["code"] for e in blocked] == ["TMFK6"]

    def test_a_live_contract_passes_the_gate(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        facade = wiring["ShioajiClientFacade"].return_value
        facade.symbols = [{"code": "TMFL6", "exchange": "FUT", "product_type": "future"}]
        facade._get_contract.return_value = SimpleNamespace(
            code="TMFL6", delivery_date=dt.date.today() + dt.timedelta(days=30)
        )
        gate = self._gate(wiring)
        assert gate() is None
        assert [e["event"] for e in logs if e["event"].startswith("stale_instrument")] == [
            "stale_instrument_gate_passed"
        ]

    def test_a_client_with_no_symbols_passes_the_gate(self, wiring) -> None:
        facade = wiring["ShioajiClientFacade"].return_value
        facade.universe_rolled = False
        facade.symbols = None
        gate = self._gate(wiring)
        assert gate() is None
        facade._get_contract.assert_not_called()


@pytest.fixture()
def governed(wiring, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HFT_SESSION_GOVERNOR_ENABLED", "1")
    governor = MagicMock()
    with (
        mock.patch("hft_platform.ops.session_governor.SessionGovernor", return_value=governor),
        mock.patch("hft_platform.ops.position_flattener.PositionFlattener"),
        mock.patch("hft_platform.ops.evidence.get_shared_autonomy_evidence_writer"),
    ):
        yield governor


class TestForceFlatPhaseCallback:
    def _callback(self, governed) -> Any:
        _build()
        return governed.register_phase_callback.call_args_list[0].args[0]

    def test_only_the_force_flat_phase_dispatches_the_strategy_hook(self, wiring, governed) -> None:
        callback = self._callback(governed)
        runner = wiring["StrategyRunner"].return_value
        runner.dispatch_session_end_force_flat = MagicMock()

        async def _drive() -> None:
            callback("night", SessionPhase.OPEN, SessionPhase.CLOSE_ONLY)
            callback("night", SessionPhase.CLOSE_ONLY, SessionPhase.CLOSED)
            await asyncio.sleep(0)

        asyncio.run(_drive())
        runner.dispatch_session_end_force_flat.assert_not_called()

    def test_force_flat_schedules_the_dispatch_on_the_running_loop(self, wiring, governed) -> None:
        callback = self._callback(governed)
        runner = wiring["StrategyRunner"].return_value
        runner.dispatch_session_end_force_flat = mock.AsyncMock()

        async def _drive() -> None:
            callback("night", SessionPhase.CLOSE_ONLY, SessionPhase.FORCE_FLAT)
            for _ in range(3):
                await asyncio.sleep(0)

        asyncio.run(_drive())
        runner.dispatch_session_end_force_flat.assert_awaited_once_with("night")

    def test_force_flat_without_a_running_loop_is_logged_and_dispatches_nothing(
        self, wiring, governed, module_log_sink
    ) -> None:
        callback = self._callback(governed)
        logs = module_log_sink(bootstrap_module)
        runner = wiring["StrategyRunner"].return_value
        runner.dispatch_session_end_force_flat = MagicMock()
        assert callback("night", SessionPhase.CLOSE_ONLY, SessionPhase.FORCE_FLAT) is None
        runner.dispatch_session_end_force_flat.assert_not_called()
        missing = [e for e in logs if e["event"] == "force_flat_dispatch_no_loop"]
        assert [e["track"] for e in missing] == ["night"]


class TestDailyReportWiring:
    @pytest.fixture()
    def reporting(self, wiring, governed, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HFT_DAILY_REPORT_ENABLED", "1")
        dispatcher = MagicMock()
        governed._notification_dispatcher = dispatcher
        with mock.patch("hft_platform.services.daily_report.DailyReportService") as report:
            yield SimpleNamespace(governor=governed, dispatcher=dispatcher, report=report)

    def test_the_governor_dispatcher_is_reused_and_the_report_follows_phase_changes(self, wiring, reporting) -> None:
        with mock.patch("hft_platform.notifications.dispatcher.NotificationDispatcher") as fresh:
            registry = _build()
        fresh.assert_not_called()
        assert registry.daily_report_service is reporting.report.return_value
        assert reporting.report.call_args.kwargs["notification_dispatcher"] is reporting.dispatcher
        reporting.governor.register_phase_callback.assert_any_call(reporting.report.return_value.on_phase_transition)

    def test_the_report_uses_the_recorder_writer_client_when_there_is_one(self, wiring, reporting) -> None:
        writer = wiring["RecorderService"].return_value.writer
        _build()
        assert reporting.report.call_args.kwargs["ch_client"] is writer.ch_client

    def test_without_a_recorder_writer_the_report_has_no_clickhouse_client(self, wiring, reporting) -> None:
        wiring["RecorderService"].return_value.writer = None
        _build()
        assert reporting.report.call_args.kwargs["ch_client"] is None

    def test_the_halt_alert_is_wired_to_the_dispatcher_and_the_risk_engine(self, wiring, reporting) -> None:
        _build()
        risk_engine = wiring["RiskEngine"].return_value
        storm_guard = wiring["StormGuard"].return_value
        assert risk_engine._notification_dispatcher is reporting.dispatcher
        assert callable(storm_guard._on_halt_callback)

    def test_a_risk_engine_without_a_dispatcher_slot_is_not_given_one(self, wiring, reporting) -> None:
        risk_engine = wiring["RiskEngine"].return_value
        del risk_engine._notification_dispatcher
        _build()
        assert not hasattr(risk_engine, "_notification_dispatcher")
        assert callable(wiring["StormGuard"].return_value._on_halt_callback)

    def test_a_governor_that_failed_to_build_leaves_the_report_unregistered(self, wiring, reporting) -> None:
        sender = MagicMock()
        dispatcher = MagicMock()
        with (
            mock.patch("hft_platform.ops.session_governor.SessionGovernor", side_effect=RuntimeError("no calendar")),
            mock.patch("hft_platform.notifications.telegram.TelegramSender", return_value=sender),
            mock.patch("hft_platform.notifications.dispatcher.NotificationDispatcher", return_value=dispatcher),
        ):
            registry = _build()
        assert registry.session_governor is None
        assert registry.daily_report_service is reporting.report.return_value
        assert reporting.report.call_args.kwargs["notification_dispatcher"] is dispatcher
        reporting.governor.register_phase_callback.assert_not_called()


class TestAutonomyMonitorWiring:
    def test_a_flattener_held_by_the_bootstrapper_is_handed_to_the_monitor(
        self, wiring, reporting_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        flattener = object()
        bootstrapper = SystemBootstrapper({})
        bootstrapper._position_flattener = flattener
        monkeypatch.setenv("HFT_AUTONOMY_MONITOR_ENABLED", "1")
        with mock.patch("hft_platform.ops.autonomy_monitor.AutonomyMonitor") as monitor_cls:
            _build(bootstrapper)
        monitor = monitor_cls.return_value
        assert monitor._position_flattener is flattener
        assert monitor._notification_dispatcher is reporting_env.dispatcher


@pytest.fixture()
def reporting_env(wiring, governed, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HFT_DAILY_REPORT_ENABLED", "1")
    dispatcher = MagicMock()
    governed._notification_dispatcher = dispatcher
    with mock.patch("hft_platform.services.daily_report.DailyReportService"):
        yield SimpleNamespace(dispatcher=dispatcher)


class TestPositionStuckMonitorWiring:
    def test_it_can_be_switched_off(self, wiring, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_POSITION_STUCK_ENABLED", "0")
        with mock.patch("hft_platform.ops.position_stuck_monitor.PositionStuckMonitor") as monitor_cls:
            registry = _build()
        monitor_cls.assert_not_called()
        assert registry.position_stuck_monitor is None

    def test_it_is_on_by_default_and_has_no_dispatcher_without_the_report(self, wiring) -> None:
        with mock.patch("hft_platform.ops.position_stuck_monitor.PositionStuckMonitor") as monitor_cls:
            registry = _build()
        assert registry.position_stuck_monitor is monitor_cls.return_value
        assert monitor_cls.call_args.kwargs["dispatcher"] is None

    def test_it_alerts_through_the_report_dispatcher_when_there_is_one(self, wiring, reporting_env) -> None:
        with mock.patch("hft_platform.ops.position_stuck_monitor.PositionStuckMonitor") as monitor_cls:
            _build()
        assert monitor_cls.call_args.kwargs["dispatcher"] is reporting_env.dispatcher


class TestBootAuditLines:
    def test_a_failing_code_identity_line_never_blocks_the_boot(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        with mock.patch(
            "hft_platform.observability.code_identity.log_code_identity", side_effect=OSError("unreadable tree")
        ):
            registry = _build()
        assert registry.broker_id == "shioaji"
        assert [e["log_level"] for e in logs if e["event"] == "code_identity_log_failed"] == ["warning"]

    def test_without_a_clickhouse_client_the_config_snapshot_is_only_logged(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        wiring["RecorderService"].return_value.writer = None
        snapshot = {"git_sha": "abc123", "yaml_hash": "deadbeef"}
        writer = MagicMock(return_value="snapshot-write-task")
        with (
            mock.patch("hft_platform.ops.config_snapshot.build_snapshot", return_value=snapshot),
            mock.patch("hft_platform.ops.config_snapshot.write_snapshot_to_clickhouse", new=writer),
        ):
            registry = _build()
        writer.assert_not_called()
        assert "snapshot-write-task" not in registry.deferred_tasks
        fallback = [e for e in logs if e["event"] == "config_snapshot_fallback"]
        assert [(e["git_sha"], e["yaml_hash"]) for e in fallback] == [("abc123", "deadbeef")]

    def test_with_a_clickhouse_client_the_snapshot_is_written_in_the_background(self, wiring, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        client = wiring["RecorderService"].return_value.writer.ch_client
        snapshot = {"git_sha": "abc123"}
        writer = MagicMock(return_value="snapshot-write-task")
        with (
            mock.patch("hft_platform.ops.config_snapshot.build_snapshot", return_value=snapshot),
            mock.patch("hft_platform.ops.config_snapshot.write_snapshot_to_clickhouse", new=writer),
        ):
            registry = _build()
        writer.assert_called_once_with(client, snapshot)
        assert "snapshot-write-task" in registry.deferred_tasks
        assert not any(e["event"] == "config_snapshot_fallback" for e in logs)


class TestKnownWiringGaps:
    @pytest.mark.xfail(
        strict=True,
        reason=(
            "HFT_DAILY_REPORT_ENABLED=1 without HFT_SESSION_GOVERNOR_ENABLED=1 raises UnboundLocalError on "
            "get_shared_autonomy_evidence_writer, which is only imported inside the governor block; the report "
            "is dropped with a warning"
        ),
    )
    def test_the_daily_report_does_not_depend_on_the_session_governor_flag(
        self, wiring, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HFT_DAILY_REPORT_ENABLED", "1")
        with (
            mock.patch("hft_platform.services.daily_report.DailyReportService") as report,
            mock.patch("hft_platform.notifications.telegram.TelegramSender"),
            mock.patch("hft_platform.notifications.dispatcher.NotificationDispatcher"),
            mock.patch("hft_platform.ops.evidence.get_shared_autonomy_evidence_writer"),
        ):
            registry = _build()
        assert registry.daily_report_service is report.return_value

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "bootstrap builds AutonomyMonitor without position_flattener and never assigns "
            "SystemBootstrapper._position_flattener, so a flatten_all decision has nothing to call"
        ),
    )
    def test_the_autonomy_monitor_can_flatten_when_the_governor_built_a_flattener(
        self, wiring, governed, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HFT_AUTONOMY_MONITOR_ENABLED", "1")
        with mock.patch("hft_platform.ops.position_flattener.PositionFlattener") as flattener_cls:
            registry = _build()
        assert registry.autonomy_monitor is not None
        assert registry.autonomy_monitor._position_flattener is flattener_cls.return_value
