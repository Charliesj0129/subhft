"""The monitor snapshot table refuses unsafe segments, cleans up after a failed open and skips what it cannot read."""

from __future__ import annotations

import importlib.util
import os
import sys

import pytest

from hft_platform.ipc import shm_snapshot
from hft_platform.ipc.shm_snapshot import ShmSnapshotReader, ShmSnapshotWriter

pytestmark = pytest.mark.skipif(shm_snapshot.fcntl is None, reason="flock is unavailable")

NAME = "monitor_snapshot"
LOB = list(range(9))
FEATURES = list(range(16))


@pytest.fixture()
def root(monkeypatch, tmp_path):
    monkeypatch.setattr(shm_snapshot, "_SHM_ROOT", tmp_path)
    return tmp_path


def segment(root):
    return root / f"{NAME}.hft-py-v1"


def open_descriptors():
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a b", "é"])
def test_a_name_that_could_leave_the_segment_directory_is_refused(root, name):
    with pytest.raises(ValueError, match="name"):
        ShmSnapshotWriter(name, 4)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("capacity", [0, -1, 10_001])
def test_a_capacity_outside_the_table_limits_is_refused(root, capacity):
    with pytest.raises(ValueError, match="capacity"):
        ShmSnapshotWriter(NAME, capacity)
    assert list(root.iterdir()) == []


def test_a_leading_slash_names_the_same_segment(root):
    with ShmSnapshotWriter(f"/{NAME}", 4) as writer:
        assert writer.max_symbols == 4
        with ShmSnapshotReader(NAME, 4) as reader:
            assert reader.max_symbols == 4


def test_a_missing_segment_directory_is_an_os_error(monkeypatch, tmp_path):
    monkeypatch.setattr(shm_snapshot, "_SHM_ROOT", tmp_path / "absent")
    with pytest.raises(OSError, match="requires"):
        ShmSnapshotWriter(NAME, 4)


def test_a_platform_without_flock_refuses_to_open(monkeypatch):
    spec = importlib.util.spec_from_file_location("shm_snapshot_without_flock", shm_snapshot.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setattr(sys, "platform", "win32")
    spec.loader.exec_module(module)
    assert module.fcntl is None
    with pytest.raises(OSError, match="requires"):
        module.ShmSnapshotWriter(NAME, 4)


def test_a_lease_that_is_not_a_regular_file_is_refused_without_leaking_its_descriptor(root):
    os.mkfifo(root / f"{NAME}.hft-py-v1.writer")
    before = open_descriptors()
    with pytest.raises(ValueError, match="regular file"):
        ShmSnapshotWriter(NAME, 4)
    assert open_descriptors() == before


@pytest.mark.parametrize("opener", [ShmSnapshotWriter, ShmSnapshotReader])
def test_a_lease_others_can_write_is_refused(root, opener):
    lease = root / f"{NAME}.hft-py-v1.writer"
    lease.touch()
    lease.chmod(0o666)
    before = open_descriptors()
    with pytest.raises(PermissionError, match="lease"):
        opener(NAME, 4)
    assert open_descriptors() == before
    assert not segment(root).exists()


def test_without_posix_fallocate_the_segment_is_written_to_its_full_size(root, monkeypatch):
    monkeypatch.delattr(os, "posix_fallocate")
    with ShmSnapshotWriter(NAME, 4) as writer, ShmSnapshotReader(NAME, 4) as reader:
        writer.publish(3, 5, 6, LOB, FEATURES)
        assert reader.read_slot(3).features == tuple(FEATURES)
        assert segment(root).stat().st_size == shm_snapshot._HEADER.size + 4 * shm_snapshot._SLOT.size


def test_a_short_allocation_leaves_no_temporary_file_and_no_lease_behind(root, monkeypatch):
    monkeypatch.delattr(os, "posix_fallocate")
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    before = open_descriptors()
    with pytest.raises(OSError, match="allocate"):
        ShmSnapshotWriter(NAME, 4)
    assert open_descriptors() == before
    assert [p.name for p in root.iterdir()] == [f"{NAME}.hft-py-v1.writer"]
    monkeypatch.undo()


def test_a_failed_publication_of_the_name_unmaps_and_removes_the_temporary_file(root, monkeypatch):
    def refuse(source, target):
        raise OSError("replace refused")

    monkeypatch.setattr(os, "replace", refuse)
    before = open_descriptors()
    with pytest.raises(OSError, match="replace refused"):
        ShmSnapshotWriter(NAME, 4)
    assert open_descriptors() == before
    assert [p.name for p in root.iterdir()] == [f"{NAME}.hft-py-v1.writer"]


def test_a_closed_writer_refuses_to_publish_and_a_closed_reader_reads_nothing(root):
    writer = ShmSnapshotWriter(NAME, 4)
    reader = ShmSnapshotReader(NAME, 4)
    writer.publish(0, 1, 2, LOB, FEATURES)
    reader.close()
    reader.close()
    assert reader.read_slot(0) is None
    assert reader.global_version() == 0
    writer.close()
    writer.close()
    with pytest.raises(ValueError, match="closed"):
        writer.publish(0, 1, 2, LOB, FEATURES)


def test_readers_see_nothing_once_the_writer_is_gone_or_the_segment_is_removed(root):
    with ShmSnapshotWriter(NAME, 4) as writer, ShmSnapshotReader(NAME, 4) as reader:
        writer.publish(0, 1, 2, LOB, FEATURES)
        assert reader.global_version() == 1
        segment(root).unlink()
        assert reader.read_slot(0) is None
        assert reader.global_version() == 0


def test_a_segment_that_vanishes_between_the_check_and_the_open_reads_as_unavailable(root, monkeypatch):
    real = shm_snapshot._open_regular

    def vanishing(path, flags):
        if path == segment(root):
            raise FileNotFoundError(path)
        return real(path, flags)

    with ShmSnapshotWriter(NAME, 4):
        monkeypatch.setattr(shm_snapshot, "_open_regular", vanishing)
        with pytest.raises(FileNotFoundError, match="unavailable"):
            ShmSnapshotReader(NAME, 4)


@pytest.mark.parametrize(
    "header", [(b"NOTMAGIC", 4), (shm_snapshot._MAGIC, 5)], ids=["foreign_magic", "other_capacity"]
)
def test_a_segment_with_a_foreign_layout_is_refused_and_unmapped(root, header):
    with ShmSnapshotWriter(NAME, 4):
        with segment(root).open("r+b") as stream:
            stream.write(shm_snapshot._HEADER.pack(*header, 0))
        before = open_descriptors()
        with pytest.raises(ValueError, match="layout"):
            ShmSnapshotReader(NAME, 4)
        assert open_descriptors() == before


def test_a_reader_skips_a_table_the_writer_holds_and_a_slot_left_half_written(root):
    lock = shm_snapshot.fcntl
    with ShmSnapshotWriter(NAME, 4) as writer, ShmSnapshotReader(NAME, 4) as reader:
        writer.publish(0, 1, 2, LOB, FEATURES)
        with segment(root).open("rb") as held:
            lock.flock(held, lock.LOCK_EX | lock.LOCK_NB)
            assert reader.read_slot(0) is None
            assert reader.global_version() == 0
        assert reader.read_slot(0).ts_ns == 1
        with segment(root).open("r+b") as stream:
            stream.seek(shm_snapshot._slot_offset(0, 4))
            stream.write(shm_snapshot._VERSION.pack(3))
        assert reader.read_slot(0) is None
