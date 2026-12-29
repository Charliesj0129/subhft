"""Bootstrap helpers that decide what survives a failure at boot.

Covers the metric publishers that must never raise into ``build()``, the hot-path wiring that refuses a broker it
cannot drive, the Redis session lease when another runtime holds it, and the HALT notification callback when the
metrics registry or the loop misbehaves: a HALT alert is still delivered if only the counters broke.
"""

from __future__ import annotations

import asyncio
import io
import threading
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import pytest

from hft_platform.hotpath import assembly as hotpath_assembly
from hft_platform.hotpath._intrinsics import read_tsc
from hft_platform.hotpath.assembly import HotpathBootRefused
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.services import bootstrap as bootstrap_module
from hft_platform.services.bootstrap import (
    SystemBootstrapper,
    _make_halt_notification_callback,
    publish_strategy_binding_liveness,
)
from tests.unit.time_stub import sleepless_time


class _Gauge:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.values: dict[str, int] = {}

    def labels(self, *, strategy_id: str) -> SimpleNamespace:
        def _set(value: int) -> None:
            if self.fail:
                raise RuntimeError("gauge backend down")
            self.values[strategy_id] = value

        return SimpleNamespace(set=_set)


def _strategy(strategy_id: str, symbols: set[str]) -> SimpleNamespace:
    return SimpleNamespace(strategy_id=strategy_id, symbols=symbols)


class _FakeSock:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)
        self.sent: list[bytes] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def settimeout(self, t):
        return None

    def makefile(self, mode):
        return self._stream

    def sendall(self, data: bytes):
        self.sent.append(data)


def _redis_env(monkeypatch: pytest.MonkeyPatch, *, takeover_ttl_s: str | None = None) -> None:
    monkeypatch.setenv("HFT_RUNTIME_INSTANCE_ID", "me:1")
    monkeypatch.setenv("HFT_REDIS_HOST", "redis")
    monkeypatch.setenv("HFT_REDIS_PORT", "6379")
    monkeypatch.delenv("HFT_REDIS_PASSWORD", raising=False)
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    monkeypatch.delenv("REDIS_PASS", raising=False)
    monkeypatch.setenv("HFT_FEED_SESSION_OWNER_TTL_S", "60")
    monkeypatch.setenv("HFT_FEED_SESSION_PREFLIGHT_TIMEOUT_S", "0.1")
    if takeover_ttl_s is None:
        monkeypatch.delenv("HFT_FEED_SESSION_STALE_TAKEOVER_TTL_S", raising=False)
    else:
        monkeypatch.setenv("HFT_FEED_SESSION_STALE_TAKEOVER_TTL_S", takeover_ttl_s)


class TestStrategyBindingLiveness:
    def test_each_strategy_reports_how_many_of_its_symbols_the_feed_carries(self) -> None:
        gauge = _Gauge()
        metrics = SimpleNamespace(strategy_bound_live_symbols=gauge)
        strategies = [_strategy("alpha", {"TMFL6", "TMFK6"}), _strategy("beta", {"TXFL6"})]
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=metrics):
            counts = publish_strategy_binding_liveness(strategies, {"TMFL6", "TXFL6", "TXFK6"})
        assert counts == {"alpha": 1, "beta": 1}
        assert gauge.values == {"alpha": 1, "beta": 1}

    def test_a_strategy_bound_only_to_expired_codes_reads_zero(self) -> None:
        gauge = _Gauge()
        metrics = SimpleNamespace(strategy_bound_live_symbols=gauge)
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=metrics):
            counts = publish_strategy_binding_liveness([_strategy("stale", {"TMFK6"})], {"TMFL6"})
        assert counts == {"stale": 0}
        assert gauge.values == {"stale": 0}

    def test_a_missing_metrics_registry_still_returns_the_counts(self) -> None:
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=None):
            counts = publish_strategy_binding_liveness([_strategy("alpha", {"TMFL6"})], {"TMFL6"})
        assert counts == {"alpha": 1}

    def test_a_gauge_without_the_family_is_skipped(self) -> None:
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=SimpleNamespace()):
            counts = publish_strategy_binding_liveness([_strategy("alpha", set())], {"TMFL6"})
        assert counts == {"alpha": 0}

    def test_a_failing_gauge_is_logged_and_does_not_stop_the_next_strategy(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        metrics = SimpleNamespace(strategy_bound_live_symbols=_Gauge(fail=True))
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=metrics):
            counts = publish_strategy_binding_liveness(
                [_strategy("alpha", {"TMFL6"}), _strategy("beta", {"TMFL6"})], {"TMFL6"}
            )
        assert counts == {"alpha": 1, "beta": 1}
        failures = [e for e in logs if e["event"] == "bound_live_symbols_gauge_failed"]
        assert [e["strategy_id"] for e in failures] == ["alpha", "beta"]
        assert failures[0]["error"] == "gauge backend down"

    def test_a_strategy_without_an_id_or_symbols_is_reported_as_unknown(self) -> None:
        with mock.patch("hft_platform.observability.metrics.get_metrics", return_value=None):
            counts = publish_strategy_binding_liveness([SimpleNamespace()], {"TMFL6"})
        assert counts == {"UNKNOWN": 0}


