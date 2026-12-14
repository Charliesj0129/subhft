"""HFT-T001: a thread target's while loop needs a broad try/except in or around it.

One uncaught exception ends a background thread. Python prints a traceback
through threading.excepthook and the thread is gone, but a "running" flag or a
liveness gauge set before the loop keeps claiming it is alive. THESHOW
2026-12-13: shioaji-contract-refresh died on shioaji.AuthError while
_contract_refresh_running and shioaji_thread_alive stayed True.

The rule is lexical. It resolves a threading.Thread(target=...) to a function
in the same module and flags a while loop in that function that has no
try/except Exception (or BaseException, or a bare except) around it or inside
its body. It is a presence check, not a coverage proof.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_discipline", ROOT / "scripts" / "check_discipline.py")
assert _spec is not None and _spec.loader is not None
cd = importlib.util.module_from_spec(_spec)
sys.modules["check_discipline"] = cd
_spec.loader.exec_module(cd)

PLATFORM_FILE = "src/hft_platform/feed_adapter/example.py"


def _t001(tmp_path: Path, source: str, rel: str = PLATFORM_FILE) -> list:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return [v for v in cd.check_file(path) if v.rule_id == "HFT-T001"]


def _lines(found: list) -> list[int]:
    return [v.line for v in found]


# --------------------------------------------------------------------------- #
# Flagged                                                                      #
# --------------------------------------------------------------------------- #


def test_local_function_target_with_an_unguarded_loop_is_rejected(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(work):\n"
        "    def _loop():\n"
        "        while True:\n"
        "            work()\n"
        "    threading.Thread(target=_loop, daemon=True).start()\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [5]
    assert found[0].severity == cd.Severity.HIGH
    assert "start._loop" in found[0].message


def test_method_target_with_an_unguarded_loop_is_rejected(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "class Poller:\n"
        "    def start(self):\n"
        "        self._t = threading.Thread(target=self._run)\n"
        "        self._t.start()\n"
        "\n"
        "    def _run(self):\n"
        "        while self._on:\n"
        "            self.poll()\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [9]
    assert "Poller._run" in found[0].message


def test_module_level_function_target_is_rejected(tmp_path):
    src = "import threading\n\ndef _loop():\n    while True:\n        pass\n\nt = threading.Thread(target=_loop)\n"
    assert _lines(_t001(tmp_path, src)) == [4]


def test_from_import_of_thread_is_recognised(tmp_path):
    src = (
        "from threading import Thread\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_aliased_threading_module_is_recognised(tmp_path):
    src = (
        "import threading as th\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    th.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_positional_target_is_recognised(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    threading.Thread(None, _loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


@pytest.mark.parametrize("partial", ["functools.partial", "partial"])
def test_partial_wrapped_target_is_followed(tmp_path, partial):
    src = (
        "import functools\n"
        "import threading\n"
        "from functools import partial\n"
        "\n"
        "def start():\n"
        "    def _loop(n):\n"
        "        while True:\n"
        "            pass\n"
        f"    threading.Thread(target={partial}(_loop, 1)).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [7]


def test_a_narrow_except_does_not_protect_the_loop(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(q):\n"
        "    def _loop():\n"
        "        while True:\n"
        "            try:\n"
        "                q.get()\n"
        "            except KeyError:\n"
        "                continue\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_try_finally_without_a_handler_does_not_protect_the_loop(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(state):\n"
        "    def _loop():\n"
        "        try:\n"
        "            while state.on:\n"
        "                state.tick()\n"
        "        finally:\n"
        "            state.on = False\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [6]


def test_a_broad_handler_that_reraises_does_not_protect_the_loop(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(state):\n"
        "    def _loop():\n"
        "        while state.on:\n"
        "            try:\n"
        "                state.tick()\n"
        "            except Exception:\n"
        "                state.log()\n"
        "                raise\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_a_loop_inside_the_handler_of_a_broad_try_is_not_protected(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(state):\n"
        "    def _loop():\n"
        "        try:\n"
        "            state.once()\n"
        "        except Exception:\n"
        "            while state.on:\n"
        "                state.tick()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [8]


def test_a_guarded_startup_does_not_protect_the_later_loop(tmp_path):
    """The shape of the pre-fix contract-refresh loop: startup guarded or not, the loop was bare."""
    src = (
        "import threading\n"
        "\n"
        "def start(rt):\n"
        "    def _refresh_loop():\n"
        "        try:\n"
        "            rt.startup()\n"
        "        except Exception:\n"
        "            pass\n"
        "        while rt.running:\n"
        "            rt.refresh()\n"
        "    threading.Thread(target=_refresh_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [9]


def test_the_pre_fix_contract_refresh_loop_is_rejected(tmp_path):
    src = (
        "import threading\n"
        "import time\n"
        "\n"
        "class ContractsRuntime:\n"
        "    def start_contract_refresh_thread(self):\n"
        "        def _refresh_loop():\n"
        "            if self.is_contract_cache_stale():\n"
        "                self.refresh_contracts_and_symbols()\n"
        "            next_refresh = time.monotonic() + self._client._contract_refresh_s\n"
        "            while self._client._contract_refresh_running:\n"
        "                time.sleep(60.0)\n"
        "                if not self._client._contract_refresh_running:\n"
        "                    break\n"
        "                if time.monotonic() >= next_refresh:\n"
        "                    self.refresh_contracts_and_symbols()\n"
        "                    next_refresh = time.monotonic() + self._client._contract_refresh_s\n"
        "            self._client._contract_refresh_running = False\n"
        "\n"
        "        self._client._contract_refresh_thread = threading.Thread(target=_refresh_loop)\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [10]
    assert "start_contract_refresh_thread._refresh_loop" in found[0].message


def test_each_unguarded_loop_in_the_target_is_reported(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.a:\n"
        "            s.tick()\n"
        "        while s.b:\n"
        "            s.tock()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5, 7]


def test_one_target_started_twice_is_reported_once(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            s.tick()\n"
        "    threading.Thread(target=_loop).start()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_the_rule_is_blocking():
    assert "HFT-T001" in cd._BLOCKING_RULES
    violation = cd.Violation("f.py", 1, cd.Severity.HIGH, "HFT-T001", "m")
    assert cd.should_fail([violation]) is True


# --------------------------------------------------------------------------- #
# Accepted                                                                     #
# --------------------------------------------------------------------------- #


def test_a_broad_try_inside_the_loop_body_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.log()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_broad_try_around_the_loop_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        try:\n"
        "            while s.on:\n"
        "                s.tick()\n"
        "        except Exception:\n"
        "            s.log()\n"
        "        finally:\n"
        "            s.on = False\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


@pytest.mark.parametrize(
    "handler",
    [
        "except Exception:",
        "except BaseException:",
        "except:",
        "except (ValueError, Exception):",
        "except builtins.Exception:",
    ],
)
def test_every_spelling_of_a_broad_handler_is_accepted(tmp_path, handler):
    src = (
        "import builtins\n"
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        f"            {handler}\n"
        "                s.log()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_handler_that_reraises_only_conditionally_is_accepted(tmp_path):
    """The Shioaji quote watchdog's shape: count errors, give up after N."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.errors += 1\n"
        "                if s.errors > 5:\n"
        "                    raise\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_broad_try_nested_in_an_if_inside_the_loop_is_accepted(tmp_path):
    """Documented limit: the rule checks presence, not that the try covers every statement."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            if s.due():\n"
        "                try:\n"
        "                    s.tick()\n"
        "                except Exception:\n"
        "                    s.log()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_except_star_exception_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "            except* Exception:\n"
        "                s.log()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_the_post_fix_contract_refresh_loop_is_accepted():
    """The real file: its refresh loop must stay clean of the rule it motivated."""
    path = ROOT / "src" / "hft_platform" / "feed_adapter" / "shioaji" / "contracts_runtime.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = [name for name, _call, _loop in cd.unguarded_thread_loops(tree, path)]
    assert not [n for n in names if "start_contract_refresh_thread" in n], names


# --------------------------------------------------------------------------- #
# Not examined                                                                 #
# --------------------------------------------------------------------------- #


def test_a_function_that_is_not_a_thread_target_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def poll(s):\n"
        "    while s.on:\n"
        "        s.tick()\n"
        "\n"
        "def start(s):\n"
        "    threading.Thread(target=s.run).start()\n"
    )
    assert _t001(tmp_path, src) == []


@pytest.mark.parametrize(
    "target",
    ["obj.method", "lambda: None", "imported_fn", "self._client._loop"],
)
def test_an_unresolvable_target_is_not_examined(tmp_path, target):
    src = (
        "import threading\n"
        "from elsewhere import imported_fn\n"
        "\n"
        "class A:\n"
        "    def start(self, obj):\n"
        f"        threading.Thread(target={target}).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_thread_class_from_another_module_is_ignored(tmp_path):
    src = (
        "from mylib import Thread\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_loop_in_a_nested_function_of_the_target_is_a_separate_scope(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        def helper():\n"
        "            while True:\n"
        "                pass\n"
        "        s.helper = helper\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_target_without_a_while_loop_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _once():\n"
        "        for item in s.items:\n"
        "            item.run()\n"
        "    threading.Thread(target=_once).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_test_files_are_not_examined(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src, rel="src/hft_platform/feed_adapter/test_example.py") == []


def test_files_outside_the_platform_package_are_not_examined(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            pass\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src, rel="research/example.py") == []


# --------------------------------------------------------------------------- #
# Exemptions                                                                   #
# --------------------------------------------------------------------------- #

_UNGUARDED = (
    "import threading\n"
    "\n"
    "def start(s):\n"
    "    def _loop():\n"
    "        while s.on:\n"
    "            s.tick()\n"
    "    threading.Thread(target=_loop).start()\n"
)


def test_an_exempted_target_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/example.py", "start._loop"), "reason")
    assert _t001(tmp_path, _UNGUARDED) == []


def test_an_exemption_is_keyed_to_its_file_and_function(tmp_path, monkeypatch):
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/other.py", "start._loop"), "reason")
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/example.py", "start._other"), "reason")
    assert _lines(_t001(tmp_path, _UNGUARDED)) == [5]


def test_exemption_lookup_ignores_a_checkout_directory_named_like_the_package(tmp_path, monkeypatch):
    """~/hft_platform/... is the repo root, not the package: key on the last hft_platform component."""
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/example.py", "start._loop"), "reason")
    rel = "hft_platform/.claude/worktrees/w/src/hft_platform/feed_adapter/example.py"
    assert _t001(tmp_path, _UNGUARDED, rel=rel) == []


def test_every_exemption_carries_a_reason():
    for key, reason in cd._HFT_T001_EXEMPT.items():
        assert isinstance(reason, str) and len(reason.split()) >= 8, f"exemption {key} needs a real reason"


# --------------------------------------------------------------------------- #
# The repository                                                               #
# --------------------------------------------------------------------------- #


def _repo_findings() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for py_file in sorted((ROOT / "src").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        rel = cd._src_relative(py_file)
        for qualname, _call, _loop in cd.unguarded_thread_loops(tree, py_file):
            found.add((rel, qualname))
    return found


def test_src_has_no_thread_loop_outside_the_exemptions():
    unexempted = sorted(_repo_findings() - set(cd._HFT_T001_EXEMPT))
    assert not unexempted, (
        "thread-target loop(s) with no try/except Exception in or around them; guard the loop "
        f"(see HFT-T001 in scripts/check_discipline.py) or record a reasoned exemption: {unexempted}"
    )


def test_every_exemption_still_matches_a_real_finding():
    """A stale exemption would silently excuse the next function that reuses the name."""
    stale = sorted(set(cd._HFT_T001_EXEMPT) - _repo_findings())
    assert not stale, f"exemption(s) no longer match any unguarded thread loop; delete them: {stale}"
