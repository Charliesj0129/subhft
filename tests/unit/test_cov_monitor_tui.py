"""Signal monitor TUI entry points: run_monitor loop, display layout and the keyboard listener."""

from __future__ import annotations

import asyncio
import io
import signal
import sys
import termios
import tty
import types

import pytest
from rich.console import Console as RealConsole
from rich.panel import Panel
from rich.text import Text

from hft_platform.monitor import _detail_panel, _health_panel, _tui
from hft_platform.monitor._types import (
    HeaderContext,
    MonitorConfig,
    MonitorState,
    Severity,
    SymbolState,
    WatchlistSymbol,
)

SYMBOL = WatchlistSymbol(code="AAA", name="alpha", product_type="stock")


def make_config(**fields) -> MonitorConfig:
    values = {"symbols": (SYMBOL,), "poll_interval_s": 0.25, "source": "redis"}
    values.update(fields)
    return MonitorConfig(**values)


def make_state(code="AAA", **fields) -> SymbolState:
    ss = SymbolState(symbol=WatchlistSymbol(code=code, name=code.lower(), product_type="stock"))
    for key, value in fields.items():
        setattr(ss, key, value)
    return ss


class FakeEngine:
    """Engine stand-in exposing exactly what run_monitor reads."""

    def __init__(self, config: MonitorConfig, harness: "Harness") -> None:
        self.config = config
        self.harness = harness
        self.state = MonitorState.LIVE
        self.error_msg = ""
        self.stop_requests = 0
        self.polls = 0
        self.init_calls = 0
        self.event_ticker = ""
        self.selected = None
        self.table = Text("TABLE")
        self._cost_lines: list[str] = []
        self._detail_visible = False
        self._paused_by_user = False
        self._show_help = False
        self._sym_states: list[SymbolState] = []
        self._force_poll = False
        self._dispatcher = types.SimpleNamespace(weights={"sqrt_ofi": 0.5})

    def initialize(self) -> None:
        self.init_calls += 1
        self.harness.on_initialize(self)

    def request_stop(self) -> None:
        self.stop_requests += 1

    def get_header_context(self) -> HeaderContext:
        return HeaderContext(
            state=self.state,
            session_display="Day Session",
            time_str="10:00:00",
            ch_status="CH ok",
            stale_symbols=[],
            event_ticker=self.event_ticker,
        )

    def get_header(self) -> Text:
        return Text("HEADER")

    def get_table(self) -> Text:
        return self.table

    def get_selected_symbol_state(self):
        return self.selected

    def poll_and_update(self) -> None:
        if self.polls >= len(self.harness.steps):
            self.harness.stop()
            return
        step = self.harness.steps[self.polls]
        self.polls += 1
        step(self)


class FakeExecutor:
    def __init__(self, max_workers=None, thread_name_prefix="") -> None:
        self.max_workers = max_workers
        self.thread_name_prefix = thread_name_prefix
        self.shutdowns: list[bool] = []

    def shutdown(self, wait: bool = True) -> None:
        self.shutdowns.append(wait)


class YieldOnce:
    """Awaitable that hands control back to the event loop once, without waiting on any timer."""

    def __await__(self):
        yield


class FakeLoop:
    def __init__(self, calls: list) -> None:
        self.calls = calls

    def run_in_executor(self, executor, fn, *args):
        self.calls.append((executor, fn))

        async def call():
            await YieldOnce()
            return fn(*args)

        return call()


class FakeLive:
    def __init__(self, renderable, **kwargs) -> None:
        self.renderables = [renderable]
        self.kwargs = kwargs
        self.entered = False
        self.exited = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc_info) -> bool:
        self.exited = True
        return False

    def update(self, renderable) -> None:
        self.renderables.append(renderable)


class RecordingLogger:
    def __init__(self, records: list, name: str) -> None:
        self.records = records
        self.name = name

    def error(self, event: str, **fields) -> None:
        self.records.append(("error", self.name, event, fields))

    def warning(self, event: str, **fields) -> None:
        self.records.append(("warning", self.name, event, fields))