class TestLeaseMetric:
    def test_a_lease_operation_increments_its_labelled_counter(self) -> None:
        counter = MagicMock()
        registry = SimpleNamespace(feed_session_lease_ops_total=counter)
        with mock.patch.object(MetricsRegistry, "get", return_value=registry):
            SystemBootstrapper._record_lease_metric("refresh", "ok")
        counter.labels.assert_called_once_with(op="refresh", result="ok")
        counter.labels.return_value.inc.assert_called_once_with()

    def test_a_registry_without_the_counter_is_ignored(self) -> None:
        with mock.patch.object(MetricsRegistry, "get", return_value=SimpleNamespace()):
            assert SystemBootstrapper._record_lease_metric("refresh", "ok") is None

    def test_a_registry_that_raises_never_breaks_the_lease_path(self) -> None:
        with mock.patch.object(MetricsRegistry, "get", side_effect=RuntimeError("registry torn down")):
            assert SystemBootstrapper._record_lease_metric("refresh", "ok") is None


class TestHotpathBrokerRefusal:
    def test_enforce_refuses_fubon_and_builds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_HOTPATH_MODE", "enforce")
        monkeypatch.setenv("HFT_MD_WORKERS", "0")
        monkeypatch.setenv("HFT_BROKER", "fubon")
        builder = MagicMock(side_effect=AssertionError("fubon must not build"))
        with mock.patch.object(hotpath_assembly, "build_hotpath_assembly", builder):
            with pytest.raises(HotpathBootRefused, match="refuses Fubon"):
                SystemBootstrapper({})._wire_hotpath(MagicMock(), MagicMock(), MagicMock(), MagicMock())
        builder.assert_not_called()

    def test_shadow_does_not_refuse_fubon_on_the_broker_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
        monkeypatch.setenv("HFT_MD_WORKERS", "0")
        monkeypatch.setenv("HFT_BROKER", "fubon")
        sentinel = object()
        builder = MagicMock(return_value=sentinel)
        runner = SimpleNamespace(strategies=[SimpleNamespace(strategy_id="R47_MAKER_TMF", contract_families=["TMF"])])
        with mock.patch.object(hotpath_assembly, "build_hotpath_assembly", builder):
            result = SystemBootstrapper({})._wire_hotpath(runner, MagicMock(), MagicMock(), MagicMock())
        assert result is sentinel
        assert builder.call_args.kwargs["config"].mode == "shadow"


class TestHotpathIngress:
    def test_a_client_without_an_ingress_setter_feeds_the_service_directly(self) -> None:
        ingress = MagicMock()
        fault = MagicMock()
        bootstrapper = SystemBootstrapper({})
        bootstrapper.hotpath_assembly = SimpleNamespace(ingest_callback=ingress, _latch_current_ingress_fault=fault)
        service = SimpleNamespace()
        bootstrapper._wire_hotpath_ingress(SimpleNamespace(), service, "shioaji")
        assert service._hotpath_ingress is ingress
        assert service._hotpath_fault is fault
        assert service._hotpath_read_tsc is read_tsc

    def test_a_client_with_a_setter_gets_the_callback_and_the_service_is_untouched(self) -> None:
        ingress = MagicMock()
        client = MagicMock()
        bootstrapper = SystemBootstrapper({})
        bootstrapper.hotpath_assembly = SimpleNamespace(ingest_callback=ingress)
        service = SimpleNamespace()
        bootstrapper._wire_hotpath_ingress(client, service, "shioaji")
        client.set_hotpath_ingress.assert_called_once_with(ingress)
        assert vars(service) == {}

    def test_without_an_assembly_nothing_is_wired(self) -> None:
        client = MagicMock()
        service = SimpleNamespace()
        SystemBootstrapper({})._wire_hotpath_ingress(client, service, "shioaji")
        client.set_hotpath_ingress.assert_not_called()
        assert vars(service) == {}


