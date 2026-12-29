"""Shared fixtures for HFT Platform unit tests."""

from __future__ import annotations

import asyncio
import functools
import inspect
import sys
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import structlog
import yaml
from structlog._base import BoundLoggerBase
from structlog._config import BoundLoggerLazyProxy

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent

_STRUCTLOG_GUARD: dict[str, Any] = {}


def _configure_without_logger_cache(original: Callable[..., None]) -> Callable[..., None]:
    """Wrap ``structlog.configure`` so ``cache_logger_on_first_use`` is always False.

    ``configure_logging`` asks for ``cache_logger_on_first_use=True``. A cached proxy keeps the
    processor list that was current when it first logged. ``configure_logging`` passes a new list
    on every call, and ``structlog.testing.capture_logs`` edits only the current one, so a module
    logger first used before a later ``configure_logging`` call is invisible to it for the rest of
    the worker. That is why ``capture_logs`` tests passed alone and failed after unrelated tests,
    and which tests failed changed with the xdist split. With the cache off every call binds
    against the live configuration, so ``capture_logs`` sees every module's events whatever ran
    before.
    """
    signature = inspect.signature(original)

    @functools.wraps(original)
    def configure(*args: Any, **kwargs: Any) -> None:
        bound = signature.bind(*args, **kwargs)
        bound.arguments["cache_logger_on_first_use"] = False
        original(*bound.args, **bound.kwargs)

    return configure


def _restore_without_pinning(logger: BoundLoggerLazyProxy, name: str, value: Any) -> None:
    """Drop a level method that ``monkeypatch`` puts back on a module logger, instead of storing it.

    The proxy has no ``warning`` of its own: reading it binds a logger to the processor list of that moment.
    ``monkeypatch.setattr(module.logger, "warning", spy)`` reads it and its undo writes it back, which would
    leave the module on that old list for the rest of the worker, where ``capture_logs`` cannot see it.
    """
    if isinstance(getattr(value, "__self__", None), BoundLoggerBase):
        vars(logger).pop(name, None)
    else:
        object.__setattr__(logger, name, value)


def pytest_configure(config: pytest.Config) -> None:
    """Install the guard before collection, so no import-time ``configure_logging`` escapes it."""
    if _STRUCTLOG_GUARD:
        return
    original = structlog.configure
    _STRUCTLOG_GUARD["configure"] = original
    _STRUCTLOG_GUARD["cache"] = structlog.get_config()["cache_logger_on_first_use"]
    setattr(structlog, "configure", _configure_without_logger_cache(original))
    original(cache_logger_on_first_use=False)
    setattr(BoundLoggerLazyProxy, "__setattr__", _restore_without_pinning)


def pytest_unconfigure(config: pytest.Config) -> None:
    if not _STRUCTLOG_GUARD:
        return
    original = _STRUCTLOG_GUARD.pop("configure")
    cache = _STRUCTLOG_GUARD.pop("cache")
    setattr(structlog, "configure", original)
    delattr(BoundLoggerLazyProxy, "__setattr__")
    original(cache_logger_on_first_use=cache)


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _disable_live_monitor_publisher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests from starting real Redis-backed monitor publisher threads by default."""
    monkeypatch.setenv("HFT_MONITOR_LIVE_ENABLED", "0")


@pytest.fixture(autouse=True)
def _disable_clickhouse_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests from attempting real ClickHouse connections unless they opt in explicitly."""
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "0")


