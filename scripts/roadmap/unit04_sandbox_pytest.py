#!/usr/bin/env python3
"""Run pytest in sandboxes that deny writes to asyncio's wakeup socket.

A short selector timeout lets the loop notice callbacks queued by executor
threads. This changes loop scheduling and must not be used for latency claims.
"""

import selectors
import sys

import pytest

original_select = selectors.EpollSelector.select


def polling_select(self, timeout=None):
    return original_select(self, min(timeout, 0.01) if timeout is not None else 0.01)


selectors.EpollSelector.select = polling_select
raise SystemExit(pytest.main(sys.argv[1:]))
