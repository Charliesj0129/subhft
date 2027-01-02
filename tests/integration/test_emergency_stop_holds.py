"""An emergency stop holds across a restart, and only an explicit release opens it.

Each "boot" below is a new ``HFTSystem`` with a new StormGuard and OrderAdapter that runs the
real ``run()`` boot sequence; only the persisted state carries over. The broker and the other
services are fakes, so nothing is contacted. A "new order" is offered to
``OrderAdapter.execute_with_outcome``, the last gate before the broker queue. The pending-order ledger is off:
it could only refuse more, and a refusal here must come from the stop.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from hft_platform.bot import handlers
from hft_platform.cli._risk import cmd_risk_halt, cmd_risk_resume
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.core import timebase
from hft_platform.ops.evidence import reset_shared_autonomy_evidence_writer
from hft_platform.ops.platform_degrade import reset_shared_platform_degrade_controller
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk import kill_switch
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.bootstrap import SystemBootstrapper
from hft_platform.services.system import HFTSystem

SYMBOL = "TMFI6"


class _Service:
    """A supervised service that idles until the boot is torn down."""

    running = True

    async def run(self) -> None:
        await asyncio.Event().wait()

    def stop(self) -> None:
        self.running = False


def _adapter(tmp_path) -> OrderAdapter:
    config = tmp_path / "order_adapter.yaml"
    config.write_text(
        "rate_limits:\n  shioaji_soft_cap: 1000\n  shioaji_hard_cap: 2000\n  window_seconds: 10\n"
        "circuit_breaker:\n  threshold: 5\n  timeout_seconds: 60\n"
    )
    client = MagicMock(spec=["place_order", "cancel_order", "update_order", "get_exchange"])
    client.get_exchange.return_value = "TAIFEX"
    return OrderAdapter(config_path=str(config), order_queue=asyncio.Queue(), broker_client=client)


def _registry(tmp_path) -> MagicMock:
    registry = MagicMock()
    for name in ("raw_queue", "raw_exec_queue", "risk_queue", "order_queue", "recorder_queue"):
        setattr(registry, name, asyncio.Queue())
    for name in (
        "md_service",
        "exec_service",
        "risk_engine",
        "recon_service",
        "strategy_runner",
        "recorder",
        "execution_gateway",
    ):
        setattr(registry, name, MagicMock(run=_Service().run, running=True, spec_set=None))
    registry.risk_engine.config = {}
    registry.risk_engine.validators = []
    registry.strategy_runner._rejection_queue = None
    registry.position_store = MagicMock(positions={})
    registry.position_store.snapshot_open_positions.return_value = {}
    registry.storm_guard = StormGuard()
    registry.order_adapter = _adapter(tmp_path)
    registry.order_client = MagicMock()
    registry.order_client.login.return_value = True
    registry.deferred_tasks = []
    for name in (
        "platform_degrade_controller",
        "platform_degrade_inputs",
        "evidence_writer",
        "gateway_service",
        "intent_channel",
        "checkpoint_writer",
        "startup_verifier",
        "startup_fill_reconciler",
        "session_governor",
        "autonomy_monitor",
        "daily_report_service",
        "position_stuck_monitor",
        "order_session_warmup",
    ):
        setattr(registry, name, None)
    return registry


@asynccontextmanager
async def _boot(tmp_path):
    """One engine process: build, run the boot sequence, and tear down."""
    bootstrapper = MagicMock()
    bootstrapper.build.return_value = _registry(tmp_path)
    bootstrapper.hotpath_assembly = None
    reset_shared_platform_degrade_controller()
    reset_shared_autonomy_evidence_writer()
    with patch("hft_platform.services.system.SystemBootstrapper", return_value=bootstrapper):
        system = HFTSystem({})
    system.health_server = _Service()
    reached_supervisor = asyncio.Event()

    async def _supervise() -> None:
        reached_supervisor.set()
        await asyncio.Event().wait()

    system._supervise = _supervise
    task = asyncio.create_task(system.run())
    try:
        waiter = asyncio.create_task(reached_supervisor.wait())
        await asyncio.wait({task, waiter}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            task.result()
        assert reached_supervisor.is_set(), "boot never reached the supervisor"
        yield system
    finally:
        system.running = False
        leftovers = [task, *system.tasks.values()]
        for pending in leftovers:
            pending.cancel()
        await asyncio.gather(*leftovers, return_exceptions=True)


async def _offer(system, intent_type=IntentType.NEW, side=Side.BUY, strategy_id="R47_MAKER_TMF") -> bool:
    """Offer one order to the dispatch gate; True when it reached the broker queue."""
    now = timebase.now_ns()
    intent = OrderIntent(
        intent_id=now,
        strategy_id=strategy_id,
        symbol=SYMBOL,
        intent_type=intent_type,
        side=side,
        price=200_000_000,
        qty=1,
        tif=TIF.LIMIT,
        timestamp_ns=now,
    )
    command = OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=now + 60_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=now,
    )
    return await system.order_adapter.execute_with_outcome(command) is True


async def _new_order_accepted(tmp_path) -> bool:
    async with _boot(tmp_path) as system:
        return await _offer(system)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Every persisted file under tmp_path, and no inherited platform setting."""
    for name in list(os.environ):
        if name.startswith("HFT_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_STARTUP_RECON_ENABLED", "0")
    monkeypatch.setenv("HFT_CHECKPOINT_ENABLED", "0")
    monkeypatch.setenv("HFT_PNL_EXPORTER_ENABLED", "0")
    monkeypatch.setenv("HFT_PLATFORM_AUTO_RECOVERY_ENABLED", "0")
    monkeypatch.setenv("HFT_AUTO_RECOVERY_ENABLED", "0")
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "order_id_map.jsonl"))
    yield
    reset_shared_platform_degrade_controller()
    reset_shared_autonomy_evidence_writer()


