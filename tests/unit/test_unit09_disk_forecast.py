from types import SimpleNamespace
from unittest.mock import MagicMock

from hft_platform.recorder.disk_monitor import DiskPressureMonitor


def test_disk_forecast_warns_at_72_hours_and_does_not_repeat(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "500")
    monitor = DiskPressureMonitor(str(tmp_path), check_interval_s=10)
    monkeypatch.setattr(monitor, "_wal_dir_size_mb", lambda: 0.0)
    clock = iter([100.0, 3700.0, 7300.0])
    monkeypatch.setattr("hft_platform.recorder.disk_monitor.time", SimpleNamespace(monotonic=lambda: next(clock)))
    available = iter([500 * 1024 + 73 * 3600, 500 * 1024 + 72 * 3600, 500 * 1024 + 71 * 3600])
    monkeypatch.setattr(
        "hft_platform.recorder.disk_monitor.os.statvfs",
        lambda _: SimpleNamespace(f_bavail=next(available), f_frsize=1024),
    )
    log = MagicMock()
    monkeypatch.setattr("hft_platform.recorder.disk_monitor.logger", log)

    monitor._check()
    monitor._check()
    monitor._check()

    log.warning.assert_called_once()
    assert log.warning.call_args.args[0] == "WAL filesystem projected to exhaust within warning horizon"
    assert log.warning.call_args.kwargs["hours_remaining"] == 72.0


def test_disk_forecast_resets_sample_when_stat_fails(tmp_path, monkeypatch):
    monitor = DiskPressureMonitor(str(tmp_path))
    monitor._forecast_sample = (10.0, 1000)

    def fail_stat(_path):
        raise OSError("unavailable")

    monkeypatch.setattr("hft_platform.recorder.disk_monitor.os.statvfs", fail_stat)
    log = MagicMock()
    monkeypatch.setattr("hft_platform.recorder.disk_monitor.logger", log)

    monitor._check_disk_forecast()

    assert monitor._forecast_sample is None
    assert log.warning.call_args.args[0] == "WAL free-space forecast unavailable"


def test_disk_forecast_warns_when_available_below_reserve(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "500")
    monitor = DiskPressureMonitor(str(tmp_path))
    monkeypatch.setattr("hft_platform.recorder.disk_monitor.time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(
        "hft_platform.recorder.disk_monitor.os.statvfs", lambda _: SimpleNamespace(f_bavail=1, f_frsize=1024)
    )
    log = MagicMock()
    monkeypatch.setattr("hft_platform.recorder.disk_monitor.logger", log)

    monitor._check_disk_forecast()

    assert log.warning.call_args.kwargs["hours_remaining"] == 0.0
