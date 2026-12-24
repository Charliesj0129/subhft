"""The shared numba cache reuses equal code across checkouts and never serves machine code for changed code."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import numba_cache, numba_cache_switch

ROOT = Path(__file__).resolve().parents[2]
HELPER = """from numba import njit


@njit(inline="always")
def step(x):
    return x + {step}
"""
KERNEL = '''"""{doc}"""
from numba import njit

from hft_platform.helper import step


@njit(cache=True)
def kernel(x):
    return step(x)
'''
RUN = "from tests import numba_cache_switch as s; s.install(); from hft_platform.kernel import kernel as k; print(k(1), sum(k.stats.cache_hits.values()))"


def _checkout(root: Path, step: int = 1, doc: str = "One.") -> Path:
    package = root / "src" / "hft_platform"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("")
    for name, text in (("helper", HELPER.format(step=step)), ("kernel", KERNEL.format(doc=doc))):
        file = package / f"{name}.py"
        if not file.exists() or file.read_text() != text:
            file.write_text(text)
    return root


def _run(checkout: Path, cache: Path) -> tuple[int, int]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("NUMBA_")}
    env |= {"PYTHONPATH": f"{checkout / 'src'}:{ROOT}", "XDG_CACHE_HOME": str(cache), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-c", RUN], env=env, capture_output=True, text=True, timeout=120, check=True)
    result, hits = done.stdout.split()
    return int(result), int(hits)


@pytest.mark.timeout(180)
def test_equal_code_in_another_checkout_is_not_compiled_again(tmp_path):
    first, second = _checkout(tmp_path / "a"), _checkout(tmp_path / "b", doc="Other words.")
    assert _run(first, tmp_path / "cache") == (2, 0)
    assert _run(second, tmp_path / "cache") == (2, 1)


@pytest.mark.timeout(180)
def test_a_changed_inlined_function_is_compiled_again(tmp_path):
    checkout = _checkout(tmp_path / "a")
    assert _run(checkout, tmp_path / "cache") == (2, 0)
    _checkout(tmp_path / "a", step=10)
    assert _run(checkout, tmp_path / "cache") == (11, 0)


@pytest.mark.timeout(180)
def test_an_unwritable_cache_falls_back_to_the_cache_beside_the_source(tmp_path):
    checkout = _checkout(tmp_path / "a")
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert _run(checkout, blocked) == (2, 0)
    assert _run(checkout, blocked) == (2, 1)


def test_the_kernels_of_the_hot_path_use_the_shared_cache():
    from hft_platform.hotpath.ring import ring_claim

    if any(name in os.environ for name in numba_cache_switch.CHOICES):
        pytest.skip("the operator chose another cache")
    assert Path(ring_claim.stats.cache_path).parent == numba_cache.base_dir()


def test_an_operators_cache_choice_is_kept(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("NUMBA_")} | {"NUMBA_CACHE_DIR": str(tmp_path)}
    code = "import tests.conftest; from hft_platform.hotpath.ring import ring_claim; print(ring_claim.stats.cache_path)"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert Path(done.stdout.strip()).parent == tmp_path


def test_child_processes_do_not_inherit_the_switch():
    assert "SharedByContent" not in os.environ.get("NUMBA_CACHE_LOCATOR_CLASSES", "")


def test_only_the_entries_used_last_are_kept(tmp_path):
    for age, name in enumerate(("new", "middle", "old")):
        (tmp_path / name).mkdir()
        os.utime(tmp_path / name, (1_000 - age, 1_000 - age))
    numba_cache.prune(tmp_path, keep=2)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["middle", "new"]


def test_an_import_inside_a_function_is_not_part_of_the_key(tmp_path):
    package = _checkout(tmp_path / "a") / "src" / "hft_platform"
    (package / "lazy.py").write_text("X = 1\n")
    (package / "user.py").write_text("def f():\n    from hft_platform import lazy\n    return lazy\n")
    before = numba_cache.digest(package / "user.py", package.parent)
    (package / "lazy.py").write_text("X = 2\n")
    numba_cache.digest.cache_clear()
    numba_cache._read.cache_clear()
    assert numba_cache.digest(package / "user.py", package.parent) == before
