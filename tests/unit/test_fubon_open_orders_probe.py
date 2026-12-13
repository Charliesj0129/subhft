"""scripts/roadmap/fubon_open_orders_probe.py: test-environment guard, read-only behaviour, report shape.

No broker is reached: the facade is a scripted fake whose order-placement methods fail the test if called.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.fubon_mock_helper import install_fubon_neo_mock

install_fubon_neo_mock()

from hft_platform.feed_adapter.fubon.open_orders import normalize_order_result

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "roadmap" / "fubon_open_orders_probe.py"
_OFFICIAL_URL = "wss://neoapitest.fbs.com.tw/TASP/XCPXWS"
_FORBIDDEN_CALLS = frozenset(
    {"place_order", "place_futopt_order", "batch_place_orders", "cancel_order", "update_order"}
)


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("fubon_open_orders_probe", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["fubon_open_orders_probe"] = module
    spec.loader.exec_module(module)
    return module


probe = _load_script()


def _row(order_no: str, status: Any, filled_lot: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        order_no=order_no,
        seq_no=f"s{order_no}",
        status=status,
        lot=2,
        after_lot=2,
        filled_lot=filled_lot,
        after_price=19900.0,
        user_def="TOK1",
        date="2026/12/08",
        last_time="13:39:05",
        symbol="FITX",
        expiry_date="202612",
        function_type=10,
        error_message=None,
    )


class _FakeFacade:
    """Scripted facade: login result, listing result or error, and a record of what was called."""

    def __init__(self, rows: list[Any] | None = None, *, login_ok: bool = True, error: Exception | None = None) -> None:
        self.rows = rows or []
        self.login_ok = login_ok
        self.error = error
        self.calls: list[str] = []
        self.markets: Any = None
        self.logout: Any = None

    def login(self) -> bool:
        self.calls.append("login")
        return self.login_ok

    def list_orders(self, markets: Any = None) -> list[Any]:
        self.calls.append("list_orders")
        self.markets = markets
        if self.error is not None:
            raise self.error
        return [normalize_order_result(row) for row in self.rows]

    def close(self, logout: bool = False) -> None:
        self.calls.append("close")
        self.logout = logout

    def place_order(self, **kwargs: Any) -> Any:
        raise AssertionError("the probe must never place an order")

    def cancel_order(self, trade: Any) -> Any:
        raise AssertionError("the probe must never cancel an order")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HFT_ORDER_MODE", "HFT_FUBON_TEST_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def official_test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_FUBON_TEST_URL", _OFFICIAL_URL)


def test_probe_refuses_live_order_mode_before_building_a_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_ORDER_MODE", "live")
    monkeypatch.setenv("HFT_FUBON_TEST_URL", _OFFICIAL_URL)
    built: list[int] = []

    code = probe.main([], facade_factory=lambda: built.append(1) or _FakeFacade())

    assert code == probe.EXIT_REFUSED
    assert built == []


def test_probe_refuses_without_a_test_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    built: list[int] = []

    code = probe.main([], facade_factory=lambda: built.append(1) or _FakeFacade())

    assert code == probe.EXIT_REFUSED
    assert built == []


def test_probe_refuses_a_url_that_is_not_the_official_test_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_FUBON_TEST_URL", "wss://other-host.example.invalid/ws")
    built: list[int] = []

    code = probe.main([], facade_factory=lambda: built.append(1) or _FakeFacade())

    assert code == probe.EXIT_REFUSED
    assert built == []


def test_probe_refuses_when_login_fails_and_still_closes(official_test_env: None) -> None:
    facade = _FakeFacade(login_ok=False)

    code = probe.main([], facade_factory=lambda: facade)

    assert code == probe.EXIT_REFUSED
    assert facade.calls == ["login", "close"]
    assert facade.logout is True


def test_probe_prints_state_counts_and_status_codes_without_placing_orders(
    official_test_env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("a", 10), _row("b", 10, filled_lot=1), _row("c", 50, filled_lot=2), _row("d", 30), _row("e", 77)]
    facade = _FakeFacade(rows)

    code = probe.main([], facade_factory=lambda: facade)

    report = json.loads(capsys.readouterr().out)
    assert code == probe.EXIT_OK
    assert facade.calls == ["login", "list_orders", "close"]
    assert facade.logout is True
    assert report["mode"] == "read-only"
    assert report["total"] == 5
    assert report["by_state"] == {"open": 2, "closed": 2, "unknown": 1}
    assert report["listed_as_open_or_unknown"] == 3
    assert report["status_codes_seen"] == {"10": 2, "30": 1, "50": 1, "77": 1}
    by_no = {order["order_no"]: order for order in report["orders"]}
    assert by_no["b"]["partially_filled"] is True
    assert by_no["a"]["price_scaled"] == 199_000_000
    assert by_no["a"]["user_def"] == "TOK1"
    assert by_no["e"]["state"] == "unknown"
    assert by_no["a"]["raw"]["function_type"] == "10"


def test_probe_passes_the_markets_option_to_the_listing(official_test_env: None) -> None:
    facade = _FakeFacade()

    code = probe.main(["--markets", "Option, OptionNight"], facade_factory=lambda: facade)

    assert code == probe.EXIT_OK
    assert facade.markets == ("Option", "OptionNight")


def test_probe_writes_the_report_to_out_when_asked(official_test_env: None, tmp_path: Path) -> None:
    out = tmp_path / "report.json"

    code = probe.main(["--out", str(out)], facade_factory=lambda: _FakeFacade([_row("a", 10)]))

    assert code == probe.EXIT_OK
    assert json.loads(out.read_text())["total"] == 1


def test_probe_reports_a_failed_listing_with_its_own_exit_code(official_test_env: None) -> None:
    facade = _FakeFacade(error=RuntimeError("get_order_results: SDK reported failure"))

    code = probe.main([], facade_factory=lambda: facade)

    assert code == probe.EXIT_LIST_FAILED
    assert facade.calls == ["login", "list_orders", "close"]
    assert facade.logout is True


def test_probe_source_calls_no_order_placement_or_cancel_method() -> None:
    tree = ast.parse(_SCRIPT.read_text())
    called = {
        node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }

    assert called.isdisjoint(_FORBIDDEN_CALLS)
    assert "list_orders" in called
