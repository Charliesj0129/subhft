"""MarketDataService feature plane: metric sampling, engine failure escalation and shadow-parity comparison."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.events import TickEvent
from hft_platform.services import market_data as md
from hft_platform.services.market_data import MarketDataService

FLAG_BIT, FLAG_LABEL = md._FEATURE_QUALITY_FLAG_LABELS[0]


def make_service() -> MarketDataService:
    tmp = tempfile.TemporaryDirectory()
    cfg = Path(tmp.name) / "symbols.yaml"
    cfg.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    env = {"HFT_FEATURE_ENGINE_ENABLED": "0", "SYMBOLS_CONFIG": str(cfg), "HFT_MONITOR_LIVE_ENABLED": "0"}
    with patch.dict(os.environ, env):
        svc = MarketDataService(MagicMock(spec=RingBufferBus), asyncio.Queue(maxsize=10), MagicMock())
    svc._tmp = tmp
    return svc


def tick() -> TickEvent:
    return TickEvent(meta=None, symbol="2330", price=5_000_000, volume=1)


def events_named(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


class Family:
    """A labelled Prometheus family double that remembers every child it handed out."""

    def __init__(self, fail_labels: bool = False) -> None:
        self.children: dict[tuple, MagicMock] = {}
        self.fail_labels = fail_labels
        self.observe = MagicMock()

    def labels(self, **labels: str) -> MagicMock:
        if self.fail_labels:
            raise RuntimeError("labels failed")
        return self.children.setdefault(tuple(sorted(labels.items())), MagicMock())


def feature_service(**registry: Any) -> MarketDataService:
    svc = make_service()
    engine = MagicMock()
    svc.feature_engine = engine
    svc._fe_process_lob_update = MagicMock(return_value=None)
    svc._maybe_run_feature_shadow_parity = MagicMock()
    svc._emit_trace = MagicMock()
    svc._md_latency_sample_every = 1
    svc._md_latency_counter = 0
    svc._feature_metrics_sample_every = 1
    svc.metrics_registry = SimpleNamespace(**registry)
    return svc


STATS = (1, 2)


class TestFeatureMetrics:
    def test_a_failing_latency_metric_does_not_lose_the_feature_update(self):
        update = SimpleNamespace(feature_set_id="fs", quality_flags=0)
        latency = Family()
        latency.observe.side_effect = RuntimeError("observe failed")
        svc = feature_service(feature_plane_latency_ns=latency)
        svc._fe_process_lob_update.return_value = update

        assert svc._maybe_update_features(tick(), STATS) is update
        latency.observe.assert_called_once()

    def test_latency_is_not_observed_between_sampling_points(self):
        latency = Family()
        svc = feature_service(feature_plane_latency_ns=latency)
        svc._md_latency_sample_every = 2
        svc._md_latency_counter = 1
        svc._fe_process_lob_update.return_value = SimpleNamespace(feature_set_id="fs", quality_flags=0)

        assert svc._maybe_update_features(tick(), STATS) is not None
        latency.observe.assert_not_called()

    def test_an_engine_without_a_feature_view_reports_no_quality_flags(self):
        updates = Family()
        svc = feature_service(feature_plane_updates_total=updates)
        svc.feature_engine = SimpleNamespace()

        assert svc._maybe_update_features(tick(), STATS) is None
        assert [dict(key)["result"] for key in updates.children] == ["updated"]

    def test_a_registry_without_the_latency_metric_skips_it(self):
        svc = feature_service()
        svc._fe_process_lob_update.return_value = SimpleNamespace(feature_set_id="fs", quality_flags=0)

        assert svc._maybe_update_features(tick(), STATS) is not None
        assert svc._feature_latency_metric_child is None

    def test_a_tick_that_changes_no_features_reports_the_engine_view_quality_flags(self):
        updates = Family()
        flags = Family()
        svc = feature_service(feature_plane_updates_total=updates, feature_quality_flags_total=flags)
        svc.feature_engine.get_feature_view.return_value = {"quality_flags": FLAG_BIT}

        assert svc._maybe_update_features(tick(), STATS) is None
        assert svc._maybe_update_features(tick(), STATS) is None

        (updated,) = updates.children.values()
        assert updated.inc.call_count == 2
        assert list(flags.children) == [((("flag", FLAG_LABEL),))]
        assert svc._feature_update_metric_children.keys() == {("updated", svc._feature_set_id_cached)}

    def test_an_engine_view_that_cannot_be_read_counts_as_no_quality_flags(self):
        updates = Family()
        flags = Family()
        svc = feature_service(feature_plane_updates_total=updates, feature_quality_flags_total=flags)
        svc.feature_engine.get_feature_view.side_effect = RuntimeError("view broken")

        assert svc._maybe_update_features(tick(), STATS) is None

        assert flags.children == {}
        assert len(updates.children) == 1

    def test_a_non_dict_engine_view_is_treated_as_having_no_quality_flags(self):
        flags = Family()
        svc = feature_service(feature_quality_flags_total=flags)
        svc.feature_engine.get_feature_view.return_value = "not a dict"

        svc._maybe_update_features(tick(), STATS)

        assert flags.children == {}

    def test_a_broken_updates_metric_never_blocks_the_hot_path_and_recovery_is_reported_to_the_guard(self):
        svc = feature_service(feature_plane_updates_total=Family(fail_labels=True))
        guard = MagicMock()
        guard.report_feature_recovery.side_effect = RuntimeError("guard busy")
        svc._storm_guard = guard
        svc._feature_consecutive_failures = 3

        assert svc._maybe_update_features(tick(), STATS) is None

        guard.report_feature_recovery.assert_called_once_with()
        assert svc._feature_consecutive_failures == 0

    def test_a_metric_less_registry_still_accepts_a_feature_update(self):
        svc = feature_service()
        svc.feature_engine.get_feature_view.return_value = {}

        assert svc._maybe_update_features(tick(), STATS) is None


class TestFeatureFailures:
    def failing_service(self, **registry: Any) -> MarketDataService:
        svc = feature_service(**registry)
        svc._fe_process_lob_update.side_effect = ValueError("engine blew up")
        return svc

    def test_failures_are_counted_individually_and_warned_until_the_escalation_threshold(self):
        updates = Family()
        svc = self.failing_service(feature_plane_updates_total=updates)
        svc._FEATURE_FAILURE_ESCALATE = 3
        guard = MagicMock()
        svc._storm_guard = guard

        with capture_logs() as logs:
            for _ in range(3):
                assert svc._maybe_update_features(tick(), STATS) is None

        (error_child,) = updates.children.values()
        assert error_child.inc.call_count == 3
        assert len(events_named(logs, "feature_engine_update_failed")) == 3
        guard.report_feature_failure.assert_called_once_with(3)

    def test_an_unreachable_storm_guard_and_broken_metric_do_not_mask_the_engine_failure(self):
        svc = self.failing_service(feature_plane_updates_total=Family(fail_labels=True))
        svc._FEATURE_FAILURE_ESCALATE = 1
        guard = MagicMock()
        guard.report_feature_failure.side_effect = RuntimeError("guard busy")
        svc._storm_guard = guard

        assert svc._maybe_update_features(tick(), STATS) is None

        guard.report_feature_failure.assert_called_once_with(1)

    def test_a_registry_without_the_updates_metric_still_records_the_failure(self):
        svc = self.failing_service()

        assert svc._maybe_update_features(tick(), STATS) is None
        assert svc._feature_consecutive_failures == 1


class Update:
    def __init__(self, ids: tuple, values: tuple, feature_set_id: str = "fs") -> None:
        self.feature_ids = ids
        self.values = values
        self.feature_set_id = feature_set_id


class Shadow:
    def __init__(self, update: Any = None, view: Any = None, fail_update: bool = False, fail_view: bool = False):
        self._update = update
        self._view = view
        self.fail_update = fail_update
        self.fail_view = fail_view

    def process_lob_update(self, event: Any, stats: Any, local_ts_ns: int = 0) -> Any:
        if self.fail_update:
            raise RuntimeError("shadow update failed")
        return self._update

    def get_feature_view(self, symbol: str) -> Any:
        if self.fail_view:
            raise RuntimeError("shadow view failed")
        return self._view


def shadow_service(shadow: Any, **registry: Any) -> MarketDataService:
    svc = make_service()
    svc._feature_shadow_engine = shadow
    svc._feature_shadow_counter = 0
    svc._feature_shadow_sample_every = 1
    svc._feature_shadow_mismatch_counter = 0
    svc._feature_shadow_warn_every = 100
    svc._feature_shadow_abs_tolerance = 0.01
    svc._emit_trace = MagicMock()
    svc.metrics_registry = SimpleNamespace(**registry)
    svc.feature_engine = MagicMock()
    return svc


def mismatches(svc: MarketDataService) -> list[str]:
    return [
        call.args[2]["mismatched_features"]
        for call in svc._emit_trace.call_args_list
        if call.args[0] == "feature_shadow_mismatch"
    ]


class TestShadowParity:
    def test_a_shadow_engine_without_the_update_hook_falls_back_to_the_stats_hook_and_failures_are_skipped(self):
        checks = Family()
        shadow = SimpleNamespace(process_lob_stats=MagicMock(side_effect=RuntimeError("stats hook failed")))
        svc = shadow_service(shadow, feature_shadow_parity_checks_total=checks)

        with capture_logs() as logs:
            svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, None)

        shadow.process_lob_stats.assert_called_once_with(STATS, local_ts_ns=0)
        assert events_named(logs, "feature_shadow_engine_update_failed")[0]["reason"] == "stats hook failed"
        assert list(checks.children) == [((("feature_set", "unknown"), ("result", "skipped")))]

    def test_comparison_runs_only_on_every_nth_event(self):
        checks = Family()
        shadow = Shadow(update=Update(("a",), (1,)))
        svc = shadow_service(shadow, feature_shadow_parity_checks_total=checks)
        svc._feature_shadow_sample_every = 2

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("a",), (1,)))
        assert checks.children == {}

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("a",), (1,)))
        assert [dict(key)["result"] for key in checks.children] == ["checked"]

    def test_identical_features_raise_no_mismatch(self):
        mismatch = Family()
        shadow = Shadow(update=Update(("a", "b"), (1, 2.0)))
        svc = shadow_service(shadow, feature_shadow_parity_mismatch_total=mismatch)

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("a", "b"), (1, 2.005)))

        assert mismatch.children == {}
        assert mismatches(svc) == []

    def test_float_and_integer_differences_are_reported_per_feature(self):
        mismatch = Family()
        shadow = Shadow(update=Update(("f", "i", "ok"), (1.0, 5, 7)))
        svc = shadow_service(shadow, feature_shadow_parity_mismatch_total=mismatch)

        with capture_logs() as logs:
            svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("f", "i", "ok"), (1.5, 6, 7)))

        assert mismatches(svc) == [["f", "i"]]
        assert sorted(dict(key)["feature_id"] for key in mismatch.children) == ["f", "i"]
        assert len(events_named(logs, "feature_shadow_parity_mismatch")) == 1

    def test_mismatch_warnings_are_rate_limited(self):
        shadow = Shadow(update=Update(("i",), (5,)))
        svc = shadow_service(shadow)
        svc._feature_shadow_warn_every = 100

        with capture_logs() as logs:
            for _ in range(3):
                svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("i",), (6,)))

        assert svc._feature_shadow_mismatch_counter == 3
        assert len(events_named(logs, "feature_shadow_parity_mismatch")) == 1

    def test_a_different_feature_layout_is_a_mismatch_of_every_primary_feature(self):
        mismatch = Family()
        shadow = Shadow(update=Update(("x",), (1,)))
        svc = shadow_service(shadow, feature_shadow_parity_mismatch_total=mismatch)

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, Update(("a", "b"), (1, 2)))

        assert sorted(dict(key)["feature_id"] for key in mismatch.children) == ["a", "b"]

    def test_without_an_update_the_primary_view_is_compared_with_the_shadow_view(self):
        view = {"values": (1, 2), "feature_ids": ("a", "b"), "feature_set_id": "fs-9"}
        shadow = Shadow(update=None, view={"values": (1, 3), "feature_ids": ("a", "b")})
        svc = shadow_service(shadow)
        svc.feature_engine.get_feature_view.return_value = view

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, None)

        assert mismatches(svc) == [["b"]]
        assert svc._emit_trace.call_args.args[2]["feature_set_id"] == "fs-9"

    @pytest.mark.parametrize(
        ("primary_view", "shadow_view"),
        [
            (RuntimeError("primary view failed"), {"values": (1,), "feature_ids": ("a",)}),
            ("not a dict", {"values": (1,), "feature_ids": ("a",)}),
            ({"values": (1,), "feature_ids": ("a",)}, RuntimeError("shadow view failed")),
            ({"values": (1,), "feature_ids": ("a",)}, "not a dict"),
        ],
    )
    def test_an_unreadable_view_on_either_side_skips_the_comparison(self, primary_view, shadow_view):
        shadow = Shadow(update=None, view=None, fail_view=isinstance(shadow_view, Exception))
        if not isinstance(shadow_view, Exception):
            shadow._view = shadow_view
        svc = shadow_service(shadow)
        if isinstance(primary_view, Exception):
            svc.feature_engine.get_feature_view.side_effect = primary_view
        else:
            svc.feature_engine.get_feature_view.return_value = primary_view

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, None)

        assert mismatches(svc) == []
        assert svc._feature_shadow_mismatch_counter == 0

    def test_a_missing_primary_engine_is_treated_as_an_unreadable_view(self):
        shadow = Shadow(update=Update(("a",), (1,)))
        svc = shadow_service(shadow)
        svc.feature_engine = None

        svc._maybe_run_feature_shadow_parity(tick(), STATS, 0, None)

        assert mismatches(svc) == []

    def test_parity_metrics_are_cached_and_survive_a_broken_registry(self):
        checks = Family()
        svc = shadow_service(Shadow(), feature_shadow_parity_checks_total=checks)

        svc._emit_feature_shadow_check_metric("checked")
        svc._emit_feature_shadow_check_metric("checked")

        (child,) = checks.children.values()
        assert child.inc.call_count == 2

        broken = shadow_service(Shadow(), feature_shadow_parity_checks_total=Family(fail_labels=True))
        broken._emit_feature_shadow_check_metric("checked")
        assert broken._feature_shadow_checks_metric_children == {}

    def test_parity_metrics_are_skipped_when_the_registry_does_not_define_them(self):
        svc = shadow_service(Shadow())

        svc._emit_feature_shadow_check_metric("checked")
        svc._emit_feature_shadow_mismatch_metric("fs", "a")

        assert svc._feature_shadow_checks_metric_children == {}
        assert svc._feature_shadow_mismatch_metric_children == {}

    def test_mismatch_metrics_are_cached_per_feature_and_survive_a_broken_registry(self):
        mismatch = Family()
        svc = shadow_service(Shadow(), feature_shadow_parity_mismatch_total=mismatch)

        svc._emit_feature_shadow_mismatch_metric("fs", "a")
        svc._emit_feature_shadow_mismatch_metric("fs", "a")

        (child,) = mismatch.children.values()
        assert child.inc.call_count == 2

        broken = shadow_service(Shadow(), feature_shadow_parity_mismatch_total=Family(fail_labels=True))
        broken._emit_feature_shadow_mismatch_metric("fs", "a")
        assert broken._feature_shadow_mismatch_metric_children == {}
