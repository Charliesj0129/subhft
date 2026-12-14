"""Gate A: what an alpha's research sources resolve to (ADR-011).

A source must be real: something this repository holds a record of and a reader
can open. It does not have to be a paper.

``paper:<key or arxiv id>`` (or a bare reference, as before)
    a row of ``research/knowledge/paper_index.json``.
``doc:<path>``
    a non-empty file inside the repository that git tracks, so the commit a run
    is stamped with fixes its content. Its sha256 goes into the Gate A report.
``alpha:<alpha_id>``
    another alpha package under ``research/alphas`` or ``research/archive``.
    This is lineage: it says what the alpha was derived from, and does not by
    itself say where the idea came from.

Anything else does not resolve. Nothing here reads the network.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hft_platform.alpha.provenance import file_sha256

PAPER = "paper"
DOC = "doc"
ALPHA = "alpha"
SCHEMES = (PAPER, DOC, ALPHA)
# A source of one of these kinds says where the idea came from.
PRIMARY_KINDS = frozenset({PAPER, DOC})


@dataclass(frozen=True, slots=True)
class SourceResolution:
    ref: str  # as the manifest wrote it
    kind: str  # paper | doc | alpha
    resolved: bool
    target: str | None = None  # index key, repo-relative path or alpha id
    reason: str = ""  # why it did not resolve
    sha256: str | None = None  # doc: content hash of the file cited
    mapped: bool | None = None  # paper: the index row lists this alpha

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def split_ref(ref: str) -> tuple[str, str]:
    """``(kind, value)``; a reference without a known scheme is a paper reference, as before ADR-011."""
    head, sep, tail = ref.partition(":")
    if sep and head in SCHEMES:
        return head, tail.strip()
    return PAPER, ref.strip()


def git_tracks(root: Path, relative: str) -> bool:
    """Whether git tracks ``relative`` in the repository at ``root`` (False when git cannot say)."""
    try:
        done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", relative],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _resolve_paper(ref: str, value: str, alpha_id: str, index: Mapping[str, Any]) -> SourceResolution:
    key: str | None = None
    row: Any = None
    if value in index and isinstance(index[value], dict):
        key, row = value, index[value]
    else:
        for candidate, candidate_row in index.items():
            if isinstance(candidate_row, dict) and str(candidate_row.get("arxiv_id", "")).strip() == value:
                key, row = str(candidate), candidate_row
                break
    if key is None or not isinstance(row, dict):
        return SourceResolution(ref, PAPER, False, reason="not a key or arxiv id in the paper index")
    listed = row.get("alphas")
    mapped = bool(alpha_id) and isinstance(listed, (list, tuple)) and alpha_id in {str(x) for x in listed}
    return SourceResolution(ref, PAPER, True, target=key, mapped=mapped)


def _resolve_doc(ref: str, value: str, root: Path | None, is_tracked: Callable[[Path, str], bool]) -> SourceResolution:
    if root is None:
        return SourceResolution(ref, DOC, False, reason="no repository root to resolve the path against")
    if not value or Path(value).is_absolute():
        return SourceResolution(ref, DOC, False, reason="a document is cited by its path inside the repository")
    base = root.resolve()
    path = (base / value).resolve()
    if not path.is_relative_to(base):
        return SourceResolution(ref, DOC, False, reason="path leaves the repository")
    relative = path.relative_to(base).as_posix()
    if not path.is_file():
        return SourceResolution(ref, DOC, False, target=relative, reason="no such file")
    if path.stat().st_size == 0:
        return SourceResolution(ref, DOC, False, target=relative, reason="file is empty")
    if not is_tracked(base, relative):
        return SourceResolution(
            ref, DOC, False, target=relative, reason="file is not tracked by git; its content is not fixed by a commit"
        )
    return SourceResolution(ref, DOC, True, target=relative, sha256=file_sha256(path, cached=False))


def _alpha_package_exists(root: Path, alpha_id: str) -> bool:
    research = root / "research"
    if (research / "alphas" / alpha_id).is_dir():
        return True
    return any(batch.is_dir() for batch in (research / "archive").glob(f"*/{alpha_id}"))


def _resolve_alpha(ref: str, value: str, alpha_id: str, root: Path | None) -> SourceResolution:
    if root is None:
        return SourceResolution(ref, ALPHA, False, reason="no repository root to look the alpha up in")
    if not value or "/" in value or value.startswith((".", "_")):
        return SourceResolution(ref, ALPHA, False, reason="not an alpha id")
    if value == alpha_id:
        return SourceResolution(ref, ALPHA, False, target=value, reason="an alpha is not its own source")
    if not _alpha_package_exists(root, value):
        return SourceResolution(ref, ALPHA, False, target=value, reason="no such alpha package")
    return SourceResolution(ref, ALPHA, True, target=value)


def resolve_sources(
    refs: Iterable[str],
    *,
    alpha_id: str,
    root: Path | None,
    paper_index: Mapping[str, Any],
    is_tracked: Callable[[Path, str], bool] = git_tracks,
) -> list[SourceResolution]:
    """One resolution per reference, in the manifest's order."""
    resolutions: list[SourceResolution] = []
    for ref in refs:
        kind, value = split_ref(ref)
        if kind == DOC:
            resolutions.append(_resolve_doc(ref, value, root, is_tracked))
        elif kind == ALPHA:
            resolutions.append(_resolve_alpha(ref, value, alpha_id, root))
        else:
            resolutions.append(_resolve_paper(ref, value, alpha_id, paper_index))
    return resolutions


def has_primary_source(resolutions: Iterable[SourceResolution]) -> bool:
    """Whether a resolved reference says where the idea came from (a paper or a document)."""
    return any(r.resolved and r.kind in PRIMARY_KINDS for r in resolutions)
