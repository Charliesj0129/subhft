"""Residual coverage for alpha._validation_helpers: root discovery with no hint and empty npz datasets."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

from hft_platform.alpha._validation_helpers import _dataset_row_count, _ensure_project_root_on_path


@pytest.fixture
def isolated_sys_path(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    path = list(sys.path)
    monkeypatch.setattr(sys, "path", path)
    return path


def test_project_root_without_a_hint_falls_back_to_the_checkout_or_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_sys_path: list[str]
) -> None:
    (tmp_path / "research").mkdir()
    monkeypatch.chdir(tmp_path)
    _ensure_project_root_on_path(None)
    assert str(tmp_path.resolve()) in isolated_sys_path


def test_project_root_hint_without_a_research_directory_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_sys_path: list[str]
) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    _ensure_project_root_on_path(bare)
    assert str(bare.resolve()) not in isolated_sys_path


def test_project_root_hint_with_a_research_directory_is_pushed_once(
    tmp_path: Path, isolated_sys_path: list[str]
) -> None:
    (tmp_path / "research").mkdir()
    _ensure_project_root_on_path(tmp_path)
    _ensure_project_root_on_path(tmp_path)
    assert isolated_sys_path.count(str(tmp_path.resolve())) == 1
    assert isolated_sys_path[0] == str(tmp_path.resolve())


def test_row_count_of_an_npz_without_arrays_is_zero(tmp_path: Path) -> None:
    path = tmp_path / "empty.npz"
    np.savez(path)
    assert _dataset_row_count(path) == 0


def test_row_count_prefers_the_data_array_then_the_first_array(tmp_path: Path) -> None:
    with_data = tmp_path / "with_data.npz"
    np.savez(with_data, other=np.zeros(7), data=np.zeros((3, 2)))
    first_only = tmp_path / "first_only.npz"
    np.savez(first_only, alpha=np.zeros((5, 2)))
    assert _dataset_row_count(with_data) == 3
    assert _dataset_row_count(first_only) == 5