class TestSessionLeaseWhenAnotherRuntimeHoldsIt:
    def test_a_stale_owner_that_reappears_after_the_delete_is_not_taken_over(
        self, monkeypatch: pytest.MonkeyPatch, module_log_sink
    ) -> None:
        _redis_env(monkeypatch, takeover_ttl_s="120")
        logs = module_log_sink(bootstrap_module)
        counter = MagicMock()
        registry = SimpleNamespace(feed_session_lease_ops_total=counter)
        stream = b"$5\r\nother\r\n:-1\r\n$5\r\nother\r\n:1\r\n$5\r\nracer\r\n"
        sock = _FakeSock(stream)
        with (
            mock.patch("hft_platform.services.bootstrap.socket.create_connection", return_value=sock),
            mock.patch.object(MetricsRegistry, "get", return_value=registry),
        ):
            acquired = SystemBootstrapper({})._check_session_ownership("engine")
        assert acquired is False
        sent = b"".join(sock.sent)
        assert b"DEL" in sent
        assert b"SETEX" not in sent
        assert [c.kwargs for c in counter.labels.call_args_list] == [
            {"op": "stale_cleanup", "result": "failed"},
            {"op": "preflight", "result": "conflict"},
        ]
        assert any(e["event"].startswith("feed_session_conflict") and e["owner"] == "other" for e in logs)

    def test_a_conflict_is_recorded_even_when_the_registry_has_no_conflict_counter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _redis_env(monkeypatch)
        counter = MagicMock()
        registry = SimpleNamespace(feed_session_lease_ops_total=counter)
        sock = _FakeSock(b"$5\r\nother\r\n:120\r\n")
        with (
            mock.patch("hft_platform.services.bootstrap.socket.create_connection", return_value=sock),
            mock.patch.object(MetricsRegistry, "get", return_value=registry),
        ):
            acquired = SystemBootstrapper({})._check_session_ownership("engine")
        assert acquired is False
        assert b"SETEX" not in b"".join(sock.sent)
        counter.labels.assert_called_once_with(op="preflight", result="conflict")

    def test_a_conflict_increments_the_role_labelled_counter_when_it_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _redis_env(monkeypatch)
        conflict = MagicMock()
        registry = SimpleNamespace(feed_session_conflict_total=conflict, feed_session_lease_ops_total=MagicMock())
        sock = _FakeSock(b"$5\r\nother\r\n:120\r\n")
        with (
            mock.patch("hft_platform.services.bootstrap.socket.create_connection", return_value=sock),
            mock.patch.object(MetricsRegistry, "get", return_value=registry),
        ):
            acquired = SystemBootstrapper({})._check_session_ownership("engine")
        assert acquired is False
        conflict.labels.assert_called_once_with(role="engine")
        conflict.labels.return_value.inc.assert_called_once_with()


