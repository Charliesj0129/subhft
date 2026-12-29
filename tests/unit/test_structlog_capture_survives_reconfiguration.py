"""``capture_logs`` still sees a module's events after ``configure_logging`` ran again.

``configure_logging`` asks structlog to cache each logger on first use and hands it a
new processor list every call. A logger first used between two calls kept the old
list, while ``capture_logs`` edits the current one, so the capture saw nothing and
the test blamed the code under test (``test_shioaji_contracts_api_alignment.py``,
``test_shioaji_family_populator.py``). Which tests failed depended on what ran
earlier in the same xdist worker. ``tests/unit/conftest.py`` now forces the cache off
for the whole unit run; these tests pin that.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import structlog
import structlog.testing

from hft_platform.utils.logging import configure_logging

module_logger = structlog.get_logger("test_structlog_capture_survives_reconfiguration")


@pytest.fixture(autouse=True)
def _restore_structlog_config() -> Iterator[None]:
    saved = structlog.get_config()
    yield
    structlog.configure(**saved)


def test_capture_logs_sees_a_module_logger_used_before_configure_logging_ran_again() -> None:
    configure_logging()
    module_logger.info("used_between_the_two_calls")
    configure_logging()

    with structlog.testing.capture_logs() as logs:
        module_logger.info("seen_by_capture_logs", fill_id=7)

    assert [entry["event"] for entry in logs] == ["seen_by_capture_logs"]
    assert logs[0]["fill_id"] == 7


def test_configure_logging_cannot_turn_the_logger_cache_back_on() -> None:
    configure_logging()

    assert structlog.get_config()["cache_logger_on_first_use"] is False


@pytest.mark.parametrize("positional", [False, True])
def test_configure_keeps_its_other_arguments_while_the_cache_stays_off(positional: bool) -> None:
    def tag(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        event_dict["tag"] = "seen"
        return event_dict

    processors = [tag]
    if positional:
        structlog.configure(processors, None, None, None, True)
    else:
        structlog.configure(processors=processors, cache_logger_on_first_use=True)

    config = structlog.get_config()
    assert config["processors"] == [tag]
    assert config["cache_logger_on_first_use"] is False


def test_undoing_a_patched_level_method_does_not_hide_the_logger_from_capture_logs() -> None:
    spied: list[str] = []
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(module_logger, "warning", spied.append)
        module_logger.warning("seen_by_the_spy")
    configure_logging()

    with structlog.testing.capture_logs() as logs:
        module_logger.warning("seen_by_capture_logs")

    assert spied == ["seen_by_the_spy"]
    assert [entry["event"] for entry in logs] == ["seen_by_capture_logs"]
