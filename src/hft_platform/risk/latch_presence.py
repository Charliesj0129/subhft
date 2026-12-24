"""Fail-closed presence checks for durable stop files."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def latch_present(path: str | Path) -> bool:
    """Only a missing directory entry proves a latch absent.

    A dangling symlink is itself a directory entry; other lookup errors leave
    presence unknown and must not be interpreted as permission to trade.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        for parent in Path(path).parents:
            try:
                os.lstat(parent)
            except FileNotFoundError:
                continue
            except OSError:
                return True
            try:
                return not stat.S_ISDIR(os.stat(parent).st_mode)
            except OSError:
                return True
        return True
    except OSError:
        return True
    return True
