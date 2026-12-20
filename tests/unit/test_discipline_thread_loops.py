"""HFT-T001: a thread target's while loop needs a broad try/except in or around it.

One uncaught exception ends a background thread. Python prints a traceback
through threading.excepthook and the thread is gone, but a "running" flag or a
liveness gauge set before the loop keeps claiming it is alive. THESHOW
2026-12-13: shioaji-contract-refresh died on shioaji.AuthError while
_contract_refresh_running and shioaji_thread_alive stayed True.

The rule is lexical. It resolves a threading.Thread(target=...) -- a function, a
method, a functools.partial, or a lambda that does nothing but call one of those
-- to a function in the same module and flags a while loop in that function
unless the loop body is protected: its work runs inside a try with a broad
handler (Exception, BaseException or a bare except) that sits inside the loop
and keeps it looping. A try around the loop, a handler that leaves the loop on
every path, and a handler that can re-raise all end the thread on an error and
so do not protect it.

A guard also has to say so and to wait. Its handler must make the failure visible (a warning-or-worse
log, a metric increment, an error counter, a call named for the failure); `pass`, `continue` and
debug or info logs hide a failure that repeats. And an outermost loop must bound its retry rate with a
sleep or a wait on the path from the handler back to the try, so a failure that repeats cannot spin
the thread.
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
    src = "import threading\n\ndef _loop():\n    while True:\n        work()\n\nt = threading.Thread(target=_loop)\n"
    assert _lines(_t001(tmp_path, src)) == [4]


def test_from_import_of_thread_is_recognised(tmp_path):
    src = (
        "from threading import Thread\n"
        "\n"
        "def start():\n"
        "    def _loop():\n"
        "        while True:\n"
        "            work()\n"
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
        "            work()\n"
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
        "            work()\n"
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
        "            work()\n"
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
        "                q.work()\n"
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


# A try AROUND the loop ends the thread on the first error ------------------------


def test_a_broad_try_around_the_loop_does_not_protect_it(tmp_path):
    """The incident's shape: the first error is logged, the thread ends, nothing clears the running flag."""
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
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [6]


def test_a_try_finally_around_the_loop_does_not_protect_it_either(tmp_path):
    """A finally that clears the flag makes the death visible; the thread is still gone after one error."""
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
    assert _lines(_t001(tmp_path, src)) == [6]


# A handler that leaves the loop on every path -------------------------------------


@pytest.mark.parametrize(
    "handler_body",
    [
        ["break"],
        ["return"],
        ["s.log()", "break"],
        ["s.log()", "return"],
        ["if s.fatal:", "    break", "else:", "    return"],
        ["try:", "    s.cleanup()", "finally:", "    break"],
    ],
    ids=["break", "return", "log-break", "log-return", "if-else-both-leave", "finally-leaves"],
)
def test_a_handler_that_leaves_the_loop_on_every_path_does_not_protect_it(tmp_path, handler_body):
    """The thread ends on the first error and its running flag is still set."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        + "".join(f"                {line}\n" for line in handler_body)
        + "    threading.Thread(target=_loop).start()\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [5]
    assert "start._loop" in found[0].message


# A handler that can re-raise -------------------------------------------------------


@pytest.mark.parametrize(
    "handler_body",
    [
        ["if s.errors > 5:", "    raise"],
        ["s.log()", "if s.errors > 5:", "    raise RuntimeError('give up')"],
        ["if s.fatal:", "    s.log()", "else:", "    raise"],
        ["with s.lock:", "    raise"],
    ],
    ids=["if-raise", "if-raise-new-error", "else-raise", "with-raise"],
)
def test_a_handler_that_can_reraise_does_not_protect_the_loop(tmp_path, handler_body):
    """Only a top-level raise used to count; any path that can raise ends the thread."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        + "".join(f"                {line}\n" for line in handler_body)
        + "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_the_quote_watchdog_shape_with_a_conditional_raise_is_rejected_until_exempted(tmp_path, monkeypatch):
    """Give up after N errors is a deliberate shutdown path, but it has to be written down.

    The rule cannot tell "deliberate, and a finally clears the flag and the liveness gauge"
    from "forgotten", so a function that can end on an error is accepted only through an
    _HFT_T001_EXEMPT entry whose reason says which it is.
    """
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        try:\n"
        "            while s.on:\n"
        "                try:\n"
        "                    s.tick()\n"
        "                except Exception:\n"
        "                    s.errors += 1\n"
        "                    if s.errors > 5:\n"
        "                        raise\n"
        "        finally:\n"
        "            s.on = False\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [6]
    reason = "gives up after five consecutive errors; the finally clears the flag and the liveness gauge, which an alert reads"
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/example.py", "start._loop"), reason)
    assert _t001(tmp_path, src) == []


