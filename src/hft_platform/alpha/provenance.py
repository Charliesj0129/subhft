"""RunStamp v1: what produced a research run (ADR-005).

A commit hash alone cannot identify the code behind a result: much of
``research/`` is git-ignored local code, and a dirty tree changes the answer
without changing the commit. The stamp therefore records the commit, whether
the tree was dirty, a sha256 of every loaded module that lives in the checkout,
a sha256 of each dataset (including files derived from it, such as the
``hftbt.npz`` the taker runner actually reads), and the config hash and profile
the run used.

v1 adds the run mode, the verdict-rules version, engine versions, the
pre-registered protocol's sha256 and the calibration state. ``None`` in any of
them means "not recorded", never "not needed". Refusing a governed run on a
dirty tree is ``alpha.evidence``'s job; the stamp only records.

A stamp identifies a run; it is not enough to run it again. Three optional
parts carry what a rerun and its comparison need (``None`` = not recorded,
so the run cannot be reproduced mechanically):

``invocation``
    the resolved validation config (``config_record``), the command line and
    the engine settings the run actually used;
``data_reads``
    every window a run read from a database instead of a file, with a sha256
    of the rows the engine was given (``data_reads_record``);
``lock_sha256``
    sha256 of the checkout's ``uv.lock``: the library set the lockfile asks
    for, not a proof of what is installed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import platform
import subprocess
import sys
from collections.abc import Iterable, Mapping
from importlib import metadata
from pathlib import Path
from typing import Any

from structlog import get_logger

from hft_platform.alpha.outcomes import VERDICT_RULES_VERSION
from hft_platform.alpha.paths import RepoRootNotFoundError, repo_root

logger = get_logger("alpha.provenance")

RUN_STAMP_SCHEMA = "run_stamp.v1"

# Distributions whose version changes a backtest's numbers.
_ENGINE_DISTRIBUTIONS = ("hftbacktest", "numpy", "numba", "scipy", "pandas", "clickhouse-connect")
_LOCK_FILE = "uv.lock"

_GIT_TIMEOUT_S = 5.0
_HASH_CHUNK = 1 << 20

# (resolved path, size, mtime_ns) -> sha256, so a file is hashed once per process.
_file_hash_cache: dict[tuple[str, int, int], str] = {}


def file_sha256(path: str | Path, *, cached: bool = True) -> str:
    """sha256 of a file's bytes, cached on (path, size, mtime).

    Pass ``cached=False`` to check integrity: a rewrite of the same size within
    one mtime tick keeps the cache key, so the cache could return the old hash.
    """
    resolved = Path(path).resolve()
    stat = resolved.stat()
    key = (str(resolved), stat.st_size, stat.st_mtime_ns)
    hit = _file_hash_cache.get(key) if cached else None
    if hit is not None:
        return hit
    digest = hashlib.sha256()
    with resolved.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _file_hash_cache[key] = value
    return value


def _git(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("run_stamp: git unavailable", args=args, error=str(exc))
        return None
    if proc.returncode != 0:
        logger.warning("run_stamp: git failed", args=args, returncode=proc.returncode)
        return None
    return proc.stdout


def git_state(root: Path) -> tuple[str | None, bool | None]:
    """``(HEAD commit, dirty)`` of ``root``; either is ``None`` when git cannot say."""
    head = _git(root, "rev-parse", "HEAD")
    status = _git(root, "status", "--porcelain")
    commit = head.strip() if head else None
    dirty = None if status is None else bool(status.strip())
    return commit, dirty


def _loaded_module_hashes(root: Path) -> dict[str, str]:
    """sha256 of every loaded module whose source file is inside ``root``, keyed by relative path."""
    hashes: dict[str, str] = {}
    for module in list(sys.modules.values()):
        source = getattr(module, "__file__", None)
        if not source or not source.endswith(".py"):
            continue
        try:
            path = Path(source).resolve()
            rel = path.relative_to(root)
        except (OSError, ValueError):
            continue
        if rel.parts and rel.parts[0] in {".venv", "tests"}:
            continue
        try:
            hashes[rel.as_posix()] = file_sha256(path)
        except OSError:
            continue
    return dict(sorted(hashes.items()))


def _dataset_hashes(data_paths: Iterable[str]) -> dict[str, str | None]:
    """sha256 per dataset path; ``None`` when the file cannot be read."""
    hashes: dict[str, str | None] = {}
    for raw in data_paths:
        try:
            hashes[str(raw)] = file_sha256(raw)
        except OSError as exc:
            logger.warning("run_stamp: dataset not hashable", path=str(raw), error=str(exc))
            hashes[str(raw)] = None
    return hashes


def _engine_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {"python": platform.python_version()}
    for dist in _ENGINE_DISTRIBUTIONS:
        try:
            versions[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            versions[dist] = None
    return versions


def canonical_sha256(payload: Any) -> str:
    """sha256 of ``payload`` as sorted, compact JSON."""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _lock_sha256(root: Path | None) -> str | None:
    """sha256 of the checkout's ``uv.lock``; ``None`` when there is none to read."""
    if root is None:
        return None
    try:
        return file_sha256(root / _LOCK_FILE)
    except OSError:
        return None


