"""Without its sub-components the Fubon facade must fail closed, never pretend to trade."""

from __future__ import annotations

import importlib.util
import sys

import pytest

from hft_platform.feed_adapter.fubon import facade

_COMPONENTS = ("session", "quote_runtime", "order_gateway", "account_gateway")


@pytest.fixture(scope="module")
def bare():
    """The facade loaded again with every optional sub-component and the SDK unimportable."""
    blocked = [f"hft_platform.feed_adapter.fubon.{name}" for name in _COMPONENTS] + ["fubon_neo", "fubon_neo.sdk"]
    saved = {name: sys.modules.get(name) for name in blocked}
    name = "hft_platform.feed_adapter.fubon._facade_without_components"
    spec = importlib.util.spec_from_file_location(name, facade.__file__)
    module = importlib.util.module_from_spec(spec)
    try:
        sys.modules.update(dict.fromkeys(blocked))
        spec.loader.exec_module(module)
    finally:
        for blocked_name, previous in saved.items():
            if previous is None:
                sys.modules.pop(blocked_name, None)
            else:
                sys.modules[blocked_name] = previous
    return module


@pytest.fixture
def client(bare, monkeypatch):
    monkeypatch.delenv("HFT_HOTPATH_MODE", raising=False)
    return bare.FubonClientFacade(symbols_path="symbols.yaml")


def test_login_and_reconnect_report_failure_without_an_sdk(client):
    assert client.login() is False
    assert client.reconnect(reason="test", force=True) is False
    assert client.logged_in is False
    client.close(logout=True)


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.place_order(symbol="TXF"),
        lambda c: c.cancel_order("id"),
        lambda c: c.update_order("id", price=10_000),
    ],
    ids=["place", "cancel", "update"],
)
def test_every_order_operation_is_refused(client, call):
    with pytest.raises(NotImplementedError, match="stub"):
        call(client)


def test_account_queries_report_no_knowledge_rather_than_an_empty_account(client):
    client._account_gateway.set_account(object())

    assert client.get_positions() is None
    assert client.get_margin() is None
    assert client.get_account_balance() == {}
    assert client.list_position_detail() == []
    assert client.list_profit_loss(begin_date="2027-01-01", end_date="2027-01-02") == []


def test_contract_queries_are_empty_and_say_they_are_stubbed(client):
    client.reload_symbols()

    assert client.validate_symbols() == []
    assert client.get_exchange("TXF") == ""
    assert client.get_contract_refresh_status() == {"refreshed": False, "source": "stub"}
    assert client.fetch_snapshots() == []
    assert client.resubscribe() is False


class _UnimplementedSession:
    is_logged_in = False
    account = None

    def login(self, *_args: object, **_kwargs: object) -> bool:
        raise NotImplementedError

    def reconnect(self, **_kwargs: object) -> bool:
        raise NotImplementedError

    def logout(self) -> None:
        raise NotImplementedError


def test_an_unimplemented_session_runtime_counts_as_a_failed_session(bare):
    session = bare._SessionAdapter(None)
    session._rt = _UnimplementedSession()

    assert session.login_with_retry() is False
    assert session.reconnect(reason="test") is False
    session.logout()
    assert session.is_logged_in is False