class TestLeaseRefreshWhenTheLeaseIsLost:
    def _run_refresh_once(self, bootstrapper: SystemBootstrapper, stream: bytes) -> None:
        sock = _FakeSock(stream)
        calls = {"n": 0}

        def _connect(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                bootstrapper._lease_refresh_running = False
                raise ConnectionRefusedError("stop")
            return sock

        class _InlineThread:
            def __init__(self, *, target, name, daemon) -> None:
                self.target = target

            def start(self) -> None:
                self.target()

            def join(self, timeout=None) -> None:
                return None

        inline_threading = SimpleNamespace(**{**vars(threading), "Thread": _InlineThread})
        with (
            mock.patch("hft_platform.services.bootstrap.socket.create_connection", side_effect=_connect),
            mock.patch.object(bootstrap_module, "time", sleepless_time()),
            mock.patch.object(bootstrap_module, "threading", inline_threading),
        ):
            bootstrapper._start_lease_refresh_thread(
                host="redis",
                port=6379,
                password="",
                key="feed:session:owner",
                owner_id="me:1",
                ttl_s=30,
                timeout_s=0.1,
            )

    def test_losing_the_lease_without_a_callback_still_latches_the_loss(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        bootstrapper = SystemBootstrapper({})
        assert bootstrapper._on_lease_lost is None
        self._run_refresh_once(bootstrapper, b"$8\r\nintruder\r\n:200\r\n")
        assert bootstrapper._lease_refresh_lost is True
        lost = [e for e in logs if e["event"] == "session_lease_lost_triggering_halt"]
        assert len(lost) == 1
        assert lost[0]["owner"] == "intruder"
        assert lost[0]["ttl_remaining_s"] == 200

    def test_losing_the_lease_reports_the_new_owner_to_the_callback(self) -> None:
        bootstrapper = SystemBootstrapper({})
        reasons: list[str] = []
        bootstrapper._on_lease_lost = reasons.append
        self._run_refresh_once(bootstrapper, b"$8\r\nintruder\r\n:200\r\n")
        assert reasons == ["SESSION_LEASE_LOST(owner=intruder)"]


class _Dispatcher:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    async def notify_halt(self, reason: str) -> None:
        self.reasons.append(reason)


class _Counter:
    def __init__(self) -> None:
        self.increments = 0

    def inc(self) -> None:
        self.increments += 1

    def labels(self, **labels: str) -> "_Counter":
        return self


class TestHaltNotificationCallback:
    def test_a_dropped_alert_with_a_broken_registry_does_not_raise(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        guard = SimpleNamespace(get_loop=lambda: None)
        dispatcher = _Dispatcher()
        callback = _make_halt_notification_callback(guard, dispatcher)
        with mock.patch.object(MetricsRegistry, "get", side_effect=RuntimeError("registry torn down")):
            assert callback() is None
        assert dispatcher.reasons == []
        assert [e["event"] for e in logs] == ["halt_callback_no_loop_bound"]

    @pytest.mark.asyncio
    async def test_the_alert_is_delivered_when_the_dispatch_counter_breaks(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        loop = asyncio.get_running_loop()
        guard = SimpleNamespace(get_loop=lambda: loop)
        dispatcher = _Dispatcher()
        callback = _make_halt_notification_callback(guard, dispatcher)
        with mock.patch.object(MetricsRegistry, "get", side_effect=RuntimeError("registry torn down")):
            callback()
            for _ in range(3):
                await asyncio.sleep(0)
        assert dispatcher.reasons == ["StormGuard HALT triggered"]
        dispatched = [e for e in logs if e["event"] == "halt_callback_dispatched"]
        assert [e["path"] for e in dispatched] == ["direct"]

    @pytest.mark.asyncio
    async def test_the_dispatch_counter_counts_a_direct_delivery(self) -> None:
        loop = asyncio.get_running_loop()
        counter = _Counter()
        registry = SimpleNamespace(halt_callback_dispatched_total=counter)
        guard = SimpleNamespace(get_loop=lambda: loop)
        dispatcher = _Dispatcher()
        callback = _make_halt_notification_callback(guard, dispatcher)
        with mock.patch.object(MetricsRegistry, "get", return_value=registry):
            callback()
            for _ in range(3):
                await asyncio.sleep(0)
        assert counter.increments == 1
        assert dispatcher.reasons == ["StormGuard HALT triggered"]

    def test_a_scheduling_failure_is_logged_and_counted(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        counter = _Counter()
        registry = SimpleNamespace(halt_callback_schedule_failed_total=counter)
        guard = SimpleNamespace(get_loop=lambda: SimpleNamespace(is_closed=lambda: False))
        dispatcher = _Dispatcher()
        callback = _make_halt_notification_callback(guard, dispatcher)

        def _refuse(coro, loop):
            coro.close()
            raise RuntimeError("loop closed under us")

        with (
            mock.patch.object(MetricsRegistry, "get", return_value=registry),
            mock.patch.object(asyncio, "run_coroutine_threadsafe", side_effect=_refuse),
        ):
            assert callback() is None
        failed = [e for e in logs if e["event"] == "halt_callback_schedule_failed"]
        assert len(failed) == 1
        assert failed[0]["path"] == "threadsafe"
        assert failed[0]["error"] == "loop closed under us"
        assert counter.increments == 1
        assert not any(e["event"] == "halt_callback_dispatched" for e in logs)

    def test_a_scheduling_failure_survives_a_broken_registry(self, module_log_sink) -> None:
        logs = module_log_sink(bootstrap_module)
        guard = SimpleNamespace(get_loop=lambda: SimpleNamespace(is_closed=lambda: False))
        callback = _make_halt_notification_callback(guard, _Dispatcher())

        def _refuse(coro, loop):
            coro.close()
            raise RuntimeError("loop closed under us")

        with (
            mock.patch.object(MetricsRegistry, "get", side_effect=RuntimeError("registry torn down")),
            mock.patch.object(asyncio, "run_coroutine_threadsafe", side_effect=_refuse),
        ):
            assert callback() is None
        assert [e["event"] for e in logs] == ["halt_callback_schedule_failed"]
