"""Bound selector waits for local tests where executor wakeups are unreliable.

Opt in only through PYTHONPATH; this is not used by production services.
"""

import selectors


class PollingSelector(selectors.PollSelector):
    def select(self, timeout=None):
        return super().select(0.01 if timeout is None else min(timeout, 0.01))


selectors.DefaultSelector = PollingSelector
