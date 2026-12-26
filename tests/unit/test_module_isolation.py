"""A test that reloads or replaces a platform module must not leave a second copy behind."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

import hft_platform.recorder.wal as wal
from tests.module_isolation import platform_modules_kept, reloads_modules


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
