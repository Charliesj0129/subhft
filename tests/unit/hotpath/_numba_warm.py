"""Fill numba's on-disk cache once per session, outside coverage and outside every per-test timeout.

A cold build of the kernels takes minutes: about 140 s on an idle core, longer under coverage tracing
and far longer when the host is loaded. If every xdist worker built them in-process, each would repeat
the work and the first test on a worker could be charged for it. Instead one process builds them in a
child interpreter (no tracing, killed at a hard budget) while the others wait on a file lock. Each worker
then loads the cached machine code in-process, which takes a second or two.
"""

from __future__ import annotations

import contextlib
import fcntl
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import numba

from hft_platform.hotpath.ring import ring_claim

ROOT = Path(__file__).resolve().parents[3]

COMPILE_TIMEOUT_S = 1200.0
LOCK_TIMEOUT_S = COMPILE_TIMEOUT_S + 120.0
LOCK_POLL_S = 0.25
ERROR_TAIL_CHARS = 2000
WARM_COMMAND = (
    "from tests import numba_cache_switch; numba_cache_switch.install(); "
    "from tests.unit.hotpath._r47_lockstep import warm_kernels; warm_kernels()"
)


class WarmUpError(RuntimeError):
    pass


def cache_dir() -> Path:
    """Directory numba writes the hot-path kernels to: the shared test cache (tests/numba_cache.py), or NUMBA_CACHE_DIR."""
    return Path(ring_claim.stats.cache_path)


@contextlib.contextmanager
def exclusive(path: Path, timeout_s: float = LOCK_TIMEOUT_S) -> Iterator[None]:
    deadline = time.monotonic() + timeout_s
    with open(path, "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WarmUpError(f"waited {timeout_s:.0f}s for the numba warm-up lock {path}") from None
                time.sleep(LOCK_POLL_S)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def compile_outside_coverage(command: str = WARM_COMMAND, timeout_s: float = COMPILE_TIMEOUT_S) -> None:
    try:
        done = subprocess.run(
            [sys.executable, "-c", command],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WarmUpError(f"numba warm-up exceeded its {timeout_s:.0f}s budget and was killed") from None
    if done.returncode != 0:
        raise WarmUpError(f"numba warm-up exited {done.returncode}: {done.stderr[-ERROR_TAIL_CHARS:]}")


def ensure_compiled(
    session: str,
    directory: Path | None = None,
    command: str = WARM_COMMAND,
    timeout_s: float = COMPILE_TIMEOUT_S,
) -> None:
    """Run the compile child once per session; `session` is the xdist run id, empty without xdist.

    With NUMBA_DISABLE_JIT there is nothing to compile and the dispatchers have no cache, so it does nothing.
    """
    if numba.config.DISABLE_JIT:
        return
    directory = cache_dir() if directory is None else directory
    stamp = directory / "warm.session"
    with exclusive(directory / "warm.lock"):
        if session and stamp.exists() and stamp.read_text() == session:
            return
        compile_outside_coverage(command, timeout_s)
        if session:
            stamp.write_text(session)
