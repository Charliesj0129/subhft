"""A test that reloads or replaces a platform module must not leave a second copy behind."""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hft_platform.recorder.wal as wal
from hft_platform.feed_adapter.shioaji.session_runtime import SessionRuntime
from hft_platform.risk import fast_gate
from tests.module_isolation import broker_loops_ended, platform_modules_kept, reloads_modules


def test_a_reloaded_module_gets_its_objects_back() -> None:
    buffered, writer = wal.WAL_BUFFERED, wal.WALBatchWriter
    with platform_modules_kept(contents=True):
        importlib.reload(wal)
        wal.left_behind = 1
        assert wal.WAL_BUFFERED is not buffered
    assert (wal.WAL_BUFFERED, wal.WALBatchWriter) == (buffered, writer)
    assert not hasattr(wal, "left_behind")


@pytest.mark.parametrize("import_again", [False, True])
def test_a_removed_module_is_put_back_in_its_package_too(import_again: bool) -> None:
    with platform_modules_kept(contents=False):
        del sys.modules[wal.__name__]
        if import_again:
            assert importlib.import_module(wal.__name__) is not wal
    assert sys.modules[wal.__name__] is wal
    assert sys.modules["hft_platform.recorder"].wal is wal


def test_a_failing_test_is_cleaned_up_as_well() -> None:
    with pytest.raises(RuntimeError), platform_modules_kept(contents=False):
        sys.modules[wal.__name__] = None
        raise RuntimeError("the test failed")
    assert sys.modules[wal.__name__] is wal


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("importlib.reload(module)", True),
        ("from importlib import reload", True),
        ("metadata.reload()", False),
        ("engine.on_config_reload(config)", False),
    ],
)
def test_only_files_that_reload_modules_pay_for_the_copies(tmp_path: Path, source: str, expected: bool) -> None:
    path = tmp_path / "test_x.py"
    path.write_text(source, encoding="utf-8")
    assert reloads_modules(path) is expected


def test_the_kill_switch_of_this_process_is_shared_with_no_other() -> None:
    assert fast_gate.KILL_SWITCH_SHM_NAME.endswith(f"_{os.getpid()}")


def _refreshing_client() -> SimpleNamespace:
    client = SimpleNamespace(
        api=object(),
        logged_in=True,
        _session_refresh_running=False,
        _session_refresh_interval_s=86_400.0,
        _session_refresh_check_interval_s=3_600.0,
        _session_refresh_holiday_aware=False,
        _session_relogin_poll_s=0.01,
        _set_thread_alive_metric=lambda *_: None,
    )
    SessionRuntime(client).start_session_refresh_thread()
    return client


def test_a_broker_loop_left_running_ends_with_its_test(request: pytest.FixtureRequest) -> None:
    assert "_end_broker_loops" in request.fixturenames
    earlier = _refreshing_client()
    with broker_loops_ended():
        left = _refreshing_client()
        assert left._session_refresh_thread.is_alive()
    left._session_refresh_thread.join(5)
    assert not left._session_refresh_thread.is_alive()
    assert earlier._session_refresh_thread.is_alive()
