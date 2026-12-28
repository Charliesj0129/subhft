"""A symbol the feed tracker forgets must leave the per-symbol gap gauge too."""

from __future__ import annotations

from types import SimpleNamespace

from prometheus_client import CollectorRegistry, Gauge

from hft_platform.services.system import HFTSystem


class _System:
    _publish_feed_gaps = HFTSystem._publish_feed_gaps
    _get_feed_gaps_by_symbol = staticmethod(HFTSystem._get_feed_gaps_by_symbol)

    def __init__(self) -> None:
        self.gaps: dict[str, float] = {}
        self.md_service = SimpleNamespace(get_feed_gaps_by_symbol=lambda: self.gaps)


def test_series_of_an_untracked_symbol_is_removed() -> None:
    registry = CollectorRegistry()
    gauge = Gauge("feed_gap_test_seconds", "gap", ["symbol"], registry=registry)
    system = _System()
    system.gaps = {"TXY36600X6": 5767.0, "TMFA7": 1.0}
    system._publish_feed_gaps(None, gauge)

    system.gaps = {"TMFA7": 2.0}
    system._publish_feed_gaps(None, gauge)

    assert registry.get_sample_value("feed_gap_test_seconds", {"symbol": "TXY36600X6"}) is None
    assert registry.get_sample_value("feed_gap_test_seconds", {"symbol": "TMFA7"}) == 2.0
