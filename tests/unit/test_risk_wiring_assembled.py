"""Every pre-trade risk check must be connected in the system bootstrap really builds.

The other risk tests hand a validator the providers it needs, so a check that
bootstrap leaves unconnected passes all of them, and so does mutation testing.
That is how the price band came to approve an order at twice the market. These
tests read the assembled ``HFTSystem``: real bootstrap, real engine, StormGuard,
order adapter and production limits; only the broker client is a fake.

A check reads its inputs from attributes. An attribute the check can reach that
is None after assembly is an input nobody connected, and it must be listed in
``KNOWN_UNWIRED`` with the reason. Connecting it makes the entry stale, which
fails too, so the list stays true.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

import numpy as np
import pytest

import hft_platform.risk as risk_package
from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.events import BidAskEvent, MetaData
from hft_platform.risk import expiry
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import PriceBandValidator, RiskValidator
from hft_platform.services.bootstrap import SystemBootstrapper
from hft_platform.services.system import HFTSystem

REPO = Path(__file__).resolve().parents[2]
PROD_LIMITS = "config/env/prod/strategy_limits.yaml"
SCALE = 10_000
MARKET = 45_000 * SCALE

_PENDING = (
    "bootstrap passes no pending_provider; SharedAdmission counts working orders against the position limit, "
    "but reduces_position() does not see them, so a second close of one lot still counts as reducing"
)

# (owner, attribute) -> why it is None in production. Connecting one is a trading change for the owner to decide.
KNOWN_UNWIRED: dict[tuple[str, str], str] = {
    ("PriceBandValidator", "lob"): (
        "bootstrap passes no book, so only the absolute price cap applies, not the band around the market; "
        "the default band (20 ticks of 0.01) would refuse normal futures quotes, so a width must be chosen first"
    ),
    ("MaxNotionalValidator", "_pending_provider"): _PENDING,
    ("PerSymbolNotionalValidator", "_pending_provider"): _PENDING,
    ("DailyLossLimitValidator", "_clock_offset_ns"): (
        "not an input: the clock reading that later steps are measured from. Boot takes it when it restores the "
        "day's loss, before any order can be sent; it is empty here because this system was built and not started"
    ),
    ("PositionLimitValidator", "_pending_provider"): _PENDING,
    ("DailyLossLimitValidator", "_pending_provider"): _PENDING,
    ("ExpiringContractValidator", "_pending_provider"): _PENDING,
    ("RiskEngine", "_pending_provider"): _PENDING,
    ("RiskEngine", "_fast_gate"): "production sets fast_gate: false; the Python validators run instead",
    ("RiskEngine", "_notification_dispatcher"): "alerts only, set when Telegram is on; it does not decide an order",
    ("RiskEngine", "_greeks_validator"): "greeks_limits is not configured in production; no options are traded",
}

# Classes in hft_platform.risk that look like a check but are not in the chain.
KNOWN_OUTSIDE_CHAIN: dict[str, str] = {
    "FastGate": KNOWN_UNWIRED[("RiskEngine", "_fast_gate")],
    "GreeksLimitValidator": KNOWN_UNWIRED[("RiskEngine", "_greeks_validator")],
    "LiquidityGate": "nothing in src constructs it, so no order is refused for a wide spread; not a RiskValidator",
}


class _FakeBroker:
    """Stands in for the Shioaji client: no login, no network, no orders."""

    mode = "simulation"

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.symbols: list[dict[str, Any]] = []

    def get_default_account_id(self) -> str:
        return "TEST"

    def get_exchange(self, _symbol: str) -> str:
        return "FUT"

    def place_order(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a wiring test must not reach the broker")

    def cancel_order(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a wiring test must not reach the broker")

    def update_order(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a wiring test must not reach the broker")


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[HFTSystem]:
    (tmp_path / "config").symlink_to(REPO / "config")
    monkeypatch.chdir(tmp_path)
    for name in (
        "HFT_GATEWAY_ENABLED",
        "HFT_PENDING_LEDGER",
        "HFT_TRADING_ACCOUNTS",
        "HFT_BROKER",
        "HFT_TELEGRAM_ENABLED",
        "HFT_STRATEGY_CONFIG",
        "SYMBOLS_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "0")
    with (
        patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade", _FakeBroker),
        patch.object(SystemBootstrapper, "_check_session_ownership", return_value=False),
    ):
        built = HFTSystem({"paths": {"strategy_limits": PROD_LIMITS}})
    for coroutine in built.registry.deferred_tasks:
        coroutine.close()
    yield built


def _attributes_read(owner: type, entry: str) -> set[str]:
    """Attributes of self that entry reads, following calls to the class's other methods and properties."""
    read: set[str] = set()
    todo, seen = [entry], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        member = inspect.getattr_static(owner, name, None)
        if isinstance(member, property):
            member = member.fget
        elif isinstance(member, (staticmethod, classmethod)):
            member = member.__func__
        if not inspect.isfunction(member):
            read.add(name)
            continue
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(member)))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
                if isinstance(node.ctx, ast.Load):
                    todo.append(node.attr)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
                target, attribute = node.args[0], node.args[1]
                if isinstance(target, ast.Name) and target.id == "self" and isinstance(attribute, ast.Constant):
                    todo.append(str(attribute.value))
    return read


