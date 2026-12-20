"""A retried contract refresh must not repeat work that an earlier pass already did."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.feed_adapter.shioaji._infra import reset_login_slot_for_tests
from hft_platform.feed_adapter.shioaji.contracts_runtime import ContractsRuntime


@pytest.fixture(autouse=True)
def _clean_login_slot():
    reset_login_slot_for_tests()
    yield
    reset_login_slot_for_tests()


def _client(tmp_path: Path, *, cached_codes: list[str], sdk_codes: list[str], subscribed: set[str]) -> MagicMock:
    cache_path = tmp_path / "contracts.json"
    cache_path.write_text(
        json.dumps(
            {
                "cache_version": 1,
                "contracts": [{"code": code, "exchange": "TSE", "type": "stock"} for code in cached_codes],
            }
        ),
        encoding="utf-8",
    )
    client = MagicMock()
    client.api = MagicMock()
    client.api.Contracts.Stocks.TSE = [SimpleNamespace(code=c, symbol=c, name=c) for c in sdk_codes]
    client.api.Contracts.Stocks.OTC = []
    client.api.Contracts.Futures.keys.return_value = []
    client.api.Contracts.Options.keys.return_value = []
    client.conn_id = "c1"
    client._contract_cache_path = str(cache_path)
    client._contract_refresh_status_path = str(tmp_path / "status.json")
    client._contract_refresh_lock = threading.Lock()
    client._contract_refresh_version = 0
    client._contract_refresh_last_diff = {}
    client._contract_refresh_last_status = {}
    client._contract_refresh_resubscribe_policy = "diff"
    client._contract_refresh_s = 3600.0
    client._contract_refresh_running = True
    client._contract_refresh_thread = None
    client._contract_fetch_stagger_gap_s = 0.0
    client._contract_fetch_stagger_timeout_s = 5.0
    client.config_path = str(tmp_path / "symbols.yaml")
    client.metrics = MagicMock()
    client.logged_in = True
    client.symbols = []
    client.subscribed_codes = subscribed
    return client


def test_a_retry_after_a_failed_cache_write_does_not_resubscribe_the_same_diff_again(tmp_path: Path):
    client = _client(tmp_path, cached_codes=["2330", "2317"], sdk_codes=["2330"], subscribed={"2317"})
    runtime = ContractsRuntime(client)

    runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_last_diff["relevant_count"] == 1
    assert client._resubscribe_all.call_count == 1

    with patch("hft_platform.config.symbols.write_contract_cache", side_effect=OSError("disk full")):
        runtime.refresh_contracts_and_symbols()
        runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_last_status["result"] == "error"
    assert client._resubscribe_all.call_count == 1


def test_a_new_diff_is_applied_even_when_an_older_one_was_applied_before(tmp_path: Path):
    client = _client(tmp_path, cached_codes=["2330", "2317", "2454"], sdk_codes=["2330", "2454"], subscribed={"2317"})
    runtime = ContractsRuntime(client)
    runtime.refresh_contracts_and_symbols()
    assert client._resubscribe_all.call_count == 1

    client.api.Contracts.Stocks.TSE = [SimpleNamespace(code="2330", symbol="2330", name="2330")]
    client.subscribed_codes = {"2454"}
    runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_version == 2
    assert client._resubscribe_all.call_count == 2


def test_a_resubscribe_that_raised_leaves_the_diff_to_be_applied_by_the_next_pass(tmp_path: Path):
    client = _client(tmp_path, cached_codes=["2330", "2317"], sdk_codes=["2330"], subscribed={"2317"})
    client._resubscribe_all.side_effect = [RuntimeError("broker busy"), None]
    runtime = ContractsRuntime(client)

    runtime.refresh_contracts_and_symbols()
    with patch("hft_platform.config.symbols.write_contract_cache", side_effect=OSError("disk full")):
        runtime.refresh_contracts_and_symbols()
        runtime.refresh_contracts_and_symbols()

    assert client._resubscribe_all.call_count == 2


def test_the_all_policy_still_resubscribes_on_every_pass(tmp_path: Path):
    client = _client(tmp_path, cached_codes=["2330"], sdk_codes=["2330"], subscribed=set())
    client._contract_refresh_resubscribe_policy = "all"
    runtime = ContractsRuntime(client)

    runtime.refresh_contracts_and_symbols()
    runtime.refresh_contracts_and_symbols()

    assert client._resubscribe_all.call_count == 2
