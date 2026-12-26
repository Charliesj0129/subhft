from __future__ import annotations

import ast
import json

import pytest

from scripts.check_test_quality_patterns import fixed_sleeps_before_an_assert, main


def _write_test_file(tmp_path, contents: str) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_quality_behavior.py").write_text(contents, encoding="utf-8")


def test_checker_allows_concrete_postcondition(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "def test_updates_state():\n    value = 2 + 2\n    assert value == 4\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 0


def test_checker_rejects_tautological_none_or_not_none(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "def test_bad():\n    value = object()\n    assert value is None or value is not None\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_rejects_tautological_eq_or_neq(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "def test_bad():\n    left = 1\n    right = 2\n    assert left == right or left != right\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_rejects_blanket_except_exception_pass(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "def test_bad():\n"
        "    try:\n"
        "        value = 1 / 1\n"
        "    except Exception:\n"
        "        pass\n"
        "    assert value == 1\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_ignores_except_exception_with_real_assertion(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "def test_handles_fallback():\n"
        "    try:\n"
        "        raise RuntimeError('boom')\n"
        "    except Exception as exc:\n"
        "        assert str(exc) == 'boom'\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 0


def test_checker_inspects_collectable_test_methods(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "class TestQualityPatterns:\n"
        "    def test_bad_method(self):\n"
        "        value = None\n"
        "        assert value is None or value is not None\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_rejects_anonymous_threading_event_wait_with_timeout(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "import threading\n\ndef test_bad():\n    threading.Event().wait(0.001)\n    assert True is True\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_rejects_anonymous_event_wait_through_from_import(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "from threading import Event as Gate\n\ndef test_bad():\n    Gate().wait(timeout=0.5)\n    assert 1 == 1\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_rejects_anonymous_event_wait_through_module_alias_in_a_helper(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "import threading as th\n\ndef _pause():\n    th.Event().wait(0.01)\n\ndef test_ok():\n    assert 1 == 1\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 1


def test_checker_allows_a_named_threading_event_wait(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "import threading\n\ndef test_ok():\n    done = threading.Event()\n    done.set()\n    assert done.wait(1.0)\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 0


def test_checker_allows_anonymous_threading_event_wait_without_a_timeout(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "import threading\n"
        "\n"
        "def _park_forever():\n"
        "    threading.Event().wait()\n"
        "    threading.Event().wait(None)\n"
        "\n"
        "def test_ok():\n"
        "    assert 1 == 1\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 0


def test_checker_allows_an_asyncio_event_wait(tmp_path, monkeypatch):
    _write_test_file(
        tmp_path,
        "import asyncio\n"
        "from asyncio import Event\n"
        "\n"
        "async def _park_forever():\n"
        "    await asyncio.Event().wait()\n"
        "    await Event().wait()\n"
        "\n"
        "def test_ok():\n"
        "    assert 1 == 1\n",
    )
    monkeypatch.chdir(tmp_path)

    assert main() == 0


FIXED_SLEEP = "import time\n\ndef test_x():\n    time.sleep(0.05)\n    assert done()\n"


def test_checker_rejects_one_fixed_sleep_more_than_the_file_may_have(tmp_path, monkeypatch, capsys):
    _write_test_file(tmp_path, FIXED_SLEEP)
    (tmp_path / "scripts").mkdir()
    monkeypatch.chdir(tmp_path)

    assert main() == 1
    assert "1 fixed sleep(s) before an assert, 0 allowed" in capsys.readouterr().out
    assert main(update_baseline=True) == 0
    assert list(json.loads((tmp_path / "scripts/fixed_sleep_baseline.json").read_text()).values()) == [1]
    assert main() == 0


def test_checker_counts_only_sleeps_that_stand_in_for_a_condition():
    source = """
def test_x():
    def slow_broker():
        time.sleep(0.1)
    while not done():
        time.sleep(0.01)
    asyncio.sleep(0)
    assert done()
    time.sleep(1)
"""
    assert fixed_sleeps_before_an_assert(ast.parse(source)) == []
    assert fixed_sleeps_before_an_assert(ast.parse(FIXED_SLEEP)) == [4]


@pytest.mark.parametrize(
    "body",
    [
        "    async def run():\n        await asyncio.sleep(0.1)\n        assert x\n    asyncio.run(run())\n",
        "    async def run():\n        await asyncio.sleep(0.1)\n    asyncio.run(run())\n    assert x\n",
        "    sleep(0.1)\n    assert x\n",
        "    time.sleep(0.1)\n    mock.assert_called_once()\n",
        "    delay = 0.1\n    time.sleep(delay)\n    assert x\n",
    ],
    ids=["checked in a nested body", "nested body, checked after", "bare name", "mock check", "named delay"],
)
def test_checker_sees_every_form_of_a_fixed_sleep(body: str) -> None:
    assert len(fixed_sleeps_before_an_assert(ast.parse("def test_x():\n" + body))) == 1
