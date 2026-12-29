"""2026-09-04: a startup position-recovery halt returned out of run(), exited clean, and the next boot traded.

Runs the real HFTSystem.run() on a stub system whose broker, recorder, strategies and audit writer are inert. Only the
startup broker recovery is scripted, to return the recorded mismatch as a halt. The checkpoint writer is a spy, since
the store it would persist is outside this process. The observations are whether run() returned before the supervisor
took over, whether the process stayed up to supervise, whether any checkpoint was written after the halt, and whether
whether the process ends in HALT, which is what keeps a boot from trading on the mismatch.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _rig

SRC = _rig.pin_tree()

from hft_platform.risk.storm_guard import StormGuardState
from hft_platform.services.system import HFTSystem


class SpyCheckpointWriter:
    def __init__(self) -> None:
        self.writes = 0

    def write_checkpoint(self) -> None:
        self.writes += 1

    async def run(self) -> None:
        return None


def build_system(inputs, checkpoint_writer, storm_guard, started):
    system = object.__new__(HFTSystem)
    system.storm_guard = storm_guard
    system.checkpoint_writer = checkpoint_writer
    system.registry = SimpleNamespace(account_id="replay", broker_id="BROKER", deferred_tasks=[])
    system.order_mode = inputs["order_mode"]
    system._exec_startup_overflow_lost = False
    system._exec_overflow_evicted = 0
    system._md_record_direct = False
    system._fill_record_direct = False
    system._order_record_direct = False
    system._recovery_halted = False
    system._halt_checkpoint_written = False
    system.running = False
    system.session_governor = None
    system.autonomy_monitor = None
    system.position_stuck_monitor = None
    system.startup_fill_reconciler = None
    system.gateway_service = None
    system.session_hook_manager = mock.MagicMock(name="session_hook_manager", enabled=False)
    system.bus = mock.MagicMock(name="bus", cursor=0)
    system.evidence_writer = mock.MagicMock(name="evidence_writer")
    system.health_server = mock.MagicMock(name="health_server")
    system.order_client = mock.MagicMock(name="order_client")
    system.order_client.login = mock.MagicMock(return_value=True)
    system.recorder = mock.MagicMock(name="recorder")
    system.md_service = mock.MagicMock(name="md_service")
    system.exec_service = mock.MagicMock(name="exec_service")
    system.risk_engine = mock.MagicMock(name="risk_engine")
    system.order_adapter = mock.MagicMock(name="order_adapter")
    system.execution_gateway = mock.MagicMock(name="execution_gateway")
    system.recon_service = mock.MagicMock(name="recon_service")
    system.strategy_runner = mock.MagicMock(name="strategy_runner")
    system.strategy_runner.set_start_cursor = mock.MagicMock()
    system.startup_verifier = mock.MagicMock(name="startup_verifier")
    system.startup_verifier.recover = mock.AsyncMock(
        return_value=SimpleNamespace(
            halted=True,
            source=inputs["source"],
            mismatches=[inputs["mismatch"]],
            positions_loaded=0,
            auto_corrected=0,
        )
    )
    system._start_service = lambda name, coro: started.append(name)
    system._supervise = mock.AsyncMock(name="_supervise")
    system.tasks = {}
    system._loop_watchdog = None
    system._audit_writer = None
    system._deferred_tasks = []
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.reserve_consumer = mock.MagicMock(name="reserve_consumer")
    system.position_store = mock.MagicMock(name="position_store")
    system._bootstrap_torn_down = False
    return system


async def boot(inputs, checkpoint_writer, storm_guard, started):
    system = build_system(inputs, checkpoint_writer, storm_guard, started)
    system.stop_async = lambda: HFTSystem.stop_async(system)
    await HFTSystem.run(system)
    return system


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    latch_dir = Path(tempfile.mkdtemp(prefix="latch-"))
    env = {
        "HFT_KILL_SWITCH_PATH": str(latch_dir / "kill_switch"),
        "HFT_HALT_CAUSE_DIR": str(latch_dir / "halt_causes"),
        "HFT_PENDING_LEDGER": "off",
        "HFT_STARTUP_RECON_ENABLED": "1",
        "HFT_CHECKPOINT_ENABLED": "1",
        "HFT_PNL_EXPORTER_ENABLED": "0",
    }
    from hft_platform.risk.storm_guard import StormGuard

    checkpoint_writer = SpyCheckpointWriter()
    storm_guard = StormGuard()
    started: list[str] = []
    audit = mock.MagicMock(name="audit_writer")
    audit.start = mock.AsyncMock()
    audit.stop = mock.AsyncMock()
    with (
        mock.patch.dict(os.environ, env),
        mock.patch("hft_platform.recorder.audit.get_audit_writer", return_value=audit),
    ):
        system = asyncio.run(boot(inputs, checkpoint_writer, storm_guard, started))
    returned_before_supervision = system._supervise.await_count == 0
    boot_halted = storm_guard.state == StormGuardState.HALT
    chain = _rig.Chain()
    chain.mark("recovery_halt_returned_from_run", returned_before_supervision)
    chain.mark("process_exited_clean_before_supervision", returned_before_supervision)
    chain.mark("final_checkpoint_written_from_empty_store", checkpoint_writer.writes > 0)
    _rig.emit(
        SRC,
        chain,
        {
            "run_returned_before_supervision": returned_before_supervision,
            "boot_halted": boot_halted,
            "checkpoint_written_after_halt": checkpoint_writer.writes > 0,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
