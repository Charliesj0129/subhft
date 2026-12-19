"""Load a numba-jitted source file as plain Python so its bodies run under coverage."""

from __future__ import annotations

import importlib.util
import pathlib
import types

import numba


def load_interpreted(module: types.ModuleType, alias: str) -> types.ModuleType:
    """Execute the source of ``module`` once more with the JIT disabled, leaving the compiled module untouched."""
    path = pathlib.Path(module.__file__)
    spec = importlib.util.spec_from_file_location(alias, path)
    interpreted = importlib.util.module_from_spec(spec)
    previous = numba.config.DISABLE_JIT
    numba.config.DISABLE_JIT = 1
    try:
        spec.loader.exec_module(interpreted)
    finally:
        numba.config.DISABLE_JIT = previous
    return interpreted
