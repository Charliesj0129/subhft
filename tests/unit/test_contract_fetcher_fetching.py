"""What the broker contract fetch returns, and how it degrades when parts of the catalogue fail."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.feed_adapter import contract_fetcher


class _Group:
    """A contract category; ``fails`` makes iteration raise, as a half-downloaded SDK category does."""

    def __init__(self, *contracts: object, fails: bool = False) -> None:
        self._contracts = contracts
        self._fails = fails

    def __iter__(self):
        if self._fails:
            raise KeyError("not downloaded")
        return iter(self._contracts)


def _contract(code: str, **fields: object) -> SimpleNamespace:
    return SimpleNamespace(code=code, **fields)


def _api(tse: _Group, otc: _Group, futures: object, options: object, refresh=None) -> SimpleNamespace:
    api = SimpleNamespace(
        Contracts=SimpleNamespace(
            Stocks=SimpleNamespace(TSE=tse, OTC=otc),
            Indexs=SimpleNamespace(TSE=_Group(_contract("001")), OTC=_Group(fails=True)),
            Futures=futures,
            Options=options,
        )
    )
    if refresh is not None:
        api.fetch_contracts = refresh
    return api


def test_exchanges_are_resolved_and_unknown_codes_are_dropped(monkeypatch):
    api = _api(_Group(_contract("2330")), _Group(_contract("6488")), [], [])
    monkeypatch.setattr(contract_fetcher, "_login_shioaji", lambda: api)

    resolved = contract_fetcher.resolve_symbol_exchanges(["6488", "9999", "2330"])

    assert resolved == [{"code": "6488", "exchange": "OTC"}, {"code": "2330", "exchange": "TSE"}]


def test_resolution_keeps_what_was_read_before_a_category_failed(monkeypatch):
    api = _api(_Group(_contract("2330")), _Group(fails=True), [], [])
    monkeypatch.setattr(contract_fetcher, "_login_shioaji", lambda: api)

    assert contract_fetcher.resolve_symbol_exchanges(["2330", "6488"]) == [{"code": "2330", "exchange": "TSE"}]


def test_all_contracts_are_tagged_by_market_and_failed_categories_are_skipped(monkeypatch):
    def refresh(**_kwargs: object) -> None:
        raise TimeoutError("refresh")

    option = _contract("TXO18000L6", option_right=SimpleNamespace(value="C"), strike_price=18000, category="TXO")
    api = _api(
        _Group(_contract("2330", reference=100.0, name=None)),
        _Group(fails=True),
        [[_contract("TXFL6", symbol="TXF202612", delivery_date="2026/12/16")]],
        [[option]],
        refresh=refresh,
    )
    monkeypatch.setattr(contract_fetcher, "_login_shioaji", lambda: api)

    rows = {row["code"]: row for row in contract_fetcher.fetch_all_contracts()}

    assert {code: (row["exchange"], row["type"]) for code, row in rows.items()} == {
        "2330": ("TSE", "stock"),
        "001": ("IDX", "index"),
        "TXFL6": ("FUT", "future"),
        "TXO18000L6": ("OPT", "option"),
    }
    assert rows["2330"] == {"code": "2330", "exchange": "TSE", "type": "stock", "reference": 100.0}
    assert rows["TXFL6"]["root"] == "TXF202612"
    assert (rows["TXO18000L6"]["root"], rows["TXO18000L6"]["right"], rows["TXO18000L6"]["strike"]) == (
        "TXO",
        "C",
        18000,
    )


@pytest.mark.parametrize("broken", ["futures", "options"])
def test_a_broken_derivative_category_leaves_the_rest_of_the_catalogue(monkeypatch, broken):
    class _Broken:
        def __getattr__(self, name: str) -> object:
            raise RuntimeError("category unavailable")

        def __iter__(self):
            raise RuntimeError("category unavailable")

    good = [[_contract("X1")]]
    api = _api(
        _Group(_contract("2330")),
        _Group(),
        _Broken() if broken == "futures" else good,
        _Broken() if broken == "options" else good,
    )
    monkeypatch.setattr(contract_fetcher, "_login_shioaji", lambda: api)

    kinds = sorted(row["type"] for row in contract_fetcher.fetch_all_contracts())

    assert kinds == sorted(["stock", "index", "option" if broken == "futures" else "future"])


def test_login_needs_the_sdk_and_both_credentials(monkeypatch):
    monkeypatch.setattr(contract_fetcher, "sj", None)
    with pytest.raises(RuntimeError, match="not installed"):
        contract_fetcher._login_shioaji()

    monkeypatch.setattr(contract_fetcher, "sj", SimpleNamespace(Shioaji=pytest.fail))
    monkeypatch.delenv("SHIOAJI_API_KEY", raising=False)
    monkeypatch.delenv("SHIOAJI_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError, match="env vars required"):
        contract_fetcher._login_shioaji()
