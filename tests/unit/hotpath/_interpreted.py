"""Hot-path modules loaded a second time with the JIT disabled, so their bodies run as Python under coverage."""

from __future__ import annotations

import importlib
import itertools
import sys
import types
from collections.abc import Callable
from typing import Any

import numba

import hft_platform.hotpath as package

_TSC = itertools.count(1)


def _atomic_max(array: Any, index: int, value: int) -> int:
    previous = int(array[index])
    array[index] = max(previous, int(value))
    return previous


_LOAD: Callable[..., Any] = lambda array, index: array[index]
_STORE: Callable[..., Any] = lambda array, index, value: array.__setitem__(index, value)
_NOTHING: Callable[..., Any] = lambda: None

PYTHON_INTRINSICS: dict[str, Callable[..., Any]] = {
    "load_acquire": _LOAD,
    "store_release": _STORE,
    "atomic_max": _atomic_max,
    "mul_overflows": lambda a, b: not -(2**63) <= int(a) * int(b) < 2**63,
    "rdtsc": lambda: next(_TSC),
    "read_tsc": lambda: next(_TSC),
    "cpu_relax": _NOTHING,
    "prefetch": lambda array, index, write: None,
    "fence_acquire": _NOTHING,
    "fence_release": _NOTHING,
    "INTRINSIC_ACQUIRE": _LOAD,
    "INTRINSIC_RELEASE": _STORE,
    "INTRINSIC_FENCE_ACQUIRE": _NOTHING,
    "INTRINSIC_FENCE_RELEASE": _NOTHING,
}


def load_interpreted(*names: str, keep: tuple[str, ...] = ()) -> types.SimpleNamespace:
    """Import hft_platform.hotpath.<name> again, in the order given, with numba.config.DISABLE_JIT set.

    Dependencies that are listed resolve to the interpreted copy of each other; everything else stays
    compiled. The LLVM intrinsics cannot run outside compiled code, so each copy gets a Python stand-in.
    Attributes named in keep are left as the module defined them. The compiled modules, the package attributes
    and the JIT setting are restored before this returns.
    """
    qualified = [f"hft_platform.hotpath.{name}" for name in names]
    originals = {name: sys.modules.get(name) for name in qualified}
    attributes = {name: getattr(package, name, None) for name in names}
    old_jit = numba.config.DISABLE_JIT
    loaded: dict[str, types.ModuleType] = {}
    try:
        numba.config.DISABLE_JIT = 1
        for name in qualified:
            sys.modules.pop(name, None)
        for short, name in zip(names, qualified, strict=True):
            loaded[short] = importlib.import_module(name)
        for module in loaded.values():
            for intrinsic, python in PYTHON_INTRINSICS.items():
                if intrinsic not in keep and hasattr(module, intrinsic):
                    setattr(module, intrinsic, python)
    finally:
        numba.config.DISABLE_JIT = old_jit
        for short, name in zip(names, qualified, strict=True):
            if originals[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = originals[name]
            if attributes[short] is None:
                if hasattr(package, short):
                    delattr(package, short)
            else:
                setattr(package, short, attributes[short])
    return types.SimpleNamespace(**loaded)