def _unwired(engine: RiskEngine) -> set[tuple[str, str]]:
    owners: list[tuple[Any, str]] = [(engine, "evaluate"), (engine.storm_guard, "validate")]
    owners += [(validator, "check") for validator in engine.validators]
    return {
        (type(owner).__name__, name)
        for owner, entry in owners
        for name in _attributes_read(type(owner), entry)
        if getattr(owner, name, None) is None
    }


def _problems(engine: RiskEngine) -> dict[str, list[tuple[str, str]]]:
    found = _unwired(engine)
    return {
        "not connected and not a known exception": sorted(found - set(KNOWN_UNWIRED)),
        "listed as a known exception but connected; remove the entry": sorted(set(KNOWN_UNWIRED) - found),
    }


def _check_classes() -> set[str]:
    """Concrete checks defined in hft_platform.risk: RiskValidator subclasses and *Validator/*Gate with check()."""
    names: set[str] = set()
    for module_info in pkgutil.walk_packages(risk_package.__path__, risk_package.__name__ + "."):
        module = importlib.import_module(module_info.name)
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__ or cls is RiskValidator:
                continue
            named_like_a_check = name.endswith(("Validator", "Gate")) and callable(getattr(cls, "check", None))
            if issubclass(cls, RiskValidator) or named_like_a_check:
                names.add(name)
    return names


def _contract(system: HFTSystem, root: str) -> str:
    """A month of root from the configured symbols; the months roll, so none is named here."""
    return next(code for code in sorted(system.symbol_metadata.meta) if code.startswith(root))


def _order(system: HFTSystem, **changes: Any) -> OrderIntent:
    fields: dict[str, Any] = {
        "intent_id": 1,
        "strategy_id": "S",
        "symbol": _contract(system, "TMF"),
        "intent_type": IntentType.NEW,
        "side": Side.BUY,
        "price": MARKET,
        "qty": 1,
        "tif": TIF.LIMIT,
    }
    return OrderIntent(**{**fields, **changes})


def _quote(system: HFTSystem, mid: int) -> None:
    now = timebase.now_ns()
    bids = np.array([[mid - SCALE, 5]], dtype=np.int64)
    asks = np.array([[mid + SCALE, 5]], dtype=np.int64)
    system.md_service.lob.process_event(BidAskEvent(MetaData(1, now, now), _contract(system, "TMF"), bids, asks))


def _buy_fill(system: HFTSystem, strategy_id: str) -> None:
    now, symbol = timebase.now_ns(), _contract(system, "TMF")
    system.position_store.on_fill(
        FillEvent("F1", "TEST", "O1", strategy_id, symbol, Side.BUY, 1, MARKET, 0, 0, now, now)
    )


def _mark(system: HFTSystem) -> None:
    """The supervisor tick's mark-to-market step."""
    snapshot = system._mtm_calculator.snapshot()
    system.risk_engine.update_unrealized_pnl(int(snapshot.total_scaled), complete=snapshot.complete)


