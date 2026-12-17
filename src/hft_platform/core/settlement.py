"""Ownership transfer for background operations which outlive caller cancellation."""

import asyncio
from collections.abc import Callable
from typing import TypeVar

_T = TypeVar("_T")


async def settle_on_cancel(task: asyncio.Task[_T], cleanup: Callable[[_T], object]) -> _T:
    """Return the result or clean it up once before propagating cancellation.

    A thread already opening a file or publishing a WAL cannot be stopped by
    cancelling the task waiting for it. Shield every wait, including retries.
    A failed operation has no result to clean up and propagates its own error.
    """
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        cleanup(task.result())
        raise
