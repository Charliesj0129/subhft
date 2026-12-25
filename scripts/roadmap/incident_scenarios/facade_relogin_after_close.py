"""The facade relogin storm after the 05:00 night close.

Runs the real supervisor tick (HFTSystem._supervise, one iteration) at recorded Taipei instants.
The real monitor gate runs in each tree: the env reconnect window in md_service.within_reconnect_window
(parent tree), or QuoteConnectionPool.reconnect_allowed inside check_facade_health (fixed tree).
The clock is the only stand-in for time, the reconnect thread is replaced by a recorder, and the
supervisor's other collaborators are MagicMock stand-ins that the tick does not depend on.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import _rig

SRC = _rig.pin_tree()

from hft_platform.feed_adapter.shioaji.facade_slot import FacadeSlot, FacadeState
from hft_platform.feed_adapter.shioaji.quote_connection_pool import QuoteConnectionPool
from hft_platform.services import system as system_module
from hft_platform.services._md_reconnect import MarketDataReconnectMixin

ORIGINAL_CHECK = QuoteConnectionPool.check_facade_health


class Inert:
    """Stand-in for a collaborator the monitor tick reads but never depends on.

    Every operation is a no-op that answers falsy zero, so comparisons, arithmetic and
    calls inside the tick succeed without reaching any real service.
    """

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return self

    def __call__(self, *args: Any, **kwargs: Any) -> "Inert":
        return self

    def __await__(self) -> Any:
        return iter(())

    def __bool__(self) -> bool:
        return False

    def __int__(self) -> int:
        return 0

    def __float__(self) -> float:
        return 0.0

    def __index__(self) -> int:
        return 0

    def __len__(self) -> int:
        return 0

    def __iter__(self) -> Any:
        return iter(())

    def __eq__(self, other: object) -> bool:
        return False

    def __hash__(self) -> int:
        return 0

    def __lt__(self, other: object) -> bool:
        return False

    def __le__(self, other: object) -> bool:
        return False

    def __gt__(self, other: object) -> bool:
        return False

    def __ge__(self, other: object) -> bool:
        return False

    def __add__(self, other: object) -> "Inert":
        return self

    __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = __truediv__ = __add__

    def __neg__(self) -> "Inert":
        return self

    def __str__(self) -> str:
        return "inert"


class SupervisorSelf:
    """Attribute bag passed as self to the unbound HFTSystem._supervise.

    Methods of HFTSystem resolve to the real functions bound to this bag; any other
    attribute the tick touches is a MagicMock.
    """

    def __init__(self, **attributes: Any) -> None:
        self.__dict__.update(attributes)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raw = inspect.getattr_static(system_module.HFTSystem, name, None)
        if isinstance(raw, staticmethod):
            return raw.__func__
        if inspect.isfunction(raw):
            return types.MethodType(raw, self)
        return Inert()


class MarketDataStub(MarketDataReconnectMixin):
    """The real reconnect-window methods, with the env-derived attributes MarketDataService sets in __init__."""

    def __init__(self, client: Any, zone: ZoneInfo) -> None:
        self.client = client
        self.reconnect_hours = os.getenv("HFT_RECONNECT_HOURS", "")
        self.reconnect_hours_2 = os.getenv("HFT_RECONNECT_HOURS_2", "")
        self.reconnect_days: set[str] = set()
        self._reconnect_tzinfo = zone

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return Inert()


def build_pool(config: dict[str, Any]) -> QuoteConnectionPool:
    """Create the real pool object with a temporary, empty symbols file and the recorded thresholds."""
    tmp = Path(tempfile.mkdtemp(prefix="incident_close_relogin_")) / "symbols.yaml"
    tmp.write_text("symbols: []\n", encoding="utf-8")
    pool = QuoteConnectionPool(str(tmp), {}, int(config["facades"]))
    pool._degraded_threshold_s = float(config["HFT_FACADE_DEGRADED_THRESHOLD_S"])
    pool._reconnect_trigger_s = float(config["HFT_FACADE_RECONNECT_TRIGGER_S"])
    if hasattr(pool, "_reconnect_pre_open_lead_s"):
        pool._reconnect_pre_open_lead_s = float(config["HFT_FACADE_RECONNECT_PRE_OPEN_LEAD_S"])
    pool._slots = [FacadeSlot("conn_%d" % index, None) for index in range(int(config["facades"]))]
    return pool


def degrade(pool: QuoteConnectionPool, degraded_for_s: float) -> None:
    """Put every slot into DEGRADED with a feed gap that has been open for the recorded time."""
    now = time.monotonic()
    for slot in pool._slots:
        slot.state = FacadeState.DEGRADED
        slot.degraded_since_mono = now - degraded_for_s
        slot.last_data_mono = now - degraded_for_s


def supervisor_tick(config: dict[str, Any], zone: ZoneInfo, local_iso: str) -> tuple[bool, list[str]]:
    """Run one HFTSystem._supervise iteration at a Taipei instant; return (health check ran, conn_ids scheduled)."""
    moment = dt.datetime.fromisoformat(local_iso).replace(tzinfo=zone)
    pool = build_pool(config)
    degrade(pool, float(config["degraded_for_s"]))
    scheduled: list[str] = []
    checked: list[bool] = []

    def spy_check(self: QuoteConnectionPool, *args: Any, **kwargs: Any) -> Any:
        checked.append(True)
        return ORIGINAL_CHECK(self, *args, **kwargs)

    system = SupervisorSelf(running=True, md_service=MarketDataStub(pool, zone))

    async def one_tick_then_stop(_seconds: float) -> None:
        system.running = False

    with patch("hft_platform.core.timebase.now_s", return_value=moment.timestamp()):
        with patch.object(QuoteConnectionPool, "_schedule_reconnect", lambda self, conn_id: scheduled.append(conn_id)):
            with patch.object(QuoteConnectionPool, "check_facade_health", spy_check):
                with patch("asyncio.sleep", one_tick_then_stop):
                    asyncio.run(system_module.HFTSystem._supervise(system))
    return bool(checked), scheduled


def main(fixture_dir: Path) -> None:
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    config = inputs["retained_config"]
    os.environ["HFT_RECONNECT_HOURS"] = str(config["HFT_RECONNECT_HOURS"])
    os.environ["HFT_RECONNECT_HOURS_2"] = str(config["HFT_RECONNECT_HOURS_2"])
    os.environ["HFT_HEARTBEAT_PATH"] = str(Path(tempfile.mkdtemp(prefix="incident_hb_")) / "heartbeat")
    zone = ZoneInfo(config["timezone"])
    chain = _rig.Chain()
    health_after_close = False
    relogin_after_close = False
    answers: dict[str, bool] = {}
    for item in inputs["instants"]:
        checked, scheduled = supervisor_tick(config, zone, item["local"])
        answers[item["label"]] = bool(scheduled)
        if item["after_close"]:
            health_after_close = health_after_close or checked
            relogin_after_close = relogin_after_close or bool(scheduled)
    chain.mark("health_check_runs_after_close", health_after_close)
    chain.mark("facade_relogin_scheduled_after_close", relogin_after_close)
    _rig.emit(SRC, chain, {"reconnect_scheduled": answers})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
