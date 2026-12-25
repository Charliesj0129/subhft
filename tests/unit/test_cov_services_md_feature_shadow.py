"""Feature-update metrics, error fallbacks and shadow-engine parity checks of the market-data service."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.feature.engine import (
    QUALITY_FLAG_GAP,
    QUALITY_FLAG_OUT_OF_ORDER,
    QUALITY_FLAG_PARTIAL,
    QUALITY_FLAG_STALE_INPUT,
    QUALITY_FLAG_STATE_RESET,
)
from hft_platform.services import _md_feature_shadow as shadow_mod


class Child:
    def __init__(self) -> None:
        self.count = 0

    def inc(self) -> None:
        self.count += 1


class Vec:
    """A labelled Prometheus counter double keyed by the label set it was asked for."""

    def __init__(self, fail: bool = False) -> None:
        self.children: dict[tuple[tuple[str, str], ...], Child] = {}
        self.requests = 0
        self.fail = fail

    def labels(self, **labels: str) -> Child:
        self.requests += 1
        if self.fail:
            raise RuntimeError("label cardinality exceeded")
        return self.children.setdefault(tuple(sorted(labels.items())), Child())

    def counts(self) -> dict[tuple[tuple[str, str], ...], int]:
        return {key: child.count for key, child in self.children.items()}


class Latency:
    def __init__(self, fail: bool = False) -> None:
        self.values: list[int] = []
        self.fail = fail

    def observe(self, value: int) -> None:
        if self.fail:
            raise RuntimeError("histogram closed")
        self.values.append(value)


def registry(**members: Any) -> SimpleNamespace:
    return SimpleNamespace(**members)


def update(feature_set_id: str = "fs", values: tuple = (1.0, 2), ids: tuple = ("alpha", "beta"), flags: int = 0):
    return SimpleNamespace(feature_set_id=feature_set_id, values=values, feature_ids=ids, quality_flags=flags)


class UpdateEngine:
    """Engine exposing process_lob_update, optionally get_feature_view."""

    def __init__(self, result=None, view: Any = "absent", raises: Exception | None = None) -> None:
        self.result = result
        self.raises = raises
        self.calls: list[tuple[Any, Any, int]] = []
        if view != "absent":
            self._view = view
            self.get_feature_view = self._get_feature_view
        self.views_asked: list[str] = []

    def _get_feature_view(self, symbol: str) -> Any:
        self.views_asked.append(symbol)
        if isinstance(self._view, Exception):
            raise self._view
        return self._view

    def process_lob_update(self, event: Any, stats: Any, local_ts_ns: int = 0):
        self.calls.append((event, stats, local_ts_ns))
        if self.raises is not None:
            raise self.raises
        return self.result


class StatsEngine:
    """Engine exposing only the older process_lob_stats entry point."""

    def __init__(self, result=None) -> None:
        self.result = result
        self.calls: list[tuple[Any, int]] = []

    def process_lob_stats(self, stats: Any, local_ts_ns: int = 0):
        self.calls.append((stats, local_ts_ns))
        return self.result


def make_svc(**overrides: Any) -> SimpleNamespace:
    traces: list[tuple[str, str, dict]] = []
    fields: dict[str, Any] = {
        "feature_engine": None,
        "_feature_shadow_engine": None,
        "_feature_latency_counter": 0,
        "_feature_metrics_counter": 0,
        "metrics_registry": None,
        "_feature_latency_sample_every": 1,
        "_feature_metrics_sample_every": 1,
        "_feature_latency_metric_child": None,
        "_feature_set_id_cached": "fs-cached",
        "_feature_update_metric_children": {},
        "_feature_quality_flag_metric_children": {},
        "_feature_shadow_counter": 0,
        "_feature_shadow_sample_every": 1,
        "_feature_shadow_checks_metric_children": {},
        "_feature_shadow_mismatch_metric_children": {},
        "_feature_shadow_abs_tolerance": 1e-6,
        "_feature_shadow_mismatch_counter": 0,
        "_feature_shadow_warn_every": 10,
        "traces": traces,
    }
    fields.update(overrides)
    svc = SimpleNamespace(**fields)
    svc._emit_trace = lambda kind, trace_id, payload: traces.append((kind, trace_id, payload))
    return svc


def make_event(symbol: str = "TXFA6", local_ts: int | None = 77) -> SimpleNamespace:
    meta = SimpleNamespace(local_ts=local_ts) if local_ts is not None else None
    return SimpleNamespace(symbol=symbol, meta=meta)


STATS = SimpleNamespace(best_bid=100, best_ask=101)


class TestInitShadowEngine:
    def test_without_a_primary_engine_nothing_is_built(self, monkeypatch):
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "1")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", "python")
        svc = make_svc(feature_engine=None)

        shadow_mod.init_feature_shadow_engine(svc)

        assert svc._feature_shadow_engine is None

    def test_parity_flag_off_builds_nothing(self, monkeypatch):
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "0")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", "python")
        svc = make_svc(feature_engine=UpdateEngine())

        shadow_mod.init_feature_shadow_engine(svc)

        assert svc._feature_shadow_engine is None

    @pytest.mark.parametrize(("backend", "reported"), [("", "auto"), ("rust", "rust")])
    def test_a_backend_other_than_python_is_refused_with_a_warning(self, monkeypatch, backend, reported):
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "yes")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", backend)
        svc = make_svc(feature_engine=UpdateEngine())

        with capture_logs() as logs:
            shadow_mod.init_feature_shadow_engine(svc)

        assert svc._feature_shadow_engine is None
        assert [(e["event"], e["requested_backend"]) for e in logs] == [("feature_shadow_engine_unavailable", reported)]

    def test_python_backend_inherits_the_primary_feature_set_id(self, monkeypatch):
        built: list[dict] = []

        class FakeEngine:
            def __init__(self, **kwargs: Any) -> None:
                built.append(kwargs)

        class Primary:
            def feature_set_id(self) -> str:
                return "lob_v3"

        monkeypatch.setattr(shadow_mod, "FeatureEngine", FakeEngine)
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "on")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", "Python")
        svc = make_svc(feature_engine=Primary())

        shadow_mod.init_feature_shadow_engine(svc)

        assert built == [{"feature_set_id": "lob_v3", "emit_events": True}]
        assert isinstance(svc._feature_shadow_engine, FakeEngine)

    def test_primary_without_a_feature_set_id_leaves_the_shadow_to_default(self, monkeypatch):
        built: list[dict] = []

        class FakeEngine:
            def __init__(self, **kwargs: Any) -> None:
                built.append(kwargs)

        monkeypatch.setattr(shadow_mod, "FeatureEngine", FakeEngine)
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "true")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", "python")
        svc = make_svc(feature_engine=object())

        shadow_mod.init_feature_shadow_engine(svc)

        assert built == [{"feature_set_id": None, "emit_events": True}]

    def test_a_shadow_constructor_failure_leaves_the_primary_running_alone(self, monkeypatch):
        def broken(**kwargs: Any):
            raise ValueError("bad feature set")

        monkeypatch.setattr(shadow_mod, "FeatureEngine", broken)
        monkeypatch.setenv("HFT_FEATURE_SHADOW_PARITY", "1")
        monkeypatch.setenv("HFT_FEATURE_SHADOW_BACKEND", "python")
        svc = make_svc(feature_engine=UpdateEngine(), _feature_shadow_engine="stale")

        with capture_logs() as logs:
            shadow_mod.init_feature_shadow_engine(svc)

        assert svc._feature_shadow_engine is None
        assert [(e["event"], e["reason"]) for e in logs] == [("feature_shadow_engine_init_failed", "bad feature set")]


class TestMaybeUpdateFeatures:
    def test_no_engine_or_no_stats_means_no_update(self):
        assert shadow_mod.maybe_update_features(make_svc(), make_event(), STATS) is None
        engine = UpdateEngine(result=update())
        assert shadow_mod.maybe_update_features(make_svc(feature_engine=engine), make_event(), None) is None
        assert engine.calls == []

    def test_stats_without_a_top_of_book_are_not_fed_to_the_engine(self):
        engine = UpdateEngine(result=update())
        svc = make_svc(feature_engine=engine)

        no_ask = SimpleNamespace(best_bid=1)
        no_bid = SimpleNamespace(best_ask=1)

        assert shadow_mod.maybe_update_features(svc, make_event(), no_ask) is None
        assert shadow_mod.maybe_update_features(svc, make_event(), no_bid) is None
        assert engine.calls == []

    def test_the_engine_receives_the_event_stats_and_local_timestamp(self):
        emitted = update()
        engine = UpdateEngine(result=emitted)
        svc = make_svc(feature_engine=engine)
        event = make_event(local_ts=123_456)

        result = shadow_mod.maybe_update_features(svc, event, STATS)

        assert result is emitted
        assert engine.calls == [(event, STATS, 123_456)]
        assert svc._feature_latency_counter == 1
        assert svc._feature_metrics_counter == 1

    def test_an_event_without_meta_runs_with_a_zero_local_timestamp(self):
        engine = UpdateEngine(result=None)
        svc = make_svc(feature_engine=engine)

        result = shadow_mod.maybe_update_features(svc, make_event(local_ts=None), STATS)

        assert result is None
        assert engine.calls[0][2] == 0

    def test_a_missing_local_ts_on_meta_counts_as_zero(self):
        engine = UpdateEngine(result=None)
        svc = make_svc(feature_engine=engine)
        event = SimpleNamespace(symbol="X", meta=SimpleNamespace(local_ts=None))

        shadow_mod.maybe_update_features(svc, event, STATS)

        assert engine.calls[0][2] == 0

    def test_an_engine_with_only_the_stats_entry_point_is_still_driven(self):
        emitted = update()
        engine = StatsEngine(result=emitted)
        svc = make_svc(feature_engine=engine)

        result = shadow_mod.maybe_update_features(svc, make_event(local_ts=9), STATS)

        assert result is emitted
        assert engine.calls == [(STATS, 9)]

    def test_latency_is_observed_on_the_sampled_calls_only(self):
        latency = Latency()
        reg = registry(feature_plane_latency_ns=latency)
        svc = make_svc(
            feature_engine=UpdateEngine(result=update()),
            metrics_registry=reg,
            _feature_latency_sample_every=2,
            _feature_metrics_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)
        assert latency.values == []
        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert len(latency.values) == 1
        assert latency.values[0] >= 0
        assert svc._feature_latency_metric_child is latency

    def test_a_registry_without_a_latency_histogram_skips_the_observation(self):
        svc = make_svc(
            feature_engine=UpdateEngine(result=update()),
            metrics_registry=registry(),
            _feature_metrics_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert svc._feature_latency_metric_child is None

    def test_a_failing_latency_histogram_never_breaks_the_update(self):
        svc = make_svc(
            feature_engine=UpdateEngine(result=update()),
            metrics_registry=registry(feature_plane_latency_ns=Latency(fail=True)),
            _feature_metrics_sample_every=1000,
        )
        emitted = svc.feature_engine.result

        assert shadow_mod.maybe_update_features(svc, make_event(), STATS) is emitted

    def test_an_emitted_update_counts_under_its_own_feature_set(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(result=update(feature_set_id="lob_v9")),
            metrics_registry=registry(feature_plane_updates_total=updates),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)
        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "lob_v9"), ("result", "emitted")): 2}
        assert updates.requests == 1
        assert svc._feature_set_id_cached == "lob_v9"

    def test_quality_flags_of_an_emitted_update_are_counted_per_flag(self):
        quality = Vec()
        flags = QUALITY_FLAG_GAP | QUALITY_FLAG_STALE_INPUT | QUALITY_FLAG_PARTIAL
        svc = make_svc(
            feature_engine=UpdateEngine(result=update(flags=flags)),
            metrics_registry=registry(feature_plane_updates_total=Vec(), feature_quality_flags_total=quality),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)
        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert quality.counts() == {(("flag", "gap"),): 2, (("flag", "stale_input"),): 2, (("flag", "partial"),): 2}
        assert quality.requests == 3

    def test_quality_flags_are_skipped_when_the_registry_has_no_such_counter(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(result=update(flags=QUALITY_FLAG_STATE_RESET | QUALITY_FLAG_OUT_OF_ORDER)),
            metrics_registry=registry(feature_plane_updates_total=updates),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "fs"), ("result", "emitted")): 1}
        assert svc._feature_quality_flag_metric_children == {}

    def test_a_registry_without_the_update_counter_records_no_metric(self):
        svc = make_svc(
            feature_engine=UpdateEngine(result=update()),
            metrics_registry=registry(feature_plane_latency_ns=Latency()),
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert svc._feature_update_metric_children == {}

    def test_no_update_counts_as_updated_with_the_flags_of_the_feature_view(self):
        updates = Vec()
        quality = Vec()
        engine = UpdateEngine(result=None, view={"quality_flags": QUALITY_FLAG_STATE_RESET | QUALITY_FLAG_OUT_OF_ORDER})
        svc = make_svc(
            feature_engine=engine,
            metrics_registry=registry(feature_plane_updates_total=updates, feature_quality_flags_total=quality),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(symbol="MXFA6"), STATS)

        assert updates.counts() == {(("feature_set", "fs-cached"), ("result", "updated")): 1}
        assert quality.counts() == {(("flag", "state_reset"),): 1, (("flag", "out_of_order"),): 1}
        assert engine.views_asked == ["MXFA6"]

    @pytest.mark.parametrize(
        "view",
        [pytest.param(RuntimeError("view unavailable"), id="view-raises"), pytest.param([1, 2], id="view-not-a-dict")],
    )
    def test_an_unusable_feature_view_leaves_the_flags_at_zero(self, view):
        updates = Vec()
        quality = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(result=None, view=view),
            metrics_registry=registry(feature_plane_updates_total=updates, feature_quality_flags_total=quality),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "fs-cached"), ("result", "updated")): 1}
        assert quality.counts() == {}

    def test_an_engine_without_a_feature_view_api_counts_updated_with_no_flags(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=StatsEngine(result=None),
            metrics_registry=registry(feature_plane_updates_total=updates),
            _feature_latency_sample_every=1000,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "fs-cached"), ("result", "updated")): 1}

    def test_metrics_are_only_recorded_every_nth_update(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(result=update()),
            metrics_registry=registry(feature_plane_updates_total=updates),
            _feature_latency_sample_every=1000,
            _feature_metrics_sample_every=3,
        )

        for _ in range(5):
            shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "fs"), ("result", "emitted")): 1}

    def test_a_failing_metric_backend_does_not_lose_the_emitted_update(self):
        emitted = update()
        svc = make_svc(
            feature_engine=UpdateEngine(result=emitted),
            metrics_registry=registry(feature_plane_updates_total=Vec(fail=True)),
            _feature_latency_sample_every=1000,
        )

        assert shadow_mod.maybe_update_features(svc, make_event(), STATS) is emitted

    def test_an_engine_failure_is_traced_counted_and_swallowed(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(raises=RuntimeError("lob desync")),
            metrics_registry=registry(feature_plane_updates_total=updates),
        )

        with capture_logs() as logs:
            result = shadow_mod.maybe_update_features(svc, make_event(symbol="TMFA6"), STATS)

        assert result is None
        assert svc.traces == [("feature_update_error", "", {"symbol": "TMFA6", "reason": "lob desync"})]
        assert updates.counts() == {(("feature_set", "fs-cached"), ("result", "error")): 1}
        assert svc._feature_metrics_counter == 1
        assert svc._feature_latency_counter == 0
        assert [(e["event"], e["reason"]) for e in logs] == [("feature_engine_update_failed", "lob desync")]

    def test_an_engine_failure_reuses_the_cached_error_counter(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(raises=RuntimeError("boom")),
            metrics_registry=registry(feature_plane_updates_total=updates),
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)
        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {(("feature_set", "fs-cached"), ("result", "error")): 2}
        assert updates.requests == 1

    def test_an_engine_failure_off_the_sampling_beat_records_no_metric(self):
        updates = Vec()
        svc = make_svc(
            feature_engine=UpdateEngine(raises=RuntimeError("boom")),
            metrics_registry=registry(feature_plane_updates_total=updates),
            _feature_metrics_sample_every=2,
        )

        shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert updates.counts() == {}
        assert len(svc.traces) == 1

    def test_an_engine_failure_with_no_registry_still_traces(self):
        svc = make_svc(feature_engine=UpdateEngine(raises=RuntimeError("boom")))

        assert shadow_mod.maybe_update_features(svc, make_event(), STATS) is None
        assert [kind for kind, _, _ in svc.traces] == ["feature_update_error"]

    def test_an_engine_failure_on_a_registry_without_the_counter_is_only_traced(self):
        svc = make_svc(feature_engine=UpdateEngine(raises=RuntimeError("boom")), metrics_registry=registry())

        assert shadow_mod.maybe_update_features(svc, make_event(), STATS) is None
        assert svc._feature_update_metric_children == {}

    def test_an_engine_failure_survives_a_failing_error_counter(self):
        svc = make_svc(
            feature_engine=UpdateEngine(raises=RuntimeError("boom")),
            metrics_registry=registry(feature_plane_updates_total=Vec(fail=True)),
        )

        with capture_logs() as logs:
            result = shadow_mod.maybe_update_features(svc, make_event(), STATS)

        assert result is None
        assert [e["event"] for e in logs] == ["operation_fallback", "feature_engine_update_failed"]
        assert logs[0]["error"] == "label cardinality exceeded"


class TestShadowParity:
    def run(self, svc, primary_update, event=None):
        event = event or make_event()
        return shadow_mod.maybe_run_feature_shadow_parity(svc, event, STATS, 5, primary_update)

    def test_without_a_shadow_engine_nothing_is_counted(self):
        svc = make_svc()

        self.run(svc, update())

        assert svc._feature_shadow_counter == 0

    def test_matching_outputs_record_a_check_and_no_mismatch(self):
        checks = Vec()
        mismatches = Vec()
        shadow = UpdateEngine(result=update(values=(1.0 + 1e-9, 2)))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            metrics_registry=registry(
                feature_shadow_parity_checks_total=checks, feature_shadow_parity_mismatch_total=mismatches
            ),
        )

        self.run(svc, update())

        assert shadow.calls[0][2] == 5
        assert checks.counts() == {(("feature_set", "fs-cached"), ("result", "checked")): 1}
        assert mismatches.counts() == {}
        assert svc._feature_shadow_mismatch_counter == 0
        assert svc.traces == []

    def test_a_shadow_without_process_lob_update_is_driven_through_process_lob_stats(self):
        shadow = StatsEngine(result=update())
        svc = make_svc(_feature_shadow_engine=shadow)

        self.run(svc, update())

        assert shadow.calls == [(STATS, 5)]
        assert svc._feature_shadow_mismatch_counter == 0

    def test_a_shadow_failure_is_logged_and_counted_as_skipped(self):
        checks = Vec()
        shadow = UpdateEngine(raises=RuntimeError("shadow crashed"))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_checks_total=checks),
        )

        with capture_logs() as logs:
            self.run(svc, update())

        assert checks.counts() == {(("feature_set", "fs-cached"), ("result", "skipped")): 1}
        assert [(e["event"], e["reason"]) for e in logs] == [("feature_shadow_engine_update_failed", "shadow crashed")]
        assert svc.traces == []

    def test_between_sampled_beats_the_shadow_runs_but_nothing_is_compared(self):
        checks = Vec()
        shadow = UpdateEngine(result=update(values=(9.0, 9)))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            _feature_shadow_sample_every=2,
            metrics_registry=registry(feature_shadow_parity_checks_total=checks),
        )

        self.run(svc, update())

        assert len(shadow.calls) == 1
        assert checks.counts() == {}
        assert svc._feature_shadow_mismatch_counter == 0

    def test_a_float_difference_beyond_tolerance_is_a_traced_mismatch(self):
        mismatches = Vec()
        shadow = UpdateEngine(result=update(values=(1.5, 2)))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches),
        )

        with capture_logs() as logs:
            self.run(svc, update(feature_set_id="lob_v3"), event=make_event(symbol="TXFA6"))

        assert svc._feature_shadow_mismatch_counter == 1
        assert mismatches.counts() == {(("feature_id", "alpha"), ("feature_set", "lob_v3")): 1}
        assert svc.traces == [
            (
                "feature_shadow_mismatch",
                "",
                {
                    "symbol": "TXFA6",
                    "feature_set_id": "lob_v3",
                    "mismatch_count": 1,
                    "mismatched_features": ["alpha"],
                },
            )
        ]
        warned = [e for e in logs if e["event"] == "feature_shadow_parity_mismatch"]
        assert [(e["symbol"], e["mismatch_count"], e["mismatched_features"]) for e in warned] == [
            ("TXFA6", 1, ["alpha"])
        ]

    def test_an_integer_feature_is_compared_exactly(self):
        shadow = UpdateEngine(result=update(values=(1.0, 3)))
        svc = make_svc(_feature_shadow_engine=shadow)

        self.run(svc, update(values=(1.0, 2)))

        assert svc.traces[0][2]["mismatched_features"] == ["beta"]

    def test_a_float_on_only_one_side_still_uses_the_tolerance(self):
        shadow = UpdateEngine(result=update(values=(1.0, 2.0)))
        svc = make_svc(_feature_shadow_engine=shadow)

        self.run(svc, update(values=(1.0, 2)))

        assert svc._feature_shadow_mismatch_counter == 0

    def test_the_mismatch_warning_repeats_only_every_nth_mismatch(self):
        shadow = UpdateEngine(result=update(values=(5.0, 2)))
        svc = make_svc(_feature_shadow_engine=shadow, _feature_shadow_warn_every=3)

        with capture_logs() as logs:
            for _ in range(4):
                self.run(svc, update())

        assert svc._feature_shadow_mismatch_counter == 4
        assert len(svc.traces) == 4
        assert [e["event"] for e in logs] == ["feature_shadow_parity_mismatch", "feature_shadow_parity_mismatch"]

    def test_mismatch_details_are_truncated_for_trace_and_log(self):
        ids = tuple(f"f{i:02d}" for i in range(20))
        shadow = UpdateEngine(result=update(values=tuple(float(i) + 1 for i in range(20)), ids=ids))
        svc = make_svc(_feature_shadow_engine=shadow)

        with capture_logs() as logs:
            self.run(svc, update(values=tuple(float(i) for i in range(20)), ids=ids))

        assert svc.traces[0][2]["mismatch_count"] == 20
        assert svc.traces[0][2]["mismatched_features"] == list(ids[:16])
        assert logs[0]["mismatched_features"] == list(ids[:8])

    def test_different_feature_ids_flag_every_primary_feature_without_a_trace(self):
        mismatches = Vec()
        shadow = UpdateEngine(result=update(ids=("alpha", "gamma")))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches),
        )

        self.run(svc, update(feature_set_id="lob_v3"))

        assert mismatches.counts() == {
            (("feature_id", "alpha"), ("feature_set", "lob_v3")): 1,
            (("feature_id", "beta"), ("feature_set", "lob_v3")): 1,
        }
        assert svc.traces == []
        assert svc._feature_shadow_mismatch_counter == 0

    def test_a_different_value_count_is_a_schema_mismatch(self):
        mismatches = Vec()
        shadow = UpdateEngine(result=update(values=(1.0,)))
        svc = make_svc(
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches),
        )

        self.run(svc, update())

        assert sum(mismatches.counts().values()) == 2
        assert svc.traces == []

    def test_without_a_primary_update_the_feature_view_stands_in(self):
        mismatches = Vec()
        primary = UpdateEngine(
            result=None, view={"values": [1.0, 7], "feature_ids": ["alpha", "beta"], "feature_set_id": "view_fs"}
        )
        shadow = UpdateEngine(result=update(values=(1.0, 2)))
        svc = make_svc(
            feature_engine=primary,
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches),
        )

        self.run(svc, None, event=make_event(symbol="MXFA6"))

        assert primary.views_asked == ["MXFA6"]
        assert mismatches.counts() == {(("feature_id", "beta"), ("feature_set", "view_fs")): 1}
        assert svc.traces[0][2]["feature_set_id"] == "view_fs"

    def test_a_primary_view_without_a_feature_set_keeps_the_cached_one(self):
        mismatches = Vec()
        primary = UpdateEngine(result=None, view={"values": [1.0, 7], "feature_ids": ["alpha", "beta"]})
        shadow = UpdateEngine(result=update(values=(1.0, 2)))
        svc = make_svc(
            feature_engine=primary,
            _feature_shadow_engine=shadow,
            metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches),
        )

        self.run(svc, None)

        assert mismatches.counts() == {(("feature_id", "beta"), ("feature_set", "fs-cached")): 1}

    @pytest.mark.parametrize(
        "primary",
        [
            pytest.param(None, id="no-primary-engine"),
            pytest.param(UpdateEngine(result=None, view=RuntimeError("down")), id="view-raises"),
            pytest.param(UpdateEngine(result=None, view="not-a-dict"), id="view-not-a-dict"),
        ],
    )
    def test_without_any_primary_output_there_is_nothing_to_compare(self, primary):
        shadow = UpdateEngine(result=update())
        svc = make_svc(feature_engine=primary, _feature_shadow_engine=shadow)

        with capture_logs() as logs:
            self.run(svc, None)

        assert svc.traces == []
        assert svc._feature_shadow_mismatch_counter == 0
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == []

    def test_without_a_shadow_update_the_shadow_feature_view_is_compared(self):
        primary_update = update(values=(1.0, 2))
        shadow = UpdateEngine(result=None, view={"values": [1.0, 3], "feature_ids": ["alpha", "beta"]})
        svc = make_svc(_feature_shadow_engine=shadow)

        self.run(svc, primary_update, event=make_event(symbol="TXFA6"))

        assert shadow.views_asked == ["TXFA6"]
        assert svc.traces[0][2]["mismatched_features"] == ["beta"]

    @pytest.mark.parametrize(
        "view",
        [pytest.param(RuntimeError("down"), id="view-raises"), pytest.param(None, id="view-is-none")],
    )
    def test_an_unusable_shadow_view_ends_the_comparison_quietly(self, view):
        shadow = UpdateEngine(result=None, view=view)
        svc = make_svc(_feature_shadow_engine=shadow)

        self.run(svc, update())

        assert svc.traces == []
        assert svc._feature_shadow_mismatch_counter == 0


class TestShadowMetricHelpers:
    def test_check_metric_is_a_noop_without_a_registry_or_counter(self):
        svc = make_svc()
        shadow_mod._emit_feature_shadow_check_metric(svc, "checked")
        svc.metrics_registry = registry()
        shadow_mod._emit_feature_shadow_check_metric(svc, "checked")

        assert svc._feature_shadow_checks_metric_children == {}

    def test_check_metric_children_are_cached_per_result(self):
        checks = Vec()
        svc = make_svc(metrics_registry=registry(feature_shadow_parity_checks_total=checks))

        shadow_mod._emit_feature_shadow_check_metric(svc, "checked")
        shadow_mod._emit_feature_shadow_check_metric(svc, "checked")
        shadow_mod._emit_feature_shadow_check_metric(svc, "skipped")

        assert checks.counts() == {
            (("feature_set", "fs-cached"), ("result", "checked")): 2,
            (("feature_set", "fs-cached"), ("result", "skipped")): 1,
        }
        assert checks.requests == 2

    def test_check_metric_failure_is_swallowed_with_a_debug_trail(self):
        svc = make_svc(metrics_registry=registry(feature_shadow_parity_checks_total=Vec(fail=True)))

        with capture_logs() as logs:
            shadow_mod._emit_feature_shadow_check_metric(svc, "checked")

        assert [(e["event"], e["log_level"]) for e in logs] == [("operation_fallback", "debug")]

    def test_mismatch_metric_is_a_noop_without_a_registry_or_counter(self):
        svc = make_svc()
        shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "alpha")
        svc.metrics_registry = registry()
        shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "alpha")

        assert svc._feature_shadow_mismatch_metric_children == {}

    def test_mismatch_metric_children_are_cached_per_feature(self):
        mismatches = Vec()
        svc = make_svc(metrics_registry=registry(feature_shadow_parity_mismatch_total=mismatches))

        shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "alpha")
        shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "alpha")
        shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "beta")

        assert mismatches.counts() == {
            (("feature_id", "alpha"), ("feature_set", "fs")): 2,
            (("feature_id", "beta"), ("feature_set", "fs")): 1,
        }
        assert mismatches.requests == 2

    def test_mismatch_metric_failure_is_swallowed_with_a_debug_trail(self):
        svc = make_svc(metrics_registry=registry(feature_shadow_parity_mismatch_total=Vec(fail=True)))

        with capture_logs() as logs:
            shadow_mod._emit_feature_shadow_mismatch_metric(svc, "fs", "alpha")

        assert [(e["event"], e["log_level"]) for e in logs] == [("operation_fallback", "debug")]
