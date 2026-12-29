"""2026-05-23: the hourly contract refresh rewrote a quote-pool shard as the full universe.

In pool mode the facade's config_path is that connection's per-connection shard. The refresh runs the real
ContractsRuntime.refresh_contracts_and_symbols with the real symbol builder and YAML writer, against a broker
listing stub, and the shard file is the one the scenario observes.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import _rig

SRC = _rig.pin_tree()

import yaml

from hft_platform.feed_adapter.shioaji.contracts_runtime import ContractsRuntime


def stock_contract(code):
    """A broker stock listing row as the SDK exposes it."""
    return SimpleNamespace(code=code, symbol=code, name=code, category=code)


def make_client(api, shard_path, cache_path):
    """Stand-in for the broker-facing client; the refresh logic under test is the real ContractsRuntime."""
    client = SimpleNamespace(
        api=api,
        config_path=str(shard_path),
        _contract_cache_path=str(cache_path),
        _contract_refresh_lock=threading.Lock(),
        _contract_refresh_version=0,
        _contract_refresh_last_diff={},
        _contract_refresh_resubscribe_policy="none",
        metrics=None,
        logged_in=False,
        subscribed_codes=set(),
    )
    client._ensure_contracts = lambda: None
    client._load_config = lambda: None
    return client


def shard_codes(path):
    return [str(row["code"]) for row in yaml.safe_load(path.read_text(encoding="utf-8"))["symbols"]]


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain = _rig.Chain()
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        config_dir = Path(temp) / "config"
        config_dir.mkdir()
        (config_dir / "symbols.list").write_text("\n".join(inputs["list_lines"]) + "\n", encoding="utf-8")
        shard_dir = Path(temp) / "hft_quote_pool_0"
        shard_dir.mkdir()
        shard = shard_dir / "symbols_group_0.yaml"
        shard.write_text(
            yaml.safe_dump(
                {"symbols": [{"code": c, "exchange": "TSE"} for c in inputs["pool_partition_codes"]]},
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        partition_before = shard_codes(shard)
        text_before = shard.read_text(encoding="utf-8")
        api = SimpleNamespace(
            Contracts=SimpleNamespace(
                Stocks=SimpleNamespace(TSE=[stock_contract(c) for c in inputs["universe_stock_codes"]], OTC=[]),
                Futures={},
                Options={},
            )
        )
        client = make_client(api, shard, config_dir / "contracts.json")
        ContractsRuntime(client).refresh_contracts_and_symbols()
        refresh_wrote_cache = (config_dir / "contracts.json").is_file()
        codes_after = shard_codes(shard)
        text_after = shard.read_text(encoding="utf-8")
    universe = set(inputs["universe_stock_codes"])
    rewritten = text_after != text_before
    promoted = set(codes_after) == universe
    corrupted = sorted(codes_after) != sorted(partition_before)
    chain.mark("pool_shard_rewritten_by_refresh", rewritten)
    chain.mark("shard_promoted_to_full_universe", promoted)
    chain.mark("pool_partition_corrupted", corrupted)
    _rig.emit(
        SRC,
        chain,
        {
            "shard_symbol_count": len(codes_after),
            "shard_is_full_universe": promoted,
            "refresh_wrote_contract_cache": refresh_wrote_cache,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
