"""Coverage tests for hft_platform.cli (package entry): sys.path bootstrap and thread stack size."""

from __future__ import annotations

import sys
import threading
from argparse import Namespace

import pytest

import hft_platform.cli as cli


@pytest.fixture()
def fake_checkout(tmp_path, monkeypatch):
    package_file = tmp_path / "src" / "hft_platform" / "cli" / "__init__.py"
    monkeypatch.setattr(cli, "__file__", str(package_file))
    monkeypatch.setattr(sys, "path", list(sys.path))
    return tmp_path.resolve()


def test_root_without_a_research_directory_is_not_added_to_sys_path(fake_checkout):
    before = list(sys.path)

    cli._ensure_project_root_on_path()

    assert sys.path == before
    assert str(fake_checkout) not in sys.path


def test_root_with_a_research_directory_is_put_first_on_sys_path(fake_checkout):
    (fake_checkout / "research").mkdir()
    assert str(fake_checkout) not in sys.path

    cli._ensure_project_root_on_path()

    assert sys.path[0] == str(fake_checkout)


def test_root_already_on_sys_path_is_not_added_twice(fake_checkout):
    (fake_checkout / "research").mkdir()
    sys.path.append(str(fake_checkout))
    before = list(sys.path)

    cli._ensure_project_root_on_path()

    assert sys.path == before


class _Parser:
    def __init__(self, parsed: Namespace) -> None:
        self.parsed = parsed
        self.seen_argv: list[list[str]] = []
        self.help_printed = 0

    def parse_args(self, argv: list[str]) -> Namespace:
        self.seen_argv.append(argv)
        return self.parsed

    def print_help(self) -> None:
        self.help_printed += 1


@pytest.fixture()
def main_env(monkeypatch):
    stack_sizes: list[int] = []
    logging_calls: list[bool] = []
    parser = _Parser(Namespace())
    monkeypatch.setattr(threading, "stack_size", lambda size: stack_sizes.append(size))
    monkeypatch.setattr(cli, "configure_logging", lambda: logging_calls.append(True))
    monkeypatch.setattr(cli, "build_parser", lambda: parser)
    monkeypatch.setattr(cli, "_ensure_project_root_on_path", lambda: None)
    return Namespace(stack_sizes=stack_sizes, logging_calls=logging_calls, parser=parser)


@pytest.mark.parametrize(("env_value", "expected"), [("0", []), ("-3", []), ("4", [4 * 1024 * 1024])])
def test_thread_stack_size_is_applied_only_when_positive(main_env, monkeypatch, env_value, expected):
    monkeypatch.setenv("HFT_THREAD_STACK_SIZE_MB", env_value)

    assert cli.main([]) == 1

    assert main_env.stack_sizes == expected
    assert main_env.logging_calls == [True]


def test_default_thread_stack_size_is_two_megabytes(main_env, monkeypatch):
    monkeypatch.delenv("HFT_THREAD_STACK_SIZE_MB", raising=False)

    cli.main([])

    assert main_env.stack_sizes == [2 * 1024 * 1024]


def test_command_without_a_handler_prints_help_and_returns_one(main_env, monkeypatch):
    monkeypatch.setenv("HFT_THREAD_STACK_SIZE_MB", "0")

    assert cli.main(["bogus"]) == 1

    assert main_env.parser.seen_argv == [["bogus"]]
    assert main_env.parser.help_printed == 1


def test_handler_receives_the_parsed_args_and_main_returns_zero(main_env, monkeypatch):
    monkeypatch.setenv("HFT_THREAD_STACK_SIZE_MB", "0")
    received: list[Namespace] = []
    main_env.parser.parsed = Namespace(func=received.append, flag=True)

    assert cli.main(["whatever"]) == 0

    assert received == [main_env.parser.parsed]
    assert main_env.parser.help_printed == 0
