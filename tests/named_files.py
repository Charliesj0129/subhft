"""When every pytest argument names a file, look only at those files.

pytest lists the whole directory again for each file argument: 54 files of tests/unit cost 13 s of collection, in every
xdist worker. Files outside the arguments would be thrown away afterwards, so skipping them changes no selection.
"""

from __future__ import annotations

from pathlib import Path

import pytest

NAMED = pytest.StashKey[frozenset[Path] | None]()


def named_files(args: list[str], start: Path) -> frozenset[Path] | None:
    """The files behind the arguments, or None when one of them is not a file (a directory, a module name)."""
    paths = [start / arg.partition("::")[0] for arg in args]
    return frozenset(path.resolve() for path in paths) if paths and all(path.is_file() for path in paths) else None


def pytest_configure(config: pytest.Config) -> None:
    config.stash[NAMED] = named_files(config.args, config.invocation_params.dir)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    named = config.stash.get(NAMED, None)
    if named is None or collection_path.suffix != ".py" or collection_path in named:
        return None
    return True