class Harness:
    """Wires run_monitor to fakes: engine, executor, loop, Live, console, signals, health and logging."""

    def __init__(self, monkeypatch) -> None:
        self.config = make_config()
        self.watchlist_calls: list[tuple] = []
        self.steps: list = []
        self.engine: FakeEngine | None = None
        self.setup = lambda engine: None
        self.on_initialize = lambda engine: None
        self.signal_handlers: dict[int, object] = {}
        self.executors: list[FakeExecutor] = []
        self.executor_calls: list[tuple] = []
        self.waits: list[float] = []
        self.lives: list[FakeLive] = []
        self.buffer = io.StringIO()
        self.logs: list[tuple] = []
        self.health_calls: list[dict] = []
        self.health_failures: dict[int, Exception] = {}
        self.health_visible = False
        self.cached_health = None
        self.health_panel_args: list = []
        self.detail_calls: list[tuple] = []
        self.listener_calls: list[tuple] = []
        self.listener_cancelled = False
        self.stop_event: asyncio.Event | None = None
        self._install(monkeypatch)

    def stop(self) -> None:
        self.signal_handlers[signal.SIGINT](signal.SIGINT, None)

    def _install(self, monkeypatch) -> None:
        harness = self

        def load_watchlist(watchlist_path, symbols_path):
            harness.watchlist_calls.append((watchlist_path, symbols_path))
            return harness.config

        def make_engine(config):
            engine = FakeEngine(config, harness)
            harness.engine = engine
            harness.setup(engine)
            return engine

        def make_executor(max_workers=None, thread_name_prefix=""):
            executor = FakeExecutor(max_workers, thread_name_prefix)
            harness.executors.append(executor)
            return executor

        def register(signum, handler):
            harness.signal_handlers[signum] = handler

        async def wait_for(aw, timeout):
            harness.waits.append(timeout)
            try:
                aw.send(None)
            except StopIteration as done:
                return done.value
            aw.close()
            raise asyncio.TimeoutError

        def key_listener(engine, stop_event):
            harness.listener_calls.append((engine, stop_event))
            harness.stop_event = stop_event

            async def blocker():
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    harness.listener_cancelled = True
                    raise

            return blocker()

        async def poll_health_async(**kwargs):
            index = len(harness.health_calls)
            harness.health_calls.append(kwargs)
            if index in harness.health_failures:
                raise harness.health_failures[index]

        def build_health_panel(health):
            harness.health_panel_args.append(health)
            return Panel("HEALTH")

        def build_detail_panel(ss, config, weights):
            harness.detail_calls.append((ss, config, weights))
            return Panel("DETAIL")

        loop = FakeLoop(self.executor_calls)
        fake_asyncio = types.SimpleNamespace(
            Event=asyncio.Event,
            create_task=asyncio.create_task,
            get_running_loop=lambda: loop,
            wait_for=wait_for,
            TimeoutError=asyncio.TimeoutError,
            CancelledError=asyncio.CancelledError,
        )
        monkeypatch.setattr(_tui, "asyncio", fake_asyncio)
        monkeypatch.setattr(
            _tui, "signal", types.SimpleNamespace(SIGINT=signal.SIGINT, SIGTERM=signal.SIGTERM, signal=register)
        )
        monkeypatch.setattr(_tui, "ThreadPoolExecutor", make_executor)
        monkeypatch.setattr(_tui, "MonitorEngine", make_engine)
        monkeypatch.setattr(_tui, "load_watchlist", load_watchlist)
        monkeypatch.setattr(_tui, "_key_listener", key_listener)
        monkeypatch.setattr(
            "rich.console.Console",
            lambda: RealConsole(file=harness.buffer, width=100, force_terminal=False, color_system=None),
        )
        monkeypatch.setattr("rich.live.Live", self._make_live)
        monkeypatch.setattr("structlog.get_logger", lambda name=None, *a, **k: RecordingLogger(harness.logs, name))
        monkeypatch.setattr(_health_panel, "poll_health_async", poll_health_async)
        monkeypatch.setattr(_health_panel, "is_health_visible", lambda: harness.health_visible)
        monkeypatch.setattr(_health_panel, "get_cached_health", lambda: harness.cached_health)
        monkeypatch.setattr(_health_panel, "build_health_panel", build_health_panel)
        monkeypatch.setattr(_detail_panel, "build_detail_panel", build_detail_panel)

    def _make_live(self, renderable, **kwargs) -> FakeLive:
        live = FakeLive(renderable, **kwargs)
        self.lives.append(live)
        return live

    def run(self, **kwargs) -> int:
        return asyncio.run(_tui.run_monitor(**kwargs))

    @property
    def output(self) -> str:
        return self.buffer.getvalue()

    def layout(self, display: int = 0, live: int = 0):
        return self.lives[live].renderables[display]

    def children(self, display: int = 0) -> list[tuple]:
        return [(child.name, child.size) for child in self.layout(display).children]


