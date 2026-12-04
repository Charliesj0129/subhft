"""Sandbox-only pytest fixture for non-concurrency reconciliation tests.

Use real threads for race tests; this plugin makes to_thread calls inline.
"""

import asyncio

import pytest


@pytest.fixture(autouse=True)
def unit06_inline_threads(monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
