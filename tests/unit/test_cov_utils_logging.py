"""The stdlib record factory scrubs the stack text of a record as well as its message."""

from __future__ import annotations

import logging

from hft_platform.utils.logging import _scrubbing_record_factory_for

SECRET = "hunter2-very-secret"


def _record(factory, stack_info):
    return factory("hft.test", logging.ERROR, __file__, 10, "plain message", None, None, sinfo=stack_info)


def test_stack_info_secrets_are_masked_in_the_record():
    factory = _scrubbing_record_factory_for(logging.LogRecord)

    record = _record(factory, f"Stack (most recent call last):\n  login(password={SECRET})")

    assert SECRET not in record.stack_info
    assert record.stack_info.startswith("Stack (most recent call last):")
    assert "login(password=" in record.stack_info
    assert record.getMessage() == "plain message"


def test_a_record_without_stack_info_keeps_it_empty():
    factory = _scrubbing_record_factory_for(logging.LogRecord)

    record = _record(factory, None)

    assert record.stack_info is None