@pytest.fixture
def harness(monkeypatch) -> Harness:
    return Harness(monkeypatch)


class TestStartup:
    def test_initialize_error_reports_message_and_returns_one(self, harness):
        def fail(engine):
            engine.state = MonitorState.ERROR
            engine.error_msg = "ClickHouse unreachable"

        harness.on_initialize = fail

        assert harness.run() == 1

        assert "ERROR: ClickHouse unreachable" in harness.output
        assert "Press q to exit" in harness.output
        assert harness.lives == []
        assert harness.engine.polls == 0
        (executor,) = harness.executors
        assert executor.shutdowns == [False]
        assert (executor.max_workers, executor.thread_name_prefix) == (1, "monitor-poll")
        assert harness.executor_calls == [(executor, harness.engine.initialize)]

    def test_watchlist_paths_are_forwarded_to_the_loader(self, harness):
        harness.on_initialize = lambda engine: setattr(engine, "state", MonitorState.ERROR)

        harness.run(watchlist_path="wl.yaml", symbols_path="sym.yaml")

        assert harness.watchlist_calls == [("wl.yaml", "sym.yaml")]

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            (None, "redis"),
            ("ch", "clickhouse"),
            ("clickhouse", "clickhouse"),
            ("redis", "redis"),
            ("hybrid", "hybrid"),
            ("unknown", "clickhouse"),
        ],
    )
    def test_source_override_maps_to_the_engine_config(self, harness, source, expected):
        harness.on_initialize = lambda engine: setattr(engine, "state", MonitorState.ERROR)

        harness.run(source=source)

        assert harness.engine.config.source == expected
        assert harness.engine.config.symbols == harness.config.symbols

    def test_without_override_the_loaded_config_is_used_as_is(self, harness):
        harness.on_initialize = lambda engine: setattr(engine, "state", MonitorState.ERROR)

        harness.run()

        assert harness.engine.config is harness.config

    def test_sigint_and_sigterm_request_a_graceful_stop(self, harness):
        harness.on_initialize = lambda engine: setattr(engine, "state", MonitorState.ERROR)

        harness.run()

        handler = harness.signal_handlers[signal.SIGINT]
        assert harness.signal_handlers[signal.SIGTERM] is handler
        assert harness.engine.stop_requests == 0
        handler(signal.SIGTERM, None)
        assert harness.engine.stop_requests == 1
        assert harness.stop_event is None


class TestMainLoop:
    def test_poll_cycle_handles_force_poll_timeouts_and_failures(self, harness):
        states = [
            make_state("LIVE1", session_active=True, tick_count=5),
            make_state("STALE", session_active=True, is_stale=True, tick_count=3),
            make_state("QUIET", session_active=True, tick_count=0),
            make_state("SHUT", session_active=False, tick_count=9),
        ]

        def nothing(engine):
            return None

        def request_force(engine):
            engine._force_poll = True

        def explode(engine):
            raise RuntimeError("poll boom")

        def stop(engine):
            harness.stop()

        harness.setup = lambda engine: setattr(engine, "_sym_states", states)
        harness.steps = [nothing, request_force, explode, stop]
        harness.health_failures = {2: ValueError("prometheus down")}

        assert harness.run() == 0

        engine = harness.engine
        assert engine.polls == 4
        assert engine.stop_requests == 1
        assert engine._force_poll is False
        assert harness.waits == [0.25, 0.25, 0.25]
        assert harness.health_calls == [{"feed_live": 1, "feed_stale": 1, "feed_total": 3}] * 4
        assert [rec for rec in harness.logs if rec[0] == "error"] == [
            ("error", "monitor.tui", "poll_error", {"error": "poll boom"})
        ]
        assert [rec for rec in harness.logs if rec[0] == "warning"] == [
            ("warning", "monitor.tui", "health_poll_error", {"error": "prometheus down"})
        ]

        (live,) = harness.lives
        assert len(live.renderables) == 5
        assert live.kwargs["refresh_per_second"] == 2
        assert live.kwargs["screen"] is True
        assert live.entered and live.exited

        (executor,) = harness.executors
        assert executor.shutdowns == [False]
        polled = [fn for _, fn in harness.executor_calls[1:]]
        assert polled == [engine.poll_and_update] * 4
        assert all(ex is executor for ex, _ in harness.executor_calls)

    def test_key_listener_is_started_with_engine_and_stop_event_then_cancelled(self, harness):
        harness.steps = [lambda engine: harness.stop()]

        assert harness.run() == 0

        ((engine, stop_event),) = harness.listener_calls
        assert engine is harness.engine
        assert stop_event.is_set()
        assert harness.listener_cancelled is True

    def test_error_state_after_a_poll_refreshes_twice_and_stops_without_waiting(self, harness):
        def break_engine(engine):
            engine.state = MonitorState.ERROR

        harness.steps = [break_engine]

        assert harness.run() == 0

        assert harness.engine.polls == 1
        assert harness.waits == []
        assert len(harness.lives[0].renderables) == 3
        assert harness.engine.stop_requests == 0
        (executor,) = harness.executors
        assert executor.shutdowns == [False]

    def test_display_is_rebuilt_from_engine_state_on_every_cycle(self, harness):
        def open_help(engine):
            engine._show_help = True
            harness.stop()

        harness.steps = [open_help]

        harness.run()

        assert [name for name, _ in harness.children(0)] == ["header", "table", "footer"]
        assert [name for name, _ in harness.children(1)] == ["help", "footer"]


