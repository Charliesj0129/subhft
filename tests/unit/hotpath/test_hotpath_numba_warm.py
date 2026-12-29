"""The numba warm-up is bounded, runs once per session, and loads every host-side helper a lockstep test calls."""

from __future__ import annotations

import time
from pathlib import Path

import numba
import pytest

from hft_platform.hotpath import ring
from hft_platform.hotpath.engine import _cmd_head, _cmd_release, _fb_push
from hft_platform.hotpath.kernel import emit_intents
from hft_platform.hotpath.risk import p5_post_approve_code, risk_decide_new
from tests.unit.hotpath import _numba_warm as warm

pytestmark = pytest.mark.timeout(func_only=True)


def test_a_hung_compile_is_killed_at_its_budget() -> None:
    started = time.monotonic()
    with pytest.raises(warm.WarmUpError, match="exceeded its 1s budget"):
        warm.compile_outside_coverage("import time; time.sleep(60)", timeout_s=1.0)
    assert time.monotonic() - started < 30


def test_a_failed_compile_surfaces_the_childs_error() -> None:
    with pytest.raises(warm.WarmUpError, match="exited 3: kaboom"):
        warm.compile_outside_coverage("import sys; sys.stderr.write('kaboom'); sys.exit(3)")


def test_the_compile_runs_once_per_xdist_session_and_again_for_the_next(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    command = f"open({str(runs)!r}, 'a').write('x')"
    warm.ensure_compiled("run-a", tmp_path, command)
    warm.ensure_compiled("run-a", tmp_path, command)
    assert runs.read_text() == "x"
    warm.ensure_compiled("run-b", tmp_path, command)
    assert runs.read_text() == "xx"


def test_without_xdist_every_session_compiles(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    command = f"open({str(runs)!r}, 'a').write('x')"
    warm.ensure_compiled("", tmp_path, command)
    warm.ensure_compiled("", tmp_path, command)
    assert runs.read_text() == "xx"


def test_nothing_is_compiled_when_the_jit_is_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(numba.config, "DISABLE_JIT", 1)
    warm.ensure_compiled("run-a", tmp_path, "import sys; sys.exit(9)")
    assert not (tmp_path / "warm.lock").exists()


def test_a_waiter_gives_up_when_the_lock_holder_never_finishes(tmp_path: Path) -> None:
    lock = tmp_path / "warm.lock"
    with warm.exclusive(lock):
        with pytest.raises(warm.WarmUpError, match="waited 0s"):
            with warm.exclusive(lock, timeout_s=0.3):
                pass


def test_warm_kernels_loads_every_entry_point_a_test_calls_from_python(compiled_kernels: None) -> None:
    for helper in (
        risk_decide_new,
        p5_post_approve_code,
        emit_intents,
        _fb_push,
        _cmd_head,
        _cmd_release,
        ring.ring_claim,
        ring.ring_commit,
    ):
        assert helper.signatures, helper.py_func.__name__
