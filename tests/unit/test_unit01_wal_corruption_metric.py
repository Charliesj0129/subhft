from prometheus_client import CollectorRegistry, Counter

from hft_platform.recorder.loader import WALLoaderService


def test_wal_corruption_counter_increments_after_successful_quarantine(tmp_path):
    loader = WALLoaderService(wal_dir=str(tmp_path))
    counter = Counter("wal_corrupt_files_total", "quarantined", registry=CollectorRegistry())
    loader.metrics = type("Metrics", (), {"wal_corrupt_files_total": counter})()
    wal = tmp_path / "bad.jsonl"
    wal.write_text("bad data\n")

    loader._quarantine_corrupt_file(str(wal), wal.name, "invalid JSON")

    assert (tmp_path / "corrupt" / wal.name).read_text() == "bad data\n"
    assert counter._value.get() == 1


def test_wal_corruption_counter_does_not_increment_when_move_fails(tmp_path):
    loader = WALLoaderService(wal_dir=str(tmp_path))
    counter = Counter("wal_corrupt_files_total", "quarantined", registry=CollectorRegistry())
    loader.metrics = type("Metrics", (), {"wal_corrupt_files_total": counter})()

    loader._quarantine_corrupt_file(str(tmp_path / "missing"), "missing", "invalid JSON")

    assert counter._value.get() == 0
