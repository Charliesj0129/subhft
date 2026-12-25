"""Engine side of the stall watcher: a heartbeat in shared memory and the process that reads it.

A thread of the engine cannot see a call that holds the GIL until the call ends,
because it cannot run either. ``stall_watcher_process`` runs outside the
interpreter and can. ``HFT_FAULT_WATCHER_ENABLED=1`` turns it on; the default is
off. It only observes, and its absence or death changes nothing in the engine.
"""

from __future__ import annotations

import mmap
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from structlog import get_logger

from hft_platform.observability.stall_watcher_process import BEAT, READY, REPORTED_AT, STALLS, WORDS

logger = get_logger("observability.stall_watcher")

SCRIPT = Path(__file__).with_name("stall_watcher_process.py")
STOP_TIMEOUT_S = 1.0
SHARED_MEMORY = "/dev/shm"  # nosec B108


class StallWatcher:
    """Start the watcher process, feed it heartbeats and disarm it before an intended stop."""

    def __init__(self, stall_s: float, evidence_dir: str | os.PathLike[str] | None, max_bytes: int) -> None:
        self._stall_ns = int(stall_s * 1e9)
        self._evidence_dir = "" if evidence_dir is None else os.path.abspath(evidence_dir)
        self._max_bytes = max_bytes
        self._process: subprocess.Popen[bytes] | None = None
        self._shared: mmap.mmap | None = None
        self._words: memoryview | None = None
        self._loss_logged = False

    def start(self) -> None:
        """Start the process disarmed; the first ``beat`` arms it."""
        if self._process is not None:
            return
        with tempfile.TemporaryFile(dir=SHARED_MEMORY if os.access(SHARED_MEMORY, os.W_OK) else None) as backing:
            descriptor = backing.fileno()
            os.ftruncate(descriptor, WORDS * 8)
            self._shared = mmap.mmap(descriptor, WORDS * 8)
            self._words = memoryview(self._shared).cast("q")
            settings = (descriptor, os.getpid(), self._stall_ns, self._max_bytes, self._evidence_dir)
            self._process = subprocess.Popen(  # nosec B603
                [sys.executable, "-I", "-S", str(SCRIPT), *map(str, settings)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                pass_fds=(descriptor,),
            )
        logger.info("stall_watcher_started", pid=self._process.pid, stall_ms=self._stall_ns / 1e6)

    def beat(self) -> None:
        """Say that Python threads run. One aligned 8-byte store."""
        if self._words is not None:
            self._words[BEAT] = time.monotonic_ns()

    def check(self) -> bool:
        """Whether the process still runs; its loss is logged once."""
        alive = self._process is not None and self._process.poll() is None
        if not alive and self._process is not None and not self._loss_logged:
            self._loss_logged = True
            logger.error("stall_watcher_lost", returncode=self._process.returncode)
        return alive

    @property
    def ready(self) -> bool:
        return self._words is not None and self._words[READY] != 0

    @property
    def stalls(self) -> int:
        return self._words[STALLS] if self._words is not None else 0

    @property
    def reported_at_ns(self) -> int:
        """CLOCK_MONOTONIC_RAW time at which the newest stall had been written out."""
        return self._words[REPORTED_AT] if self._words is not None else 0

    def stop(self) -> None:
        if self._words is not None:
            self._words[BEAT] = 0
        process, self._process = self._process, None
        if process is not None:
            process.terminate()
            try:
                process.wait(STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._words is not None and self._shared is not None:
            self._words.release()
            self._words = None
            self._shared.close()
            self._shared = None
