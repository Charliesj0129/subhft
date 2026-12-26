"""WALLoaderService run loops, ClickHouse reconnect circuit breaker and start-up wiring."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder import _loader_wal, replay_contract, wal_scheduler
from hft_platform.recorder import loader as loader_mod
from hft_platform.recorder.loader import WALLoaderService

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def isolated_loader_env(monkeypatch):
    for name in (
        "HFT_CLICKHOUSE_HOST",
        "CLICKHOUSE_HOST",
        "HFT_CLICKHOUSE_PORT",
        "CLICKHOUSE_PORT",
        "HFT_WAL_POLL_INTERVAL_S",
        "HFT_CONNECT_MAX_RETRIES",
        "HFT_WAL_USE_MANIFEST",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def loader(tmp_path) -> WALLoaderService:
    return WALLoaderService(wal_dir=str(tmp_path / "wal"), archive_dir=str(tmp_path / "wal" / "archive"))


class Scheduler:
    def __init__(self, running: bool = True) -> None:
        self.running = running
        self.stopped = 0
        self.started = 0

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1


class Pacer:
    """Stops a loader after a fixed number of poll sleeps and records what it slept."""

    def __init__(self, loader: WALLoaderService, rounds: int) -> None:
        self.loader = loader
        self.rounds = rounds
        self.sleeps: list[float] = []

    def tick(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if len(self.sleeps) >= self.rounds:
            self.loader.running = False


def quiet_startup(loader: WALLoaderService, scheduler: Scheduler | None = None) -> list[str]:
    """Replace start-up wiring and cleanup with recorders so a loop can be driven alone."""
    calls: list[str] = []
    loader._init_run_common = lambda: calls.append("init")
    loader._run_cleanup_sync = lambda: calls.append("cleanup")
    loader._wal_scheduler = scheduler if scheduler is not None else Scheduler(running=False)
    return calls


class TestSyncRunLoop:
    def test_it_creates_the_archive_directory_then_polls_until_stopped(self, loader, monkeypatch):
        calls = quiet_startup(loader)
        pacer = Pacer(loader, rounds=2)
        monkeypatch.setattr(loader_mod.time, "sleep", pacer.tick)
        loader.ch_client = object()
        loader.poll_interval_s = 0.25
        processed: list[int] = []
        loader.process_files = lambda force=False: processed.append(1)

        loader.run()

        assert os.path.isdir(loader.archive_dir)
        assert len(processed) == 2
        assert pacer.sleeps == [0.25, 0.25]
        assert calls == ["init", "cleanup", "cleanup"]

    def test_an_existing_archive_directory_is_left_alone(self, loader, monkeypatch):
        quiet_startup(loader)
        os.makedirs(loader.archive_dir)
        marker = os.path.join(loader.archive_dir, "tick_1.jsonl")
        with open(marker, "w") as handle:
            handle.write("{}")
        monkeypatch.setattr(loader_mod.time, "sleep", Pacer(loader, rounds=1).tick)
        loader.ch_client = object()
        loader.process_files = lambda force=False: None

        loader.run()

        assert os.listdir(loader.archive_dir) == ["tick_1.jsonl"]

    def test_the_scheduler_is_stopped_when_the_loop_exits_running(self, loader, monkeypatch):
        scheduler = Scheduler(running=True)
        quiet_startup(loader, scheduler)
        pacer = Pacer(loader, rounds=1)
        monkeypatch.setattr(loader_mod.time, "sleep", pacer.tick)
        loader.ch_client = object()
        loader.process_files = lambda force=False: None

        loader.run()

        assert scheduler.stopped == 1

    def test_the_scheduler_is_stopped_even_when_a_cleanup_crashes_the_loop(self, loader, monkeypatch):
        scheduler = Scheduler(running=True)
        quiet_startup(loader, scheduler)
        loader.ch_client = object()
        loader.process_files = lambda force=False: None

        def crash() -> None:
            raise KeyboardInterrupt

        loader._run_cleanup_sync = crash
        monkeypatch.setattr(loader_mod.time, "sleep", lambda s: None)

        with pytest.raises(KeyboardInterrupt):
            loader.run()

        assert scheduler.stopped == 1

    def test_a_disconnected_loader_retries_the_connection_before_it_processes_anything(self, loader, monkeypatch):
        quiet_startup(loader)
        monkeypatch.setattr(loader_mod.time, "sleep", lambda s: None)
        attempts: list[int] = []

        def reconnect() -> bool:
            attempts.append(1)
            if len(attempts) == 1:
                return False
            loader.ch_client = object()
            return True

        loader._handle_reconnect_sync = reconnect
        pacer = Pacer(loader, rounds=1)
        monkeypatch.setattr(loader_mod.time, "sleep", pacer.tick)
        processed: list[int] = []
        loader.process_files = lambda force=False: processed.append(1)

        loader.run()

        assert len(attempts) == 2
        assert len(processed) == 1

    @pytest.mark.parametrize(
        ("error", "event", "drops_client"),
        [
            (ConnectionError("refused"), "Connection error during file processing", True),
            (TimeoutError("slow"), "Timeout during file processing", False),
            (OSError(28, "no space"), "OS error during file processing", False),
            (ValueError("bad row"), "Unexpected error processing files", False),
        ],
    )
    def test_a_processing_failure_is_logged_and_the_loop_keeps_polling(
        self, loader, monkeypatch, error, event, drops_client
    ):
        calls = quiet_startup(loader)
        pacer = Pacer(loader, rounds=1)
        monkeypatch.setattr(loader_mod.time, "sleep", pacer.tick)
        client = object()
        loader.ch_client = client

        def failing(force: bool = False) -> None:
            raise error

        loader.process_files = failing

        with capture_logs() as logs:
            loader.run()

        failed = [entry for entry in logs if entry["event"] == event]
        assert len(failed) == 1
        assert failed[0]["error"] == str(error)
        assert (loader.ch_client is None) == drops_client
        assert calls == ["init", "cleanup"]
        assert len(pacer.sleeps) == 1

    def test_an_os_error_reports_its_errno(self, loader, monkeypatch):
        quiet_startup(loader)
        monkeypatch.setattr(loader_mod.time, "sleep", Pacer(loader, rounds=1).tick)
        loader.ch_client = object()

        def failing(force: bool = False) -> None:
            raise OSError(28, "no space")

        loader.process_files = failing

        with capture_logs() as logs:
            loader.run()

        assert [entry["errno"] for entry in logs if entry["event"] == "OS error during file processing"] == [28]

    def test_an_unexpected_error_reports_its_type(self, loader, monkeypatch):
        quiet_startup(loader)
        monkeypatch.setattr(loader_mod.time, "sleep", Pacer(loader, rounds=1).tick)
        loader.ch_client = object()

        def failing(force: bool = False) -> None:
            raise KeyError("table")

        loader.process_files = failing

        with capture_logs() as logs:
            loader.run()

        failed = [entry for entry in logs if entry["event"] == "Unexpected error processing files"]
        assert [entry["error_type"] for entry in failed] == ["KeyError"]


class TestAsyncRunLoop:
    def drive(self, loader: WALLoaderService, rounds: int) -> list[float]:
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def pace(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= rounds:
                loader.running = False
            await real_sleep(0)

        loader_mod.asyncio.sleep = pace
        try:
            asyncio.run(loader.run_async())
        finally:
            loader_mod.asyncio.sleep = real_sleep
        return sleeps

    def test_it_polls_cleans_and_stops_the_scheduler(self, loader):
        scheduler = Scheduler(running=True)
        quiet_startup(loader, scheduler)
        loader.ch_client = object()
        loader.poll_interval_s = 0.5
        order: list[str] = []
        loader.process_files = lambda force=False: order.append("process")
        loader._cleanup_old_dlq_files = lambda: order.append("dlq")
        loader._cleanup_old_corrupt_files = lambda: order.append("corrupt")
        loader._cleanup_old_archive_files = lambda: order.append("archive")
        loader._check_wal_accumulation = lambda: order.append("accumulation")

        sleeps = self.drive(loader, rounds=1)

        assert os.path.isdir(loader.archive_dir)
        assert order == ["process", "dlq", "corrupt", "archive", "accumulation"]
        assert sleeps == [0.5]
        assert scheduler.stopped == 1

    def test_an_existing_archive_directory_is_left_alone(self, loader):
        quiet_startup(loader)
        os.makedirs(loader.archive_dir)
        marker = os.path.join(loader.archive_dir, "tick_1.jsonl")
        with open(marker, "w") as handle:
            handle.write("{}")
        loader.ch_client = object()
        loader.process_files = lambda force=False: None
        loader._cleanup_old_dlq_files = lambda: None
        loader._cleanup_old_corrupt_files = lambda: None
        loader._cleanup_old_archive_files = lambda: None
        loader._check_wal_accumulation = lambda: None

        self.drive(loader, rounds=1)

        assert os.listdir(loader.archive_dir) == ["tick_1.jsonl"]

    def test_a_disconnected_loader_reconnects_before_processing(self, loader):
        quiet_startup(loader)
        attempts: list[int] = []

        async def reconnect() -> bool:
            attempts.append(1)
            if len(attempts) == 1:
                return False
            loader.ch_client = object()
            return True

        loader._handle_reconnect_async = reconnect
        processed: list[int] = []
        loader.process_files = lambda force=False: processed.append(1)
        loader._cleanup_old_dlq_files = lambda: None
        loader._cleanup_old_corrupt_files = lambda: None
        loader._cleanup_old_archive_files = lambda: None
        loader._check_wal_accumulation = lambda: None

        self.drive(loader, rounds=1)

        assert len(attempts) == 2
        assert len(processed) == 1

    @pytest.mark.parametrize(
        ("error", "event", "drops_client"),
        [
            (ConnectionError("refused"), "Connection error during file processing", True),
            (TimeoutError("slow"), "Timeout during file processing", False),
            (OSError(5, "io"), "OS error during file processing", False),
            (RuntimeError("boom"), "Unexpected error processing files", False),
        ],
    )
    def test_a_processing_failure_is_logged_and_the_loop_keeps_polling(self, loader, error, event, drops_client):
        quiet_startup(loader)
        loader.ch_client = object()

        def failing(force: bool = False) -> None:
            raise error

        loader.process_files = failing
        loader._cleanup_old_dlq_files = lambda: None
        loader._cleanup_old_corrupt_files = lambda: None
        loader._cleanup_old_archive_files = lambda: None
        loader._check_wal_accumulation = lambda: None

        with capture_logs() as logs:
            self.drive(loader, rounds=1)

        failed = [entry for entry in logs if entry["event"] == event]
        assert len(failed) == 1
        assert failed[0]["error"] == str(error)
        assert (loader.ch_client is None) == drops_client

    def test_cleanup_and_accumulation_failures_are_logged_not_fatal(self, loader):
        quiet_startup(loader)
        loader.ch_client = object()
        loader.process_files = lambda force=False: None

        def failing() -> None:
            raise OSError("disk gone")

        loader._cleanup_old_dlq_files = failing
        loader._check_wal_accumulation = failing

        with capture_logs() as logs:
            self.drive(loader, rounds=1)

        assert [entry["event"] for entry in logs if entry["log_level"] == "warning"] == [
            "Cleanup task failed",
            "WAL accumulation check failed",
        ]


class TestReconnect:
    def test_an_open_circuit_sleeps_out_the_wait_without_connecting(self, loader, monkeypatch):
        monkeypatch.setattr(loader_mod.timebase, "now_s", lambda: NOW)
        slept: list[float] = []
        monkeypatch.setattr(loader_mod.time, "sleep", slept.append)
        loader._circuit_open_until = NOW + 20.0
        loader.connect = lambda: pytest.fail("must not connect while the circuit is open")

        assert loader._handle_reconnect_sync() is False
        assert slept == [20.0]

    def test_an_open_circuit_wait_is_capped_at_one_minute(self, loader, monkeypatch):
        monkeypatch.setattr(loader_mod.timebase, "now_s", lambda: NOW)
        slept: list[float] = []
        monkeypatch.setattr(loader_mod.time, "sleep", slept.append)
        loader._circuit_open_until = NOW + 900.0

        assert loader._handle_reconnect_sync() is False
        assert slept == [60.0]

    def test_a_successful_connect_resets_the_breaker(self, loader):
        loader._connect_failures = 4
        loader._circuit_open_until = 0.0

        def connect() -> None:
            loader.ch_client = object()

        loader.connect = connect

        assert loader._handle_reconnect_sync() is True
        assert loader._connect_failures == 0
        assert loader._circuit_open_until == 0.0

    def test_a_failed_connect_backs_off_before_the_breaker_trips(self, loader, monkeypatch):
        slept: list[float] = []
        monkeypatch.setattr(loader_mod.time, "sleep", slept.append)
        loader._compute_connect_backoff = lambda attempt: 2.0 * attempt
        loader._connect_failures = 2
        loader.connect = lambda: None

        with capture_logs() as logs:
            assert loader._handle_reconnect_sync() is False

        assert loader._connect_failures == 3
        assert slept == [6.0]
        assert loader._circuit_open_until == 0.0
        retried = [entry for entry in logs if entry["event"].startswith("ClickHouse connection failed, retrying")]
        assert [(entry["attempt"], entry["delay_s"]) for entry in retried] == [(3, 6.0)]

    def test_repeated_failures_open_the_breaker_instead_of_sleeping(self, loader, monkeypatch):
        monkeypatch.setattr(loader_mod.timebase, "now_s", lambda: NOW)
        slept: list[float] = []
        monkeypatch.setattr(loader_mod.time, "sleep", slept.append)
        attempts: list[int] = []
        loader._compute_connect_backoff = lambda attempt: attempts.append(attempt) or 90.0
        loader._connect_max_retries = 3
        loader._connect_failures = 2
        loader.connect = lambda: None

        with capture_logs() as logs:
            assert loader._handle_reconnect_sync() is False

        assert attempts == [0]
        assert loader._circuit_open_until == NOW + 90.0
        assert slept == []
        opened = [entry for entry in logs if entry["event"].endswith("circuit breaker opened")]
        assert [(entry["failures"], entry["backoff_s"]) for entry in opened] == [(3, 90.0)]

    def test_async_open_circuit_awaits_the_wait_without_connecting(self, loader, monkeypatch):
        monkeypatch.setattr(loader_mod.timebase, "now_s", lambda: NOW)
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(loader_mod.asyncio, "sleep", fake_sleep)
        loader._circuit_open_until = NOW + 5.0
        loader.connect = lambda: pytest.fail("must not connect while the circuit is open")

        assert asyncio.run(loader._handle_reconnect_async()) is False
        assert slept == [5.0]

    def test_async_successful_connect_resets_the_breaker(self, loader):
        loader._connect_failures = 7
        loader._circuit_open_until = 0.0

        def connect() -> None:
            loader.ch_client = object()

        loader.connect = connect

        assert asyncio.run(loader._handle_reconnect_async()) is True
        assert loader._connect_failures == 0

    def test_async_failed_connect_backs_off_before_the_breaker_trips(self, loader, monkeypatch):
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(loader_mod.asyncio, "sleep", fake_sleep)
        loader._compute_connect_backoff = lambda attempt: 3.0 * attempt
        loader._connect_failures = 0
        loader.connect = lambda: None

        assert asyncio.run(loader._handle_reconnect_async()) is False
        assert slept == [3.0]
        assert loader._connect_failures == 1

    def test_async_repeated_failures_open_the_breaker(self, loader, monkeypatch):
        monkeypatch.setattr(loader_mod.timebase, "now_s", lambda: NOW)
        loader._compute_connect_backoff = lambda attempt: 40.0
        loader._connect_max_retries = 1
        loader._connect_failures = 0
        loader.connect = lambda: None

        assert asyncio.run(loader._handle_reconnect_async()) is False
        assert loader._circuit_open_until == NOW + 40.0
        assert loader._connect_failures == 1

    def test_the_real_backoff_grows_with_failures_and_is_capped(self, loader):
        loader._connect_base_delay_s = 5.0
        loader._connect_max_backoff_s = 40.0

        first = loader._compute_connect_backoff(1)
        capped = loader._compute_connect_backoff(10)

        assert 7.5 <= first <= 12.5
        assert 30.0 <= capped <= 50.0


class TestStartupWiring:
    def test_metrics_registry_failure_leaves_the_loader_running_without_metrics(self, loader, monkeypatch):
        def broken() -> None:
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))
        monkeypatch.setattr(replay_contract, "validate_replay_preconditions", lambda svc: [])

        with capture_logs() as logs:
            loader._init_run_common()

        assert loader.metrics is None
        assert [entry["error"] for entry in logs if entry["event"] == "Failed to initialize metrics"] == [
            "registry unavailable"
        ]

    def test_the_manifest_is_loaded_and_stale_claims_recovered(self, loader, monkeypatch):
        registry = object()
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: registry))
        monkeypatch.setattr(replay_contract, "validate_replay_preconditions", lambda svc: [])
        seen: list[str] = []
        loader._load_manifest = lambda: seen.append("manifest")
        loader._claim_registry = SimpleNamespace(recover_stale_claims=lambda: seen.append("claims"))

        loader._init_run_common()

        assert loader.metrics is registry
        assert seen == ["manifest", "claims"]

    def test_a_disabled_manifest_is_not_loaded(self, loader, monkeypatch):
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: object()))
        monkeypatch.setattr(replay_contract, "validate_replay_preconditions", lambda svc: [])
        loader._manifest_enabled = False
        loader._load_manifest = lambda: pytest.fail("manifest disabled")
        loader._claim_registry = SimpleNamespace(recover_stale_claims=lambda: None)

        loader._init_run_common()

        assert loader.metrics is not None

    def test_stale_claim_recovery_failure_is_logged_not_fatal(self, loader, monkeypatch):
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: object()))
        monkeypatch.setattr(replay_contract, "validate_replay_preconditions", lambda svc: [])
        loader._manifest_enabled = False

        def broken() -> None:
            raise OSError("claim dir unreadable")

        loader._claim_registry = SimpleNamespace(recover_stale_claims=broken)

        with capture_logs() as logs:
            loader._init_run_common()

        assert [entry["error"] for entry in logs if entry["event"] == "Stale claim recovery failed"] == [
            "claim dir unreadable"
        ]

    def test_each_replay_contract_violation_is_warned_about(self, loader, monkeypatch):
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: object()))
        monkeypatch.setattr(replay_contract, "validate_replay_preconditions", lambda svc: ["no dedup", "no order"])
        loader._manifest_enabled = False
        loader._claim_registry = SimpleNamespace(recover_stale_claims=lambda: None)

        with capture_logs() as logs:
            loader._init_run_common()

        assert [entry["violation"] for entry in logs if entry["event"] == "ReplayContract violation"] == [
            "no dedup",
            "no order",
        ]

    def test_the_scheduler_is_created_and_started_once(self, loader, monkeypatch):
        built: list[Scheduler] = []

        class FakeScheduler(Scheduler):
            def __init__(self, svc: Any) -> None:
                super().__init__()
                self.svc = svc
                built.append(self)

        monkeypatch.setattr(wal_scheduler, "WALScheduler", FakeScheduler)

        loader._ensure_scheduler()
        loader._ensure_scheduler()

        assert len(built) == 1
        assert built[0].svc is loader
        assert built[0].started == 1

    def test_a_scheduler_that_fails_to_start_is_logged_not_fatal(self, loader, monkeypatch):
        class Broken:
            def __init__(self, svc: Any) -> None:
                raise RuntimeError("thread limit")

        monkeypatch.setattr(wal_scheduler, "WALScheduler", Broken)

        with capture_logs() as logs:
            loader._ensure_scheduler()

        assert loader._wal_scheduler is None
        assert [entry["error"] for entry in logs if entry["event"] == "Failed to start WAL scheduler"] == [
            "thread limit"
        ]

    def test_the_sync_cleanup_runs_every_sweep_and_survives_failures(self, loader):
        order: list[str] = []

        def failing() -> None:
            order.append("dlq")
            raise OSError("boom")

        loader._cleanup_old_dlq_files = failing
        loader._cleanup_old_corrupt_files = lambda: order.append("corrupt")
        loader._cleanup_old_archive_files = lambda: order.append("archive")

        def accumulation() -> None:
            order.append("accumulation")
            raise RuntimeError("metrics down")

        loader._check_wal_accumulation = accumulation

        with capture_logs() as logs:
            loader._run_cleanup_sync()

        assert order == ["dlq", "accumulation"]
        assert [entry["event"] for entry in logs if entry["log_level"] == "warning"] == [
            "Cleanup task failed",
            "WAL accumulation check failed",
        ]

    def test_the_sync_cleanup_visits_every_sweep_when_none_fail(self, loader):
        order: list[str] = []
        loader._cleanup_old_dlq_files = lambda: order.append("dlq")
        loader._cleanup_old_corrupt_files = lambda: order.append("corrupt")
        loader._cleanup_old_archive_files = lambda: order.append("archive")
        loader._check_wal_accumulation = lambda: order.append("accumulation")

        with capture_logs() as logs:
            loader._run_cleanup_sync()

        assert order == ["dlq", "corrupt", "archive", "accumulation"]
        assert logs == []

    def test_the_inner_single_file_delegate_forwards_its_arguments(self, loader, monkeypatch):
        seen: list[tuple[Any, ...]] = []

        def inner(svc: Any, fpath: str, fname: str, force: bool) -> bool:
            seen.append((svc, fpath, fname, force))
            return True

        monkeypatch.setattr(_loader_wal, "_process_single_file_inner", inner)

        assert loader._process_single_file_inner("/w/a.jsonl", "a.jsonl", True) is True
        assert seen == [(loader, "/w/a.jsonl", "a.jsonl", True)]
