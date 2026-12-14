"""Precision and checkpoint compatibility for execution fill identities."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key


@pytest.mark.parametrize("fill_id", ["deal", ""])
@pytest.mark.parametrize("as_text", [False, True])
def test_fill_identity_preserves_adjacent_integer_nanosecond_timestamps(fill_id, as_text):
    normalizer = ExecutionNormalizer()
    data = {
        "ordno": "synthetic-order",
        "code": "TEST",
        "action": "Buy",
        "price": 100,
        "quantity": 1,
        "account_id": "synthetic-account",
        "custom_field": "synthetic-strategy",
        "seqno": fill_id,
        "ts": 1_700_000_000_000_000_001,
    }
    ts = data["ts"]
    if as_text:
        data["ts"] = str(ts)
    first = normalizer.normalize_fill(RawExecEvent("deal", data, 1))
    second_ts = str(ts + 1) if as_text else ts + 1
    second = normalizer.normalize_fill(RawExecEvent("deal", {**data, "ts": second_ts}, 2))
    assert first is not None and second is not None
    assert first.match_ts_ns == ts
    assert second.match_ts_ns == ts + 1
    assert fill_dedup_key(first) != fill_dedup_key(second)


@pytest.mark.parametrize("version", ["v2", "v3"])
@pytest.mark.parametrize("fill_id", ["deal", ""])
def test_fill_identity_classifies_previously_rounded_checkpoint(fill_id, version, tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    data = {
        "ordno": "synthetic-order",
        "code": "TEST",
        "action": "Buy",
        "price": 100,
        "quantity": 1,
        "account_id": "synthetic-account",
        "custom_field": "synthetic-strategy",
        "seqno": fill_id,
        "ts": 1_700_000_000_000_000_001,
    }
    fill = ExecutionNormalizer().normalize_fill(RawExecEvent("deal", data, 1))
    assert fill is not None
    rounded = int(float(data["ts"]))
    old_id = fill_id or f"synth_{fill.symbol}|{fill.order_id}|{fill.side.name}|{fill.price}|{fill.qty}|{rounded}"
    account = f"{len(fill.account_id)}:{fill.account_id}|" if version == "v3" else ""
    old_key = f"{version}|{account}{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}|{rounded}|{old_id}"
    (tmp_path / "dedup").write_text(json.dumps(old_key) + "\n")
    router = ExecutionRouter(
        MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), default_account_id_provider=lambda: fill.account_id
    )
    assert fill_dedup_key(fill).startswith("v4|")
    assert router._is_legacy_fill_duplicate(fill) is True
    if version == "v3":
        assert not router._is_legacy_fill_duplicate(replace(fill, account_id="other-synthetic-account"))


def test_fill_identity_skips_rounded_legacy_synthetic_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    timestamp = 1_700_000_000_000_000_001
    data = {
        "ordno": "synthetic-order",
        "code": "TEST",
        "action": "Buy",
        "price": 100,
        "quantity": 1,
        "account_id": "synthetic-account",
        "custom_field": "synthetic-strategy",
        "ts": timestamp,
    }
    fill = ExecutionNormalizer().normalize_fill(RawExecEvent("deal", data, 1))
    assert fill is not None
    old_id = f"synth_{fill.symbol}|{fill.order_id}|{fill.side.name}|{fill.price}|{fill.qty}|{int(float(timestamp))}"
    (tmp_path / "dedup").write_text(json.dumps(old_id) + "\n")
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    assert router._is_legacy_fill_duplicate(fill)


def test_fill_identity_accepts_adjacent_new_v4_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    data = {
        "ordno": "synthetic-order",
        "code": "TEST",
        "action": "Buy",
        "price": 100,
        "quantity": 1,
        "account_id": "synthetic-account",
        "custom_field": "synthetic-strategy",
        "seqno": "deal",
        "ts": 1_700_000_000_000_000_001,
    }
    first = router.normalizer.normalize_fill(RawExecEvent("deal", data, 1))
    second = router.normalizer.normalize_fill(RawExecEvent("deal", {**data, "ts": data["ts"] + 1}, 2))
    assert first is not None and second is not None
    router._seen_fill_ids[fill_dedup_key(first)] = None
    assert fill_dedup_key(second) not in router._seen_fill_ids
    assert not router._is_legacy_fill_duplicate(second)