def _latch():
    return kill_switch.Path(kill_switch.DEFAULT_PATH)


async def _telegram_stop(monkeypatch) -> None:
    owner = "1001"
    monkeypatch.setenv("HFT_TELEGRAM_CHAT_ID", owner)
    update = MagicMock()
    update.effective_chat.id = int(owner)
    update.message.reply_text = AsyncMock()
    with patch("hft_platform.bot.app._get_owner_chat_id", return_value=int(owner)):
        await handlers.cmd_stop(update, SimpleNamespace(args=["drill"]))


def _cli_stop() -> None:
    cmd_risk_halt(SimpleNamespace(reason="drill"))


def _cli_release(token: str, reason: str) -> None:
    cmd_risk_resume(SimpleNamespace(token=token, reason=reason))


@pytest.mark.asyncio
async def test_a_boot_without_a_stop_accepts_a_new_order(tmp_path):
    assert await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["cli", "telegram"])
async def test_stop_holds_across_restarts_until_the_token_release(tmp_path, monkeypatch, entry_point):
    async with _boot(tmp_path) as system:
        assert await _offer(system)
        if entry_point == "cli":
            _cli_stop()
        else:
            await _telegram_stop(monkeypatch)
    token = kill_switch.current_token()

    for _ in range(2):
        async with _boot(tmp_path) as system:
            assert system.storm_guard.state == StormGuardState.HALT
            assert system.storm_guard.kill_switch_hold
            assert not await _offer(system)

    for wrong_token, reason in (("000000000000", "checked"), (token, "  ")):
        with pytest.raises(SystemExit):
            _cli_release(wrong_token, reason)
    assert not await _new_order_accepted(tmp_path)

    _cli_release(token, "owner checked the book")

    assert await _new_order_accepted(tmp_path)
    audit = _latch().with_name(kill_switch.AUDIT_FILE).read_text()
    assert "owner checked the book" in audit


@pytest.mark.asyncio
async def test_halt_still_passes_orders_that_close_what_is_held(tmp_path):
    """The latched stop is not "no order leaves": this is what the procedure warns about."""
    _cli_stop()

    async with _boot(tmp_path) as system:
        held = SimpleNamespace(symbol=SYMBOL, strategy_id="R47_MAKER_TMF", net_qty=2)
        system.order_adapter.position_store = SimpleNamespace(positions={"held": held})
        system.storm_guard.set_position_provider(lambda symbol, strategy_id: held.net_qty)

        assert not await _offer(system, side=Side.BUY)
        assert await _offer(system, side=Side.SELL)
        assert await _offer(system, intent_type=IntentType.FORCE_FLAT, side=Side.SELL)


@pytest.mark.asyncio
async def test_a_strategy_named_as_exempt_does_not_trade_through_the_stop(tmp_path, monkeypatch):
    """The setting is retired; a value left in the environment must open nothing."""
    monkeypatch.setenv("HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES", "R47_MAKER_TMF")
    assert await _new_order_accepted(tmp_path)
    _cli_stop()

    assert not await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