def _price_cap(system: HFTSystem, _monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    return _order(system, price=600_000 * SCALE)


def _big_contract(system: HFTSystem, _monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    return _order(system, symbol=_contract(system, "TXF"))


def _per_symbol(system: HFTSystem, _monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    """Both notional caps are equal in production, so take the earlier one out of the way."""
    chain = system.risk_engine.validators
    chain[:] = [validator for validator in chain if type(validator).__name__ != "MaxNotionalValidator"]
    return _order(system, symbol=_contract(system, "TXF"))


def _second_lot(system: HFTSystem, _monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    _buy_fill(system, "S")
    return _order(system)


def _losing_day(system: HFTSystem, _monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    _quote(system, MARKET)
    _mark(system)
    _buy_fill(system, "OTHER")
    _quote(system, MARKET - 100 * SCALE)
    _mark(system)
    return _order(system)


def _expiry_afternoon(system: HFTSystem, monkeypatch: pytest.MonkeyPatch) -> OrderIntent:
    symbol = _contract(system, "TMF")
    window = expiry.expiry_window_ns(symbol, timebase.now_ns(), expiry.DEFAULT_EXPIRY_CUTOFF_MINUTE)
    monkeypatch.setattr(timebase, "now_ns", lambda: window[0] + 1)
    return _order(system)


# One bad order per check, refused by that check using only what bootstrap connected.
REFUSALS: dict[str, tuple[Callable[[HFTSystem, pytest.MonkeyPatch], OrderIntent], str]] = {
    "PriceBandValidator": (_price_cap, "PRICE_EXCEEDS_CAP"),
    "MaxNotionalValidator": (_big_contract, "MAX_NOTIONAL_EXCEEDED"),
    "PerSymbolNotionalValidator": (_per_symbol, "PER_SYMBOL_NOTIONAL_EXCEEDED"),
    "PositionLimitValidator": (_second_lot, "POSITION_LIMIT_EXCEEDED"),
    "DailyLossLimitValidator": (_losing_day, "SOFT_LIMIT"),
    "ExpiringContractValidator": (_expiry_afternoon, "EXPIRY_CUTOFF"),
}


def test_every_input_a_check_reads_is_connected_or_a_known_exception(system: HFTSystem) -> None:
    assert _problems(system.risk_engine) == {
        "not connected and not a known exception": [],
        "listed as a known exception but connected; remove the entry": [],
    }


def test_every_check_class_is_in_the_chain_or_a_known_exception(system: HFTSystem) -> None:
    chain = {type(validator).__name__ for validator in system.risk_engine.validators}
    assert _check_classes() - chain == set(KNOWN_OUTSIDE_CHAIN)


def test_every_check_in_the_chain_has_an_order_it_refuses(system: HFTSystem) -> None:
    assert {type(validator).__name__ for validator in system.risk_engine.validators} == set(REFUSALS)


@pytest.mark.parametrize("check", sorted(REFUSALS))
def test_the_assembled_engine_refuses_the_bad_order(
    system: HFTSystem, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    assert system.risk_engine.evaluate(_order(system, intent_id=99)).approved is True
    prepare, reason = REFUSALS[check]
    decision = system.risk_engine.evaluate(prepare(system, monkeypatch))
    assert decision.approved is False
    assert decision.reason_code.startswith(reason)


def test_the_checks_share_the_live_objects(system: HFTSystem) -> None:
    """A provider that is connected to a private copy is as blind as one that is missing."""
    engine = system.risk_engine
    assert engine.storm_guard is system.storm_guard
    assert system.order_adapter._storm_guard is system.storm_guard
    assert system.exec_service._risk_engine is engine
    assert system.order_adapter.position_store is system.position_store
    for validator in engine.validators:
        assert validator._multiplier_fn.__self__ is system.symbol_metadata
    assert engine.admission is not None, "working orders are counted nowhere else"
    assert engine.admission.durable_journal is not None
    _buy_fill(system, "S")
    assert engine._current_strategy_symbol_net_position(_contract(system, "TMF"), "S") == 1


def test_the_position_loss_limit_closes_the_position(system: HFTSystem) -> None:
    """The 5,000 NTD per-position stop is not in the chain: the supervisor reads the book and submits the exit."""
    _buy_fill(system, "S")
    _quote(system, MARKET - 499 * SCALE)
    system._run_loss_exit()
    assert system.risk_queue.empty()
    _quote(system, MARKET - 500 * SCALE)
    system._run_loss_exit()
    exit_order = system.risk_queue.get_nowait()
    assert (exit_order.intent_type, exit_order.side, exit_order.qty) == (IntentType.FORCE_FLAT, Side.SELL, 1)
    assert system.risk_engine.evaluate(exit_order).approved is True


def test_disconnecting_an_input_is_reported(system: HFTSystem) -> None:
    system.risk_engine.validators[3]._position_provider = None
    found = _problems(system.risk_engine)["not connected and not a known exception"]
    assert found == [("PositionLimitValidator", "_position_provider")]


def test_a_new_check_with_an_unconnected_input_is_reported(system: HFTSystem) -> None:
    class NewCheck(RiskValidator):
        def check(self, intent: OrderIntent) -> tuple[bool, str]:
            return self.lob is None or self._in_book(intent), "OK"

        def _in_book(self, intent: OrderIntent) -> bool:
            return self.lob.get_l1_scaled(intent.symbol) is not None

    system.risk_engine.validators.append(NewCheck(system.risk_engine.config))
    found = _problems(system.risk_engine)["not connected and not a known exception"]
    assert found == [("NewCheck", "lob")]


def test_connecting_a_known_exception_asks_for_its_removal(system: HFTSystem) -> None:
    band = next(v for v in system.risk_engine.validators if isinstance(v, PriceBandValidator))
    band.lob = system.md_service.lob
    stale = _problems(system.risk_engine)["listed as a known exception but connected; remove the entry"]
    assert stale == [("PriceBandValidator", "lob")]
