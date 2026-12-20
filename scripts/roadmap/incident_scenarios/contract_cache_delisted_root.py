"""2026-11-05: one delisted stock-future root froze the contract cache for 44 rewrites.

The cache on disk holds a root that has left the broker's listing. The refresh writes the fresh
listing 44 times, as the hourly refresh did, through the real cache writer.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import _rig

SRC = _rig.pin_tree()

from hft_platform.config import _symbols_contracts as contracts


def attempt_write(listing, path, protected_codes):
    kwargs = {}
    if "protected_codes" in inspect.signature(contracts.write_contract_cache).parameters:
        kwargs["protected_codes"] = protected_codes
    try:
        contracts.write_contract_cache(listing, str(path), **kwargs)
    except Exception as error:
        return type(error).__name__
    return ""


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    as_of_ns = int(dt.datetime.fromisoformat(inputs["as_of"]).timestamp() * 1e9)
    refusals = 0
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        path = Path(temp) / "contracts.json"
        path.write_text(
            json.dumps({"cache_version": inputs["cache_version_before"], "contracts": inputs["cached_contracts"]}),
            encoding="utf-8",
        )
        with patch("hft_platform.core.timebase.now_ns", return_value=as_of_ns):
            for _ in range(inputs["rewrite_attempts"]):
                refusals += attempt_write(inputs["fresh_listing"], path, inputs["protected_configured_codes"]) != ""
        stored = json.loads(path.read_text(encoding="utf-8"))
    codes = {row["code"] for row in stored["contracts"]}
    advanced = stored["cache_version"] > inputs["cache_version_before"]
    has_new = inputs["new_contract_code"] in codes
    chain = _rig.Chain()
    chain.mark("listing_without_delisted_root_refused", refusals > 0)
    chain.mark("cache_version_frozen", not advanced)
    chain.mark("new_contracts_never_reach_cache", not has_new)
    _rig.emit(
        SRC,
        chain,
        {"refused_rewrites": refusals, "cache_version_advanced": advanced, "new_contract_in_cache": has_new},
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
