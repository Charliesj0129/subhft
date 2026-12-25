"""Loader WAL manifest, batch integrity and archive paths: a file is retained unless it is fully inserted."""

from __future__ import annotations

import errno
import hashlib
import os
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.core import timebase
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder import _loader_wal as lw
from hft_platform.utils import jsonfast

NOW = 2_000_000_000.0
WAL_NAME = "market_data_1700000000000000000_1.jsonl"


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


def os_with(**overrides: Any) -> SimpleNamespace:
    return patched_module(os, **overrides)


def make_service(tmp_path, **overrides: Any) -> SimpleNamespace:
    root = tmp_path / "wal"
    (root / "archive").mkdir(parents=True, exist_ok=True)
    fields: dict[str, Any] = {
        "wal_dir": str(root),
        "archive_dir": str(root / "archive"),
        "_manifest_path": str(root / "manifest.txt"),
        "_manifest": set(),
        "_manifest_lock": threading.Lock(),
        "_manifest_enabled": True,
        "_strict_order": False,
        "_loader_stats_lock": threading.Lock(),
        "_last_processed_ts": 0,
        "_retained_files": set(),
        "_processed_files_total": 0,
        "_loader_concurrency": 1,
        "ch_client": MagicMock(),
        "inserted": [],
        "quarantined": [],
    }
    fields.update(overrides)
    svc = SimpleNamespace(**fields)

    def insert(table: str, rows: list, fname: str) -> bool:
        svc.inserted.append((table, rows))
        return True

    def quarantine(fpath: str, fname: str, reason: str) -> None:
        svc.quarantined.append((fname, reason))

    svc._insert_with_dedup = insert
    svc._quarantine_corrupt_file = quarantine
    return svc


def section(table: str, rows: list[dict]) -> list[str]:
    raws = [jsonfast.dumps(row).decode() for row in rows]
    digest = hashlib.sha256(jsonfast.dumps([table, len(rows)]) + b"\n")
    for raw in raws:
        digest.update(raw.encode() + b"\n")
    header = {
        "__wal_table__": table,
        "__wal_version__": 2,
        "__row_count__": len(rows),
        "__sha256__": digest.hexdigest(),
    }
    return [jsonfast.dumps(header).decode(), *raws]


def parsed(lines: list[str]) -> tuple[list, list[str]]:
    return [jsonfast.loads(line) for line in lines], lines


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(timebase, "now_s", lambda: NOW)


