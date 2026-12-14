"""Gate A: what an alpha's research sources resolve to (ADR-011).

A source must be real: something this repository holds a record of and a reader
can open. It does not have to be a paper.

``paper:<key or arxiv id>`` (or a bare reference, as before)
    a row of ``research/knowledge/paper_index.json``.
``doc:<path>``
    a non-empty document (``.md``, ``.rst``, ``.txt``, ``.pdf``, ``.ipynb``)
    under ``docs/``, ``research/`` or ``outputs/`` that git tracks, so the
    commit a run is stamped with fixes its content, and that is not part of an
    alpha package: an alpha's own files are not its source, and another alpha
    is cited as ``alpha:``. Its sha256 goes into the Gate A report.
``alpha:<alpha_id>``
    another alpha package (a directory with ``impl.py`` or ``manifest.yaml``)
    under ``research/alphas`` or a batch of ``research/archive``. This is
    lineage: it says what the alpha was derived from, and does not by itself
    say where the idea came from.

``PRIMARY_KINDS`` (paper and doc) are the kinds that do say where the idea came from. ``DOC_SUFFIXES`` limit a
``doc:`` reference to written material, not code, configuration or data. ``DOC_ROOTS`` are where research material
lives: agent rules, test notes and build files are not research sources.

Anything else does not resolve. Nothing here reads the network.
"""

from __future__ import annotations

import os
import re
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
PRIMARY_KINDS = frozenset({PAPER, DOC})
DOC_SUFFIXES = frozenset({".md", ".rst", ".txt", ".pdf", ".ipynb"})
DOC_ROOTS = ("docs", "research", "outputs")
_ALPHA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_PACKAGE_FILES = ("impl.py", "manifest.yaml")


@dataclass(frozen=True, slots=True)
class SourceResolution:
    """What one reference resolved to.

    ``ref`` is the reference as the manifest wrote it; ``kind`` is paper, doc or alpha; ``target`` is the index key,
    repo-relative path or alpha id; ``reason`` says why it did not resolve; ``sha256`` is the content hash of the doc
    cited; ``mapped`` is whether the paper's index row lists this alpha.
    """

    ref: str
    kind: str
    resolved: bool
    target: str | None = None
    reason: str = ""
    sha256: str | None = None
    mapped: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def split_ref(ref: str) -> tuple[str, str]:
    """``(kind, value)``; a reference without a known scheme is a paper reference, as before ADR-011."""
    head, sep, tail = ref.partition(":")
    if sep and head in SCHEMES:
        return head, tail.strip()
    return PAPER, ref.strip()


def git_tracks(root: Path, relative: str) -> bool:
    """Whether git tracks ``relative`` in the repository at ``root`` (False when git cannot say).

    The path goes to git with ``--literal-pathspecs``: it names one file, and "*" in it is not a pattern.
    """
    try:
        done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["git", "--literal-pathspecs", "-C", str(root), "ls-files", "--error-unmatch", "--", relative],  # noqa: S607 -- git resolved from PATH, argv fixed
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _resolve_paper(ref: str, value: str, alpha_id: str, index: Mapping[str, Any]) -> SourceResolution:
    """Resolve a paper reference against the index; a reference that names no paper does not resolve.

    A row without an arxiv id must not answer for a reference that names nothing.
    """
    key: str | None = None
    row: Any = None
    if not value:
        return SourceResolution(ref, PAPER, False, reason="the reference names no paper")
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
    """Resolve a document reference to a tracked, non-empty file under ``DOC_ROOTS`` that is not in an alpha package.

    The path is checked as written and as resolved: a package directory that is a link elsewhere is still the package.
    """
    if root is None:
        return SourceResolution(ref, DOC, False, reason="no repository root to resolve the path against")
    if not value or Path(value).is_absolute():
        return SourceResolution(ref, DOC, False, reason="a document is cited by its path inside the repository")
    base = root.resolve()
    path = (base / value).resolve()
    if not path.is_relative_to(base):
        return SourceResolution(ref, DOC, False, reason="path leaves the repository")
    relative = path.relative_to(base).as_posix()
    written = Path(os.path.normpath(value)).parts
    if _inside_alpha_package(written) or _inside_alpha_package(path.relative_to(base).parts):
        return SourceResolution(
            ref, DOC, False, target=relative, reason="part of an alpha package; an alpha is cited as alpha:<id>"
        )
    if path.relative_to(base).parts[0] not in DOC_ROOTS:
        return SourceResolution(
            ref, DOC, False, target=relative, reason=f"research documents live under {', '.join(DOC_ROOTS)}"
        )
    if path.suffix.lower() not in DOC_SUFFIXES:
        return SourceResolution(
            ref, DOC, False, target=relative, reason=f"not a document ({', '.join(sorted(DOC_SUFFIXES))})"
        )
    if not path.is_file():
        return SourceResolution(ref, DOC, False, target=relative, reason="no such file")
    if path.stat().st_size == 0:
        return SourceResolution(ref, DOC, False, target=relative, reason="file is empty")
    if not is_tracked(base, relative):
        return SourceResolution(
            ref, DOC, False, target=relative, reason="file is not tracked by git; its content is not fixed by a commit"
        )
    return SourceResolution(ref, DOC, True, target=relative, sha256=file_sha256(path, cached=False))


def _inside_alpha_package(parts: tuple[str, ...]) -> bool:
    """Whether a repository-relative path lies in ``research/alphas/<x>/`` or ``research/archive/<batch>/<x>/``."""
    if parts[:2] == ("research", "alphas"):
        return len(parts) > 3
    return parts[:2] == ("research", "archive") and len(parts) > 4


def _is_package(directory: Path) -> bool:
    return directory.is_dir() and any((directory / name).is_file() for name in _PACKAGE_FILES)


def _alpha_package_exists(root: Path, alpha_id: str) -> bool:
    research = root / "research"
    if _is_package(research / "alphas" / alpha_id):
        return True
    archive = research / "archive"
    if not archive.is_dir():
        return False
    return any(_is_package(batch / alpha_id) for batch in archive.iterdir() if batch.is_dir())


def _resolve_alpha(ref: str, value: str, alpha_id: str, root: Path | None) -> SourceResolution:
    if root is None:
        return SourceResolution(ref, ALPHA, False, reason="no repository root to look the alpha up in")
    if not _ALPHA_ID.fullmatch(value):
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