async def test_finding_removing_the_latch_file_opens_trading_without_a_release(tmp_path):
    """FINDING: absence is read as "never stopped" (risk/latch_presence.py:latch_present)."""
    _cli_stop()
    assert not await _new_order_accepted(tmp_path)

    _latch().unlink()

    assert await _new_order_accepted(tmp_path)
    assert not _latch().with_name(kill_switch.AUDIT_FILE).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["garbage", "directory", "dangling_symlink", "no_permission"])
async def test_unreadable_latch_keeps_trading_closed_and_cannot_be_released(tmp_path, damage):
    _cli_stop()
    token = kill_switch.current_token()
    latch = _latch()
    if damage == "garbage":
        latch.write_text("{not json")
    elif damage == "no_permission":
        if os.geteuid() == 0:
            pytest.skip("root reads any file")
        latch.chmod(0)
    else:
        latch.unlink()
        if damage == "directory":
            latch.mkdir()
        else:
            latch.symlink_to(tmp_path / "gone")

    assert not await _new_order_accepted(tmp_path)
    for quoted in (token, kill_switch.current_token()):
        with pytest.raises(SystemExit):
            _cli_release(quoted, "checked")
    assert not await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
async def test_disabled_order_mode_refuses_new_orders_on_every_boot(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")

    for _ in range(2):
        async with _boot(tmp_path) as system:
            assert system.order_mode == "disabled"
            assert not {"strat", "risk", "order"} & set(system.tasks)
            system.order_client.login.assert_not_called()
            assert not await _offer(system)
            assert not await _offer(system, intent_type=IntentType.FORCE_FLAT, side=Side.SELL)

    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    assert await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
async def test_finding_an_unset_order_mode_opens_trading(tmp_path, monkeypatch):
    """FINDING: the mode defaults to sim (services/bootstrap.py:resolve_order_mode), which dispatches."""
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")
    assert not await _new_order_accepted(tmp_path)

    monkeypatch.delenv("HFT_ORDER_MODE")

    assert await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
async def test_an_unrecognised_order_mode_refuses_to_boot(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_ORDER_MODE", "disabld")

    with pytest.raises(SystemExit):
        await _new_order_accepted(tmp_path)


@pytest.mark.asyncio
async def test_a_clean_exit_leaves_the_stop_in_place(tmp_path):
    """The boots above end by cancelling; an engine that is told to end runs its own shutdown."""
    async with _boot(tmp_path) as system:
        _cli_stop()
        latched = _latch().read_bytes()
        system.bus = None
        system.tasks["recorder"].cancel()  # its fake has nothing to write and would be waited for
        system.stop()
        await asyncio.wait_for(system._stop_async_task, timeout=30)

    assert _latch().read_bytes() == latched
    assert not await _new_order_accepted(tmp_path)


def test_building_the_services_leaves_the_stop_in_place(monkeypatch):
    """The boots above are given their services; this one builds them, with everything that has a connection faked."""
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
    _cli_stop()
    latched = _latch().read_bytes()
    names = (
        "MarketDataService OrderAdapter ExecutionGateway ExecutionRouter RiskEngine ReconciliationService "
        "StrategyRunner RecorderService SymbolMetadata SymbolMetadataPriceScaleProvider"
    )
    with ExitStack() as fakes:
        fakes.enter_context(patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade"))
        fakes.enter_context(patch("hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool"))
        fakes.enter_context(patch.object(SystemBootstrapper, "_check_session_ownership", return_value=False))
        for name in names.split():
            fake = fakes.enter_context(patch(f"hft_platform.services.bootstrap.{name}"))
            fake.return_value.committed_view = None
        SystemBootstrapper({}).build()

    assert _latch().read_bytes() == latched


def test_the_latch_lies_in_a_folder_the_container_keeps():
    """A file in the container's own layer is gone when the container is made again."""
    compose = yaml.safe_load((Path(__file__).parents[2] / "docker-compose.yml").read_text())
    kept = [PurePosixPath(volume.split(":")[1]) for volume in compose["services"]["hft-engine"]["volumes"]]
    latch = PurePosixPath("/app") / kill_switch.DEFAULT_PATH

    assert any(latch.is_relative_to(folder) for folder in kept)
