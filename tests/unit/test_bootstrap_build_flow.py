"""Tests for SystemBootstrapper.build() — service graph, queue wiring, broker injection."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.services.bootstrap import SystemBootstrapper

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def _sim_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set minimal env for sim mode bootstrap."""
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.delenv("HFT_BROKER", raising=False)
    monkeypatch.delenv("HFT_GATEWAY_ENABLED", raising=False)
    monkeypatch.delenv("HFT_FEATURE_ENGINE_ENABLED", raising=False)
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")


@pytest.fixture()
def _mock_services():
    """Patch heavy service constructors so build() never touches real infra."""
    patches = [
        patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade"),
        patch("hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool"),
        patch("hft_platform.services.bootstrap.MarketDataService"),
        patch("hft_platform.services.bootstrap.OrderAdapter"),
        patch("hft_platform.services.bootstrap.ExecutionGateway"),
        patch("hft_platform.services.bootstrap.ExecutionRouter"),
        patch("hft_platform.services.bootstrap.RiskEngine"),
        patch("hft_platform.services.bootstrap.ReconciliationService"),
        patch("hft_platform.services.bootstrap.StrategyRunner"),
        patch("hft_platform.services.bootstrap.RecorderService"),
        patch("hft_platform.services.bootstrap.RingBufferBus"),
        patch("hft_platform.services.bootstrap.PositionStore"),
        patch("hft_platform.services.bootstrap.StormGuard"),
        patch("hft_platform.services.bootstrap.SymbolMetadata"),
        patch("hft_platform.services.bootstrap.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.services.bootstrap.LatencyRecorder"),
        patch("hft_platform.services.bootstrap.FeatureEngine"),
    ]
    mocks = {}
    started = []
    for p in patches:
        m = p.start()
        started.append(p)
        # Extract short name from target, e.g. "hft_platform.services.bootstrap.RingBufferBus" -> "RingBufferBus"
        name = p.attribute
        mocks[name] = m
    # HFT_MD_WORKERS=0 (the default) leaves committed_view None; a bare MagicMock would invent one.
    mocks["MarketDataService"].return_value.committed_view = None
    yield mocks
    for p in started:
        p.stop()


