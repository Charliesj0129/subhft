"""Command-line entry and rate-less generation for the synthetic tick generator."""

from __future__ import annotations

import asyncio
import runpy
import sys

from hft_platform.events import TickEvent
from hft_platform.testing import load_generator
from hft_platform.testing.load_generator import SyntheticTickGenerator


class SteppedLoop:
    """Event-loop stand-in whose clock returns the scripted readings one by one."""

    def __init__(self, readings: list[float]) -> None:
        self._readings = iter(readings)

    def time(self) -> float:
        return next(self._readings)


def test_generate_with_zero_rate_never_sleeps_and_stops_at_the_deadline(monkeypatch):
    loop = SteppedLoop([0.0, 0.1, 0.2, 5.0])
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    sleeps: list[float] = []

    async def fail_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fail_sleep)
    queue: asyncio.Queue = asyncio.Queue()
    gen = SyntheticTickGenerator(symbol="2330", seed=3)

    produced = asyncio.run(gen.generate(queue, rate=0.0, duration_s=1.0, symbol="TMF"))

    assert produced == 2
    assert sleeps == []
    items = [queue.get_nowait() for _ in range(queue.qsize())]
    assert len(items) == 2
    assert all(isinstance(item, TickEvent) and item.symbol == "TMF" for item in items)


def test_main_passes_the_cli_arguments_to_the_generator_and_prints_the_totals(monkeypatch, capsys):
    seen: dict[str, object] = {}
    real_init = SyntheticTickGenerator.__init__

    def recording_init(self, *args, **kwargs):
        seen["init"] = kwargs
        real_init(self, *args, **kwargs)

    async def fake_generate(self, queue, rate, duration_s, symbol=None):
        seen["generate"] = (rate, duration_s, symbol)
        await queue.put(self.make_tick())
        return 7

    monkeypatch.setattr(SyntheticTickGenerator, "__init__", recording_init)
    monkeypatch.setattr(SyntheticTickGenerator, "generate", fake_generate)
    monkeypatch.setattr(
        sys, "argv", ["load_generator", "--rate", "250", "--duration", "2.5", "--symbol", "TMF", "--seed", "9"]
    )

    load_generator.main()

    assert capsys.readouterr().out == "Produced 7 events, queue size: 1\n"
    assert seen["init"] == {"symbol": "TMF", "seed": 9}
    assert seen["generate"] == (250.0, 2.5, "TMF")


def test_main_defaults_when_no_arguments_are_given(monkeypatch, capsys):
    seen: dict[str, object] = {}

    async def fake_generate(self, queue, rate, duration_s, symbol=None):
        seen["generate"] = (rate, duration_s, symbol)
        return 0

    monkeypatch.setattr(SyntheticTickGenerator, "generate", fake_generate)
    monkeypatch.setattr(sys, "argv", ["load_generator"])

    load_generator.main()

    assert seen["generate"] == (1000.0, 5.0, "2330")
    assert capsys.readouterr().out == "Produced 0 events, queue size: 0\n"


def test_module_entry_point_runs_the_generator_main(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(load_generator, "main", lambda: calls.append("main"))

    runpy.run_module("hft_platform.testing.__main__", run_name="__main__")

    assert calls == ["main"]