class TestDisplay:
    def run_once(self, harness, setup=None):
        harness.steps = [lambda engine: harness.stop()]
        if setup is not None:
            harness.setup = setup
        assert harness.run() == 0

    def test_default_layout_is_header_table_footer(self, harness):
        self.run_once(harness)

        assert harness.children() == [("header", 3), ("table", None), ("footer", 1)]
        layout = harness.layout()
        assert layout["table"].renderable is harness.engine.table
        assert layout["header"].renderable.renderable.plain == "HEADER"

    def test_event_ticker_makes_the_header_taller(self, harness):
        self.run_once(harness, lambda engine: setattr(engine, "event_ticker", "AAA crossed 0"))

        assert harness.children()[0] == ("header", 4)

    def test_health_panel_is_inserted_when_visible_and_cached(self, harness):
        harness.health_visible = True
        harness.cached_health = object()

        self.run_once(harness)

        assert harness.children() == [("header", 3), ("health", 8), ("table", None), ("footer", 1)]
        assert harness.health_panel_args[0] is harness.cached_health

    def test_health_panel_is_skipped_without_a_cached_reading(self, harness):
        harness.health_visible = True
        harness.cached_health = None

        self.run_once(harness)

        assert [name for name, _ in harness.children()] == ["header", "table", "footer"]
        assert harness.health_panel_args == []

    def test_health_panel_is_skipped_when_hidden(self, harness):
        harness.health_visible = False
        harness.cached_health = object()

        self.run_once(harness)

        assert [name for name, _ in harness.children()] == ["header", "table", "footer"]
        assert harness.health_panel_args == []

    def test_cost_attribution_panel_sits_between_health_and_table(self, harness):
        harness.health_visible = True
        harness.cached_health = object()

        self.run_once(harness, lambda engine: setattr(engine, "_cost_lines", ["TMF  12.0", "TXF  3.0"]))

        assert harness.children() == [
            ("header", 3),
            ("health", 8),
            ("cost", 5),
            ("table", None),
            ("footer", 1),
        ]
        panel = harness.layout()["cost"].renderable
        assert panel.title == "Cost Attribution"
        assert panel.renderable.plain == "Cost Attribution:\nTMF  12.0\nTXF  3.0"

    def test_detail_panel_is_built_for_the_selected_symbol(self, harness):
        selected = make_state("SEL")

        def setup(engine):
            engine._detail_visible = True
            engine.selected = selected

        self.run_once(harness, setup)

        assert harness.children() == [("header", 3), ("table", None), ("detail", 8), ("footer", 1)]
        assert harness.detail_calls[0] == (selected, harness.config, {"sqrt_ofi": 0.5})
        assert harness.layout()["detail"].renderable.renderable == "DETAIL"

    def test_help_overlay_replaces_the_main_content(self, harness):
        self.run_once(harness, lambda engine: setattr(engine, "_show_help", True))

        assert harness.children() == [("help", None), ("footer", 1)]
        layout = harness.layout()
        assert layout["help"].renderable.title == "Keyboard Shortcuts"
        assert layout["footer"].renderable.plain == "Press any key to close"

    @pytest.mark.parametrize(
        ("attributes", "expected_fragment"),
        [
            ({"_paused_by_user": True}, "[p] resume"),
            ({"_detail_visible": True}, "[ESC] close"),
            ({"_sym_states": [make_state("WARN", max_severity=Severity.WARN)]}, "[w] warnings only"),
            ({"_sym_states": [make_state("INFO", max_severity=Severity.INFO)]}, "[Space] refresh"),
            ({}, "[Space] refresh"),
        ],
    )
    def test_footer_reflects_engine_modes(self, harness, attributes, expected_fragment):
        def setup(engine):
            for key, value in attributes.items():
                setattr(engine, key, value)

        self.run_once(harness, setup)

        footer = harness.layout()["footer"].renderable
        assert expected_fragment in footer.plain
        assert footer.plain.endswith("[?] all keys")