# A try that covers only part of the loop's work ------------------------------------


def test_work_after_the_guarded_try_is_not_covered(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.first()\n"
        "            except Exception:\n"
        "                s.log()\n"
        "            s.second()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_work_before_the_guarded_try_is_not_covered(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            s.prepare()\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.log()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_a_try_that_wraps_something_trivial_does_not_protect_the_work_beside_it(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.flag = 1\n"
        "            except Exception:\n"
        "                s.log()\n"
        "            s.tick()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_a_guarded_try_nested_beside_work_in_an_if_is_not_covered(tmp_path):
    """The options-refresh loop's old shape: the try guards one call of the block, not the block."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            if s.due:\n"
        "                try:\n"
        "                    s.refresh()\n"
        "                except Exception:\n"
        "                    s.log()\n"
        "                s.report()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_a_call_in_the_condition_of_an_if_around_the_guard_is_not_covered(tmp_path):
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
    assert _lines(_t001(tmp_path, src)) == [5]


@pytest.mark.parametrize("tail", ["else:\n                s.after()", "finally:\n                s.after()"])
def test_work_in_the_else_or_finally_of_the_guarded_try_is_not_covered(tmp_path, tail):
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
        f"            {tail}\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_an_inner_loop_outside_the_guard_is_reported_with_the_outer_one(tmp_path):
    src = (
        "import threading\n"
        "import time\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            time.sleep(1)\n"
        "            while s.more:\n"
        "                s.tick()\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [6, 8]


# A lambda target is followed into the function it calls ----------------------------


def test_a_lambda_calling_a_method_is_followed_into_it(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "class Poller:\n"
        "    def start(self):\n"
        "        self._t = threading.Thread(target=lambda: self._run())\n"
        "        self._t.start()\n"
        "\n"
        "    def _run(self):\n"
        "        while self._on:\n"
        "            self.poll()\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [9]
    assert "Poller._run" in found[0].message


@pytest.mark.parametrize("call", ["_loop()", "_loop(1, key=2)"])
def test_a_lambda_calling_a_module_function_is_followed_into_it(tmp_path, call):
    src = (
        "import threading\n"
        "\n"
        "def _loop(*args, **kwargs):\n"
        "    while True:\n"
        "        work()\n"
        "\n"
        f"t = threading.Thread(target=lambda: {call})\n"
    )
    assert _lines(_t001(tmp_path, src)) == [4]


def test_a_lambda_calling_a_local_function_is_followed_into_it(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            s.tick()\n"
        "    threading.Thread(target=lambda: _loop()).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


def test_a_lambda_given_as_the_positional_target_is_followed(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            s.tick()\n"
        "    threading.Thread(None, lambda: _loop()).start()\n"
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
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_guard_inside_the_loop_inside_a_try_finally_is_accepted(tmp_path):
    """The contract-refresh shape: the finally reports the thread's end, the inner guard keeps it looping."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        try:\n"
        "            while not s.stop.wait(1):\n"
        "                try:\n"
        "                    s.tick()\n"
        "                except Exception:\n"
        "                    s.logger.error('failed')\n"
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
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.tick()\n"
        f"            {handler}\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_broad_try_nested_in_an_if_with_an_inert_condition_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            if s.due:\n"
        "                try:\n"
        "                    s.tick()\n"
        "                except Exception:\n"
        "                    s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_pacing_logging_and_flag_checks_beside_the_guard_are_accepted(tmp_path):
    """Waits, log calls and "should I stop" checks are not work the rule asks a try to cover."""
    src = (
        "import threading\n"
        "import time\n"
        "\n"
        "def start(s, logger):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            time.sleep(1.0)\n"
        "            s._stop.wait(0.5)\n"
        "            if not s.on or s._stop.is_set():\n"
        "                break\n"
        "            started = time.monotonic()\n"
        "            logger.info('tick')\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "            s.last = started\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_queue_consumer_with_a_narrow_fetch_and_a_guarded_handler_is_accepted(tmp_path):
    src = (
        "import queue\n"
        "import threading\n"
        "\n"
        "def start(s, q):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                item = q.get(timeout=0.5)\n"
        "            except queue.Empty:\n"
        "                continue\n"
        "            try:\n"
        "                s.handle(item)\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_every_statement_in_a_with_around_the_guard_may_be_inert(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            with s.lock:\n"
        "                try:\n"
        "                    s.tick()\n"
        "                except Exception:\n"
        "                    s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_an_inner_loop_inside_the_guard_is_covered_by_it(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                while s.more:\n"
        "                    s.tick()\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


@pytest.mark.parametrize(
    "handler_body",
    [
        ["s.logger.error('failed')"],
        ["s.logger.error('failed')", "continue"],
        ["s.logger.error('failed')", "if s.stopping:", "    break"],
        ["s.logger.error('failed')", "if s.stopping:", "    return"],
        ["s.logger.error('failed')", "for _ in s.items:", "    break"],
    ],
    ids=["log", "log-continue", "conditional-break", "conditional-return", "break-of-an-inner-loop"],
)
def test_a_handler_that_keeps_the_loop_going_on_some_path_is_accepted(tmp_path, handler_body):
    """A conditional exit is the loop's own stop logic; only "always leaves" and "can raise" end the thread."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                pass\n"
        "    threading.Thread(target=_loop).start()\n"
    ).replace(
        "                pass\n",
        "".join(f"                {line}\n" for line in handler_body),
    )
    assert _t001(tmp_path, src) == []


def test_a_break_that_only_leaves_an_inner_for_loop_does_not_end_the_thread(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            for item in s.items:\n"
        "                try:\n"
        "                    item.run()\n"
        "                except Exception:\n"
        "                    s.logger.error('failed')\n"
        "                    break\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_guarded_loop_reached_through_a_lambda_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "class Poller:\n"
        "    def start(self):\n"
        "        self._t = threading.Thread(target=lambda: self._run())\n"
        "\n"
        "    def _run(self):\n"
        "        while not self._stop.wait(1):\n"
        "            try:\n"
        "                self.poll()\n"
        "            except Exception:\n"
        "                self.logger.error('failed')\n"
    )
    assert _t001(tmp_path, src) == []


def test_except_star_exception_is_accepted(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.tick()\n"
        "            except* Exception:\n"
        "                s.logger.error('failed')\n"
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
# A handler that hides a failure, or retries it without waiting                #
# --------------------------------------------------------------------------- #


def _guarded_loop(handler_lines: list[str], before: str = "", after: str = "", condition: str = "s.on") -> str:
    """A thread loop with one guard; before and after are spliced around the try, at loop-body level."""
    handler = "".join(f"                {line}\n" for line in handler_lines)
    return (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        f"        while {condition}:\n" + (f"            {before}\n" if before else "") + "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        + handler
        + (f"            {after}\n" if after else "")
        + "    threading.Thread(target=_loop).start()\n"
    )


@pytest.mark.parametrize(
    "handler_lines",
    [
        ["pass"],
        ["continue"],
        ["..."],
        ["logger.debug('failed')"],
        ["logger.info('failed')"],
        ["logger.debug('failed')", "pass"],
        ["s.last_error = 'x'"],
        ["s.flag.set()"],
    ],
    ids=["pass", "continue", "ellipsis", "debug", "info", "debug-pass", "stored-attribute", "event-set"],
)
def test_a_handler_that_hides_the_failure_is_rejected(tmp_path, handler_lines):
    found = _t001(tmp_path, _guarded_loop(handler_lines, before="s.stop.wait(1)"))
    assert len(found) == 1
    assert "hides the failure" in found[0].message
    assert "start._loop" in found[0].message


@pytest.mark.parametrize(
    "handler_lines",
    [
        ["logger.warning('failed')"],
        ["logger.warn('failed')"],
        ["logger.error('failed')"],
        ["logger.exception('failed')"],
        ["logger.critical('failed')"],
        ["metrics.errors.labels(kind='x').inc()"],
        ["metrics.duration.observe(1.0)"],
        ["s.loop_errors += 1"],
        ["s.record_error(exc)"],
        ["s.disarm()"],
        ["logger.debug('failed')", "logger.error('failed')"],
    ],
    ids=[
        "warning",
        "warn",
        "error",
        "exception",
        "critical",
        "inc",
        "observe",
        "error-counter",
        "named-for-the-failure",
        "disarm",
        "debug-then-error",
    ],
)
def test_a_handler_with_a_visible_signal_is_accepted(tmp_path, handler_lines):
    assert _t001(tmp_path, _guarded_loop(handler_lines, before="s.stop.wait(1)")) == []


def test_a_silent_guard_around_nothing_but_a_metric_write_is_accepted_beside_a_loud_one(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s, q):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "            try:\n"
        "                s.metrics.depth.labels(q='a').set(q.qsize())\n"
        "            except Exception:\n"
        "                pass\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_a_silent_guard_around_real_work_does_not_protect_it(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            try:\n"
        "                s.sample_cpu()\n"
        "            except Exception:\n"
        "                pass\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    found = _t001(tmp_path, src)
    assert _lines(found) == [5] and "hides the failure" in found[0].message


def test_a_loud_handler_that_continues_with_no_wait_anywhere_is_rejected(tmp_path):
    found = _t001(tmp_path, _guarded_loop(["logger.exception('failed')", "continue"]))
    assert _lines(found) == [5]
    assert "no wait on the retry path" in found[0].message


def test_a_loud_handler_that_falls_through_with_no_wait_anywhere_is_rejected(tmp_path):
    found = _t001(tmp_path, _guarded_loop(["logger.exception('failed')"]))
    assert _lines(found) == [5] and "no wait on the retry path" in found[0].message


def test_a_wait_after_the_try_does_not_pace_a_handler_that_continues(tmp_path):
    src = _guarded_loop(["logger.exception('failed')", "continue"], after="s.stop.wait(1)")
    found = _t001(tmp_path, src)
    assert _lines(found) == [5] and "no wait on the retry path" in found[0].message


def test_a_wait_in_the_try_body_after_other_work_does_not_pace_the_retry(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                s.tick()\n"
        "                s.stop.wait(1)\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _lines(_t001(tmp_path, src)) == [5]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"before": "s.stop.wait(1)"},
        {"before": "time.sleep(1)"},
        {"before": "s.cond.wait_for(s.ready, 1)"},
        {"before": "item = s.queue.get(timeout=1)"},
        {"before": "item = s.queue.get()"},
        {"condition": "not s.stop.wait(1)"},
        {"after": "s.stop.wait(1)"},
    ],
    ids=["event-wait", "sleep", "condition-wait", "get-timeout", "blocking-get", "wait-in-condition", "wait-after"],
)
def test_a_retry_path_with_a_wait_is_accepted(tmp_path, kwargs):
    assert _t001(tmp_path, _guarded_loop(["logger.error('failed')"], **kwargs)) == []


@pytest.mark.parametrize("pacing", ["s.stop.wait(1)", "time.sleep(2)", "s._sleep_while_running(5)"])
def test_a_wait_in_the_handler_paces_a_handler_that_continues(tmp_path, pacing):
    assert _t001(tmp_path, _guarded_loop(["logger.error('failed')", pacing, "continue"])) == []


def test_a_dict_get_is_not_a_wait(tmp_path):
    found = _t001(tmp_path, _guarded_loop(["logger.error('failed')"], before="x = s.cfg.get('k', 1)"))
    assert _lines(found) == [5] and "no wait on the retry path" in found[0].message


def test_a_sleep_as_the_first_statement_of_the_try_body_paces_the_retry(tmp_path):
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while s.on:\n"
        "            try:\n"
        "                time.sleep(s.interval())\n"
        "                s.tick()\n"
        "            except Exception:\n"
        "                s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_an_inner_while_is_not_examined_for_a_wait(tmp_path):
    """A drain loop nested in a paced loop leaves when the work runs out; its iterations are not retries."""
    src = (
        "import threading\n"
        "\n"
        "def start(s):\n"
        "    def _loop():\n"
        "        while not s.stop.wait(1):\n"
        "            while s.more:\n"
        "                try:\n"
        "                    s.take()\n"
        "                except Exception:\n"
        "                    s.logger.error('failed')\n"
        "    threading.Thread(target=_loop).start()\n"
    )
    assert _t001(tmp_path, src) == []


def test_an_exemption_covers_a_silent_or_unpaced_loop_too(tmp_path, monkeypatch):
    monkeypatch.setitem(cd._HFT_T001_EXEMPT, ("hft_platform/feed_adapter/example.py", "start._loop"), "reason")
    assert _t001(tmp_path, _guarded_loop(["pass"])) == []


def test_unguarded_thread_loops_still_reports_every_reason(tmp_path):
    path = tmp_path / PLATFORM_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_guarded_loop(["pass"]))
    tree = ast.parse(path.read_text())
    assert [name for name, _call, _loop in cd.unguarded_thread_loops(tree, path)] == ["start._loop"]
    assert [reason for *_rest, reason in cd.thread_loop_findings(tree, path)] == [cd.REASON_SILENT]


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
    [
        "obj.method",
        "lambda: None",
        "imported_fn",
        "self._client._loop",
        "lambda: obj.method()",
        "lambda: imported_fn()",
        "lambda: (obj.pre(), self.run())",
    ],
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
        "            work()\n"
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
        "                work()\n"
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
        "            work()\n"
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
        "            work()\n"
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