@pytest.fixture(autouse=True)
def _scrub_operator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip developer .env / shell pollution before each unit test.

    Makefile uses ``-include .env`` (see :file:`Makefile:4`), so values like
    ``HFT_MODE=real`` and ``HFT_QUOTE_CONNECTIONS=2`` reach pytest under
    ``make ci`` but not under a bare ``uv run pytest`` shell. This made unit
    tests pass standalone but fail under CI for any test that:

      * loads :class:`HftConfig` via the L1 strict validator (rejects
        ``mode='real'``);
      * exercises the single-conn broker facade path (multi-conn pool
        replaces the facade, breaking ``call_count`` assertions).

    Tests that need these vars must set them explicitly via their own
    ``monkeypatch.setenv`` — the autouse fixture only clears the *defaults*.
    """
    for var in (
        "HFT_MODE",
        "HFT_ENV",
        "HFT_QUOTE_CONNECTIONS",
        "HFT_LOOP_ID",
        "HFT_LOOP",
        "HFT_ORDER_MODE",
        "HFT_LIVE_CONFIRM",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def module_log_sink(monkeypatch: pytest.MonkeyPatch):
    """Record one module's structlog events, independent of global config.

    ``structlog.testing.capture_logs`` swaps the *global* processor chain, so it
    only observes a logger that re-binds on every call. ``configure_logging``
    sets ``cache_logger_on_first_use=True`` (:file:`utils/logging.py:107`), so
    once any earlier test builds a real ``HFTSystem`` — ``test_system_supervision.py``
    does, without patching ``configure_logging`` the way its neighbours do — the
    module-level loggers hold a cached bound logger and ``capture_logs`` goes
    blind for the rest of the session.

    ``pytest_configure`` above now keeps that cache off for the whole unit run, so
    ``capture_logs`` is reliable again; this fixture remains for tests that want a
    recorder independent of the processor chain.

    The failure is nastier than a plain flake: the event still reaches stdout,
    so the test reads as "the code stopped logging" when the code is fine and
    only the capture broke. It depends on file ordering, so it passes in
    isolation. ``test_post_connect_binding_chain.py`` fails exactly this way on
    main.

    Usage::

        events = module_log_sink(hft_platform.risk.storm_guard)
        StormGuard()
        assert any(e["event"] == "..." for e in events)
    """

    def _bind(module) -> list[dict]:
        entries: list[dict] = []

        class _Recorder:
            def bind(self, **kw):
                return self

            # Positional-only: structlog treats every keyword as a log field,
            # and real call sites use names that would otherwise collide with
            # the recorder's own parameters — ``storm_guard.py:331`` logs
            # ``level=`` as a field.
            def _emit(self, level: str, event=None, /, **kw) -> None:
                entries.append({"event": event, "log_level": level, **kw})

            def debug(self, event=None, /, **kw) -> None:
                self._emit("debug", event, **kw)

            def info(self, event=None, /, **kw) -> None:
                self._emit("info", event, **kw)

            def warning(self, event=None, /, **kw) -> None:
                self._emit("warning", event, **kw)

            def error(self, event=None, /, **kw) -> None:
                self._emit("error", event, **kw)

            def critical(self, event=None, /, **kw) -> None:
                self._emit("critical", event, **kw)

            def exception(self, event=None, /, **kw) -> None:
                self._emit("error", event, **kw)

        monkeypatch.setattr(module, "logger", _Recorder())
        return entries

    return _bind


@pytest.fixture()
def symbols_yaml(tmp_path):
    """Write a minimal symbols.yaml and return its path."""
    data = {
        "symbols": {
            "2330": {
                "name": "TSMC",
                "exchange": "TWSE",
                "price_scale": 10000,
                "tick_size": 0.01,
            }
        }
    }
    p = tmp_path / "symbols.yaml"
    p.write_text(yaml.dump(data))
    return str(p)


@pytest.fixture()
def risk_yaml(tmp_path):
    """Write a minimal strategy_limits.yaml and return its path."""
    data = {
        "global_defaults": {
            "max_price_cap": 5000.0,
            "tick_size": 0.01,
            "price_band_ticks": 20,
            "max_notional": 10_000_000,
            "max_order_size": 1000,
            "position_limit": 100,
            "daily_loss_limit": 500_000,
        },
        "strategies": {},
    }
    p = tmp_path / "strategy_limits.yaml"
    p.write_text(yaml.dump(data))
    return str(p)


# ---------------------------------------------------------------------------
# Factory fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def make_fill():
    """Factory that returns FillEvent instances with sensible defaults."""
    _counter = 0

    def _factory(**overrides):
        nonlocal _counter
        _counter += 1
        defaults = dict(
            fill_id=f"fill_{_counter}",
            account_id="acc_test",
            order_id=f"ord_{_counter}",
            strategy_id="test_strategy",
            symbol="2330",
            side=Side.BUY,
            qty=1,
            price=1_000_000,  # 100.0 scaled x10000
            fee=0,
            tax=0,
            ingest_ts_ns=_counter * 1_000_000,
            match_ts_ns=_counter * 1_000_000,
        )
        defaults.update(overrides)
        return FillEvent(**defaults)

    return _factory


@pytest.fixture()
def make_intent():
    """Factory that returns OrderIntent instances with sensible defaults."""
    _counter = 0

    def _factory(**overrides):
        nonlocal _counter
        _counter += 1
        defaults = dict(
            intent_id=_counter,
            strategy_id="test_strategy",
            symbol="2330",
            intent_type=IntentType.NEW,
            side=Side.BUY,
            price=1_000_000,  # 100.0 scaled x10000
            qty=1,
            tif=TIF.LIMIT,
            timestamp_ns=_counter * 1_000_000,
        )
        defaults.update(overrides)
        return OrderIntent(**defaults)

    return _factory


# ---------------------------------------------------------------------------
# Component fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def risk_engine(tmp_path, monkeypatch):
    """Create a RiskEngine with mocked externals."""
    monkeypatch.setenv("HFT_RISK_FAST_GATE", "0")

    data = {
        "global_defaults": {
            "max_price_cap": 5000.0,
            "tick_size": 0.01,
            "price_band_ticks": 20,
            "max_notional": 10_000_000,
            "max_order_size": 1000,
            "position_limit": 100,
            "daily_loss_limit": 500_000,
        },
        "strategies": {},
    }
    cfg_path = tmp_path / "strategy_limits.yaml"
    cfg_path.write_text(yaml.dump(data))

    with (
        patch("hft_platform.risk.engine.MetricsRegistry") as mock_mr,
        patch("hft_platform.risk.engine.LatencyRecorder") as mock_lr,
        patch("hft_platform.recorder.audit.get_audit_writer", return_value=MagicMock()),
    ):
        mock_mr.get.return_value = None
        mock_lr.get.return_value = None
        from hft_platform.risk.engine import RiskEngine

        engine = RiskEngine(str(cfg_path), asyncio.Queue(), asyncio.Queue())
        engine.metrics = None
        yield engine


@pytest.fixture()
def position_store():
    """Create a PositionStore with metrics disabled."""
    with patch("hft_platform.execution.positions.MetricsRegistry") as mock_mr:
        mock_mr.get.return_value = None
        from hft_platform.execution.positions import PositionStore

        store = PositionStore()
        store.metrics = None
        yield store


@pytest.fixture()
def normalizer():
    """Create a MarketDataNormalizer with metrics disabled."""
    with patch("hft_platform.feed_adapter.normalizer.MetricsRegistry") as mock_mr:
        mock_mr.get.return_value = None
        from hft_platform.feed_adapter.normalizer import MarketDataNormalizer

        norm = MarketDataNormalizer.__new__(MarketDataNormalizer)
        norm.metrics = None
        yield norm


@pytest.fixture(autouse=True)
def _reset_fubon_connection_slots() -> Iterator[None]:
    """Clear the process-wide futopt connection count around each test.

    A runtime that a test never stops keeps its slot, so one test's leftovers would count against
    the next test's cap.  Only a module some test already imported can hold slots.
    """
    quote_runtime = sys.modules.get("hft_platform.feed_adapter.fubon.quote_runtime")
    if quote_runtime is not None:
        quote_runtime._reset_connection_slots()
    yield
    quote_runtime = sys.modules.get("hft_platform.feed_adapter.fubon.quote_runtime")
    if quote_runtime is not None:
        quote_runtime._reset_connection_slots()


@pytest.fixture
def own_kill_switch(monkeypatch):
    """A kill switch of this test only: the real name is one for the whole machine, a running platform included."""
    from multiprocessing import shared_memory

    from hft_platform.risk import fast_gate

    name = f"hft_test_{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(fast_gate, "KILL_SWITCH_SHM_NAME", name)
    yield name
    try:
        left = shared_memory.SharedMemory(name=name)
    except FileNotFoundError:
        return
    left.close()
    left.unlink()