KEY_METHODS = {
    "request_stop",
    "toggle_pause",
    "request_reconnect",
    "reset_session",
    "request_force_poll",
    "clear_warnings",
    "toggle_warning_filter",
    "toggle_help",
    "toggle_event_log",
    "toggle_problem_log",
    "cycle_sort_mode",
    "toggle_closed_collapse",
    "move_selection",
    "toggle_detail",
    "close_detail",
}

TIMEOUT = object()
BOOM = object()


class KeyEngine:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name: str):
        if name not in KEY_METHODS:
            raise AttributeError(name)

        def record(*args):
            self.calls.append((name, args))
            if name == "toggle_pause" and self.calls and getattr(self, "explode", False):
                raise RuntimeError("engine failure")

        return record


class FakeStdin:
    def __init__(self, script: list, listener: "Listener") -> None:
        self.script = list(script)
        self.listener = listener

    def fileno(self) -> int:
        return 7

    def read(self, size: int) -> str:
        assert size == 1
        item = self.script.pop(0)
        if item is TIMEOUT:
            raise asyncio.TimeoutError
        if callable(item):
            return item(self.listener)
        return item


class Listener:
    """Runs _key_listener against a scripted stdin and a recording terminal."""

    def __init__(self, monkeypatch, script: list) -> None:
        self.engine = KeyEngine()
        self.stop_event: asyncio.Event | None = None
        self.cbreak: list[int] = []
        self.restored: list[tuple] = []
        self.timeouts: list[float] = []
        self.executors: list = []
        self.health_toggles = 0
        listener = self

        async def wait_for(aw, timeout):
            listener.timeouts.append(timeout)
            return await aw

        class Loop:
            def run_in_executor(self, executor, fn):
                listener.executors.append(executor)

                async def call():
                    return fn()

                return call()

        def toggle_health_visible():
            listener.health_toggles += 1

        monkeypatch.setattr(
            _tui,
            "asyncio",
            types.SimpleNamespace(get_event_loop=lambda: Loop(), wait_for=wait_for, TimeoutError=asyncio.TimeoutError),
        )
        monkeypatch.setattr(sys, "stdin", FakeStdin(script, self))
        monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["saved-settings", fd])
        monkeypatch.setattr(tty, "setcbreak", lambda fd: listener.cbreak.append(fd))
        monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: listener.restored.append((fd, when, attrs)))
        monkeypatch.setattr(_health_panel, "toggle_health_visible", toggle_health_visible)

    def run(self) -> "Listener":
        async def main():
            self.stop_event = asyncio.Event()
            await _tui._key_listener(self.engine, self.stop_event)

        asyncio.run(main())
        return self


def set_stop_and_return(char: str):
    def action(listener: Listener) -> str:
        listener.stop_event.set()
        return char

    return action


QUIT = "q"


