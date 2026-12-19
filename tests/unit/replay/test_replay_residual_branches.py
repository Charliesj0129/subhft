"""Residual replay behaviours: tolerant fixture parsing, optional parity fields and fallbacks."""

from __future__ import annotations

import io
import json
import tarfile
from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.replay import cli_runner, intent_log, strategy_replay, wal_fixture_loader


def _archive(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for name, payload in members:
            if payload is None:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
                continue
            data = payload.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


HEADER = json.dumps({"__wal_table__": "hft.market_data"})


class TestShardRows:
    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            (["", "  ", HEADER, "", '{"seq": 1}', "", '{"seq": 2}'], [{"seq": 1}, {"seq": 2}]),
            ([HEADER, '{"seq": 1}', "{not json", '{"seq": 3}'], [{"seq": 1}, {"seq": 3}]),
            (["{not json", '{"seq": 1}'], []),
            ([json.dumps({"__wal_table__": "hft.orders"}), '{"seq": 1}'], []),
            ([], []),
        ],
    )
    def test_yields_body_rows_and_tolerates_junk(self, lines, expected):
        assert list(wal_fixture_loader._iter_shard_rows(iter(lines))) == expected


class TestLoadMarketDataEvents:
    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(wal_fixture_loader.FixtureLoadError, match="fixture not found"):
            list(wal_fixture_loader.load_market_data_events(tmp_path / "nope.tar.gz"))

    def test_skips_directories_and_non_jsonl_members_and_sorts_by_exchange_time(self, tmp_path):
        shard_a = "\n".join(
            [HEADER, json.dumps({"symbol": "TXF", "exch_ts": 30}), json.dumps({"symbol": "MXF", "exch_ts": 10})]
        )
        shard_b = "\n".join([HEADER, json.dumps({"symbol": "TXF", "exch_ts": 20})])
        path = _archive(
            tmp_path / "fixture.tar.gz",
            [
                ("wal", None),
                ("readme.txt", json.dumps({"symbol": "TXF", "exch_ts": 1})),
                ("a.jsonl", shard_a),
                ("b.jsonl", shard_b),
            ],
        )
        rows = list(wal_fixture_loader.load_market_data_events(path))
        assert [r["exch_ts"] for r in rows] == [10, 20, 30]
        only_txf = list(wal_fixture_loader.load_market_data_events(path, symbols={"TXF"}))
        assert [r["exch_ts"] for r in only_txf] == [20, 30]

    def test_member_without_a_file_object_is_skipped(self, tmp_path, monkeypatch):
        path = _archive(
            tmp_path / "fixture.tar.gz", [("a.jsonl", "\n".join([HEADER, json.dumps({"symbol": "TXF", "exch_ts": 5})]))]
        )
        monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda self, member: None)
        assert list(wal_fixture_loader.load_market_data_events(path)) == []


class TestIntentLog:
    def _intent(self, **extra):
        base = {
            "intent_id": 1,
            "strategy_id": "s",
            "symbol": "TXF",
            "intent_type": SimpleNamespace(name="NEW"),
            "side": SimpleNamespace(name="BUY"),
            "tif": SimpleNamespace(name="IOC"),
            "price": 10,
            "qty": 1,
            "timestamp_ns": 5_000,
        }
        base.update(extra)
        return SimpleNamespace(**base)

    def test_default_canonical_form_has_no_optional_fields(self):
        record = intent_log._intent_to_canonical(self._intent(session_phase="OPEN", force_flat_triggered=True))
        assert "session_phase" not in record and "force_flat_triggered" not in record
        assert record["timestamp_us"] == 5

    def test_enabled_optional_fields_are_projected_by_type(self, monkeypatch):
        monkeypatch.setattr(
            intent_log, "_OPTIONAL_PARITY_FIELDS", ("session_phase", "force_flat_triggered", "absent", "unset")
        )
        intent = self._intent(session_phase="OPEN", force_flat_triggered=1, unset=None)
        record = intent_log._intent_to_canonical(intent)
        assert record["session_phase"] == "OPEN"
        assert record["force_flat_triggered"] is True
        assert "absent" not in record and "unset" not in record

    @pytest.mark.parametrize(
        ("row", "timestamp_ns"),
        [
            ({"timestamp_us": 7}, 7_000),
            ({"timestamp_us": 7, "timestamp_ns": 7_999}, 7_999),
            ({"timestamp_ns": 3_000}, 3_000),
            ({}, 0),
        ],
    )
    def test_from_jsonl_promotes_microseconds_only_when_nanoseconds_are_absent(self, tmp_path, row, timestamp_ns):
        record = {
            "intent_id": 1,
            "strategy_id": "s",
            "symbol": "TXF",
            "intent_type": "NEW",
            "side": "BUY",
            "tif": "IOC",
            **row,
        }
        path = tmp_path / "intents.jsonl"
        path.write_text("\n" + json.dumps({**record, "unknown_future_key": 1}) + "\n\n", encoding="utf-8")
        log = intent_log.ReplayedIntentLog.from_jsonl(path)
        assert log.n_intents() == 1
        assert log.intents[0].timestamp_ns == timestamp_ns
        assert not hasattr(log.intents[0], "unknown_future_key")


