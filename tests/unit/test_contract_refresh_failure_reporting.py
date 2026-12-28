"""The hourly contract refresh must report a failed fetch as a failure.

Production ran for a long time with every hourly refresh on all four pooled
facades failing, while logging "Contract data refreshed from broker" and
incrementing ``contract_refresh_total{result="ok"}`` each time. Three bugs
stacked up:

* ``_ensure_contracts`` called ``api.fetch_contracts`` directly, bypassing the
  ``InflightGuard``, so the four facades entered the SDK's Rust ``_core``
  together and it aborted them with "exclusive access lost";
* it swallowed the exception and returned ``contracts_ready``, which is
  ``hasattr(api, "Contracts")`` — always True once logged in;
* the caller ignored the return value and accepted the ``Fetched`` status the
  *login-time* fetch had left behind.

These tests pin each half of the repair: the fetch reports its own failure, and
the refresh routine stops claiming success on top of it.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import structlog.testing
import yaml

from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji._infra import reset_login_slot_for_tests
from hft_platform.feed_adapter.shioaji.contracts_runtime import ContractsRuntime
from tests.metrics_registry import reset_metrics


@pytest.fixture(autouse=True)
def _clean_login_slot():
    reset_login_slot_for_tests()
    yield
    reset_login_slot_for_tests()


# --------------------------------------------------------------------------- #
# _ensure_contracts                                                            #
# --------------------------------------------------------------------------- #


def _client(tmp_path: Path):
    from hft_platform.feed_adapter.shioaji_client import ShioajiClient

    cfg = tmp_path / "symbols.yaml"
    cfg.write_text(yaml.dump({"symbols": [{"code": "2330", "exchange": "TSE"}]}))
    c = ShioajiClient(config_path=str(cfg))
    c.metrics = MagicMock()
    return c


def test_ensure_contracts_returns_false_when_sdk_call_fails(tmp_path: Path):
    """A raising fetch is a failure even though api.Contracts still exists."""
    c = _client(tmp_path)
    api = MagicMock()
    api.Contracts = MagicMock()  # login-time contracts are still attached
    api.fetch_contracts = MagicMock(side_effect=RuntimeError("exclusive access lost"))
    c.api = api

    assert c.contracts_ready is True  # the old return value — always True
    assert c._ensure_contracts() is False


def test_ensure_contracts_records_error_latency_when_sdk_call_fails(tmp_path: Path):
    c = _client(tmp_path)
    api = MagicMock()
    api.Contracts = MagicMock()
    api.fetch_contracts = MagicMock(side_effect=RuntimeError("exclusive access lost"))
    c.api = api
    c._record_api_latency = MagicMock()

    c._ensure_contracts()

    assert c._record_api_latency.call_args[0][0] == "fetch_contracts"
    assert c._record_api_latency.call_args[1]["ok"] is False


def test_ensure_contracts_is_refused_while_a_previous_worker_is_abandoned(tmp_path: Path):
    """The fetch must go through the InflightGuard like every other SDK call.

    Calling ``api.fetch_contracts`` directly is what let four facades enter the
    non-reentrant SDK object at once.
    """
    c = _client(tmp_path)
    api = MagicMock()
    api.Contracts = MagicMock()
    api.fetch_contracts = MagicMock()
    c.api = api
    c._sdk_busy_grace_s = 0.0
    # A previous call timed out and its worker is still inside the SDK.
    c._sdk_inflight.record_abandoned("login", threading.Event())

    assert c._ensure_contracts() is False
    api.fetch_contracts.assert_not_called()


def test_ensure_contracts_returns_true_on_a_clean_fetch(tmp_path: Path):
    c = _client(tmp_path)
    api = MagicMock()
    api.Contracts = MagicMock()
    api.fetch_contracts = MagicMock()
    c.api = api

    assert c._ensure_contracts() is True
    api.fetch_contracts.assert_called_once_with(contract_download=True)


# --------------------------------------------------------------------------- #
# refresh_contracts_and_symbols                                                #
# --------------------------------------------------------------------------- #


def _refresh_client(tmp_path: Path, *, cached_contracts: list[dict] | None = None):
    """A minimal client wired for refresh_contracts_and_symbols()."""
    cache_path = tmp_path / "contracts.json"
    cache_path.write_text(
        json.dumps({"cache_version": 1, "contracts": cached_contracts or [{"code": "2330"}]}),
        encoding="utf-8",
    )

    client = MagicMock()
    client.api = MagicMock()
    client._contract_cache_path = str(cache_path)
    client._contract_refresh_status_path = str(tmp_path / "status.json")
    client._contract_refresh_lock = threading.Lock()
    client._contract_refresh_version = 0
    client._contract_refresh_last_diff = {}
    client._contract_refresh_resubscribe_policy = "none"
    client._contract_refresh_s = 3600.0
    client._contract_refresh_running = True
    client._contract_refresh_thread = None
    client._contract_fetch_stagger_gap_s = 0.0
    client._contract_fetch_stagger_timeout_s = 5.0
    client.config_path = str(tmp_path / "symbols.yaml")
    client.metrics = MagicMock()
    client.logged_in = False
    client.symbols = []
    client.subscribed_codes = set()
    return client


def test_contract_refresh_no_longer_calls_the_doomed_fetch(tmp_path: Path):
    """``fetch_contracts`` cannot succeed on a subscribed facade, so don't call it.

    shioaji 1.5.6's Rust ``_core`` needs sole ownership of the inner client and
    the facade's live subscriptions hold references for the whole session.
    Measured on THESHOW: 96 attempts, 96 failures, zero successes in 24 h. The
    refresh now re-reads what login already loaded instead.
    """
    client = _refresh_client(tmp_path)
    runtime = ContractsRuntime(client)

    with structlog.testing.capture_logs() as logs:
        runtime.refresh_contracts_and_symbols()

    client._ensure_contracts.assert_not_called()
    events = [entry.get("event") for entry in logs]
    assert "contract_refresh_fetch_failed" not in events
    assert "contract_refresh_reading_sdk_contracts" in events


def test_contract_refresh_names_the_sdk_status_it_read(tmp_path: Path):
    """The log must say which load it is re-serialising, not imply a fetch."""
    client = _refresh_client(tmp_path)
    client.api.Contracts.status = "FetchStatus.Fetched"

    with structlog.testing.capture_logs() as logs:
        ContractsRuntime(client).refresh_contracts_and_symbols()

    read = [entry for entry in logs if entry.get("event") == "contract_refresh_reading_sdk_contracts"]
    assert read
    assert read[0]["status"] == "FetchStatus.Fetched"


def test_contract_refresh_releases_its_lock_after_a_rebuild(tmp_path: Path):
    """A path that leaks the lock would wedge every later refresh."""
    client = _refresh_client(tmp_path)
    runtime = ContractsRuntime(client)

    runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False


def test_contract_refresh_releases_its_lock_when_integrity_check_fails(tmp_path: Path):
    """The derivative-integrity bail-out is the one early return left."""
    client = _refresh_client(
        tmp_path,
        cached_contracts=[{"code": "TXFH6", "exchange": "TAIFEX", "type": "future"}],
    )
    client.api.Contracts.Stocks.TSE = []
    client.api.Contracts.Stocks.OTC = []
    client.api.Contracts.Futures.keys.return_value = []
    client.api.Contracts.Options.keys.return_value = []

    with structlog.testing.capture_logs() as logs:
        ContractsRuntime(client).refresh_contracts_and_symbols()

    events = [entry.get("event") for entry in logs]
    assert "contract_refresh_integrity_failed" in events
    assert client._contract_refresh_lock.locked() is False


def test_contract_refresh_takes_the_shared_slot_around_the_sdk_read(tmp_path: Path):
    """Four facades walking the SDK's contract store at once is still contention.

    The read is not a fetch, but it is the same process-wide SDK entry that made
    concurrent fetches abort, so it stays serialised on the login slot.
    """
    client = _refresh_client(tmp_path, cached_contracts=[{"code": "2330", "exchange": "TSE", "type": "stock"}])
    calls: list[str] = []
    client.api.Contracts.Stocks.TSE = [SimpleNamespace(code="2330", symbol="2330", name="TSMC")]
    client.api.Contracts.Stocks.OTC = []
    client.api.Contracts.Futures.keys.return_value = []
    client.api.Contracts.Options.keys.return_value = []

    with (
        patch(
            "hft_platform.feed_adapter.shioaji.contracts_runtime.acquire_login_slot",
            side_effect=lambda **kw: calls.append("acquire") or True,
        ),
        patch(
            "hft_platform.feed_adapter.shioaji.contracts_runtime.release_login_slot",
            side_effect=lambda: calls.append("release"),
        ),
        patch(
            "hft_platform.feed_adapter.shioaji.contracts_runtime.iter_contract_category",
            side_effect=lambda _cat: (calls.append("read"), [])[1],
        ),
    ):
        ContractsRuntime(client).refresh_contracts_and_symbols()

    assert calls[0] == "acquire"
    assert calls[-1] == "release"
    assert "read" in calls


def test_contract_refresh_does_not_release_a_slot_it_never_held(tmp_path: Path):
    """acquire_login_slot returning False means "proceed unserialised"."""
    client = _refresh_client(tmp_path)
    released: list[str] = []

    with (
        patch(
            "hft_platform.feed_adapter.shioaji.contracts_runtime.acquire_login_slot",
            return_value=False,
        ),
        patch(
            "hft_platform.feed_adapter.shioaji.contracts_runtime.release_login_slot",
            side_effect=lambda: released.append("release"),
        ),
    ):
        ContractsRuntime(client).refresh_contracts_and_symbols()

    assert released == []


def test_contract_cache_gauge_is_not_advanced_by_a_refresh_that_never_reached_the_broker(tmp_path: Path):
    """``contract_cache_last_success_ts`` must keep meaning "loaded from broker".

    The refresh now rebuilds the cache from the SDK's in-memory contracts, which
    is not new information. Stamping the gauge here would let
    ``ContractsStaleVsBrokerAnnouncement`` clear itself within an hour of any
    announcement without anything having been re-read. Only login stamps it.
    """
    client = _refresh_client(tmp_path, cached_contracts=[{"code": "2330", "exchange": "TSE", "type": "stock"}])
    client.api.Contracts.Stocks.TSE = [SimpleNamespace(code="2330", symbol="2330", name="TSMC")]
    client.api.Contracts.Stocks.OTC = []
    client.api.Contracts.Futures.keys.return_value = []
    client.api.Contracts.Options.keys.return_value = []

    with patch("hft_platform.config.symbols.write_contract_cache"):
        with patch("hft_platform.config.symbols.build_symbols") as build:
            build.return_value = MagicMock(symbols=[], errors=[])
            ContractsRuntime(client).refresh_contracts_and_symbols()

    results = [call.kwargs.get("result") for call in client.metrics.contract_refresh_total.labels.call_args_list]
    assert "ok" in results, "the rebuild itself still succeeds"
    assert client.metrics.contract_cache_last_success_ts.set.call_count == 0


class _FuturesInfo179:
    """1.7.9 ``FuturesInfo`` leaf: ``root`` and a ``date``, no ``category``/``symbol``."""

    __slots__ = ("code", "name", "root", "delivery_date")

    def __init__(self, code: str, delivery: object) -> None:
        self.code = code
        self.name = code
        self.root = "TMF"
        self.delivery_date = delivery


def _refresh_client_179(tmp_path: Path, futures: list[object]):
    client = _refresh_client(tmp_path, cached_contracts=[{"code": "2330", "exchange": "TSE", "type": "stock"}])
    client.api.Contracts.Stocks.TSE = [SimpleNamespace(code="2330", symbol="2330", name="TSMC", category="24")]
    client.api.Contracts.Stocks.OTC = []
    client.api.Contracts.Futures = futures
    client.api.Contracts.Options = []
    return client


def test_contract_refresh_writes_the_cache_from_179_rows_with_dates_and_roots(tmp_path: Path):
    """THESHOW 10/28-11/01: 332 rebuilds died on a ``date`` and the cache never moved."""
    import datetime as dt

    client = _refresh_client_179(tmp_path, [_FuturesInfo179("TMFK6", dt.date(2026, 11, 18))])

    with structlog.testing.capture_logs() as logs:
        ContractsRuntime(client).refresh_contracts_and_symbols()

    events = [entry.get("event") for entry in logs]
    assert "Symbol rebuild failed, keeping existing symbols" not in events
    rows = json.loads(Path(client._contract_cache_path).read_text(encoding="utf-8"))["contracts"]
    tmf = next(r for r in rows if r["code"] == "TMFK6")
    assert tmf["root"] == "TMF"
    assert tmf["delivery_date"] == "2026/11/18"
    results = [call.kwargs.get("result") for call in client.metrics.contract_refresh_total.labels.call_args_list]
    assert results == ["ok"]


def test_contract_refresh_reports_error_when_the_rebuild_raises(tmp_path: Path):
    """A rebuild that never wrote the cache must not count as ``result="ok"``."""
    client = _refresh_client_179(tmp_path, [_FuturesInfo179("TMFK6", object())])
    before = Path(client._contract_cache_path).read_text(encoding="utf-8")

    ContractsRuntime(client).refresh_contracts_and_symbols()

    results = [call.kwargs.get("result") for call in client.metrics.contract_refresh_total.labels.call_args_list]
    assert results == ["error"]
    status = json.loads(Path(client._contract_refresh_status_path).read_text(encoding="utf-8"))
    assert status["result"] == "error"
    assert "not JSON serializable" in status["error"]
    assert Path(client._contract_cache_path).read_text(encoding="utf-8") == before
    assert client._contract_refresh_lock.locked() is False


def test_registry_creates_the_alerted_contract_refresh_results_at_zero() -> None:
    from hft_platform.observability.metrics import MetricsRegistry

    reset_metrics()
    try:
        counter = MetricsRegistry.get().contract_refresh_total
        samples = {
            s.labels["result"]: s.value
            for metric in counter.collect()
            for s in metric.samples
            if s.name.endswith("_total")
        }
    finally:
        reset_metrics()

    assert {r: samples.get(r) for r in ("ok", "error")} == {"ok": 0.0, "error": 0.0}


def test_registry_creates_every_contract_refresh_failure_trigger_at_zero() -> None:
    from hft_platform.observability.metrics import MetricsRegistry

    reset_metrics()
    try:
        counter = MetricsRegistry.get().contract_refresh_failures_total
        samples = {
            s.labels["trigger"]: s.value
            for metric in counter.collect()
            for s in metric.samples
            if s.name.endswith("_total")
        }
    finally:
        reset_metrics()

    assert samples == {"startup": 0.0, "scheduled": 0.0, "retry": 0.0}


def test_registry_labels_the_consecutive_failure_gauge_by_facade() -> None:
    from hft_platform.observability.metrics import MetricsRegistry

    reset_metrics()
    try:
        gauge = MetricsRegistry.get().contract_refresh_consecutive_failures
        gauge.labels(conn_id="0").set(2)
        gauge.labels(conn_id="1").set(0)
        samples = {s.labels["conn_id"]: s.value for metric in gauge.collect() for s in metric.samples}
        names = {s.name for metric in gauge.collect() for s in metric.samples}
    finally:
        reset_metrics()

    assert samples == {"0": 2.0, "1": 0.0}
    assert names == {"contract_refresh_consecutive_failures"}


@pytest.mark.parametrize(
    ("error", "reconnects"),
    [("code: NotReady, sub_code: SubCode(SessionNotEstablished)", 1), ("unexpected field", 0)],
)
def test_contract_refresh_reconnects_when_the_session_is_down(tmp_path: Path, error: str, reconnects: int):
    """THESHOW 2026-12-27: a 2 min network loss left refreshes reporting "no contracts" until a restart."""
    client = _refresh_client(tmp_path, cached_contracts=[{"code": "TXFH6", "exchange": "TAIFEX", "type": "future"}])
    client.api.Contracts.Stocks.TSE = []
    client.api.Contracts.Stocks.OTC = []
    client.reconnect = MagicMock(return_value=True)

    with patch(
        "hft_platform.feed_adapter.shioaji.contracts_runtime.iter_contract_category",
        side_effect=RuntimeError(error),
    ):
        ContractsRuntime(client).refresh_contracts_and_symbols()

    assert client.reconnect.call_count == reconnects


def test_refresh_status_writers_do_not_share_a_temporary_file(tmp_path: Path):
    client = _refresh_client(tmp_path)
    client._contract_refresh_status_path = str(tmp_path / "status.json")
    runtime = ContractsRuntime(client)
    seen: list[str] = []
    real_replace = Path.replace

    def _replace(source: Path, target: Path) -> Path:
        seen.append(source.name)
        return real_replace(source, target)

    with patch.object(Path, "replace", _replace):
        runtime.write_refresh_status(result="ok")
        worker = threading.Thread(target=runtime.write_refresh_status, kwargs={"result": "ok"})
        worker.start()
        worker.join()

    assert len(set(seen)) == 2


def test_contract_refresh_leaves_a_session_that_still_delivers_quotes(tmp_path: Path):
    client = _refresh_client(tmp_path, cached_contracts=[{"code": "TXFH6", "exchange": "TAIFEX", "type": "future"}])
    client.api.Contracts.Stocks.TSE = []
    client.api.Contracts.Stocks.OTC = []
    client.reconnect = MagicMock(return_value=True)
    client._last_quote_data_ts = timebase.now_s()

    with patch(
        "hft_platform.feed_adapter.shioaji.contracts_runtime.iter_contract_category",
        side_effect=RuntimeError("SubCode(SessionNotEstablished)"),
    ):
        ContractsRuntime(client).refresh_contracts_and_symbols()

    client.reconnect.assert_not_called()