def config_record(config: Any) -> dict[str, Any]:
    """A validation config as plain JSON values, enough to build the same config again.

    Every dataclass field is kept by name. ``profile`` (an object) becomes its
    name and a sha256 of its loaded content, so a rerun can load the profile
    by name and prove it is the same one; a profile that is not a dataclass
    has no stable content to hash and gets ``sha256: None`` (not recorded).
    Values JSON cannot hold (a ``Path``) are written as their ``str``.
    """
    record: dict[str, Any] = {}
    for field in dataclasses.fields(config):
        if field.name != "profile":
            record[field.name] = getattr(config, field.name)
    record = json.loads(json.dumps(record, default=str))
    profile = getattr(config, "profile", None)
    if profile is None:
        record["profile"] = None
    else:
        is_instance = dataclasses.is_dataclass(profile) and not isinstance(profile, type)
        digest = canonical_sha256(dataclasses.asdict(profile)) if is_instance else None
        record["profile"] = {"name": getattr(profile, "name", None), "sha256": digest}
    return record


def _portable_argv(root: Path | None) -> list[str]:
    """The command line with the checkout and the home directory replaced by ``<repo>`` and ``~``."""
    swaps = [(str(root), "<repo>")] if root is not None else []
    swaps.append((str(Path.home()), "~"))
    out: list[str] = []
    for arg in sys.argv:
        text = str(arg)
        for prefix, token in swaps:
            text = text.replace(prefix, token)
        out.append(text)
    return out


def invocation_record(config: Any, *, engine: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What a rerun needs: the resolved config, the command line and the engine settings used.

    ``config`` keeps the paths the run was given (a rerun needs them); ``argv`` is informational.
    """
    try:
        root: Path | None = repo_root()
    except RepoRootNotFoundError:
        root = None
    return {
        "argv": _portable_argv(root),
        "config": config_record(config),
        "engine": dict(engine) if engine is not None else None,
    }


def data_reads_record(reads: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The database windows a run read, in read order, and one sha256 over all of them.

    Each read is the reader's own provenance mapping and should carry
    ``rows_sha256`` (content of the rows handed to the engine). Two digests:

    ``content_sha256``
        over ``(symbol, start_ns, end_ns, rows_sha256)`` of every read: which
        windows were read and what was in them. This is the data identity.
        ``None`` unless every read carries ``rows_sha256`` (``rows_hashed``).
    ``sha256``
        over the whole provenance of every read. It also covers statistics
        that describe more than the window (dedup counts over the context
        days), so it can differ between two runs that were given the same rows.
    """
    listed = [dict(read) for read in reads]
    hashed = bool(listed) and all(read.get("rows_sha256") for read in listed)
    content = [[r.get("symbol"), r.get("start_ns"), r.get("end_ns"), r.get("rows_sha256")] for r in listed]
    return {
        "n_reads": len(listed),
        "rows_out": sum(int(read.get("rows_out") or 0) for read in listed),
        "rows_hashed": hashed,
        "content_sha256": canonical_sha256(content) if hashed else None,
        "sha256": canonical_sha256(listed),
        "reads": listed,
    }


def build_run_stamp(
    *,
    data_paths: Iterable[str],
    config_hash: str,
    profile: str | None = None,
    mode: str = "exploratory",
    protocol_sha256: str | None = None,
    calibration: str | None = None,
    invocation: Mapping[str, Any] | None = None,
    data_reads: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The RunStamp v1 mapping written into a run's ``meta.json``.

    ``data_paths`` should include derived inputs the engine reads (e.g. the
    converted ``hftbt.npz``), not only the files the caller was given.
    ``invocation`` (``invocation_record``) and ``data_reads``
    (``data_reads_record``) are what a rerun needs; ``None`` means the run did
    not record them.
    """
    try:
        root: Path | None = repo_root()
    except RepoRootNotFoundError:
        root = None
    commit, dirty = git_state(root) if root is not None else (None, None)
    modules = _loaded_module_hashes(root) if root is not None else {}
    modules_digest = hashlib.sha256("\n".join(f"{k} {v}" for k, v in modules.items()).encode("utf-8")).hexdigest()
    return {
        "schema": RUN_STAMP_SCHEMA,
        "mode": str(mode),
        "git_commit": commit,
        "git_dirty": dirty,
        "modules_sha256": modules_digest,
        "modules": modules,
        "datasets": _dataset_hashes(data_paths),
        "config_hash": str(config_hash),
        "profile": profile,
        "verdict_rules_version": VERDICT_RULES_VERSION,
        "engine_versions": _engine_versions(),
        "protocol_sha256": protocol_sha256,
        "calibration": calibration,
        "lock_sha256": _lock_sha256(root),
        "invocation": dict(invocation) if invocation is not None else None,
        "data_reads": dict(data_reads) if data_reads is not None else None,
    }
