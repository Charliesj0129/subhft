"""2026-11-09: a roll's worker-thread metadata reload poisons a loop-thread lookup.

Drives SymbolMetadata.apply_runtime_overlay on a worker thread, holds its YAML parse
open, reads the futures contract the way the event loop does, lets the reload finish,
and then sends the order the adapter would build through the real OrderGateway and the
real shioaji SDK (never logged in, so a correctly typed order fails with AuthError and a
mistyped one with the SDK's own price type error).
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import warnings
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

import yaml

from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.feed_adapter.shioaji.order_gateway import OrderGateway
from hft_platform.feed_adapter.shioaji_client import sj

JOIN_TIMEOUT_S = 10


class BrokerStub:
    """Minimal broker client: a futures contract, no login."""

    contracts_ready = True

    def __init__(self, api, security_type):
        self.api = api
        self.security_type = security_type

    def _get_contract(self, exchange, code, product_type=None, allow_synthetic=False):
        return sj.BaseContract(security_type=self.security_type, exchange="TAIFEX", code=code)

    def _record_api_latency(self, *args, **kwargs):
        return None


def reload_with_reader(meta, overlay, futures_code, stock_code):
    """Hold the worker's YAML parse open and read the way the event loop does."""
    entered, release = threading.Event(), threading.Event()
    real_load = yaml.safe_load

    def blocking_load(stream):
        entered.set()
        release.wait(JOIN_TIMEOUT_S)
        return real_load(stream)

    yaml.safe_load = blocking_load
    worker = threading.Thread(target=meta.apply_runtime_overlay, args=(overlay,))
    worker.start()
    in_window = entered.wait(JOIN_TIMEOUT_S)
    during = [meta.product_type(futures_code), meta.exchange(futures_code), meta.price_scale(stock_code)]
    release.set()
    worker.join(JOIN_TIMEOUT_S)
    yaml.safe_load = real_load
    return in_window, during


def place(gateway, order, product_type):
    try:
        gateway.place_order(product_type=product_type or None, **order)
    except Exception as error:
        return type(error).__name__, str(error)
    return "", ""


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain = _rig.Chain()
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        path = Path(temp) / "symbols.yaml"
        path.write_text((fixture_dir / "symbols.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        meta = SymbolMetadata(str(path))
        in_window, during = reload_with_reader(meta, inputs["roll_overlay"], inputs["futures_code"], inputs["stock_code"])
        chain.mark("roll_worker_reload_in_progress", in_window)
        chain.mark("loop_lookup_returned_empty_mid_reload", during[0] == "" and during[1] == "")
        settled = meta.product_type(inputs["futures_code"])
        chain.mark("empty_product_type_cached_past_reload", settled == "")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            api = sj.Shioaji(simulation=True)
        gateway = OrderGateway(BrokerStub(api, inputs["broker_security_type"]))
        error_type, message = place(gateway, inputs["order"], settled)
    rejected = "PriceType must be" in message
    chain.mark("sdk_rejected_order_price_type", rejected)
    _rig.emit(
        SRC,
        chain,
        {
            "read_during_reload": during,
            "product_type_after_reload": settled,
            "sdk_price_type_rejection": rejected,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