class TestKeyListener:
    @pytest.mark.parametrize(
        ("keys", "expected"),
        [
            (["p"], [("toggle_pause", ())]),
            (["P"], [("toggle_pause", ())]),
            (["R"], [("request_reconnect", ())]),
            (["r"], [("reset_session", ())]),
            (["\x12"], [("reset_session", ())]),
            ([" "], [("request_force_poll", ())]),
            (["x"], [("clear_warnings", ())]),
            (["w"], [("toggle_warning_filter", ())]),
            (["?"], [("toggle_help", ())]),
            (["e"], [("toggle_event_log", ())]),
            (["l"], [("toggle_problem_log", ())]),
            (["s"], [("cycle_sort_mode", ())]),
            (["S"], [("cycle_sort_mode", ())]),
            (["c"], [("toggle_closed_collapse", ())]),
            (["C"], [("toggle_closed_collapse", ())]),
            (["j"], [("move_selection", (1,))]),
            (["k"], [("move_selection", (-1,))]),
            (["d"], [("toggle_detail", ())]),
            (["\r"], [("toggle_detail", ())]),
            (["\n"], [("toggle_detail", ())]),
            (["z", "Z", "1"], []),
            (
                ["p", "j", "j", "k", "d"],
                [
                    ("toggle_pause", ()),
                    ("move_selection", (1,)),
                    ("move_selection", (1,)),
                    ("move_selection", (-1,)),
                    ("toggle_detail", ()),
                ],
            ),
        ],
    )
    def test_key_dispatches_to_engine(self, monkeypatch, keys, expected):
        listener = Listener(monkeypatch, [*keys, QUIT]).run()

        assert listener.engine.calls == [*expected, ("request_stop", ())]

    @pytest.mark.parametrize("key", ["q", "Q"])
    def test_quit_requests_stop_and_ends_the_loop(self, monkeypatch, key):
        listener = Listener(monkeypatch, [key, "p"]).run()

        assert listener.engine.calls == [("request_stop", ())]
        assert listener.stop_event.is_set()
        assert listener.executors == [None]

    @pytest.mark.parametrize("key", ["h", "H"])
    def test_health_keys_toggle_the_health_panel_not_the_engine(self, monkeypatch, key):
        listener = Listener(monkeypatch, [key, QUIT]).run()

        assert listener.health_toggles == 1
        assert listener.engine.calls == [("request_stop", ())]

    def test_read_timeouts_are_skipped(self, monkeypatch):
        listener = Listener(monkeypatch, [TIMEOUT, TIMEOUT, "p", QUIT]).run()

        assert listener.engine.calls == [("toggle_pause", ()), ("request_stop", ())]
        assert listener.timeouts == [0.5, 0.5, 0.5, 0.5]

    @pytest.mark.parametrize(
        ("script", "expected"),
        [
            (["\x1b", "[", "A"], [("move_selection", (-1,))]),
            (["\x1b", "[", "B"], [("move_selection", (1,))]),
            (["\x1b", "[", "C"], []),
            (["\x1b", "x"], [("close_detail", ())]),
            (["\x1b", TIMEOUT], [("close_detail", ())]),
            (["\x1b", "[", TIMEOUT], [("close_detail", ())]),
        ],
    )
    def test_escape_sequences(self, monkeypatch, script, expected):
        listener = Listener(monkeypatch, [*script, QUIT]).run()

        assert listener.engine.calls == [*expected, ("request_stop", ())]

    def test_escape_follow_up_reads_use_the_short_timeout(self, monkeypatch):
        listener = Listener(monkeypatch, ["\x1b", "[", "A", QUIT]).run()

        assert listener.timeouts == [0.5, 0.05, 0.05, 0.5]

    def test_loop_ends_when_stop_event_is_set_elsewhere(self, monkeypatch):
        listener = Listener(monkeypatch, ["z", set_stop_and_return("z")]).run()

        assert listener.engine.calls == []
        assert listener.stop_event.is_set()
        assert listener.restored == [(7, termios.TCSADRAIN, ["saved-settings", 7])]

    def test_terminal_is_put_in_cbreak_mode_and_restored_on_exit(self, monkeypatch):
        listener = Listener(monkeypatch, [QUIT]).run()

        assert listener.cbreak == [7]
        assert listener.restored == [(7, termios.TCSADRAIN, ["saved-settings", 7])]

    def test_terminal_is_restored_when_the_engine_raises(self, monkeypatch):
        listener = Listener(monkeypatch, ["p", QUIT])
        listener.engine.explode = True

        with pytest.raises(RuntimeError, match="engine failure"):
            listener.run()

        assert listener.restored == [(7, termios.TCSADRAIN, ["saved-settings", 7])]
