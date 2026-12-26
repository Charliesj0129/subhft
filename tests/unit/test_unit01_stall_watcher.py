"""The watcher process must see a held GIL while it is held, and must never matter to the engine."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hft_platform.observability import fault_detector, stall_watcher_process
from hft_platform.observability.fault_detector import CriticalFaultDetector, stall_watcher_from_env
from hft_platform.observability.stall_watcher import StallWatcher

pytestmark = pytest.mark.timeout(150)

STALL_S = 0.3
HOLD_S = 1.2


def _raw_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def _hold_gil(seconds: float) -> None:
    ctypes.PyDLL(None).usleep(int(seconds * 1e6))


def _records(directory: Path) -> list[dict]:
    return [json.loads(line) for path in directory.glob("*.jsonl") for line in path.read_text().splitlines()]


def _wait(condition, seconds: float = 60.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    return bool(condition())


@pytest.fixture
def watcher(tmp_path):
    instance = StallWatcher(STALL_S, tmp_path / "evidence", 1_000_000)
    instance.start()
    assert _wait(lambda: instance.ready)
    yield instance
    instance.stop()


def test_held_gil_is_reported_before_it_is_released(watcher, tmp_path):
    watcher.beat()
    started = _raw_ns()
    _hold_gil(HOLD_S)
    released = _raw_ns()
    assert watcher.stalls == 1
    assert started < watcher.reported_at_ns < released
    (record,) = _records(tmp_path / "evidence")
    assert record["fault"] == "event_loop_stall"
    assert record["subject"] == "python_threads_stopped"
    assert record["pid"] == os.getpid() != record["watcher_pid"]
    assert STALL_S * 1000 <= record["bound_ms"] < HOLD_S * 1000


def test_one_stall_is_one_report_and_the_next_stall_is_another(watcher):
    for expected in (1, 2):
        watcher.beat()
        assert _wait(lambda expected=expected: watcher.stalls == expected)
        time.sleep(STALL_S)
        assert watcher.stalls == expected


def test_disarmed_watcher_reports_nothing(watcher, tmp_path):
    time.sleep(2 * STALL_S)
    assert watcher.stalls == 0
    assert _records(tmp_path / "evidence") == []


def test_storage_failure_does_not_stop_the_watcher(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    instance = StallWatcher(0.05, blocker / "evidence", 1_000_000)
    instance.start()
    try:
        assert _wait(lambda: instance.ready)
        for expected in (1, 2):
            instance.beat()
            assert _wait(lambda expected=expected: instance.stalls == expected)
    finally:
        instance.stop()


def test_lost_watcher_is_noticed_and_beats_stay_harmless(watcher):
    assert watcher.check()
    os.kill(watcher._process.pid, signal.SIGKILL)
    assert _wait(lambda: not watcher.check())
    watcher.beat()
    watcher.stop()
    watcher.beat()
    assert not watcher.check()


def _has_ended(pid: int) -> bool:
    """A process that ends between the open and the read of its stat file raises instead of vanishing."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


def test_a_process_that_ends_while_its_state_is_read_has_ended(monkeypatch):
    def gone(_self):
        raise ProcessLookupError(3, "No such process")

    assert not _has_ended(os.getpid())
    monkeypatch.setattr(Path, "read_text", gone)
    assert _has_ended(os.getpid())


def test_watcher_reports_an_engine_that_died_and_then_exits(tmp_path):
    evidence = tmp_path / "evidence"
    program = (
        "import os, sys, time\n"
        "from hft_platform.observability.stall_watcher import StallWatcher\n"
        "w = StallWatcher(5.0, sys.argv[1], 1_000_000)\n"
        "w.start()\n"
        "while not w.ready: time.sleep(0.01)\n"
        "w.beat()\n"
        "print(w._process.pid, flush=True)\n"
        "os._exit(9)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program, str(evidence)], stdout=subprocess.PIPE, text=True, timeout=120, check=False
    )
    pid = int(done.stdout.split()[-1])
    assert _wait(lambda: _has_ended(pid))
    assert [record["subject"] for record in _records(evidence)] == ["engine_process_gone"]


def test_time_the_watcher_itself_was_stopped_does_not_count(monkeypatch):
    """A suspended host stops both processes; the first look afterwards must not call that a stall."""
    now = [1_000_000_000]
    words = [now[0], 0, 0, 0]
    steps = iter([5_000_000, 60_000_000_000, 5_000_000, None])
    reports = []

    def sleep(_seconds):
        step = next(steps)
        if step is None:
            raise StopIteration
        now[0] += step

    monkeypatch.setattr(stall_watcher_process.time, "sleep", sleep)
    monkeypatch.setattr(stall_watcher_process.time, "monotonic_ns", lambda: now[0])
    monkeypatch.setattr(stall_watcher_process, "report", lambda *args: reports.append(args))
    with pytest.raises(StopIteration):
        stall_watcher_process.watch(words, os.getppid(), 100_000_000, "", 1)
    assert reports == []


def test_watcher_is_off_by_default_and_follows_the_detector_settings(monkeypatch, tmp_path):
    monkeypatch.delenv("HFT_FAULT_WATCHER_ENABLED", raising=False)
    assert stall_watcher_from_env(0.05) is None
    monkeypatch.setenv("HFT_FAULT_WATCHER_ENABLED", "1")
    monkeypatch.setenv("HFT_FAULT_EVIDENCE_DIR", str(tmp_path))
    built = stall_watcher_from_env(0.05)
    assert built._evidence_dir == str(tmp_path)
    assert built._stall_ns == 50_000_000
    monkeypatch.setenv("HFT_FAULT_EVIDENCE_DIR", "off")
    assert stall_watcher_from_env(0.05)._evidence_dir == ""


def test_detector_runs_without_a_watcher_that_cannot_start(monkeypatch):
    broken = StallWatcher(0.05, None, 1)
    monkeypatch.setattr(broken, "start", lambda: (_ for _ in ()).throw(OSError("no process")))
    detector = CriticalFaultDetector({"stormguard_halt": lambda: {}}, watcher=broken)
    detector.start()
    try:
        assert detector.watcher is None
        assert _wait(lambda: detector._thread.is_alive())
    finally:
        detector.stop()


def test_detector_feeds_the_watcher_and_an_intended_stop_is_no_stall(tmp_path):
    watcher = StallWatcher(STALL_S, tmp_path / "evidence", 1_000_000)
    detector = CriticalFaultDetector({"stormguard_halt": lambda: {}}, watcher=watcher)
    detector.start()
    try:
        assert _wait(lambda: watcher.ready)
        _hold_gil(HOLD_S)
        assert watcher.stalls == 1
    finally:
        pid = watcher._process.pid
        detector.stop()
    assert not Path(f"/proc/{pid}").exists()
    assert len(_records(tmp_path / "evidence")) == 1
    assert fault_detector.WATCHER_CHECK_EVERY > 0