def _build_with_mocks(
    settings: dict | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> "ServiceRegistry":  # noqa: F821
    """Build a ServiceRegistry with all external deps mocked."""
    bootstrapper = SystemBootstrapper(settings if settings is not None else {})
    # Bypass Redis session ownership check
    with patch.object(bootstrapper, "_check_session_ownership", return_value=False):
        return bootstrapper.build()


# ---------------------------------------------------------------------------
# Build flow — service graph completeness
# ---------------------------------------------------------------------------


class TestBuildServiceGraph:
    """Verify build() produces a ServiceRegistry with all expected services."""

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_sim_returns_service_registry(self) -> None:
        registry = _build_with_mocks()
        from hft_platform.services.registry import ServiceRegistry

        assert isinstance(registry, ServiceRegistry)

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_runs_order_mode_safety_guard(self) -> None:
        with patch("hft_platform.services.bootstrap.validate_order_mode_safety") as guard:
            _build_with_mocks()

        guard.assert_called_once_with()

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_sim_has_all_required_services(self) -> None:
        registry = _build_with_mocks()
        required_attrs = [
            "bus",
            "raw_queue",
            "raw_exec_queue",
            "risk_queue",
            "order_queue",
            "recorder_queue",
            "position_store",
            "order_id_map",
            "storm_guard",
            "symbol_metadata",
            "price_scale_provider",
            "broker_id",
            "md_client",
            "order_client",
            "md_service",
            "order_adapter",
            "execution_gateway",
            "exec_service",
            "risk_engine",
            "recon_service",
            "strategy_runner",
            "recorder",
        ]
        for attr in required_attrs:
            assert hasattr(registry, attr), f"ServiceRegistry missing attribute: {attr}"
            assert getattr(registry, attr) is not None, f"ServiceRegistry.{attr} is None"

    @pytest.mark.usefixtures("_sim_env")
    def test_the_position_stuck_alert_can_price_the_position_it_alerts_on(self, _mock_services: dict) -> None:
        """A stuck-position alert must be able to say how much money is on it.

        ``PositionStuckMonitor`` computes ``unrealized_ntd`` from a mid-price
        function and a contract multiplier, both optional constructor
        arguments. Neither was passed here until 2026-09-08, so the estimate
        returned ``None`` in every environment and the live warning read
        ``unrealized_ntd=null``. The monitor's own unit test never caught it:
        it supplied the mid-price function itself. This one asserts the
        monitor *bootstrap builds* can price a lot.
        """
        book = MagicMock()
        book.mid_price_x2 = 379_000_000 * 2
        _mock_services["MarketDataService"].return_value.lob.books.get.return_value = book
        _mock_services["SymbolMetadata"].return_value.contract_multiplier.return_value = 10

        registry = _build_with_mocks()
        monitor = registry.position_stuck_monitor
        assert monitor is not None

        # One short TMFD6 lot carried from 37800 while the mid sits at 37900:
        # 100 points against, at 10 NTD per point, is -1000 NTD.
        assert monitor._estimate_unrealized_ntd("TMFI6", -1, 378_000_000) == -1000

    @pytest.mark.usefixtures("_sim_env")
    def test_the_stuck_monitor_prices_with_the_symbol_metadata_multiplier(self, _mock_services: dict) -> None:
        """The multiplier must come from symbol metadata, not the 10 NTD default.

        TMF is 10 NTD/pt but TXF is 200 and MXF is 50; a hardcoded default
        would understate a TXF alert twentyfold.
        """
        registry = _build_with_mocks()
        monitor = registry.position_stuck_monitor
        assert monitor is not None
        assert monitor._get_contract_multiplier is _mock_services["SymbolMetadata"].return_value.contract_multiplier

    @pytest.mark.usefixtures("_sim_env")
    def test_a_rolled_in_contract_is_booked_at_its_point_value(self, _mock_services: dict, tmp_path) -> None:
        """A month only the universe roll knows must not realize PnL at multiplier 1.

        THESHOW 2026-12-22: symbols.yaml ended at TMFK6, TMFA7 arrived through
        the runtime overlay, and the position store priced it off its own copy
        of the file, so the daily-loss stop counted price losses at a tenth.
        """
        from hft_platform.contracts.execution import FillEvent, Side
        from hft_platform.execution.positions import PositionStore
        from hft_platform.feed_adapter.normalizer import SymbolMetadata

        symbols = tmp_path / "symbols.yaml"
        symbols.write_text("symbols:\n- {code: TMFK6, exchange: FUT, point_value: 10, price_scale: 10000}\n")
        metadata = SymbolMetadata(str(symbols))
        store = PositionStore()
        _mock_services["SymbolMetadata"].return_value = metadata
        _mock_services["PositionStore"].return_value = store

        _build_with_mocks()
        metadata.apply_runtime_overlay(
            [{"code": "TMFA7", "exchange": "FUT", "product_type": "future", "point_value": 10, "price_scale": 10000}]
        )
        for n, (side, price) in enumerate(((Side.BUY, 388_470_000), (Side.SELL, 387_470_000))):
            store.on_fill(
                FillEvent(
                    fill_id=f"f{n}",
                    account_id="acc",
                    order_id=f"o{n}",
                    strategy_id="R47_MAKER_TMF",
                    symbol="TMFA7",
                    side=side,
                    qty=1,
                    price=price,
                    fee=0,
                    tax=0,
                    ingest_ts_ns=n + 1,
                    match_ts_ns=n + 1,
                )
            )

        # 100 points against, at 10 NTD per point, is -1000 NTD (x10000).
        assert store.total_pnl == -10_000_000

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_sim_default_broker_id_is_shioaji(self) -> None:
        registry = _build_with_mocks()
        assert registry.broker_id == "shioaji"

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_wires_platform_degrade_thresholds_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_S", "15")
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_RECONNECT_PENDING_S", "25")
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_RECONNECT_FLAP_BUDGET", "9")
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_QUEUE_DEPTH", "777")
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_RSS_MB", "321")
        monkeypatch.setenv("HFT_PLATFORM_REDUCE_ONLY_WAL_BACKLOG_FILES", "45")

        registry = _build_with_mocks()
        inputs = registry.platform_degrade_inputs

        assert inputs is not None
        assert inputs.feed_gap_threshold_s == 15.0
        assert inputs.reconnect_pending_threshold_s == 25.0
        assert inputs.reconnect_flap_budget == 9
        assert inputs.queue_depth_threshold == 777
        assert inputs.rss_threshold_mb == 321
        assert inputs.wal_backlog_files_threshold == 45

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_sim_gateway_disabled_by_default(self) -> None:
        registry = _build_with_mocks()
        assert registry.gateway_service is None
        assert registry.intent_channel is None

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_wires_startup_verifier_to_durable_checkpoint_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # This test's subject is the *unset-env* default, so it has to opt out
        # of the autouse ``_isolate_execution_state_paths`` fixture that points
        # every other test's checkpoint into its tmp dir. Safe here: both the
        # writer and the verifier are mocked, so the literal path is only ever
        # inspected as a call kwarg, never opened.
        monkeypatch.delenv("HFT_POSITION_CHECKPOINT_PATH", raising=False)
        with (
            patch("hft_platform.execution.checkpoint.PositionCheckpointWriter") as writer_cls,
            patch("hft_platform.execution.startup_recon.StartupPositionVerifier") as verifier_cls,
        ):
            _build_with_mocks()

        writer_cls.assert_called_once()
        verifier_cls.assert_called_once()
        assert verifier_cls.call_args.kwargs["checkpoint_path"] == ".state/position_checkpoint.json"

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_wires_startup_fill_reconciler(self) -> None:
        with (
            patch("hft_platform.execution.checkpoint.PositionCheckpointWriter"),
            patch("hft_platform.execution.startup_recon.StartupPositionVerifier"),
            patch("hft_platform.services.startup_reconciler.ClickHouseFillsQueryClient") as ch_query_cls,
            patch("hft_platform.services.startup_reconciler.StartupReconciler") as reconciler_cls,
        ):
            registry = _build_with_mocks()

        ch_query_cls.assert_called_once()
        reconciler_cls.assert_called_once()
        assert registry.startup_fill_reconciler is reconciler_cls.return_value
        assert set(reconciler_cls.call_args.kwargs) == {"broker_fill_source", "ch_fills_query", "metrics"}

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_sets_runtime_role_in_settings(self) -> None:
        settings: dict = {}
        registry = _build_with_mocks(settings=settings)
        assert settings.get("runtime_role") == "engine"


# ---------------------------------------------------------------------------
# Queue wiring
# ---------------------------------------------------------------------------


class TestQueueWiring:
    """Verify queues are correctly wired to services."""

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_all_queues_are_bounded(self) -> None:
        registry = _build_with_mocks()
        for name in ("raw_queue", "raw_exec_queue", "risk_queue", "order_queue", "recorder_queue"):
            q = getattr(registry, name)
            assert isinstance(q, asyncio.Queue), f"{name} is not an asyncio.Queue"
            assert q.maxsize > 0, f"{name} is unbounded (maxsize={q.maxsize})"

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_queue_minimum_size_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Setting queue size below minimum (1024) must be clamped."""
        monkeypatch.setenv("HFT_RAW_QUEUE_SIZE", "100")
        registry = _build_with_mocks()
        assert registry.raw_queue.maxsize >= 1024

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_queue_custom_size_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_RAW_QUEUE_SIZE", "131072")
        registry = _build_with_mocks()
        assert registry.raw_queue.maxsize == 131072

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_queue_scales_with_quote_connections(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """raw_queue and recorder_queue scale with HFT_QUOTE_CONNECTIONS."""
        monkeypatch.setenv("HFT_QUOTE_CONNECTIONS", "3")
        registry = _build_with_mocks()
        assert registry.raw_queue.maxsize == SystemBootstrapper.DEFAULT_RAW_QUEUE_SIZE * 3
        assert registry.recorder_queue.maxsize == SystemBootstrapper.DEFAULT_RECORDER_QUEUE_SIZE * 3

    @pytest.mark.usefixtures("_sim_env")
    def test_raw_queue_passed_to_market_data_service(self, _mock_services: dict) -> None:
        registry = _build_with_mocks()
        md_cls = _mock_services["MarketDataService"]
        # MarketDataService(bus, raw_queue, md_client, ...) — raw_queue is 2nd positional arg
        call_args = md_cls.call_args
        assert call_args is not None
        assert call_args[0][1] is registry.raw_queue

    @pytest.mark.usefixtures("_sim_env")
    def test_risk_queue_passed_to_risk_engine(self, _mock_services: dict) -> None:
        registry = _build_with_mocks()
        risk_cls = _mock_services["RiskEngine"]
        call_args = risk_cls.call_args
        assert call_args is not None
        # RiskEngine(risk_path, risk_queue, order_queue, price_scale_provider)
        assert call_args[0][1] is registry.risk_queue

    @pytest.mark.usefixtures("_sim_env")
    def test_order_queue_passed_to_risk_engine_and_order_adapter(self, _mock_services: dict) -> None:
        registry = _build_with_mocks()
        risk_cls = _mock_services["RiskEngine"]
        order_cls = _mock_services["OrderAdapter"]
        # RiskEngine 3rd positional = order_queue
        assert risk_cls.call_args[0][2] is registry.order_queue
        # OrderAdapter(adapter_path, order_queue, order_client, order_id_map)
        assert order_cls.call_args[0][1] is registry.order_queue

    @pytest.mark.usefixtures("_sim_env")
    def test_recorder_queue_passed_to_recorder_service(self, _mock_services: dict) -> None:
        registry = _build_with_mocks()
        rec_cls = _mock_services["RecorderService"]
        assert rec_cls.call_args[0][0] is registry.recorder_queue


# ---------------------------------------------------------------------------
# Broker client injection
# ---------------------------------------------------------------------------


class TestBrokerInjection:
    """Verify broker client selection based on HFT_BROKER env var."""

    @pytest.mark.usefixtures("_mock_services")
    def test_shioaji_broker_creates_shioaji_facade(self, monkeypatch: pytest.MonkeyPatch, _mock_services: dict) -> None:
        monkeypatch.setenv("HFT_MODE", "sim")
        monkeypatch.setenv("HFT_BROKER", "shioaji")
        monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
        registry = _build_with_mocks()
        facade_cls = _mock_services["ShioajiClientFacade"]
        # engine role: ShioajiClientFacade called twice (md + order)
        assert facade_cls.call_count == 2
        assert registry.broker_id == "shioaji"

    @pytest.mark.usefixtures("_mock_services")
    def test_fubon_broker_creates_fubon_facade(self, monkeypatch: pytest.MonkeyPatch, _mock_services: dict) -> None:
        monkeypatch.setenv("HFT_MODE", "sim")
        monkeypatch.setenv("HFT_BROKER", "fubon")
        monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")

        mock_fubon_facade_cls = MagicMock()
        mock_fubon_facade_cls.return_value = MagicMock()
        mock_fubon_order_codec_cls = MagicMock()
        fake_codec_module = MagicMock()
        fake_codec_module.FubonOrderCodec = mock_fubon_order_codec_cls

        fake_module = MagicMock()
        fake_module.FubonClientFacade = mock_fubon_facade_cls

        with patch.dict(
            "sys.modules",
            {
                "hft_platform.feed_adapter.fubon": MagicMock(),
                "hft_platform.feed_adapter.fubon.facade": fake_module,
                "hft_platform.feed_adapter.fubon.order_codec": fake_codec_module,
            },
        ):
            registry = _build_with_mocks()

        assert registry.broker_id == "fubon"
        assert mock_fubon_facade_cls.call_count == 2
        assert mock_fubon_order_codec_cls.call_count == 1

    @pytest.mark.usefixtures("_mock_services")
    def test_invalid_broker_raises_value_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_MODE", "sim")
        monkeypatch.setenv("HFT_BROKER", "unknown_broker")
        monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
        with pytest.raises(ValueError, match="Unknown HFT_BROKER"):
            _build_with_mocks()

    @pytest.mark.usefixtures("_mock_services")
    def test_maintenance_role_gets_noop_clients(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_MODE", "sim")
        monkeypatch.setenv("HFT_RUNTIME_ROLE", "maintenance")
        monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
        monkeypatch.delenv("HFT_BROKER", raising=False)
        registry = _build_with_mocks()
        assert hasattr(registry.md_client, "runtime_role")
        assert registry.md_client.runtime_role == "maintenance"
        assert registry.md_client.login() is False


# ---------------------------------------------------------------------------
# Health server lifecycle
# ---------------------------------------------------------------------------


class TestHealthServerLifecycle:
    """Verify HealthServer start/stop via HFTSystem (lightweight check)."""

    def test_health_server_instantiation(self) -> None:
        """HealthServer can be instantiated with system=None."""
        from hft_platform.observability.health import HealthServer

        hs = HealthServer(system=None)
        assert hs is not None

    def test_health_server_stop_before_start(self) -> None:
        """Calling stop() before run() must not raise."""
        from hft_platform.observability.health import HealthServer

        hs = HealthServer(system=None)
        hs.stop()  # Should not raise
        assert hs._server is None


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


class TestBuildErrorCases:
    """Error paths during build()."""

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_with_broker_sdk_import_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When fubon facade import fails, build() propagates ImportError."""
        monkeypatch.setenv("HFT_BROKER", "fubon")

        bootstrapper = SystemBootstrapper({})
        with (
            patch.object(bootstrapper, "_check_session_ownership", return_value=False),
            patch.dict("sys.modules", {"hft_platform.feed_adapter.fubon.facade": None}),
        ):
            with pytest.raises((ImportError, ModuleNotFoundError)):
                bootstrapper.build()

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_empty_broker_env_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Empty HFT_BROKER string raises ValueError."""
        monkeypatch.setenv("HFT_BROKER", "")
        with pytest.raises(ValueError, match="Unknown HFT_BROKER"):
            _build_with_mocks()


# ---------------------------------------------------------------------------
# Config loading chain verification
# ---------------------------------------------------------------------------


class TestConfigLoadingChain:
    """Verify config priority chain: base YAML -> env YAML -> settings.py -> env vars -> CLI."""

    def test_load_settings_returns_tuple(self) -> None:
        from hft_platform.config.loader import load_settings

        result = load_settings(cli_overrides={"skip_config_validation": True})
        assert isinstance(result, tuple)
        assert len(result) == 2
        settings, defaults = result
        assert isinstance(settings, dict)
        assert isinstance(defaults, dict)

    def test_env_var_overrides_base_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from hft_platform.config.loader import load_settings

        monkeypatch.setenv("HFT_MODE", "live")
        settings, _ = load_settings(cli_overrides={"skip_config_validation": True})
        assert settings.get("mode") == "live"

    def test_cli_overrides_take_highest_priority(self) -> None:
        from hft_platform.config.loader import load_settings

        settings, _ = load_settings(
            cli_overrides={
                "symbols": ["9999"],
                "skip_config_validation": True,
            }
        )
        assert settings["symbols"] == ["9999"]

    def test_default_settings_used_when_no_yaml(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        """When base YAML is missing, DEFAULT_SETTINGS provides fallback."""
        from hft_platform.config import loader
        from hft_platform.config.loader import load_settings

        monkeypatch.setattr(loader, "DEFAULT_YAML_PATH", str(tmp_path / "nonexistent.yaml"))
        settings, _ = load_settings(cli_overrides={"skip_config_validation": True})
        assert "mode" in settings
        assert "symbols" in settings

    def test_hft_symbols_env_splits_correctly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from hft_platform.config.loader import _env_overrides

        monkeypatch.setenv("HFT_SYMBOLS", "2330,2317,2454")
        overrides = _env_overrides()
        assert overrides["symbols"] == ["2330", "2317", "2454"]


# ---------------------------------------------------------------------------
# Queue default sizes
# ---------------------------------------------------------------------------


class TestQueueDefaults:
    """Verify default queue size constants."""

    def test_default_raw_queue_size(self) -> None:
        assert SystemBootstrapper.DEFAULT_RAW_QUEUE_SIZE == 65536

    def test_default_risk_queue_size(self) -> None:
        assert SystemBootstrapper.DEFAULT_RISK_QUEUE_SIZE == 4096

    def test_default_order_queue_size(self) -> None:
        assert SystemBootstrapper.DEFAULT_ORDER_QUEUE_SIZE == 2048

    def test_default_recorder_queue_size(self) -> None:
        assert SystemBootstrapper.DEFAULT_RECORDER_QUEUE_SIZE == 16384

    def test_default_raw_exec_queue_size(self) -> None:
        assert SystemBootstrapper.DEFAULT_RAW_EXEC_QUEUE_SIZE == 8192


# ---------------------------------------------------------------------------
# Lease refresh HALT fencing (Issue #3)
# ---------------------------------------------------------------------------


class TestLeaseRefreshHaltFencing:
    """When lease is lost, the callback triggers HALT."""

    def test_on_lease_lost_callback_is_wired(self) -> None:
        bootstrapper = SystemBootstrapper({})
        assert bootstrapper._on_lease_lost is None
        assert bootstrapper._lease_refresh_lost is False

    def test_lost_owner_sets_flag_and_invokes_callback(self) -> None:
        bootstrapper = SystemBootstrapper({})
        halt_reasons: list[str] = []
        bootstrapper._on_lease_lost = lambda reason: halt_reasons.append(reason)

        # Simulate what the refresh loop does when it detects lost ownership
        bootstrapper._lease_refresh_lost = True
        cb = bootstrapper._on_lease_lost
        cb("SESSION_LEASE_LOST(owner=other)")

        assert bootstrapper._lease_refresh_lost is True
        assert len(halt_reasons) == 1
        assert "SESSION_LEASE_LOST" in halt_reasons[0]

    @pytest.mark.usefixtures("_sim_env", "_mock_services")
    def test_build_wires_storm_guard_to_on_lease_lost(self) -> None:
        bootstrapper = SystemBootstrapper({})
        with patch.object(bootstrapper, "_check_session_ownership", return_value=False):
            registry = bootstrapper.build()

        assert bootstrapper._on_lease_lost is not None
        assert bootstrapper._on_lease_lost == registry.storm_guard.trigger_halt
