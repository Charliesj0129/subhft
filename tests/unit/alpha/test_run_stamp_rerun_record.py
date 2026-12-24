"""What a rerun needs, recorded in the run stamp (commit 7a07edcf5).

A stamp used to identify a run without being enough to run it again: the maker lane read ClickHouse
and recorded neither which windows nor what the rows were, its config hash was empty, and no run kept
its resolved validation config. These tests pin the new parts (``invocation``, ``data_reads``,
``lock_sha256``), the maker lane's config hash and read provenance, the ``reproduces`` link on
sealed manifests and ledger events, and the reproduction ledger. ``None`` in a stamp still means
"not recorded", never a made-up value.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import sys
import types
from importlib import metadata
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hft_platform.alpha import _gate_c, evidence, provenance, validation
from hft_platform.alpha._validation_profile import ValidationProfile, load_profile
from hft_platform.alpha._validation_types import GateReport, ValidationConfig
from hft_platform.alpha.evidence import (
    EVIDENCE_ROOT_ENV,
    REPRODUCTION_OUTCOMES,
    REPRODUCTION_SCHEMA,
    REPRODUCTIONS_RELPATH,
    EvidenceWriter,
    RunMode,
)
from hft_platform.alpha.experiments import ExperimentTracker
from hft_platform.alpha.paths import repo_root
from hft_platform.alpha.provenance import (
    build_run_stamp,
    canonical_sha256,
    config_record,
    data_reads_record,
    invocation_record,
)
from research.backtest import rolled_series
from research.backtest.cost_models import load_cost_profile
from research.backtest.fill_models import QueueDepletionFill
from research.backtest.maker_engine import LatencyProfile, MakerEngine, TickData

_TZ = ZoneInfo("Asia/Taipei")
_SCALE = 1_000_000

# --- canonical_sha256 ---------------------------------------------------------------------


def test_evidence_canonical_sha256_is_the_provenance_function() -> None:
    assert evidence.canonical_sha256 is provenance.canonical_sha256


def test_canonical_sha256_does_not_depend_on_key_order() -> None:
    first = {"a": 1, "b": {"x": [1, 2], "y": None}}
    second = {"b": {"y": None, "x": [1, 2]}, "a": 1}
    assert canonical_sha256(first) == canonical_sha256(second)
    assert canonical_sha256({"a": 1}) != canonical_sha256({"a": 2})


def test_canonical_sha256_keeps_the_sorted_compact_json_layout_sealed_stamps_were_hashed_with() -> None:
    # Moving the function from evidence to provenance must not change a digest already in a manifest.
    assert canonical_sha256({"b": 1, "a": [1, 2]}) == hashlib.sha256(b'{"a":[1,2],"b":1}').hexdigest()


# --- config_record ------------------------------------------------------------------------


def _profile(**thresholds: Any) -> ValidationProfile:
    return ValidationProfile(
        name="unit_strict",
        is_strict=True,
        thresholds={"maker": {"sharpe_oos_min": 1.0, "min_fills": 300, **thresholds}},
        blocking_sub_gates=("sharpe_threshold", "max_drawdown"),
    )


def _config(**overrides: Any) -> ValidationConfig:
    fields: dict[str, Any] = {
        "alpha_id": "a1",
        "data_paths": ["research/data/raw/x.npz"],
        "is_oos_split": 0.6,
        "run_mode": "governed",
        "reproduces": "run-0",
        "profile": _profile(),
    }
    fields.update(overrides)
    return ValidationConfig(**fields)


def test_config_record_keeps_every_validation_config_field_by_name() -> None:
    record = config_record(_config())
    assert set(record) == {f.name for f in dataclasses.fields(ValidationConfig)}
    assert record["alpha_id"] == "a1"
    assert record["data_paths"] == ["research/data/raw/x.npz"]
    assert record["is_oos_split"] == 0.6
    assert record["run_mode"] == "governed"
    assert record["reproduces"] == "run-0"
    assert record["max_position"] == ValidationConfig.__dataclass_fields__["max_position"].default


def test_config_record_turns_tuples_into_lists() -> None:
    config = _config(
        allowed_data_roots=("a", "b"),
        required_data_provenance_fields=("source", "symbol"),
        maker_days=("2026-03-17", "2026-03-18"),
    )
    record = config_record(config)
    assert record["allowed_data_roots"] == ["a", "b"]
    assert record["required_data_provenance_fields"] == ["source", "symbol"]
    assert record["maker_days"] == ["2026-03-17", "2026-03-18"]
    assert type(record["allowed_data_roots"]) is list
    assert type(record["required_data_provenance_fields"]) is list
    assert type(record["maker_days"]) is list
    assert config_record(_config(required_data_provenance_fields=()))["required_data_provenance_fields"] == []


def test_config_record_keeps_unpinned_maker_days_as_none_not_as_an_empty_pin() -> None:
    assert ValidationConfig(alpha_id="a1", data_paths=[]).maker_days is None
    assert config_record(_config())["maker_days"] is None
    assert config_record(_config(maker_days=()))["maker_days"] == []


def test_config_record_is_json_serialisable() -> None:
    record = config_record(_config())
    assert json.loads(json.dumps(record)) == record


def test_config_record_writes_a_path_value_as_its_string() -> None:
    config = _config(data_paths=[Path("/data/a.npz"), "b.npz"], experiments_dir=Path("/evidence/root"))
    record = config_record(config)
    assert record["data_paths"] == ["/data/a.npz", "b.npz"]
    assert record["experiments_dir"] == "/evidence/root"
    assert json.loads(json.dumps(record)) == record  # no ``default=`` needed to serialise it


def test_config_record_round_trips_to_an_equal_config_once_the_profile_is_loaded_again() -> None:
    config = _config(profile=None, allowed_data_roots=("a", "b"), maker_days=("2026-03-17",))
    record = config_record(config)
    rebuilt = ValidationConfig(
        **{
            **record,
            "allowed_data_roots": tuple(record["allowed_data_roots"]),
            "required_data_provenance_fields": tuple(record["required_data_provenance_fields"]),
            "maker_days": tuple(record["maker_days"]),
        }
    )
    assert rebuilt == config


def test_config_record_replaces_the_profile_by_its_name_and_content_digest() -> None:
    profile = _profile()
    record = config_record(_config(profile=profile))
    assert set(record["profile"]) == {"name", "sha256"}
    assert record["profile"]["name"] == "unit_strict"
    assert record["profile"]["sha256"] == canonical_sha256(dataclasses.asdict(profile))
    assert not isinstance(record["profile"], ValidationProfile)


def test_config_record_keeps_a_missing_profile_as_none() -> None:
    record = config_record(_config(profile=None))
    assert record["profile"] is None
    assert "profile" in record


def test_config_record_profile_digest_changes_when_one_threshold_changes() -> None:
    loose = config_record(_config(profile=_profile(sharpe_oos_min=0.5)))["profile"]
    strict = config_record(_config(profile=_profile(sharpe_oos_min=1.5)))["profile"]
    assert loose["name"] == strict["name"]
    assert loose["sha256"] != strict["sha256"]


def test_config_record_profile_digest_is_equal_for_the_same_content() -> None:
    first = config_record(_config(profile=_profile()))["profile"]
    second = config_record(_config(profile=_profile()))["profile"]
    reordered = ValidationProfile(
        name="unit_strict",
        is_strict=True,
        thresholds={"maker": {"min_fills": 300, "sharpe_oos_min": 1.0}},
        blocking_sub_gates=("sharpe_threshold", "max_drawdown"),
    )
    assert first == second
    assert config_record(_config(profile=reordered))["profile"] == first


def test_config_record_profile_digest_is_the_same_for_two_loads_of_the_shipped_profile() -> None:
    path = repo_root() / "config" / "research" / "profiles" / "vm_ul6_strict_v2.yaml"
    first = config_record(_config(profile=load_profile(path)))["profile"]
    second = config_record(_config(profile=load_profile(path)))["profile"]
    assert first["name"]
    assert len(first["sha256"]) == 64
    assert first == second


def test_config_record_profile_that_is_not_a_dataclass_has_a_name_and_no_digest() -> None:
    # No stable content to hash: the digest says "not recorded" (None), it is not a digest of a repr.
    record = config_record(_config(profile=types.SimpleNamespace(name="vm_ul6_strict_v2")))
    assert record["profile"] == {"name": "vm_ul6_strict_v2", "sha256": None}


# --- invocation_record --------------------------------------------------------------------


def test_invocation_record_has_argv_as_a_list_of_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["prog", "--alpha-id", "a1", Path("/data/x.npz")])
    record = invocation_record(_config())
    assert record["argv"] == ["prog", "--alpha-id", "a1", "/data/x.npz"]
    assert all(isinstance(arg, str) for arg in record["argv"])


def test_invocation_record_argv_replaces_the_checkout_and_the_home_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home" / "someone"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        sys, "argv", [f"{repo_root()}/research/pipeline.py", "--data", f"{home}/data/x.npz", "--seed", "7"]
    )
    assert invocation_record(_config())["argv"] == [
        "<repo>/research/pipeline.py",
        "--data",
        "~/data/x.npz",
        "--seed",
        "7",
    ]


def test_invocation_record_argv_names_the_checkout_even_when_it_sits_under_the_home_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(repo_root().parent))
    monkeypatch.setattr(sys, "argv", [f"{repo_root()}/run.py", f"{repo_root().parent}/elsewhere/y.npz"])
    assert invocation_record(_config())["argv"] == ["<repo>/run.py", "~/elsewhere/y.npz"]


def test_invocation_record_argv_still_replaces_the_home_directory_without_a_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _no_checkout() -> Path:
        raise provenance.RepoRootNotFoundError("no checkout")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(provenance, "repo_root", _no_checkout)
    monkeypatch.setattr(sys, "argv", ["prog", f"{tmp_path}/x.npz"])
    assert invocation_record(_config())["argv"] == ["prog", "~/x.npz"]


def test_invocation_record_config_keeps_the_paths_the_run_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    given = f"{repo_root()}/research/data/raw/x.npz"
    monkeypatch.setattr(sys, "argv", ["prog", given])
    record = invocation_record(_config(data_paths=[given]))
    assert record["argv"] == ["prog", "<repo>/research/data/raw/x.npz"]
    assert record["config"]["data_paths"] == [given]  # a rerun needs the real path


def test_invocation_record_carries_the_config_record() -> None:
    config = _config()
    assert invocation_record(config)["config"] == config_record(config)


def test_invocation_record_engine_is_none_when_not_given() -> None:
    record = invocation_record(_config())
    assert "engine" in record
    assert record["engine"] is None


def test_invocation_record_engine_is_a_copy_of_the_settings_given() -> None:
    settings = {"engine": "maker_engine", "queue_fraction": 0.5}
    record = invocation_record(_config(), engine=settings)
    assert record["engine"] == settings
    assert record["engine"] is not settings
    settings["queue_fraction"] = 0.9
    assert record["engine"]["queue_fraction"] == 0.5


def test_invocation_record_is_json_serialisable() -> None:
    record = invocation_record(_config(), engine={"engine": "maker_engine", "roll": None})
    assert json.loads(json.dumps(record)) == record


# --- data_reads_record --------------------------------------------------------------------


def _read(symbol: str, rows_out: int, digest: str | None) -> dict[str, Any]:
    read: dict[str, Any] = {"reader": "governed_ck_reader_v1", "symbol": symbol, "rows_out": rows_out}
    if digest is not None:
        read["rows_sha256"] = digest
    return read


def test_data_reads_record_counts_the_reads_and_sums_the_rows_out() -> None:
    record = data_reads_record(
        [_read("TMFC6", 100, "aa" * 32), _read("TMFD6", 250, "bb" * 32), _read("TMFD6", 7, "cc" * 32)]
    )
    assert record["n_reads"] == 3
    assert record["rows_out"] == 357


def test_data_reads_record_counts_a_read_without_rows_out_as_zero_rows() -> None:
    record = data_reads_record([{"rows_sha256": "aa" * 32}, _read("TMFC6", 5, "bb" * 32)])
    assert record["n_reads"] == 2
    assert record["rows_out"] == 5


def test_data_reads_record_keeps_the_reads_in_order_as_copies() -> None:
    reads = [_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)]
    record = data_reads_record(tuple(reads))
    assert record["reads"] == reads
    assert all(kept is not given for kept, given in zip(record["reads"], reads, strict=True))
    reads[0]["rows_out"] = 999
    assert record["reads"][0]["rows_out"] == 1


def test_data_reads_record_accepts_any_iterable_of_reads() -> None:
    reads = [_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)]
    assert data_reads_record(iter(reads)) == data_reads_record(reads)


def test_data_reads_record_sha256_is_the_same_for_the_same_reads() -> None:
    reads = [_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)]
    assert data_reads_record(reads)["sha256"] == data_reads_record([dict(r) for r in reads])["sha256"]
    assert len(data_reads_record(reads)["sha256"]) == 64


def test_data_reads_record_sha256_changes_when_a_reads_rows_sha256_changes() -> None:
    before = data_reads_record([_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)])
    after = data_reads_record([_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bc" * 32)])
    assert after["n_reads"] == before["n_reads"]
    assert after["rows_out"] == before["rows_out"]
    assert after["sha256"] != before["sha256"]


def test_data_reads_record_sha256_changes_when_the_order_of_reads_changes() -> None:
    first, second = _read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)
    assert data_reads_record([first, second])["sha256"] != data_reads_record([second, first])["sha256"]


def test_data_reads_record_sha256_changes_when_a_read_is_dropped() -> None:
    first, second = _read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)
    assert data_reads_record([first, second])["sha256"] != data_reads_record([first])["sha256"]


def test_data_reads_record_rows_hashed_is_false_for_no_reads() -> None:
    record = data_reads_record([])
    assert record["rows_hashed"] is False
    assert (record["n_reads"], record["rows_out"], record["reads"]) == (0, 0, [])


@pytest.mark.parametrize("extra", [{}, {"rows_sha256": None}, {"rows_sha256": ""}], ids=["absent", "none", "empty"])
def test_data_reads_record_rows_hashed_is_false_when_one_read_lacks_the_content_hash(extra: dict[str, Any]) -> None:
    odd = {**_read("TMFD6", 2, None), **extra}
    record = data_reads_record([_read("TMFC6", 1, "aa" * 32), odd])
    assert record["rows_hashed"] is False
    assert record["n_reads"] == 2


def test_data_reads_record_rows_hashed_is_true_when_every_read_carries_the_content_hash() -> None:
    record = data_reads_record([_read("TMFC6", 1, "aa" * 32), _read("TMFD6", 2, "bb" * 32)])
    assert record["rows_hashed"] is True


def test_data_reads_record_is_json_serialisable() -> None:
    record = data_reads_record([_read("TMFC6", 1, "aa" * 32)])
    assert json.loads(json.dumps(record)) == record


def _window(symbol: str, start_ns: int, end_ns: int, digest: str | None, **extra: Any) -> dict[str, Any]:
    """A read as ``WindowRead.provenance()`` shapes it: the window, the content hash, and counters about it."""
    read: dict[str, Any] = {
        "reader": "governed_ck_reader_v1",
        "symbol": symbol,
        "start_ns": start_ns,
        "end_ns": end_ns,
        "rows_out": 10,
        "tick_dedup": {"rule": "dedup_v1", "rows_in": 12, "rows_out": 10},
        "bidask_removed": 1,
    }
    if digest is not None:
        read["rows_sha256"] = digest
    read.update(extra)
    return read


def test_data_reads_record_content_sha256_is_the_hash_of_window_and_content_of_every_read() -> None:
    reads = [_window("TMFC6", 1, 2, "aa" * 32), _window("TMFD6", 2, 3, "bb" * 32)]
    expected = canonical_sha256([["TMFC6", 1, 2, "aa" * 32], ["TMFD6", 2, 3, "bb" * 32]])
    assert data_reads_record(reads)["content_sha256"] == expected


def test_data_reads_record_content_sha256_is_none_unless_every_read_carries_the_content_hash() -> None:
    assert data_reads_record([])["content_sha256"] is None
    assert data_reads_record([_window("TMFC6", 1, 2, None)])["content_sha256"] is None
    mixed = data_reads_record([_window("TMFC6", 1, 2, "aa" * 32), _window("TMFD6", 2, 3, None)])
    assert mixed["rows_hashed"] is False
    assert mixed["content_sha256"] is None
    assert data_reads_record([_window("TMFC6", 1, 2, "aa" * 32)])["content_sha256"] is not None


def test_data_reads_record_content_sha256_ignores_statistics_that_only_describe_the_reads() -> None:
    before = data_reads_record([_window("TMFC6", 1, 2, "aa" * 32)])
    # Dedup counts are taken over the context days around a window, so two runs given the same rows can differ.
    after = data_reads_record(
        [_window("TMFC6", 1, 2, "aa" * 32, tick_dedup={"rule": "dedup_v1", "rows_in": 99, "rows_out": 98})]
    )
    assert after["content_sha256"] == before["content_sha256"]
    assert after["sha256"] != before["sha256"]


@pytest.mark.parametrize(
    "changed",
    [
        {"symbol": "TMFD6"},
        {"start_ns": 5},
        {"end_ns": 5},
        {"rows_sha256": "bc" * 32},
    ],
    ids=["symbol", "start_ns", "end_ns", "rows_sha256"],
)
def test_data_reads_record_content_sha256_changes_with_the_window_or_the_content(changed: dict[str, Any]) -> None:
    before = data_reads_record([_window("TMFC6", 1, 2, "aa" * 32)])
    edited = {**_window("TMFC6", 1, 2, "aa" * 32), **changed}
    after = data_reads_record([edited])
    assert after["content_sha256"] != before["content_sha256"]


def test_data_reads_record_content_sha256_changes_when_the_order_of_reads_changes() -> None:
    first, second = _window("TMFC6", 1, 2, "aa" * 32), _window("TMFD6", 2, 3, "bb" * 32)
    assert data_reads_record([first, second])["content_sha256"] != data_reads_record([second, first])["content_sha256"]


# --- build_run_stamp ----------------------------------------------------------------------

_OLD_STAMP_KEYS = {
    "schema",
    "mode",
    "git_commit",
    "git_dirty",
    "modules_sha256",
    "modules",
    "datasets",
    "config_hash",
    "profile",
    "verdict_rules_version",
    "engine_versions",
    "protocol_sha256",
    "calibration",
}
_ENGINE_DISTRIBUTIONS = {"hftbacktest", "numpy", "numba", "scipy", "pandas", "clickhouse-connect"}


@pytest.fixture(scope="module")
def plain_stamp() -> dict[str, Any]:
    return build_run_stamp(data_paths=[], config_hash="h")


def test_build_run_stamp_without_invocation_or_reads_records_them_as_none(plain_stamp: dict[str, Any]) -> None:
    assert "invocation" in plain_stamp
    assert "data_reads" in plain_stamp
    assert plain_stamp["invocation"] is None
    assert plain_stamp["data_reads"] is None


def test_build_run_stamp_keeps_every_key_it_had_before(plain_stamp: dict[str, Any]) -> None:
    assert _OLD_STAMP_KEYS <= set(plain_stamp)
    assert {"lock_sha256", "invocation", "data_reads"} <= set(plain_stamp)
    assert plain_stamp["schema"] == provenance.RUN_STAMP_SCHEMA
    assert plain_stamp["config_hash"] == "h"


def test_build_run_stamp_lock_sha256_is_the_sha256_of_the_checkouts_uv_lock(
    plain_stamp: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = hashlib.sha256((repo_root() / "uv.lock").read_bytes()).hexdigest()
    assert plain_stamp["lock_sha256"] == expected
    monkeypatch.chdir(tmp_path)  # the checkout's lock, not whatever the cwd holds
    assert build_run_stamp(data_paths=[], config_hash="h")["lock_sha256"] == expected


def test_build_run_stamp_lock_sha256_follows_the_lock_file_of_the_root_it_stamps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "uv.lock").write_bytes(b"version = 1\n")
    monkeypatch.setattr(provenance, "repo_root", lambda: tmp_path)
    stamp = build_run_stamp(data_paths=[], config_hash="h")
    assert stamp["lock_sha256"] == hashlib.sha256(b"version = 1\n").hexdigest()


def test_build_run_stamp_lock_sha256_is_none_when_there_is_no_lock_to_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(provenance, "repo_root", lambda: tmp_path)
    stamp = build_run_stamp(data_paths=[], config_hash="h")
    assert stamp["lock_sha256"] is None


def test_build_run_stamp_lock_sha256_is_none_when_there_is_no_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_checkout() -> Path:
        raise provenance.RepoRootNotFoundError("no checkout")

    monkeypatch.setattr(provenance, "repo_root", _no_checkout)
    stamp = build_run_stamp(data_paths=[], config_hash="h")
    assert stamp["lock_sha256"] is None
    assert stamp["git_commit"] is None


def test_build_run_stamp_stores_invocation_and_data_reads_as_given() -> None:
    invocation = invocation_record(_config(), engine={"engine": "maker_engine"})
    reads = data_reads_record([_read("TMFC6", 1, "aa" * 32)])
    stamp = build_run_stamp(data_paths=[], config_hash="h", invocation=invocation, data_reads=reads)
    assert stamp["invocation"] == invocation
    assert stamp["data_reads"] == reads
    assert stamp["invocation"] is not invocation
    assert stamp["data_reads"] is not reads


def test_build_run_stamp_engine_versions_has_the_six_distributions_and_python(plain_stamp: dict[str, Any]) -> None:
    versions = plain_stamp["engine_versions"]
    assert _ENGINE_DISTRIBUTIONS <= set(versions)
    assert versions["python"]
    assert versions["numpy"] == metadata.version("numpy")
    assert versions["scipy"] == metadata.version("scipy")
    assert versions["pandas"] == metadata.version("pandas")


def test_build_run_stamp_engine_version_of_a_missing_distribution_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def _version(name: str) -> str:
        if name in {"scipy", "clickhouse-connect"}:
            raise metadata.PackageNotFoundError(name)
        return "1.2.3"

    monkeypatch.setattr(provenance.metadata, "version", _version)
    versions = build_run_stamp(data_paths=[], config_hash="h")["engine_versions"]
    assert versions["scipy"] is None
    assert versions["clickhouse-connect"] is None
    assert versions["pandas"] == "1.2.3"
    assert versions["python"]


# --- gate C: _run_stamp and the maker lane's engine settings -------------------------------


def _maker_settings(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "instrument": "TMFC6",
        "fill_model": QueueDepletionFill(queue_fraction=0.5),
        "queue_fraction": 0.5,
        "cost_model": load_cost_profile("TMF"),
        "latency_profile": "r47_maker_shioaji_p95_v2026-04-24_measured",
        "latency": LatencyProfile(place_ns=800_000_000, cancel_ns=800_000_000),
        "roll": None,
        "days": ["2026-03-17"],
    }
    args.update(overrides)
    return _gate_c._maker_engine_settings(**args)


def test_maker_engine_settings_name_every_setting_handed_to_the_engine() -> None:
    settings = _maker_settings()
    assert set(settings) == {
        "engine",
        "instrument",
        "pipeline_mode",
        "fill_model",
        "queue_fraction",
        "cost_model",
        "latency_profile",
        "latency",
        "roll",
        "days",
    }
    assert settings["engine"] == "maker_engine"
    assert settings["pipeline_mode"] == "strict"
    assert settings["instrument"] == "TMFC6"
    assert settings["fill_model"] == QueueDepletionFill(queue_fraction=0.5).label
    assert settings["queue_fraction"] == 0.5
    assert settings["cost_model"] == load_cost_profile("TMF").label
    assert settings["latency_profile"] == "r47_maker_shioaji_p95_v2026-04-24_measured"
    assert settings["roll"] is None
    assert settings["days"] == ["2026-03-17"]


def test_maker_engine_settings_record_the_latency_numbers_of_a_dataclass_profile() -> None:
    settings = _maker_settings(latency=LatencyProfile(place_ns=12_000_000, cancel_ns=34_000_000))
    assert settings["latency"] == {"place_ns": 12_000_000, "cancel_ns": 34_000_000, "profile_id": ""}


def test_maker_engine_settings_record_the_label_a_latency_profile_carries() -> None:
    settings = _maker_settings(latency=LatencyProfile(place_ns=1, cancel_ns=2, profile_id="r47_named"))
    assert settings["latency"] == {"place_ns": 1, "cancel_ns": 2, "profile_id": "r47_named"}


@pytest.mark.parametrize("latency", [None, "r47_profile_name", {"place_ns": 1}, LatencyProfile])
def test_maker_engine_settings_record_no_latency_numbers_for_anything_but_a_profile_instance(latency: Any) -> None:
    assert _maker_settings(latency=latency)["latency"] is None


def test_maker_engine_settings_days_are_a_copy_of_the_days_given() -> None:
    days = ["2026-03-17", "2026-03-18"]
    settings = _maker_settings(days=days)
    assert settings["days"] == days
    assert settings["days"] is not days
    days.append("2026-03-19")
    assert settings["days"] == ["2026-03-17", "2026-03-18"]


def test_maker_engine_settings_are_plain_json_values() -> None:
    roll = {"protocol_id": "front_month_roll_v1", "protocol_sha256": "ab" * 32, "contracts": ["TMFC6", "TMFD6"]}
    settings = _maker_settings(roll=roll)
    assert json.loads(json.dumps(settings)) == settings
    assert settings["roll"] == roll


def test_maker_engine_settings_text_a_model_without_a_label_by_its_string() -> None:
    settings = _maker_settings(fill_model="qdf(0.5)", cost_model="flat")
    assert settings["fill_model"] == "qdf(0.5)"
    assert settings["cost_model"] == "flat"


def test_maker_engine_settings_queue_fraction_is_a_float_so_its_hash_is_one_value() -> None:
    whole, floated = _maker_settings(queue_fraction=1), _maker_settings(queue_fraction=1.0)
    assert isinstance(whole["queue_fraction"], float)
    assert canonical_sha256(whole) == canonical_sha256(floated)


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("instrument", "TMFD6"),
        ("fill_model", QueueDepletionFill(queue_fraction=0.8)),
        ("queue_fraction", 0.8),
        ("cost_model", load_cost_profile("TXF")),
        ("latency_profile", "r47_maker_shioaji_p95_v2026-04-09"),
        ("latency", LatencyProfile(place_ns=800_000_000, cancel_ns=900_000_000)),
        ("roll", {"protocol_id": "front_month_roll_v1", "protocol_sha256": "ab" * 32, "contracts": ["TMFC6"]}),
        ("days", ["2026-03-17", "2026-03-18"]),
        ("days", ["2026-03-18"]),
    ],
)
def test_maker_engine_settings_hash_changes_when_one_setting_changes(change: str, value: Any) -> None:
    base = canonical_sha256(_maker_settings())
    assert canonical_sha256(_maker_settings(**{change: value})) != base


def test_maker_engine_settings_hash_changes_with_the_latency_numbers_under_the_same_profile_name() -> None:
    # The profile file can be edited while keeping its id; the numbers the engine ran with are in the hash.
    fast = _maker_settings(latency_profile="p", latency=LatencyProfile(place_ns=1, cancel_ns=1))
    slow = _maker_settings(latency_profile="p", latency=LatencyProfile(place_ns=2, cancel_ns=1))
    assert canonical_sha256(fast) != canonical_sha256(slow)


def test_maker_engine_settings_hash_is_the_same_for_the_same_settings() -> None:
    assert canonical_sha256(_maker_settings()) == canonical_sha256(_maker_settings())


_AVAILABLE = ["2026-03-16", "2026-03-17", "2026-03-18"]


def test_pinned_days_without_a_pin_run_every_available_day() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[])
    run_days, missing = _gate_c._pinned_days(config, _AVAILABLE)
    assert run_days == _AVAILABLE
    assert run_days is not _AVAILABLE
    assert missing == []


def test_pinned_days_run_only_the_pinned_days() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[], maker_days=("2026-03-17",))
    assert _gate_c._pinned_days(config, _AVAILABLE) == (["2026-03-17"], [])


def test_pinned_days_name_the_pinned_days_the_source_does_not_hold() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[], maker_days=("2026-03-17", "2026-03-30", "2025-01-02"))
    run_days, missing = _gate_c._pinned_days(config, _AVAILABLE)
    assert run_days == ["2026-03-17"]
    assert missing == ["2026-03-30", "2025-01-02"]


def test_pinned_days_with_every_day_missing_run_nothing() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[], maker_days=("2030-01-02",))
    assert _gate_c._pinned_days(config, _AVAILABLE) == ([], ["2030-01-02"])


def test_pinned_days_an_empty_pin_selects_no_day_instead_of_every_day() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[], maker_days=())
    assert _gate_c._pinned_days(config, _AVAILABLE) == ([], [])


def test_pinned_days_run_in_the_source_order_whatever_order_the_pin_lists_them() -> None:
    config = ValidationConfig(alpha_id="a1", data_paths=[], maker_days=("2026-03-18", "2026-03-16"))
    assert _gate_c._pinned_days(config, _AVAILABLE) == (["2026-03-16", "2026-03-18"], [])


def test_pinned_days_a_day_pinned_twice_runs_once_and_is_named_missing_once() -> None:
    config = ValidationConfig(
        alpha_id="a1", data_paths=[], maker_days=("2026-03-17", "2026-03-17", "2030-01-02", "2030-01-02")
    )
    assert _gate_c._pinned_days(config, _AVAILABLE) == (["2026-03-17"], ["2030-01-02"])


def test_run_stamp_records_the_resolved_config_and_the_engine_settings_used() -> None:
    config = _config()
    settings = _maker_settings()
    stamp = _gate_c._run_stamp([], "h", config, engine=settings)
    assert stamp["invocation"]["config"] == config_record(config)
    assert stamp["invocation"]["engine"] == settings
    assert stamp["profile"] == "unit_strict"
    assert stamp["mode"] == "governed"


def test_run_stamp_without_reads_records_none_for_them() -> None:
    assert _gate_c._run_stamp([], "h", _config())["data_reads"] is None


def test_run_stamp_with_a_reads_source_that_has_read_nothing_records_zero_reads_not_none() -> None:
    record = _gate_c._run_stamp([], "h", _config(), data_reads=())["data_reads"]
    assert record is not None
    assert record["n_reads"] == 0
    assert record["rows_hashed"] is False


def test_run_stamp_records_the_reads_it_is_given() -> None:
    reads = (_read("TMFC6", 3, "aa" * 32), _read("TMFD6", 4, "bb" * 32))
    assert _gate_c._run_stamp([], "h", _config(), data_reads=reads)["data_reads"] == data_reads_record(reads)


def test_run_stamp_of_a_config_that_is_not_a_dataclass_records_no_invocation() -> None:
    config = types.SimpleNamespace(profile=None, run_mode="exploratory")
    stamp = _gate_c._run_stamp([], "h", config, engine=_maker_settings())
    assert stamp["invocation"] is None
    assert stamp["mode"] == "exploratory"


# --- gate C: the maker lane end to end ------------------------------------------------------


def _ns(day: dt.date, hh: int, mm: int = 0) -> int:
    return int(dt.datetime.combine(day, dt.time(hh, mm), tzinfo=_TZ).timestamp()) * 1_000_000_000


class _FileLikeSource:
    """A ClickHouseSource stand-in that keeps no read provenance (no ``reads`` attribute)."""

    _host, _port = "fake", 0

    def __init__(self) -> None:
        self.loaded: list[str] = []  # trading days handed to the engine, single-contract path
        self.windows: list[str] = []  # contracts whose window was handed to the engine, rolled path

    def health_check(self) -> None:
        return None

    def available_dates(self, symbol: str) -> list[str]:
        return list(_AVAILABLE)

    def load_day(self, symbol: str, date: str) -> list[TickData]:
        self.loaded.append(date)
        day = dt.date.fromisoformat(date)
        return self._events(_ns(day, 9))

    def available_local_slots(self, root: str, tz: str, split_minute: int) -> list[tuple[dt.date, bool]]:
        return [(dt.date(2026, 3, d), False) for d in (17, 18, 19)]

    def load_window(self, symbol: str, start_ns: int, end_ns: int) -> list[TickData]:
        self.windows.append(symbol)
        return self._events(start_ns)

    @staticmethod
    def _events(start_ns: int) -> list[TickData]:
        t = start_ns + 60_000_000_000
        quote = TickData(t, 20000 * _SCALE, 20010 * _SCALE, 1, 1, 0, 0, False, _SCALE)
        trade = TickData(t + 1_000_000, 0, 0, 0, 0, 20000 * _SCALE, 5, True, _SCALE)
        return [quote, trade]


_FAKE_READS = (
    {
        "reader": "governed_ck_reader_v1",
        "symbol": "TMFC6",
        "start_ns": 1,
        "end_ns": 2,
        "rows_out": 2,
        "rows_sha256": "aa" * 32,
    },
    {
        "reader": "governed_ck_reader_v1",
        "symbol": "TMFC6",
        "start_ns": 2,
        "end_ns": 3,
        "rows_out": 3,
        "rows_sha256": "bb" * 32,
    },
)


class _ReadingSource(_FileLikeSource):
    """The same source with the provenance of two reads, as ``ClickHouseSource.reads`` exposes it."""

    reads = _FAKE_READS


class _Strategy:
    def set_active_symbol(self, symbol: str) -> None:
        return None

    def on_tick(self, tick: TickData) -> list:
        from hft_platform.contracts.maker_actions import Hold

        return [Hold()]

    def on_fill(self, side: str, price: int, mid_price: float) -> None:
        return None


def _runtime(source: Any, engine_calls: list[tuple[str, dict[str, Any]]]) -> types.SimpleNamespace:
    class _SpyEngine(MakerEngine):
        """The real engine; it only notes which run method the lane called and with what."""

        def run(self, *args: Any, **kwargs: Any) -> Any:
            engine_calls.append(("run", dict(kwargs)))
            return super().run(*args, **kwargs)

        def run_rolled(self, *args: Any, **kwargs: Any) -> Any:
            engine_calls.append(("run_rolled", dict(kwargs)))
            return super().run_rolled(*args, **kwargs)

    maker_runtime = types.SimpleNamespace(
        load_cost_profile=load_cost_profile,
        queue_depletion_fill=QueueDepletionFill,
        clickhouse_source=lambda: source,
        latency_profile=LatencyProfile,
        maker_engine=_SpyEngine,
        rolled_schedule=rolled_series.schedule_from_source,
    )

    def _scorecard(payload: dict[str, Any], **_kw: Any) -> types.SimpleNamespace:
        return types.SimpleNamespace(to_dict=lambda: dict(payload, signals=None))

    return types.SimpleNamespace(
        hft_native_runner=None,
        ensure_hftbt_npz=None,
        backtest_config=None,
        walk_forward_config=None,
        compute_scorecard=_scorecard,
        load_maker_runtime=lambda: maker_runtime,
    )


def _run_maker(
    base: Path,
    source: Any,
    *,
    instrument: str = "TMFC6",
    latency_profile: str = "r47_maker_shioaji_p95_v2026-04-24_measured",
    config: ValidationConfig | None = None,
    expect_run: bool = True,
) -> types.SimpleNamespace:
    base.mkdir(parents=True, exist_ok=True)
    manifest = types.SimpleNamespace(
        alpha_id="maker_x", strategy_type="maker", instrument=instrument, latency_profile=latency_profile
    )
    alpha = types.SimpleNamespace(manifest=manifest, create_maker_strategy=_Strategy)
    config = config or ValidationConfig(alpha_id="maker_x", data_paths=[])
    engine_calls: list[tuple[str, dict[str, Any]]] = []
    report, run_id, config_hash, _scorecard_path, meta_path = _gate_c.run_gate_c(
        alpha, config, base, [], base, runtime=_runtime(source, engine_calls)
    )
    run = types.SimpleNamespace(
        report=report,
        run_id=run_id,
        config_hash=config_hash,
        engine_calls=engine_calls,
        source=source,
        base=base,
        meta=None,
        stamp=None,
    )
    if expect_run:
        assert run_id, report.details
        run.meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
        run.stamp = run.meta["run_stamp"]
    return run


def test_maker_run_stamp_records_the_engine_settings_it_ran_with(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _ReadingSource())
    engine = run.stamp["invocation"]["engine"]
    assert engine["engine"] == "maker_engine"
    assert engine["instrument"] == "TMFC6"
    assert engine["pipeline_mode"] == "strict"
    assert engine["fill_model"] == QueueDepletionFill(queue_fraction=0.5).label
    assert engine["queue_fraction"] == 0.5
    assert engine["cost_model"] == load_cost_profile("TMFC6").label
    assert engine["latency_profile"] == "r47_maker_shioaji_p95_v2026-04-24_measured"
    assert engine["roll"] is None
    assert engine["days"] == _AVAILABLE


def test_maker_run_stamp_records_the_latency_numbers_the_engine_ran_with(tmp_path: Path) -> None:
    from hft_platform.alpha.latency_profiles import resolve_profile

    name = "r47_maker_shioaji_p95_v2026-04-24_measured"
    resolved = resolve_profile(name)
    run = _run_maker(tmp_path, _ReadingSource(), latency_profile=name)
    assert run.stamp["invocation"]["engine"]["latency"] == {
        "place_ns": int(float(resolved["submit_ack_latency_ms"]) * 1_000_000),
        "cancel_ns": int(float(resolved["cancel_ack_latency_ms"]) * 1_000_000),
        "profile_id": "",
    }


def test_maker_run_stamp_records_the_resolved_validation_config(tmp_path: Path) -> None:
    config = ValidationConfig(alpha_id="maker_x", data_paths=[], is_oos_split=0.55, reproduces="run-0")
    run = _run_maker(tmp_path, _ReadingSource(), config=config)
    assert run.stamp["invocation"]["config"] == config_record(config)
    assert run.stamp["invocation"]["config"]["is_oos_split"] == 0.55
    assert all(isinstance(arg, str) for arg in run.stamp["invocation"]["argv"])


def test_maker_run_config_hash_is_the_hash_of_the_engine_settings_and_not_empty(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _ReadingSource())
    expected = canonical_sha256(run.stamp["invocation"]["engine"])
    assert expected
    assert run.stamp["config_hash"] == expected


def test_maker_run_config_hash_is_the_same_value_wherever_the_run_reports_it(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _ReadingSource())
    expected = canonical_sha256(run.stamp["invocation"]["engine"])
    assert run.report.details["config_hash"] == expected
    assert run.config_hash == expected
    assert run.meta["config_hash"] == expected


def test_maker_run_config_hash_changes_when_the_engine_settings_change(tmp_path: Path) -> None:
    first = _run_maker(tmp_path / "first", _ReadingSource(), instrument="TMFC6")
    second = _run_maker(tmp_path / "second", _ReadingSource(), instrument="TMFD6")
    again = _run_maker(tmp_path / "again", _ReadingSource(), instrument="TMFC6")
    assert first.config_hash != second.config_hash
    assert first.config_hash == again.config_hash  # a rerun on the same settings has the same hash
    assert first.run_id != again.run_id


def test_maker_run_config_hash_follows_the_latency_profile_the_engine_was_given(tmp_path: Path) -> None:
    measured = _run_maker(
        tmp_path / "m", _ReadingSource(), latency_profile="r47_maker_shioaji_p95_v2026-04-24_measured"
    )
    other = _run_maker(tmp_path / "o", _ReadingSource(), latency_profile="r47_maker_shioaji_p95_v2026-04-09")
    assert other.stamp["invocation"]["engine"]["latency_profile"] == "r47_maker_shioaji_p95_v2026-04-09"
    assert other.config_hash != measured.config_hash


def test_maker_run_on_a_rolled_instrument_stamps_the_roll_into_the_engine_settings(tmp_path: Path) -> None:
    run = _run_maker(tmp_path / "rolled", _ReadingSource(), instrument="TMF_frontmonth")
    single = _run_maker(tmp_path / "single", _ReadingSource(), instrument="TMFC6")
    roll = run.stamp["invocation"]["engine"]["roll"]
    assert roll["protocol_id"] == "front_month_roll_v1"
    assert roll["protocol_sha256"] == run.stamp["protocol_sha256"]
    assert roll["contracts"] == ["TMFC6", "TMFD6"]
    assert run.stamp["config_hash"] == canonical_sha256(run.stamp["invocation"]["engine"])
    assert run.config_hash != single.config_hash


def test_maker_run_stamp_data_reads_reflect_the_reads_the_source_made(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _ReadingSource())
    reads = run.stamp["data_reads"]
    assert reads == data_reads_record(_FAKE_READS)
    assert reads["n_reads"] == 2
    assert reads["rows_out"] == 5
    assert reads["rows_hashed"] is True
    assert [r["rows_sha256"] for r in reads["reads"]] == ["aa" * 32, "bb" * 32]
    assert reads["content_sha256"] == canonical_sha256([["TMFC6", 1, 2, "aa" * 32], ["TMFC6", 2, 3, "bb" * 32]])


def test_maker_run_stamp_data_reads_is_none_for_a_source_that_keeps_no_reads(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _FileLikeSource())
    assert not hasattr(_FileLikeSource(), "reads")
    assert "data_reads" in run.stamp
    assert run.stamp["data_reads"] is None
    assert run.stamp["invocation"]["engine"]["engine"] == "maker_engine"  # the rest is still recorded


def test_maker_run_stamp_data_reads_digest_follows_the_row_content_of_the_reads(tmp_path: Path) -> None:
    class _ChangedSource(_FileLikeSource):
        reads = (_FAKE_READS[0], {**_FAKE_READS[1], "rows_sha256": "bc" * 32})

    same = _run_maker(tmp_path / "same", _ReadingSource())
    changed = _run_maker(tmp_path / "changed", _ChangedSource())
    assert changed.stamp["data_reads"]["sha256"] != same.stamp["data_reads"]["sha256"]
    assert changed.stamp["data_reads"]["content_sha256"] != same.stamp["data_reads"]["content_sha256"]
    assert changed.stamp["config_hash"] == same.stamp["config_hash"]  # same settings, different data


# --- gate C: the trading days a maker run is fixed to ----------------------------------------


def _pinned(*days: str) -> ValidationConfig:
    return ValidationConfig(alpha_id="maker_x", data_paths=[], maker_days=days)


def _day_of(row: dict[str, Any]) -> str:
    return str(row["date"])


def test_maker_run_without_a_pin_runs_and_records_every_day_the_source_holds(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source)
    assert run.stamp["invocation"]["engine"]["days"] == _AVAILABLE
    assert source.loaded == _AVAILABLE
    assert [_day_of(r) for r in run.report.details["daily_pnl"]] == _AVAILABLE
    assert [(name, kwargs["dates"]) for name, kwargs in run.engine_calls] == [("run", _AVAILABLE)]


def test_maker_run_with_a_pin_hands_the_engine_only_the_pinned_days_and_records_them(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source, config=_pinned("2026-03-17"))
    assert [(name, kwargs["dates"]) for name, kwargs in run.engine_calls] == [("run", ["2026-03-17"])]
    assert source.loaded == ["2026-03-17"]
    assert [_day_of(r) for r in run.report.details["daily_pnl"]] == ["2026-03-17"]
    assert run.stamp["invocation"]["engine"]["days"] == ["2026-03-17"]
    assert run.stamp["invocation"]["config"]["maker_days"] == ["2026-03-17"]


def test_maker_run_config_hash_follows_the_days_it_was_fixed_to(tmp_path: Path) -> None:
    unpinned = _run_maker(tmp_path / "all", _ReadingSource())
    one = _run_maker(tmp_path / "one", _ReadingSource(), config=_pinned("2026-03-17"))
    again = _run_maker(tmp_path / "again", _ReadingSource(), config=_pinned("2026-03-17"))
    assert one.config_hash != unpinned.config_hash
    assert one.config_hash == again.config_hash
    # Pinning every day the source holds is the same run as not pinning.
    every = _run_maker(tmp_path / "every", _ReadingSource(), config=_pinned(*_AVAILABLE))
    assert every.config_hash == unpinned.config_hash


def test_maker_run_pinned_to_a_day_the_source_does_not_hold_is_invalid_and_runs_no_engine(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source, config=_pinned("2026-03-17", "2030-01-02"), expect_run=False)
    assert run.report.passed is False
    assert run.report.details["verdict"]["verdict"] == "INVALID"
    assert run.report.details["error"] == "pinned_days_missing"
    assert run.report.details["missing"] == ["2030-01-02"]
    assert run.report.details["gate_c_checks"][0]["name"] == "gate_c.maker_days"
    assert (run.run_id, run.config_hash) == ("", "")
    assert run.engine_calls == []
    assert source.loaded == []
    assert not (tmp_path / "runs").exists()


def test_maker_run_with_an_empty_pin_is_invalid_and_runs_no_engine(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source, config=_pinned(), expect_run=False)
    assert run.report.passed is False
    assert run.report.details["verdict"]["verdict"] == "INVALID"
    assert run.report.details["error"] == "pinned_days_empty"
    assert run.report.details["gate_c_checks"][0]["name"] == "gate_c.maker_days"
    assert run.engine_calls == []
    assert source.loaded == []


def test_maker_run_with_a_pin_out_of_order_runs_the_days_in_the_source_order(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source, config=_pinned("2026-03-18", "2026-03-16", "2026-03-18"))
    assert run.engine_calls[0][1]["dates"] == ["2026-03-16", "2026-03-18"]
    assert run.stamp["invocation"]["engine"]["days"] == ["2026-03-16", "2026-03-18"]


def test_maker_run_on_a_rolled_instrument_without_a_pin_records_every_scheduled_day(tmp_path: Path) -> None:
    run = _run_maker(tmp_path, _ReadingSource(), instrument="TMF_frontmonth")
    assert run.stamp["invocation"]["engine"]["days"] == ["2026-03-17", "2026-03-18", "2026-03-19"]
    assert [_day_of(r) for r in run.report.details["daily_pnl"]] == ["2026-03-17", "2026-03-18", "2026-03-19"]
    assert [name for name, _ in run.engine_calls] == ["run_rolled"]


def test_maker_run_on_a_rolled_instrument_with_a_pin_runs_only_the_pinned_days(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(tmp_path, source, instrument="TMF_frontmonth", config=_pinned("2026-03-19"))
    scheduled = run.engine_calls[0][1]["schedule"]
    assert [d.trading_day.isoformat() for d in scheduled.days] == ["2026-03-19"]
    assert [_day_of(r) for r in run.report.details["daily_pnl"]] == ["2026-03-19"]
    assert run.stamp["invocation"]["engine"]["days"] == ["2026-03-19"]
    # The roll record describes the series that ran: only the contract quoted on the pinned day.
    assert run.report.details["roll"]["contracts"] == ["TMFD6"]
    assert run.stamp["invocation"]["engine"]["roll"]["contracts"] == ["TMFD6"]
    assert set(source.windows) == {"TMFD6"}


def test_maker_run_on_a_rolled_instrument_pinned_to_a_day_outside_the_schedule_is_invalid(tmp_path: Path) -> None:
    source = _ReadingSource()
    run = _run_maker(
        tmp_path, source, instrument="TMF_frontmonth", config=_pinned("2026-03-18", "2026-03-31"), expect_run=False
    )
    assert run.report.details["verdict"]["verdict"] == "INVALID"
    assert run.report.details["error"] == "pinned_days_missing"
    assert run.report.details["missing"] == ["2026-03-31"]
    assert run.engine_calls == []
    assert source.windows == []
    assert run.run_id == ""


# --- validation: a rerun is sealed with its link and appends no verdict event ---------------------


def _report(gate: str, passed: bool, **details: Any) -> GateReport:
    return GateReport(gate=gate, passed=passed, details=dict(details))


@dataclasses.dataclass(frozen=True)
class _Profile:
    """A profile with content to hash: what a governed run resolves (``config_record`` hashes dataclasses only)."""

    name: str = "vm_ul6_strict_v2"
    floor: float = 1.0


def _original_config(**fields: Any) -> ValidationConfig:
    """The config the sealed original of these tests recorded."""
    return ValidationConfig(**{"alpha_id": "a1", "data_paths": [], "profile": _Profile(), **fields})


def _rerun_config(run_id: str = "abc", **fields: Any) -> ValidationConfig:
    """A config that repeats ``run_id`` and is otherwise the one :func:`_original_config` recorded."""
    return _original_config(reproduces=run_id, **fields)


_NO_ENGINE: Any = object()


def _seal_original_run(
    root: Path,
    run_id: str,
    *,
    alpha_id: str = "a1",
    commit: str | None = "c0ffee",
    reproduces: str | None = None,
    config: ValidationConfig | None = None,
    record_config: bool = True,
    engine: Any = None,
) -> Path:
    """A sealed governed run under ``root``: the run a rerun names in ``reproduces``.

    It recorded ``config`` (default: :func:`_original_config`) and ``engine`` settings; ``record_config=False``
    makes it a run stamped before invocations were recorded.
    """
    run_dir = root / "runs" / run_id
    run_dir.mkdir(parents=True)
    run_stamp: dict[str, Any] = {"git_commit": commit, "git_dirty": False}
    if record_config:
        run_stamp["invocation"] = {"argv": [], "config": config_record(config or _original_config()), "engine": engine}
    stamp = {"run_stamp": run_stamp}
    (run_dir / "meta.json").write_text(json.dumps(stamp), encoding="utf-8")
    extra: dict[str, Any] = {"run_id": run_id}
    if reproduces:
        extra["reproduces"] = reproduces
    EvidenceWriter(root).seal(run_dir, alpha_id=alpha_id, mode=RunMode.GOVERNED, extra=extra)
    return run_dir


@pytest.fixture
def governed_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> types.SimpleNamespace:
    """``run_alpha_validation`` with stubbed gates, a clean fake tree state and an evidence root."""
    root = tmp_path / "evidence"
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(root))
    monkeypatch.setattr(validation, "git_state", lambda _root: ("c0ffee", False))
    alpha = types.SimpleNamespace(manifest=types.SimpleNamespace(alpha_id="a1"))
    registry = types.SimpleNamespace(discover=lambda _path: {"a1": alpha})
    monkeypatch.setattr("hft_platform.alpha.discovery.AlphaDiscoveryRegistry", lambda: registry)
    gate_a_calls: list[str] = []

    def _gate_a_stub(*_a, **_k):
        gate_a_calls.append("a")
        return _report("Gate A", True)

    def _gate_c_stub(_alpha, _config, _root, _data, experiments_base, runtime=None):
        meta = ExperimentTracker(base_dir=experiments_base).log_run(
            run_id="run-1",
            alpha_id="a1",
            config_hash="h",
            data_paths=[],
            metrics={},
            gate_status={},
            scorecard_payload={},
            backtest_report_payload={},
            run_stamp={"git_commit": "c0ffee", "git_dirty": False},
        )
        report = _report("Gate C", False, verdict={"verdict": "NEEDS-MORE-DAYS"})
        return report, "run-1", "h", str(meta.parent / "scorecard.json"), str(meta)

    monkeypatch.setattr(validation, "run_gate_a", _gate_a_stub)
    monkeypatch.setattr(validation, "run_gate_b", lambda **_k: _report("Gate B", True))
    monkeypatch.setattr(validation, "run_gate_c", _gate_c_stub)

    def _config(**overrides: Any) -> ValidationConfig:
        cfg: dict[str, Any] = {
            "alpha_id": "a1",
            "data_paths": [],
            "project_root": str(tmp_path),
            "experiments_dir": str(root),
            "run_mode": "governed",
            "profile": _Profile(),
        }
        cfg.update(overrides)
        return ValidationConfig(**cfg)

    def _run(*, original: dict[str, Any] | None = None, seal: bool = True, **overrides: Any) -> types.SimpleNamespace:
        """Run once; a config with ``reproduces`` first gets the sealed original it names (``original`` tunes it)."""
        if overrides.get("reproduces") and seal:
            _seal_original_run(root, str(overrides["reproduces"]), **{"config": _config(), **(original or {})})
        validation.run_alpha_validation(_config(**overrides))
        paths = [root / "runs" / "run-1" / "manifest.json", *sorted(root.glob("validations/a1/*/manifest.json"))]
        manifests = {p.relative_to(root).as_posix(): json.loads(p.read_text(encoding="utf-8")) for p in paths}
        return types.SimpleNamespace(root=root, events=list(EvidenceWriter(root).read_verdicts()), manifests=manifests)

    return types.SimpleNamespace(run=_run, config=_config, root=root, gate_a_calls=gate_a_calls)


def test_governed_run_that_reproduces_another_carries_the_link_on_both_manifests(governed_run) -> None:
    published = governed_run.run(reproduces="abc")
    assert len(published.manifests) == 2
    assert all(m["reproduces"] == "abc" for m in published.manifests.values())


def test_governed_run_with_a_link_keeps_the_rest_of_its_manifests(governed_run) -> None:
    published = governed_run.run(reproduces="abc")
    run_manifest = published.manifests["runs/run-1/manifest.json"]
    assert run_manifest["run_id"] == "run-1"
    assert run_manifest["alpha_id"] == "a1"
    assert run_manifest["run_stamp_sha256"] == canonical_sha256({"git_commit": "c0ffee", "git_dirty": False})
    assert EvidenceWriter.verify(published.root / "runs" / "run-1") == []


def test_governed_run_that_reproduces_another_appends_no_verdict_event(governed_run) -> None:
    published = governed_run.run(reproduces="abc")
    assert published.events == []
    assert not (published.root / evidence.LEDGER_RELPATH).exists()


def test_governed_run_that_reproduces_another_leaves_the_verdict_ledger_as_it_was(governed_run) -> None:
    governed_run.root.mkdir(parents=True)
    writer = EvidenceWriter(governed_run.root)
    writer.append_verdict({"alpha_id": "a1", "stage": "gate_c", "passed": True, "run_id": "abc"}, mode=RunMode.GOVERNED)
    before = writer.ledger_path.read_bytes()
    governed_run.run(reproduces="abc")
    assert writer.ledger_path.read_bytes() == before


def test_governed_run_that_reproduces_nothing_appends_one_event_per_gate_without_a_link(governed_run) -> None:
    published = governed_run.run(reproduces=None)
    assert [e["stage"] for e in published.events] == ["gate_a", "gate_b", "gate_c"]
    assert all("reproduces" not in e for e in published.events)
    assert published.events[2]["verdict"] == "NEEDS-MORE-DAYS"
    assert all(e["run_id"] == "run-1" and e["git_commit"] == "c0ffee" for e in published.events)


def test_governed_run_that_reproduces_nothing_carries_no_link_on_manifests(governed_run) -> None:
    published = governed_run.run(reproduces=None)
    assert len(published.manifests) == 2
    assert all("reproduces" not in m for m in published.manifests.values())


def test_validation_config_reproduces_defaults_to_none() -> None:
    assert ValidationConfig(alpha_id="a1", data_paths=[]).reproduces is None


def test_exploratory_run_that_names_a_run_to_reproduce_is_refused_before_anything_starts(governed_run) -> None:
    with pytest.raises(ValueError, match="only a governed run can repeat it"):
        governed_run.run(run_mode="exploratory", reproduces="abc", seal=False)
    assert governed_run.gate_a_calls == []
    assert not (governed_run.root / "validations").exists()
    assert not (governed_run.root / "runs").exists()


def test_governed_run_that_reproduces_a_missing_run_is_refused_before_any_gate_runs(governed_run) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="no sealed run with a readable manifest and meta.json"):
        governed_run.run(reproduces="never-sealed", seal=False)
    assert governed_run.gate_a_calls == []
    assert not (governed_run.root / "validations").exists()
    assert not (governed_run.root / "runs" / "run-1").exists()
    assert not (governed_run.root / evidence.LEDGER_RELPATH).exists()


def test_governed_run_that_reproduces_a_run_of_another_alpha_is_refused(governed_run) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="is a run of 'other_alpha', not of 'a1'"):
        governed_run.run(reproduces="abc", original={"alpha_id": "other_alpha"})
    assert governed_run.gate_a_calls == []


def test_governed_run_that_reproduces_a_rerun_is_refused(governed_run) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="is itself a rerun"):
        governed_run.run(reproduces="abc", original={"reproduces": "first"})
    assert governed_run.gate_a_calls == []


def test_governed_run_that_reproduces_a_run_of_other_code_is_refused(governed_run) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="a new evaluation, not a rerun"):
        governed_run.run(reproduces="abc", original={"commit": "deadbeef"})
    assert governed_run.gate_a_calls == []


@pytest.mark.parametrize("run_id", ["../abc", "a/b", "/abs/run", "."])
def test_governed_run_that_reproduces_something_that_is_not_a_run_id_is_refused(governed_run, run_id: str) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="is not a run id"):
        governed_run.run(reproduces=run_id, seal=False)
    assert governed_run.gate_a_calls == []


def test_governed_run_that_reproduces_the_parent_directory_is_refused_as_not_a_run_id(governed_run) -> None:
    with pytest.raises(evidence.GovernedRunRefused, match="is not a run id"):
        governed_run.run(reproduces="..", seal=False)
    assert governed_run.gate_a_calls == []


def test_rerun_refusals_of_a_run_that_may_be_repeated_is_empty(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc")
    config = _rerun_config("abc")
    assert validation._rerun_refusals(tmp_path, config, "c0ffee") == []


@pytest.mark.parametrize("missing", ["manifest.json", "meta.json"])
def test_rerun_refusals_name_a_run_whose_sealed_files_are_not_both_readable(tmp_path: Path, missing: str) -> None:
    run_dir = _seal_original_run(tmp_path, "abc")
    (run_dir / missing).unlink()
    config = _rerun_config("abc")
    (reason,) = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert "no sealed run with a readable manifest and meta.json" in reason


@pytest.mark.parametrize("broken", ["manifest.json", "meta.json"])
def test_rerun_refusals_name_a_run_whose_sealed_file_is_not_json(tmp_path: Path, broken: str) -> None:
    run_dir = _seal_original_run(tmp_path, "abc")
    (run_dir / broken).write_text("{not json", encoding="utf-8")
    config = _rerun_config("abc")
    (reason,) = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert "no sealed run with a readable manifest and meta.json" in reason


def test_rerun_refusals_name_every_reason_at_once(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", alpha_id="other_alpha", commit="deadbeef", reproduces="first")
    config = _rerun_config("abc")
    reasons = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert len(reasons) == 3
    assert any("is a run of 'other_alpha'" in r for r in reasons)
    assert any("is itself a rerun" in r for r in reasons)
    assert any("ran on commit deadbeef, this checkout is on c0ffee" in r for r in reasons)


def test_rerun_refusals_refuse_an_original_that_recorded_no_config(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", record_config=False)
    (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc"), "c0ffee")
    assert "did not record its config" in reason


@pytest.mark.parametrize(
    ("field", "value"),
    [("is_oos_split", 0.55), ("data_paths", ["other.npz"]), ("signal_threshold", 0.9), ("run_mode", "governed")],
)
def test_rerun_refusals_name_the_config_field_that_differs_from_the_original(
    tmp_path: Path, field: str, value: Any
) -> None:
    _seal_original_run(tmp_path, "abc")
    assert getattr(_original_config(), field) != value
    (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc", **{field: value}), "c0ffee")
    assert reason == f"config differs from the one 'abc' recorded in: {field}"


def test_rerun_refusals_name_every_differing_config_field_in_one_reason(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc")
    config = _rerun_config("abc", is_oos_split=0.55, signal_threshold=0.9)
    (reason,) = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert reason.endswith("recorded in: is_oos_split, signal_threshold")


def test_rerun_refusals_refuse_a_profile_of_the_same_name_with_other_content(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc")
    config = _rerun_config("abc", profile=_Profile(floor=0.5))
    assert config.profile.name == _original_config().profile.name
    (reason,) = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert reason.endswith("recorded in: profile")


@pytest.mark.parametrize("profile", [None, types.SimpleNamespace(name="vm_ul6_strict_v2")])
def test_rerun_refusals_refuse_an_original_whose_profile_content_was_not_recorded(tmp_path: Path, profile: Any) -> None:
    # Both sides agree (same name, no hash on either): equal records, and still not shown to be the same rules.
    _seal_original_run(tmp_path, "abc", config=_original_config(profile=profile))
    (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc", profile=profile), "c0ffee")
    assert "did not record its profile's content" in reason


def test_rerun_refusals_allow_a_rerun_from_another_checkout_path_and_evidence_root(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", config=_original_config(project_root="/a", experiments_dir="/a/ev"))
    config = _rerun_config("abc", project_root="/b", experiments_dir="/b/ev")
    assert validation._rerun_refusals(tmp_path, config, "c0ffee") == []


_DAYS_RAN = ["2026-03-17", "2026-03-18"]


def test_rerun_refusals_allow_a_maker_rerun_pinned_to_the_days_the_original_ran(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", engine={"engine": "maker_engine", "days": _DAYS_RAN})
    config = _rerun_config("abc", maker_days=tuple(_DAYS_RAN))
    assert validation._rerun_refusals(tmp_path, config, "c0ffee") == []


@pytest.mark.parametrize(
    "pinned",
    [None, (), ("2026-03-17",), ("2026-03-18", "2026-03-17"), ("2026-03-17", "2026-03-18", "2026-03-19")],
)
def test_rerun_refusals_refuse_a_maker_rerun_not_pinned_to_exactly_the_days_the_original_ran(
    tmp_path: Path, pinned: tuple[str, ...] | None
) -> None:
    _seal_original_run(tmp_path, "abc", engine={"engine": "maker_engine", "days": _DAYS_RAN})
    (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc", maker_days=pinned), "c0ffee")
    assert reason == "maker_days are not the 2 trading days 'abc' ran on"


def test_rerun_refusals_refuse_an_original_whose_engine_settings_lack_its_days(tmp_path: Path) -> None:
    # A maker run stamped before the days were recorded: nothing says which days to repeat.
    _seal_original_run(tmp_path, "abc", engine={"engine": "maker_engine"})
    for pinned in (None, tuple(_DAYS_RAN)):
        (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc", maker_days=pinned), "c0ffee")
        assert reason == "reproduces 'abc' recorded engine settings without its trading days"


def test_rerun_refusals_refuse_pinned_days_for_an_original_without_engine_settings(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", engine=None)
    (reason,) = validation._rerun_refusals(tmp_path, _rerun_config("abc", maker_days=tuple(_DAYS_RAN)), "c0ffee")
    assert reason == "maker_days are pinned but 'abc' recorded no trading days"


def test_governed_run_that_reproduces_a_run_with_another_config_is_refused_before_any_gate_runs(governed_run) -> None:
    with pytest.raises(
        evidence.GovernedRunRefused, match="config differs from the one 'abc' recorded in: is_oos_split"
    ):
        governed_run.run(reproduces="abc", is_oos_split=0.55)
    assert governed_run.gate_a_calls == []
    assert not (governed_run.root / "validations").exists()
    assert not (governed_run.root / "runs" / "run-1").exists()
    assert not (governed_run.root / evidence.LEDGER_RELPATH).exists()
    assert not (governed_run.root / evidence.HOLDOUT_ACCESS_RELPATH).exists()


@pytest.mark.parametrize("commit", [None, ""])
def test_rerun_refusals_refuse_a_checkout_whose_commit_is_unknown(tmp_path: Path, commit: str | None) -> None:
    _seal_original_run(tmp_path, "abc", commit=None)
    config = _rerun_config("abc")
    (reason,) = validation._rerun_refusals(tmp_path, config, commit)
    assert "a new evaluation, not a rerun" in reason


def test_rerun_refusals_refuse_an_original_whose_stamp_names_no_commit(tmp_path: Path) -> None:
    _seal_original_run(tmp_path, "abc", commit=None)
    config = _rerun_config("abc")
    (reason,) = validation._rerun_refusals(tmp_path, config, "c0ffee")
    assert "ran on commit None" in reason


# --- evidence: the holdout read of a rerun -----------------------------------------------------


def _holdout_gate_c(key: str) -> GateReport:
    return GateReport(gate="Gate C", passed=False, details={"fill_backtest": {"holdout": {"key": key}}})


def _read_holdout(writer: EvidenceWriter, run_id: str, *, reproduces: str | None = None) -> dict[str, Any]:
    return writer.record_holdout_access(
        holdout_key="k1", alpha_id="a1", run_id=run_id, mode=RunMode.GOVERNED, reproduces=reproduces
    )


def test_holdout_read_of_a_rerun_is_recorded_with_the_run_it_repeats(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    _read_holdout(writer, "r1")
    _read_holdout(writer, "r2", reproduces="r1")
    first, second = list(writer.read_holdout_accesses())
    assert "reproduces" not in first
    assert second["reproduces"] == "r1"
    assert (second["run_id"], second["alpha_id"], second["holdout_key"]) == ("r2", "a1", "k1")


def test_holdout_read_of_a_rerun_is_not_counted_as_a_look_by_later_reads(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    _read_holdout(writer, "r1")
    _read_holdout(writer, "r2", reproduces="r1")
    _read_holdout(writer, "r3", reproduces="r1")
    access = _read_holdout(writer, "r4")
    assert access["prior_reads"] == 1
    assert access["prior_reads_any_alpha"] == 1
    assert access["prior_run_ids"] == ["r1"]
    assert access["reused"] is True
    assert access["prior_reruns"] == 2


def test_holdout_read_of_a_rerun_whose_original_never_read_the_holdout_is_a_look(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    first = _read_holdout(writer, "r2", reproduces="r1")
    assert first["repeat_of_recorded_read"] is False
    (record,) = list(writer.read_holdout_accesses())
    assert record["reproduces"] == "r1"
    assert record["new_look"] is True
    access = _read_holdout(writer, "r3")
    assert access["prior_reads"] == 1
    assert access["prior_reads_any_alpha"] == 1
    assert access["prior_run_ids"] == ["r2"]
    assert access["reused"] is True
    assert access["prior_reruns"] == 0


def test_holdout_read_of_a_rerun_on_another_holdout_than_its_original_read_is_a_look(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    _read_holdout(writer, "r1")
    moved = writer.record_holdout_access(
        holdout_key="k2", alpha_id="a1", run_id="r2", mode=RunMode.GOVERNED, reproduces="r1"
    )
    assert moved["repeat_of_recorded_read"] is False
    later = writer.record_holdout_access(holdout_key="k2", alpha_id="a1", run_id="r3", mode=RunMode.GOVERNED)
    assert later["prior_reads"] == 1
    assert later["prior_run_ids"] == ["r2"]
    assert later["reused"] is True
    assert later["prior_reruns"] == 0


def test_holdout_read_of_a_rerun_that_repeats_a_recorded_read_says_so(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    assert _read_holdout(writer, "r1")["repeat_of_recorded_read"] is None
    repeat = _read_holdout(writer, "r2", reproduces="r1")
    assert repeat["repeat_of_recorded_read"] is True
    assert "new_look" not in list(writer.read_holdout_accesses())[1]


def test_holdout_read_that_names_a_repeat_as_its_original_is_a_look(tmp_path: Path) -> None:
    # r2 repeated r1's read; r3 naming r2 has no first read of r2 to repeat.
    writer = EvidenceWriter(tmp_path / "ev")
    _read_holdout(writer, "r1")
    _read_holdout(writer, "r2", reproduces="r1")
    chained = _read_holdout(writer, "r3", reproduces="r2")
    assert chained["repeat_of_recorded_read"] is False
    assert _read_holdout(writer, "r4")["prior_run_ids"] == ["r1", "r3"]


def test_holdout_read_without_a_link_counts_no_reruns(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    _read_holdout(writer, "r1")
    assert _read_holdout(writer, "r2")["prior_reruns"] == 0


def test_governed_validation_passes_the_link_to_the_holdout_log(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    config = ValidationConfig(alpha_id="a1", data_paths=[], run_mode="governed", reproduces="r1")
    plain = ValidationConfig(alpha_id="a1", data_paths=[], run_mode="governed")
    validation._record_holdout_access(writer, plain, _holdout_gate_c("k1"), "r1")
    validation._record_holdout_access(writer, config, _holdout_gate_c("k1"), "r2")
    first, second = list(writer.read_holdout_accesses())
    assert "reproduces" not in first
    assert second["reproduces"] == "r1"


# --- evidence: reproduction events --------------------------------------------------------


def _event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "alpha_id": "a1",
        "original_run_id": "run-1",
        "rerun_run_id": "run-2",
        "outcome": "REPRODUCED",
    }
    event.update(overrides)
    return event


def _file(writer: EvidenceWriter) -> Path:
    return writer.root / REPRODUCTIONS_RELPATH


def test_reproduction_outcomes_are_the_three_the_ledger_knows() -> None:
    assert REPRODUCTION_OUTCOMES == ("REPRODUCED", "NOT_REPRODUCED", "INPUTS_CHANGED")
    assert REPRODUCTIONS_RELPATH == "ledger/reproductions.jsonl"
    assert REPRODUCTION_SCHEMA == "reproduction_event.v1"


def test_append_reproduction_returns_the_record_it_wrote(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    record = writer.append_reproduction(_event())
    assert record["schema"] == "reproduction_event.v1"
    assert len(record["event_id"]) == 32
    assert dt.datetime.fromisoformat(record["recorded_at"]).tzinfo is not None
    assert (record["alpha_id"], record["original_run_id"], record["rerun_run_id"], record["outcome"]) == (
        "a1",
        "run-1",
        "run-2",
        "REPRODUCED",
    )


def test_append_reproduction_is_readable_through_read_reproductions(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    record = writer.append_reproduction(_event(details={"modules_differ": ["a.py"]}))
    assert _file(writer).is_file()
    assert list(writer.read_reproductions()) == [json.loads(json.dumps(record))]
    assert list(writer.read_reproductions())[0]["details"] == {"modules_differ": ["a.py"]}


def test_append_reproduction_keeps_events_in_order_with_distinct_ids(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    first = writer.append_reproduction(_event(rerun_run_id="run-2", outcome="REPRODUCED"))
    second = writer.append_reproduction(_event(rerun_run_id="run-3", outcome="NOT_REPRODUCED"))
    events = list(writer.read_reproductions())
    assert [e["rerun_run_id"] for e in events] == ["run-2", "run-3"]
    assert [e["outcome"] for e in events] == ["REPRODUCED", "NOT_REPRODUCED"]
    assert first["event_id"] != second["event_id"]
    assert len(_file(writer).read_text(encoding="utf-8").splitlines()) == 2


@pytest.mark.parametrize("outcome", REPRODUCTION_OUTCOMES)
def test_append_reproduction_accepts_each_known_outcome(tmp_path: Path, outcome: str) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    assert writer.append_reproduction(_event(outcome=outcome))["outcome"] == outcome


def test_read_reproductions_of_a_root_with_none_is_empty(tmp_path: Path) -> None:
    assert list(EvidenceWriter(tmp_path / "ev").read_reproductions()) == []


@pytest.mark.parametrize("missing", ["alpha_id", "original_run_id", "rerun_run_id", "outcome"])
@pytest.mark.parametrize("how", ["absent", "empty", "none"])
def test_append_reproduction_refuses_a_missing_or_empty_required_field(tmp_path: Path, missing: str, how: str) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    event = _event()
    if how == "absent":
        del event[missing]
    else:
        event[missing] = "" if how == "empty" else None
    with pytest.raises(ValueError, match=f"lacks .*{missing}"):
        writer.append_reproduction(event)
    assert not _file(writer).exists()


@pytest.mark.parametrize("outcome", ["reproduced", "PASS", "MAYBE_REPRODUCED", "REPRODUCED "])
def test_append_reproduction_refuses_an_outcome_outside_the_known_set(tmp_path: Path, outcome: str) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    with pytest.raises(ValueError, match="not one of"):
        writer.append_reproduction(_event(outcome=outcome))
    assert not _file(writer).exists()


def test_append_reproduction_refuses_a_run_that_reproduces_itself(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    with pytest.raises(ValueError, match="cannot reproduce itself"):
        writer.append_reproduction(_event(original_run_id="run-1", rerun_run_id="run-1"))
    assert not _file(writer).exists()


@pytest.mark.parametrize("reserved", ["schema", "event_id", "recorded_at"])
def test_append_reproduction_refuses_an_event_that_sets_a_field_the_ledger_writes_itself(
    tmp_path: Path, reserved: str
) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    with pytest.raises(ValueError, match=f"reserved field.*{reserved}"):
        writer.append_reproduction(_event(**{reserved: "forged"}))
    assert not _file(writer).exists()


def test_append_reproduction_names_every_reserved_field_the_event_sets(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    with pytest.raises(ValueError, match="event_id, recorded_at"):
        writer.append_reproduction(_event(event_id="x", recorded_at="2020-01-01T00:00:00+00:00"))
    assert not _file(writer).exists()


def test_append_reproduction_refused_event_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    writer.append_reproduction(_event())
    before = _file(writer).read_bytes()
    for bad in (
        _event(outcome="NOPE"),
        _event(alpha_id=""),
        _event(original_run_id="run-9", rerun_run_id="run-9"),
        _event(event_id="forged"),
    ):
        with pytest.raises(ValueError):
            writer.append_reproduction(bad)
    assert _file(writer).read_bytes() == before
    assert len(list(writer.read_reproductions())) == 1


def test_append_reproduction_never_touches_the_verdict_ledger(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    writer.append_reproduction(_event())
    assert not writer.ledger_path.exists()
    assert list(writer.read_verdicts()) == []


def test_append_reproduction_leaves_an_existing_verdict_ledger_byte_for_byte(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    writer.append_verdict(
        {"alpha_id": "a1", "stage": "gate_c", "passed": False, "run_id": "run-1"}, mode=RunMode.GOVERNED
    )
    before = writer.ledger_path.read_bytes()
    writer.append_reproduction(_event())
    writer.append_reproduction(_event(rerun_run_id="run-3", outcome="INPUTS_CHANGED"))
    assert writer.ledger_path.read_bytes() == before
    assert [e["stage"] for e in writer.read_verdicts()] == ["gate_c"]


def test_read_reproductions_refuses_a_line_that_is_not_a_reproduction_event(tmp_path: Path) -> None:
    writer = EvidenceWriter(tmp_path / "ev")
    writer.append_verdict({"alpha_id": "a1", "stage": "gate_c", "passed": False}, mode=RunMode.GOVERNED)
    _file(writer).parent.mkdir(parents=True, exist_ok=True)
    _file(writer).write_bytes(writer.ledger_path.read_bytes())
    with pytest.raises(ValueError, match="not a reproduction_event.v1 record"):
        list(writer.read_reproductions())