class TestStrategyReplayHelpers:
    @pytest.mark.parametrize(
        ("prices", "vols", "expected"),
        [
            ([], [1], []),
            (None, None, []),
            ([100, 99], [], []),
            ([100, 99, 98], [5, 6], [[100, 5], [99, 6]]),
            ([100.0], [3.0], [[100, 3]]),
        ],
    )
    def test_zip_book(self, prices, vols, expected):
        book = strategy_replay._zip_book(prices, vols)
        assert book.dtype == np.int64
        assert book.shape == (len(expected), 2)
        assert book.tolist() == expected

    def test_book_stats_needs_both_sides(self):
        bids = np.array([[100, 4]], dtype=np.int64)
        empty = np.empty((0, 2), dtype=np.int64)
        assert strategy_replay._book_stats(bids, empty) is None
        assert strategy_replay._book_stats(empty, bids) is None
        stats = strategy_replay._book_stats(bids, np.array([[102, 2], [103, 2]], dtype=np.int64))
        assert (stats.best_bid, stats.best_ask, stats.bid_depth, stats.ask_depth) == (100, 102, 4, 4)
        assert stats.mid_price == 101.0 and stats.spread == 2.0 and stats.imbalance == 0.0


class StrictStrategy:
    def __init__(self, strategy_id):
        self.strategy_id = strategy_id


class RngStrategy:
    def __init__(self, strategy_id, rng):
        self.strategy_id = strategy_id
        self.rng = rng


class TestCliRunnerFallbacks:
    def _settings(self, class_name):
        return {"strategy": {"module": __name__, "class": class_name, "id": "sid"}}

    def test_factory_passes_rng_when_accepted(self):
        factory = cli_runner._build_strategy_factory(self._settings("RngStrategy"))
        strategy = factory(rng="rng-token")
        assert (strategy.strategy_id, strategy.rng) == ("sid", "rng-token")

    def test_factory_falls_back_when_the_strategy_has_no_rng_keyword(self):
        factory = cli_runner._build_strategy_factory(self._settings("StrictStrategy"))
        strategy = factory(rng="rng-token")
        assert isinstance(strategy, StrictStrategy) and strategy.strategy_id == "sid"

    @pytest.mark.parametrize(
        "settings",
        [
            {},
            {"strategy": {"module": "x"}},
            {"strategy": {"module": "no_such_module_zz", "class": "C"}},
            {"strategy": {"module": __name__, "class": "NoSuchClass"}},
        ],
    )
    def test_unbuildable_strategies_give_no_factory(self, settings):
        assert cli_runner._build_strategy_factory(settings) is None

    def test_client_or_none_returns_the_default_client(self, monkeypatch):
        sentinel = object()
        monkeypatch.setattr("hft_platform.replay.eligibility._default_ck_client", lambda: sentinel)
        assert cli_runner._client_or_none() is sentinel

    def test_client_or_none_swallows_connection_errors(self, monkeypatch):
        def boom():
            raise ConnectionError("clickhouse down")

        monkeypatch.setattr("hft_platform.replay.eligibility._default_ck_client", boom)
        assert cli_runner._client_or_none() is None
