"""The Friday night session's after-midnight tail was outside the reconnect window.

Asks the real market-data reconnect mixin whether each recorded Taipei instant is inside the
reconnect window, with the production day and hour configuration recorded with the incident.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import _rig

SRC = _rig.pin_tree()

from hft_platform.services._md_reconnect import MarketDataReconnectMixin


class WindowProbe(MarketDataReconnectMixin):
    """A reconnect mixin carrying nothing but the window configuration."""

    def __init__(self, config):
        self.reconnect_days = set(config["days"])
        self.reconnect_hours = config["hours"]
        self.reconnect_hours_2 = config["hours_2"]
        self._reconnect_tzinfo = ZoneInfo(config["timezone"])


def within_window(probe, local_iso, zone):
    moment = dt.datetime.fromisoformat(local_iso).replace(tzinfo=zone)
    with patch("hft_platform.services._md_reconnect.timebase.now_s", return_value=moment.timestamp()):
        return bool(probe._within_reconnect_window())


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    probe = WindowProbe(inputs["config"])
    zone = ZoneInfo(inputs["config"]["timezone"])
    answers = {item["label"]: within_window(probe, item["local"], zone) for item in inputs["instants"]}
    chain = _rig.Chain()
    tail_rejected = [label for label in inputs["night_tail_instants"] if not answers[label]]
    chain.mark("live_night_session_tail_outside_reconnect_window", bool(tail_rejected))
    _rig.emit(SRC, chain, {"within_window": answers})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
