"""Keep a test that reloads or replaces a platform module from changing it for the tests after it.

A module that is loaded twice exists twice: its sentinels and classes stop being the ones other modules hold, and an
``is`` or ``isinstance`` in an unrelated test fails, depending on the order of the run.
"""

from __future__ import annotations

import functools
import os
import re
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

_PREFIX = "hft_platform"
_RELOADS = re.compile(r"(?<![\w.])reload\(|importlib\.reload\b|import reload\b")


@functools.cache
def reloads_modules(path: Path) -> bool:
    """Whether a test file calls ``importlib.reload``; only then is the content of every module worth copying."""
    return _RELOADS.search(path.read_text(encoding="utf-8")) is not None


def _platform_modules() -> dict[str, ModuleType]:
    return {
        name: module
        for name, module in list(sys.modules.items())
        if isinstance(module, ModuleType) and (name == _PREFIX or name.startswith(_PREFIX + "."))
    }


@contextmanager
def platform_modules_kept(*, contents: bool) -> Iterator[None]:
    """Put back every platform module that the block replaced or removed and, with *contents*, reloaded."""
    before = _platform_modules()
    copies = {name: (module.__spec__, dict(vars(module))) for name, module in before.items()} if contents else {}
    try:
        yield
    finally:
        for name, module in before.items():
            if sys.modules.get(name) is not module:
                sys.modules[name] = module
            parent, _, child = name.rpartition(".")
            if parent in before and isinstance(getattr(before[parent], child, None), ModuleType):
                setattr(before[parent], child, module)
        for name, (spec, content) in copies.items():
            namespace = vars(before[name])
            if namespace.get("__spec__") is not spec:
                for added in namespace.keys() - content.keys():
                    del namespace[added]
                namespace.update(content)


@contextmanager
def environment_kept() -> Iterator[None]:
    """Give ``os.environ`` back exactly as it was; pytest itself owns ``PYTEST_CURRENT_TEST``."""
    before = dict(os.environ)
    try:
        yield
    finally:
        for name in os.environ.keys() - before.keys() - {"PYTEST_CURRENT_TEST"}:
            del os.environ[name]
        for name, value in before.items():
            if name != "PYTEST_CURRENT_TEST" and os.environ.get(name) != value:
                os.environ[name] = value


@contextmanager
def order_heartbeats_ended() -> Iterator[None]:
    """Stop the order-token heartbeats the test started and left running.

    Every OrderAdapter that sends starts one, and it writes and syncs a file on its own clock. Left behind, it
    took the ``os.fsync`` failure that a later test had injected for the emergency WAL.
    """
    before = set(threading.enumerate())
    try:
        yield
    finally:
        started = [t for t in threading.enumerate() if t.name == "order-token-heartbeat" and t not in before]
        for thread in started:
            for argument in getattr(thread, "_args", ()):
                if isinstance(argument, threading.Event):
                    argument.set()
        for thread in started:
            thread.join(timeout=5.0)
