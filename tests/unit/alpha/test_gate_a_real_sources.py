"""ADR-011: Gate A asks for a real source, not for a paper, and judges the data the lane reads.

Before: a reference passed only as a key (or arxiv id) of the paper index, so an alpha whose idea
came from the desk's own analysis could not pass strict Gate A at all; and the manifest's
``data_fields`` were checked against ``--data`` files the maker lane never opens.
"""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from hft_platform.alpha._gate_a import LANE_SOURCE, run_gate_a
from hft_platform.alpha._gate_a_sources import (
    ALPHA,
    DOC,
    PAPER,
    git_tracks,
    has_primary_source,
    resolve_sources,
    split_ref,
)
from hft_platform.alpha._validation_types import ValidationConfig
from hft_platform.alpha.provenance import file_sha256
from hft_platform.alpha.validation import _lane_source_fields

_ALPHA_ID = "c_new_maker"
_DOC = "docs/research/desk_note.md"
_UNTRACKED = "docs/research/untracked_note.md"
_EMPTY = "docs/research/empty_note.md"
_LANE_FIELDS = ("exch_ts", "bid_price", "ask_price", "bid_qty", "ask_qty", "mid_price", "spread_pts")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repository with a paper index, two alpha packages, and tracked, untracked and empty notes."""
    root = tmp_path / "repo"
    (root / "docs" / "research").mkdir(parents=True)
    (root / _DOC).write_text("# Desk note\n\nQueue depletion on TMF after a spread change.\n", encoding="utf-8")
    (root / _EMPTY).write_text("", encoding="utf-8")
    knowledge = root / "research" / "knowledge"
    knowledge.mkdir(parents=True)
    index = {
        "007": {"ref": "007", "arxiv_id": "1806.05101", "alphas": [_ALPHA_ID], "title": "lob mm"},
        "008": {"ref": "008", "arxiv_id": "2403.02572", "alphas": [], "title": "someone else's paper"},
    }
    (knowledge / "paper_index.json").write_text(json.dumps(index), encoding="utf-8")
    for package in ("research/alphas/c_parent", f"research/alphas/{_ALPHA_ID}", "research/archive/batch1/c_old"):
        (root / package).mkdir(parents=True)
        (root / package / "manifest.yaml").write_text("alpha_id: x\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)  # noqa: S603, S607 -- test fixture
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)  # noqa: S603, S607 -- test fixture
    (root / _UNTRACKED).write_text("written after the add\n", encoding="utf-8")
    return root


def _resolve(repo: Path, *refs: str, alpha_id: str = _ALPHA_ID) -> list[Any]:
    index = json.loads((repo / "research" / "knowledge" / "paper_index.json").read_text())
    return resolve_sources(refs, alpha_id=alpha_id, root=repo, paper_index=index)


def _manifest(**overrides: Any) -> types.SimpleNamespace:
    fields: dict[str, Any] = {
        "alpha_id": _ALPHA_ID,
        "paper_refs": (),
        "data_fields": (),
        "complexity": "O(1)",
        "strategy_type": "maker",
        "latency_profile": None,
    }
    fields.update(overrides)
    return types.SimpleNamespace(**fields)


def _strict(**overrides: Any) -> ValidationConfig:
    # The latency-profile check is not under test here; everything else Gate A enforces stays on.
    fields: dict[str, Any] = {
        "alpha_id": _ALPHA_ID,
        "data_paths": [],
        "require_paper_refs": True,
        "enforce_latency_profile": False,
    }
    fields.update(overrides)
    return ValidationConfig(**fields)


def _sources(repo: Path, *refs: str, **config: Any) -> dict[str, Any]:
    report = run_gate_a(_manifest(paper_refs=refs), [], config=_strict(**config), root=repo)
    return {"passed": report.passed, **report.details["paper_governance"]}


# --- reference kinds -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("doc:docs/a.md", (DOC, "docs/a.md")),
        ("alpha:c60", (ALPHA, "c60")),
        ("paper:007", (PAPER, "007")),
        ("007", (PAPER, "007")),
        ("Cont-Kukanov 2014: OFI", (PAPER, "Cont-Kukanov 2014: OFI")),  # an unknown scheme is not a scheme
        ("doc: docs/a.md ", (DOC, "docs/a.md")),
    ],
)
def test_split_ref_reads_a_known_scheme_and_treats_everything_else_as_a_paper(ref: str, expected: tuple) -> None:
    assert split_ref(ref) == expected


# --- a paper -------------------------------------------------------------------------------------


@pytest.mark.parametrize("ref", ["007", "paper:007", "1806.05101", "paper:1806.05101"])
def test_paper_resolves_by_index_key_or_arxiv_id(repo: Path, ref: str) -> None:
    (source,) = _resolve(repo, ref)
    assert (source.kind, source.resolved, source.target, source.mapped) == (PAPER, True, "007", True)


def test_paper_the_index_does_not_hold_is_unresolved(repo: Path) -> None:
    (source,) = _resolve(repo, "2008_Avellaneda_Stoikov_HFT_LOB")
    assert not source.resolved
    assert "paper index" in source.reason


def test_paper_whose_row_does_not_list_the_alpha_is_resolved_but_unmapped(repo: Path) -> None:
    (source,) = _resolve(repo, "008")
    assert source.resolved
    assert source.mapped is False


# --- a document ----------------------------------------------------------------------------------


def test_doc_resolves_to_a_tracked_file_and_records_its_content_hash(repo: Path) -> None:
    (source,) = _resolve(repo, f"doc:{_DOC}")
    assert (source.kind, source.resolved, source.target) == (DOC, True, _DOC)
    assert source.sha256 == file_sha256(repo / _DOC, cached=False)


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("doc:docs/research/no_such_note.md", "no such file"),
        (f"doc:{_EMPTY}", "empty"),
        (f"doc:{_UNTRACKED}", "not tracked"),
        ("doc:docs/research", "no such file"),  # a directory is not a document
        ("doc:", "path inside the repository"),
        ("doc:../outside.md", "leaves the repository"),
    ],
)
def test_doc_that_is_not_a_tracked_non_empty_file_in_the_repository_is_unresolved(
    repo: Path, ref: str, reason: str
) -> None:
    (repo.parent / "outside.md").write_text("outside\n", encoding="utf-8")
    (source,) = _resolve(repo, ref)
    assert not source.resolved
    assert reason in source.reason


def test_doc_cited_by_an_absolute_path_is_unresolved_even_when_the_file_is_the_tracked_one(repo: Path) -> None:
    (source,) = _resolve(repo, f"doc:{repo / _DOC}")
    assert not source.resolved


def test_doc_that_is_a_link_to_a_file_outside_the_repository_is_unresolved(repo: Path) -> None:
    outside = repo.parent / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    (repo / "docs" / "research" / "link.md").symlink_to(outside)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)  # noqa: S603, S607 -- test fixture
    (source,) = _resolve(repo, "doc:docs/research/link.md")
    assert not source.resolved
    assert "leaves the repository" in source.reason


def test_git_tracks_says_no_when_the_directory_is_not_a_repository(tmp_path: Path) -> None:
    (tmp_path / "note.md").write_text("x\n", encoding="utf-8")
    assert git_tracks(tmp_path, "note.md") is False


# --- another alpha -------------------------------------------------------------------------------


@pytest.mark.parametrize("ref", ["alpha:c_parent", "alpha:c_old"])
def test_alpha_resolves_to_a_package_under_alphas_or_an_archive_batch(repo: Path, ref: str) -> None:
    (source,) = _resolve(repo, ref)
    assert (source.kind, source.resolved) == (ALPHA, True)


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("alpha:c_never_existed", "no such alpha package"),
        (f"alpha:{_ALPHA_ID}", "its own source"),
        ("alpha:../knowledge", "not an alpha id"),
        ("alpha:", "not an alpha id"),
    ],
)
def test_alpha_that_is_missing_or_is_the_alpha_itself_is_unresolved(repo: Path, ref: str, reason: str) -> None:
    (source,) = _resolve(repo, ref)
    assert not source.resolved
    assert reason in source.reason


def test_lineage_alone_is_not_a_primary_source(repo: Path) -> None:
    assert not has_primary_source(_resolve(repo, "alpha:c_parent"))
    assert has_primary_source(_resolve(repo, "alpha:c_parent", f"doc:{_DOC}"))
    assert not has_primary_source(_resolve(repo, "alpha:c_parent", "doc:docs/research/no_such_note.md"))


# --- Gate A's source governance ------------------------------------------------------------------


def test_gate_a_passes_an_alpha_whose_only_source_is_a_tracked_document(repo: Path) -> None:
    """The defect: this alpha had no way through strict Gate A, because its source is not a paper."""
    result = _sources(repo, f"doc:{_DOC}", require_paper_index_link=True)
    assert result["passed"] is True
    assert result["unresolved_paper_refs"] == []
    assert result["sources"][0]["sha256"] == file_sha256(repo / _DOC, cached=False)


def test_gate_a_does_not_ask_the_paper_index_to_list_an_alpha_for_a_document(repo: Path) -> None:
    result = _sources(repo, f"doc:{_DOC}", "007", require_paper_index_link=True)
    assert result["passed"] is True
    assert result["unmapped_paper_refs"] == []


def test_gate_a_still_fails_a_reference_that_resolves_to_nothing(repo: Path) -> None:
    result = _sources(repo, f"doc:{_DOC}", "r47_maker_strategy")
    assert result["passed"] is False
    assert result["unresolved_paper_refs"] == ["r47_maker_strategy"]


@pytest.mark.parametrize("ref", [f"doc:{_UNTRACKED}", f"doc:{_EMPTY}", "doc:docs/research/no_such_note.md"])
def test_gate_a_fails_a_document_that_does_not_resolve(repo: Path, ref: str) -> None:
    result = _sources(repo, ref)
    assert result["passed"] is False
    assert result["unresolved_paper_refs"] == [ref]


def test_gate_a_fails_an_alpha_that_cites_only_its_lineage(repo: Path) -> None:
    result = _sources(repo, "alpha:c_parent")
    assert result["unresolved_paper_refs"] == []
    assert result["no_primary_source"] is True
    assert result["passed"] is False


def test_gate_a_still_fails_an_alpha_with_no_source_at_all(repo: Path) -> None:
    result = _sources(repo)
    assert result["paper_ref_missing"] is True
    assert result["passed"] is False


def test_gate_a_still_fails_a_paper_whose_index_row_does_not_list_the_alpha(repo: Path) -> None:
    result = _sources(repo, "008", require_paper_index_link=True)
    assert result["unmapped_paper_refs"] == ["008"]
    assert result["passed"] is False


def test_gate_a_without_source_governance_does_not_resolve_references(repo: Path) -> None:
    report = run_gate_a(
        _manifest(paper_refs=("nothing at all",)), [], config=_strict(require_paper_refs=False), root=repo
    )
    assert report.passed is True
    assert report.details["paper_governance"]["sources"] == []


# --- the data a lane reads -----------------------------------------------------------------------


def test_gate_a_judges_a_maker_manifest_against_the_fields_the_lane_reads(repo: Path) -> None:
    manifest = _manifest(data_fields=("bid_px", "ask_price", "mid_price", "spread_pts"))  # bid_px: alias of bid_price
    report = run_gate_a(
        manifest, [], config=_strict(require_paper_refs=False), root=repo, lane_source_fields=_LANE_FIELDS
    )
    assert report.passed is True
    assert report.details["missing_fields_by_path"] == {}
    assert report.details["data_governance"]["lane_source"] is True


def test_gate_a_fails_a_field_the_lane_does_not_hand_a_strategy(repo: Path) -> None:
    manifest = _manifest(data_fields=("bid_price", "trade_direction", "foreign_io_zscore"))
    report = run_gate_a(
        manifest, [], config=_strict(require_paper_refs=False), root=repo, lane_source_fields=_LANE_FIELDS
    )
    assert report.passed is False
    assert report.details["missing_fields_by_path"] == {LANE_SOURCE: ["trade_direction", "foreign_io_zscore"]}


def test_gate_a_does_not_open_or_judge_data_files_the_lane_never_reads(repo: Path) -> None:
    ghost = str(repo / "data" / "not_there.npz")
    config = _strict(require_paper_refs=False, enforce_data_governance=True, require_data_meta=True)
    report = run_gate_a(
        _manifest(data_fields=("bid_price",)), [ghost], config=config, root=repo, lane_source_fields=_LANE_FIELDS
    )
    assert report.passed is True
    governance = report.details["data_governance"]
    assert governance["data_paths_not_read"] == [ghost]
    assert governance["missing_data_metadata"] == {}


def test_gate_a_without_a_lane_source_still_needs_data_files_for_the_fields(repo: Path) -> None:
    report = run_gate_a(_manifest(data_fields=("bid_price",)), [], config=_strict(require_paper_refs=False), root=repo)
    assert report.passed is False
    assert report.details["missing_fields_by_path"] == {"<no_data_paths>": ["bid_price"]}
    assert report.details["data_governance"]["lane_source"] is False


# --- which lane declares its fields --------------------------------------------------------------


def _runtime(fields: tuple[str, ...]) -> Any:
    return types.SimpleNamespace(load_maker_runtime=lambda: types.SimpleNamespace(strategy_fields=fields))


def test_lane_source_fields_are_the_maker_runtimes_for_a_maker_alpha() -> None:
    assert _lane_source_fields(_manifest(), _runtime(_LANE_FIELDS)) == _LANE_FIELDS


@pytest.mark.parametrize(
    ("manifest", "runtime"),
    [
        (_manifest(strategy_type="taker"), _runtime(_LANE_FIELDS)),  # the taker lane reads the files
        (_manifest(), None),  # no runtime: Gate C cannot run either
        (_manifest(), _runtime(())),  # a lane that declares nothing
    ],
)
def test_lane_source_fields_are_absent_when_the_lane_reads_the_data_files(manifest: Any, runtime: Any) -> None:
    assert _lane_source_fields(manifest, runtime) is None


def test_the_research_maker_runtime_declares_what_a_tick_hands_a_strategy() -> None:
    from research.backtest.gate_c_runtime import _build_maker_runtime

    fields = set(_build_maker_runtime().strategy_fields)
    assert {"exch_ts", "bid_price", "ask_price", "bid_qty", "ask_qty", "trade_price", "trade_volume"} <= fields
    assert {"mid_price", "spread_pts"} <= fields  # properties of the event
    assert "trade_direction" not in fields  # the reader hands no aggressor side
