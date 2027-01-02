"""The scheduled contract refresh waits for the close: it holds every Python thread while it rebuilds.

On the production engine 277 of the recorded stalls began within 15 s of the hourly refresh, most of them in a session.
The clock is simulated; the sessions come from the real TAIFEX calendar. 2027-01-20 is a monthly settlement day.
"""

from __future__ import annotations

import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from hft_platform.core.market_calendar import get_calendar
from hft_platform.feed_adapter.shioaji import contracts_runtime as cr
from hft_platform.feed_adapter.shioaji.contracts_runtime import PASS_FAILED, PASS_OK, ContractsRuntime

TAIPEI = ZoneInfo("Asia/Taipei")
SETTLEMENT = dt.datetime(2027, 1, 20, 13, 30, tzinfo=TAIPEI)


def _at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2027, 1, day, hour, minute, tzinfo=TAIPEI)


@pytest.fixture
def passes(monkeypatch, tmp_path):
    """Run the refresh loop from ``start`` to ``end`` and return the time of every pass."""

    def _run(start: dt.datetime, end: dt.datetime, *, interval_s: float = 3600.0, results=()) -> list[dt.datetime]:
        clock = {"now": start.timestamp()}
        client = MagicMock()
        client._contract_refresh_s = interval_s
        client._contract_refresh_running = False
        client._contract_refresh_status_path = str(tmp_path / "status.json")
        client._contract_refresh_retry_base_s = cr.CONTRACT_REFRESH_RETRY_BASE_S
        client._contract_refresh_retry_max_s = cr.CONTRACT_REFRESH_RETRY_MAX_S
        runtime = ContractsRuntime(client)
        done: list[dt.datetime] = []
        outcome = iter(results)

        def _sleep(seconds: float) -> None:
            clock["now"] += seconds
            if clock["now"] >= end.timestamp():
                client._contract_refresh_running = False

        def _pass(_self, _trigger: str) -> str:
            done.append(dt.datetime.fromtimestamp(clock["now"], TAIPEI))
            return next(outcome, PASS_OK)

        fake = SimpleNamespace(**{**vars(time), "sleep": _sleep, "monotonic": lambda: clock["now"]})
        monkeypatch.setattr(cr, "time", fake)
        monkeypatch.setattr(cr.timebase, "now_s", lambda: clock["now"])
        monkeypatch.setattr(ContractsRuntime, "_run_refresh_pass", _pass)
        monkeypatch.setattr(ContractsRuntime, "is_contract_cache_stale", lambda _self: False)
        runtime.start_contract_refresh_thread()
        client._contract_refresh_thread.join(20)
        assert not client._contract_refresh_thread.is_alive()
        return done

    return _run


def _in_session(moment: dt.datetime) -> bool:
    return get_calendar().is_trading_hours(moment, product_type="future")


@pytest.mark.parametrize("interval_s", [3600.0, 86400.0])
def test_no_scheduled_refresh_runs_in_a_session(passes, interval_s):
    done = passes(_at(18, 9), _at(23, 9), interval_s=interval_s)
    assert done
    assert [moment for moment in done if _in_session(moment)] == []


@pytest.mark.parametrize("interval_s", [3600.0, 86400.0])
@pytest.mark.parametrize("start", [_at(20, 10), _at(19, 14, 30), _at(20, 6)])
def test_the_night_after_settlement_opens_on_contracts_read_after_settlement(passes, interval_s, start):
    done = passes(start, _at(20, 15, 1), interval_s=interval_s)
    assert done[-1] > SETTLEMENT
    assert done[-1] < _at(20, 15)


def test_every_session_opens_on_contracts_read_since_the_previous_close(passes):
    done = passes(_at(18, 9), _at(20, 15, 1), interval_s=86400.0)
    for close, reopen in [
        (_at(18, 13, 45), _at(18, 15)),
        (_at(19, 5), _at(19, 8, 45)),
        (_at(19, 13, 45), _at(19, 15)),
        (_at(20, 5), _at(20, 8, 45)),
        (_at(20, 13, 45), _at(20, 15)),
    ]:
        assert [moment for moment in done if close <= moment < reopen], close


def test_a_failed_refresh_is_retried_without_waiting_for_the_close(passes):
    """Trading on contracts that could not be read is worse than a stall."""
    done = passes(_at(18, 14, 50), _at(18, 16), results=[PASS_FAILED, PASS_OK], interval_s=300.0)
    assert len(done) == 2
    assert not _in_session(done[0])
    assert _in_session(done[1])


def test_an_unusable_calendar_leaves_the_refresh_on_its_interval(passes, monkeypatch):
    def _broken() -> None:
        raise RuntimeError("no calendar")

    monkeypatch.setattr(cr, "get_calendar", _broken, raising=False)
    assert len(passes(_at(18, 9), _at(18, 12))) >= 2