class TestPruneAndSaveManifest:
    def test_an_unreadable_archive_directory_prunes_nothing(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        svc._manifest = {"gone.jsonl"}
        real_listdir = os.listdir

        def listdir(path: str) -> list[str]:
            if path == svc.archive_dir:
                raise OSError("io error")
            return real_listdir(path)

        monkeypatch.setattr(lw, "os", os_with(listdir=listdir))

        assert lw.prune_manifest(svc) == 0
        assert svc._manifest == {"gone.jsonl"}

    def test_without_an_archive_directory_only_the_wal_directory_keeps_entries_alive(self, tmp_path):
        svc = make_service(tmp_path, archive_dir="")
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        svc._manifest = {WAL_NAME, "archived_long_ago.jsonl"}

        assert lw.prune_manifest(svc) == 1
        assert svc._manifest == {WAL_NAME}

    def test_a_rename_that_leaves_the_temp_file_behind_is_cleaned_up_even_without_metrics(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        svc._manifest = {WAL_NAME}
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: None))
        monkeypatch.setattr(lw, "os", os_with(rename=lambda src, dst: None))

        with capture_logs() as logs:
            lw.save_manifest(svc)

        sidecar = lw.manifest_sidecar_dir(svc._manifest_path)
        assert [f for f in os.listdir(sidecar) if f.endswith(".tmp")] == []
        assert [e for e in logs if e["log_level"] == "warning"] == []
        assert not os.path.exists(svc._manifest_path)

    def test_a_legacy_sidecar_that_cannot_be_removed_is_reported_and_the_manifest_is_still_saved(
        self, tmp_path, monkeypatch
    ):
        svc = make_service(tmp_path)
        svc._manifest = {WAL_NAME}
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        legacy = svc._manifest_path + ".bak"
        open(legacy, "w").close()
        real_unlink = os.unlink

        def unlink(path: str) -> None:
            if path == legacy:
                raise PermissionError("immutable")
            real_unlink(path)

        monkeypatch.setattr(lw, "os", os_with(unlink=unlink))

        with capture_logs() as logs:
            lw.save_manifest(svc)

        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["Could not remove legacy manifest sidecar"]
        with open(svc._manifest_path) as handle:
            assert handle.read().split() == [WAL_NAME]

    def test_a_directory_fsync_failure_does_not_fail_a_completed_rename(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        svc._manifest = {WAL_NAME}
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        real_open = os.open

        def fail_dir_open(path: str, flags: int, *args: Any) -> int:
            if flags & os.O_DIRECTORY:
                raise OSError("no dir fsync")
            return real_open(path, flags, *args)

        monkeypatch.setattr(lw, "os", os_with(open=fail_dir_open))

        with capture_logs() as logs:
            lw.save_manifest(svc)

        assert [e for e in logs if e["log_level"] == "warning"] == []
        with open(svc._manifest_path) as handle:
            assert handle.read().split() == [WAL_NAME]

    @pytest.mark.parametrize("metrics_mode", ["counts", "absent", "raises"])
    def test_a_failed_rename_leaves_no_orphan_temp_file(self, tmp_path, monkeypatch, metrics_mode):
        svc = make_service(tmp_path)
        svc._manifest = {WAL_NAME}
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        counter = MagicMock()

        def get() -> Any:
            if metrics_mode == "raises":
                raise RuntimeError("registry down")
            if metrics_mode == "absent":
                return None
            return SimpleNamespace(wal_orphan_tmp_cleaned_total=counter)

        def rename(src: str, dst: str) -> None:
            raise OSError("rename refused")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(get))
        monkeypatch.setattr(lw, "os", os_with(rename=rename))

        with capture_logs() as logs:
            lw.save_manifest(svc)

        sidecar = lw.manifest_sidecar_dir(svc._manifest_path)
        assert [f for f in os.listdir(sidecar) if f.endswith(".tmp")] == []
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["Failed to save manifest"]
        if metrics_mode == "counts":
            counter.labels.assert_called_once_with(location="loader_manifest")
            counter.labels.return_value.inc.assert_called_once_with()
        else:
            counter.labels.assert_not_called()

    def test_a_temp_file_that_cannot_be_removed_after_a_failed_rename_is_tolerated(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        svc._manifest = {WAL_NAME}
        open(os.path.join(svc.wal_dir, WAL_NAME), "w").close()
        counter = MagicMock()

        def rename(src: str, dst: str) -> None:
            raise OSError("rename refused")

        def unlink(path: str) -> None:
            raise PermissionError("immutable")

        monkeypatch.setattr(
            MetricsRegistry, "get", staticmethod(lambda: SimpleNamespace(wal_orphan_tmp_cleaned_total=counter))
        )
        monkeypatch.setattr(lw, "os", os_with(rename=rename, unlink=unlink))

        lw.save_manifest(svc)

        counter.labels.assert_not_called()


class TestNameParsing:
    def test_a_batch_name_without_a_sequence_still_yields_its_timestamp(self):
        assert lw.extract_file_ts("batch_123.jsonl") == 123

    def test_a_batch_name_with_a_sequence_uses_the_embedded_timestamp(self):
        assert lw.extract_file_ts("batch_1700000000000000000_7.jsonl") == 1700000000000000000

    def test_a_name_without_a_timestamp_is_zero(self):
        assert lw.extract_file_ts("batch_x.jsonl") == 0

    def test_audit_tables_keep_their_schema_prefixed_name(self):
        assert lw.parse_batch_table_name("hft.audit.orders_log") == "audit.orders_log"
        assert lw.parse_batch_table_name("audit.risk_log") == "audit.risk_log"

    def test_unknown_batch_tables_are_rejected(self):
        with pytest.raises(ValueError, match="Unknown table name"):
            lw.parse_batch_table_name("hft.nonsense")


class TestBatchIntegrity:
    def file_header(self, lines: list[str], sections: int | None = None, digest: str | None = None) -> dict:
        header = jsonfast.loads(lines[0])
        header["__wal_file_sections__"] = 1 if sections is None else sections
        header["__wal_file_sha256__"] = "a" * 64 if digest is None else digest
        return header

    def test_a_plain_versioned_section_is_valid(self):
        lines = section("market_data", [{"a": 1}])

        assert lw._batch_integrity_valid(*parsed(lines)) is True

    def test_a_section_that_is_shorter_than_declared_is_rejected(self):
        lines = section("market_data", [{"a": 1}, {"a": 2}])

        assert lw._batch_integrity_valid(*parsed(lines[:-1])) is False

    def test_a_section_cut_short_before_the_next_header_is_rejected(self):
        first = section("market_data", [{"a": 1}, {"a": 2}])[:-1]
        second = section("orders", [{"b": 1}])

        assert lw._batch_integrity_valid(*parsed(first + second)) is False

    def test_file_level_integrity_without_a_version_is_rejected(self):
        lines = [
            jsonfast.dumps(
                {"__wal_table__": "market_data", "__wal_file_sections__": 1, "__wal_file_sha256__": "a" * 64}
            ).decode(),
            '{"a":1}',
        ]

        assert lw._batch_integrity_valid(*parsed(lines)) is False

    @pytest.mark.parametrize(
        ("sections", "digest"),
        [(0, "a" * 64), ("1", "a" * 64), (1, "short"), (1, 5)],
    )
    def test_malformed_file_level_markers_are_rejected(self, sections, digest):
        lines = section("market_data", [{"a": 1}])
        header = self.file_header(lines, sections=sections, digest=digest)
        lines[0] = jsonfast.dumps(header).decode()

        assert lw._batch_integrity_valid(*parsed(lines)) is False

    def test_a_later_section_that_drops_the_file_level_markers_is_rejected(self):
        first = section("market_data", [{"a": 1}])
        first[0] = jsonfast.dumps(self.file_header(first, sections=2)).decode()
        second = section("orders", [{"b": 1}])

        assert lw._batch_integrity_valid(*parsed(first + second)) is False

    def test_a_later_section_that_disagrees_on_the_section_count_is_rejected(self):
        first = section("market_data", [{"a": 1}])
        first[0] = jsonfast.dumps(self.file_header(first, sections=2)).decode()
        second = section("orders", [{"b": 1}])
        second[0] = jsonfast.dumps(self.file_header(second, sections=3)).decode()

        assert lw._batch_integrity_valid(*parsed(first + second)) is False

    def test_a_file_whose_section_digest_does_not_match_is_rejected(self):
        first = section("market_data", [{"a": 1}])
        first[0] = jsonfast.dumps(self.file_header(first, sections=1)).decode()

        assert lw._batch_integrity_valid(*parsed(first)) is False

    def test_a_correct_file_level_digest_is_accepted(self):
        lines = section("market_data", [{"a": 1}])
        header = jsonfast.loads(lines[0])
        sections = [[header["__wal_table__"], header["__row_count__"], header["__sha256__"]]]
        header["__wal_file_sections__"] = 1
        header["__wal_file_sha256__"] = hashlib.sha256(jsonfast.dumps(sections)).hexdigest()
        lines[0] = jsonfast.dumps(header).decode()

        assert lw._batch_integrity_valid(*parsed(lines)) is True


class TestProcessSingleFile:
    def write(self, svc: SimpleNamespace, name: str, lines: list[str]) -> str:
        path = os.path.join(svc.wal_dir, name)
        with open(path, "w") as handle:
            handle.write("\n".join(lines) + "\n")
        return path

    def test_blank_lines_in_a_wal_file_are_ignored_and_the_rows_are_inserted(self, tmp_path):
        svc = make_service(tmp_path)
        path = self.write(svc, WAL_NAME, ['{"a":1}', "", "   ", '{"a":2}'])

        assert lw._process_single_file_inner(svc, path, WAL_NAME, True) is True

        assert svc.inserted == [("market_data", [{"a": 1}, {"a": 2}])]
        assert os.path.exists(os.path.join(svc.archive_dir, WAL_NAME))
        assert not os.path.exists(path)
        assert svc._processed_files_total == 1

    def test_an_archive_collision_after_insert_retains_the_source_and_reports_it(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        path = self.write(svc, WAL_NAME, ['{"a":1}'])

        def collide(source: str, destination: str) -> None:
            raise FileExistsError(errno.EEXIST, "collision", destination)

        monkeypatch.setattr(lw, "_archive_without_overwrite", collide)

        with capture_logs() as logs:
            assert lw._process_single_file_inner(svc, path, WAL_NAME, True) is False

        assert [e["event"] for e in logs if e["log_level"] == "error"] == [
            "WAL archive destination exists; retaining source"
        ]
        assert os.path.exists(path)
        assert svc._processed_files_total == 0
        assert svc._manifest == set()


class TestArchive:
    def test_files_of_different_sizes_do_not_match(self, tmp_path):
        left = tmp_path / "a.jsonl"
        right = tmp_path / "b.jsonl"
        left.write_text("one\n")
        right.write_text("longer content\n")

        assert lw._archive_contents_match(str(left), str(right)) is False

    def test_files_of_the_same_size_but_different_content_do_not_match(self, tmp_path):
        left = tmp_path / "a.jsonl"
        right = tmp_path / "b.jsonl"
        left.write_text("aaaa")
        right.write_text("bbbb")

        assert lw._archive_contents_match(str(left), str(right)) is False

    @pytest.mark.parametrize(("racer_content", "raises"), [("payload", False), ("different", True)])
    def test_a_cross_device_copy_that_loses_the_publish_race_checks_the_winner(
        self, tmp_path, monkeypatch, racer_content, raises
    ):
        source = tmp_path / "src.jsonl"
        destination = tmp_path / "archive" / "src.jsonl"
        destination.parent.mkdir()
        source.write_text("payload")
        calls: list[str] = []

        def link(src: str, dst: str) -> None:
            calls.append(dst)
            if len(calls) == 1:
                raise OSError(errno.EXDEV, "cross-device link")
            destination.write_text(racer_content)
            raise FileExistsError(errno.EEXIST, "exists", dst)

        monkeypatch.setattr(lw, "os", os_with(link=link))

        if raises:
            with pytest.raises(FileExistsError):
                lw._archive_without_overwrite(str(source), str(destination))
            assert source.exists()
        else:
            lw._archive_without_overwrite(str(source), str(destination))
            assert not source.exists()
        assert destination.read_text() == racer_content
        assert [f for f in os.listdir(destination.parent) if f.startswith(".wal-archive-")] == []


class TestProcessFiles:
    def seed(self, tmp_path, count: int, **overrides: Any) -> SimpleNamespace:
        overrides.setdefault("_manifest_enabled", False)
        svc = make_service(tmp_path, **overrides)
        for index in range(count):
            open(os.path.join(svc.wal_dir, f"market_data_170000000000000000{index}_1.jsonl"), "w").close()
        return svc

    def test_a_pool_run_counts_only_files_that_were_archived(self, tmp_path, monkeypatch):
        svc = self.seed(tmp_path, 3, _loader_concurrency=2)
        seen: list[str] = []

        def process(service: Any, fpath: str, force: bool) -> bool:
            seen.append(os.path.basename(fpath))
            if fpath.endswith("0_1.jsonl"):
                raise RuntimeError("boom")
            return fpath.endswith("1_1.jsonl")

        monkeypatch.setattr(lw, "process_single_file", process)

        with capture_logs() as logs:
            lw.process_files(svc)

        assert len(seen) == 3
        failed = [e for e in logs if e["event"] == "File processing failed"]
        assert [(os.path.basename(e["file"]), e["error"]) for e in failed] == [
            ("market_data_1700000000000000000_1.jsonl", "boom")
        ]

    def test_a_sequential_run_survives_a_file_that_raises(self, tmp_path, monkeypatch):
        svc = self.seed(tmp_path, 2)
        seen: list[str] = []

        def process(service: Any, fpath: str, force: bool) -> bool:
            seen.append(os.path.basename(fpath))
            if len(seen) == 1:
                raise RuntimeError("boom")
            return True

        monkeypatch.setattr(lw, "process_single_file", process)

        with capture_logs() as logs:
            lw.process_files(svc)

        assert len(seen) == 2
        assert [e["error"] for e in logs if e["event"] == "File processing failed"] == ["boom"]

    @pytest.mark.parametrize(("processed", "saves"), [(True, 1), (False, 0)])
    def test_the_manifest_is_saved_only_when_something_was_processed(self, tmp_path, monkeypatch, processed, saves):
        svc = self.seed(tmp_path, 1, _manifest_enabled=True)
        saved: list[int] = []
        monkeypatch.setattr(lw, "save_manifest", lambda service: saved.append(1))
        monkeypatch.setattr(lw, "process_single_file", lambda service, fpath, force: processed)

        lw.process_files(svc)

        assert len(saved) == saves
