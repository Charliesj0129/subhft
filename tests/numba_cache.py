"""A numba cache for test runs, shared by every checkout and keyed by what the sources say.

numba's own cache sits next to the source and trusts its mtime and size. So a new worktree compiles the hot-path
kernels again (minutes), and a kernel that inlines a function from another module keeps the old machine code after that
module changes. Here the key is the code of the function's module and of every hft_platform module it imports at
import time: the same code is compiled once per machine, and changed code never finds the old result. Comments, docstrings
and formatting are not part of the key.

tests/numba_cache_switch.py turns it on. It stays off when NUMBA_CACHE_DIR or NUMBA_CACHE_LOCATOR_CLASSES is already set,
and a test that sets numba.config.CACHE_DIR gets that directory.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import os
import shutil
from pathlib import Path

import numba
from numba.core.caching import _CacheLocator

PACKAGE = "hft_platform"
KEEP = 60


def base_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "hft-numba"


def _module_file(src: Path, name: str) -> Path | None:
    path = src.joinpath(*name.split("."))
    for candidate in (path.with_suffix(".py"), path / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _without_docstrings(tree: ast.Module) -> ast.Module:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = node.body[1:]
    return tree


def _outside_functions(tree: ast.AST) -> list[ast.AST]:
    found, todo = [], list(ast.iter_child_nodes(tree))
    while todo:
        node = todo.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))
    return found


@functools.cache
def _read(path: Path, src: Path) -> tuple[str, frozenset[Path]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = path.relative_to(src).parent.parts
    names: set[str] = set()
    for node in _outside_functions(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            anchor = package[: len(package) - node.level + 1] if node.level else ()
            base = ".".join((*anchor, *filter(None, [node.module])))
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    files = {_module_file(src, name) for name in names if name.split(".")[0] == PACKAGE}
    return ast.dump(_without_docstrings(tree)), frozenset(file for file in files if file)


@functools.cache
def digest(path: Path, src: Path) -> str:
    """Hash of the code of `path` and of every package module it reaches through imports outside functions."""
    seen, todo = {path}, [path]
    while todo:
        new = _read(todo.pop(), src)[1] - seen
        seen |= new
        todo.extend(new)
    total = hashlib.sha256(numba.__version__.encode())
    for file in sorted(seen):
        total.update(str(file.relative_to(src)).encode() + b"\0" + _read(file, src)[0].encode() + b"\0")
    return total.hexdigest()


def prune(base: Path, keep: int = KEEP) -> None:
    """Drop all but the `keep` entries used last."""
    entries = sorted(
        (entry for entry in base.iterdir() if entry.is_dir()), key=lambda e: e.stat().st_mtime, reverse=True
    )
    for entry in entries[keep:]:
        shutil.rmtree(entry, ignore_errors=True)


class SharedByContent(_CacheLocator):
    def __init__(self, py_func, py_file, src: Path) -> None:
        path = Path(py_file).resolve()
        self._line = py_func.__code__.co_firstlineno
        self._digest = digest(path, src)
        self._path = base_dir() / f"{path.stem}-{self._digest[:20]}"

    def get_cache_path(self) -> str:
        return str(self._path)

    def get_source_stamp(self) -> str:
        return self._digest

    def get_disambiguator(self) -> str:
        return str(self._line)

    @classmethod
    def from_function(cls, py_func, py_file):
        path = Path(py_file).resolve()
        package = next((parent for parent in path.parents if parent.name == PACKAGE), None)
        if package is None or not path.is_file():
            return None
        locator = cls(py_func, py_file, package.parent)
        fresh = not locator._path.exists()
        try:
            locator.ensure_cache_path()
            os.utime(locator._path)
            if fresh:
                prune(base_dir())
        except OSError:
            return None
        return locator
