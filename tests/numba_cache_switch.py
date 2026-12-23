"""Point numba at the shared test cache (tests/numba_cache.py) when, and only when, a test process imports numba.

Importing numba takes most of a second, so this must not import it. An environment variable would reach every child process,
and one started outside the repository root could not import the locator.
"""

from __future__ import annotations

import os
import sys

LOCATORS = "UserProvidedCacheLocator,tests.numba_cache.SharedByContent,InTreeCacheLocator,UserWideCacheLocator"
CHOICES = ("NUMBA_CACHE_DIR", "NUMBA_CACHE_LOCATOR_CLASSES")


class _OnNumbaCaching:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name == "numba.core.caching":
            sys.modules["numba.core.config"].CACHE_LOCATOR_CLASSES = LOCATORS
        return None


def install() -> None:
    """Do nothing when the operator chose a cache, or when numba is already loaded."""
    if "numba" not in sys.modules and not any(name in os.environ for name in CHOICES):
        sys.meta_path.insert(0, _OnNumbaCaching)
