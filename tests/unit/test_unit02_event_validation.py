import pytest

from hft_platform.feed_adapter.normalizer import MarketDataNormalizer


@pytest.fixture
def normalizer(tmp_path):
    config = tmp_path / "symbols.yaml"
    config.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    return MarketDataNormalizer(str(config))


@pytest.mark.parametrize("field", ["volume", "total_volume"])
@pytest.mark.parametrize("value", [-1, -0.5, 1.5])
def test_tick_rejects_invalid_quantity(normalizer, field, value):
    payload = {"code": "2330", "close": 100, "volume": 1, field: value}
    assert normalizer.normalize_tick(payload) is None


@pytest.mark.parametrize("value", [-1, -0.5, 1.5])
def test_bidask_rejects_invalid_quantity(normalizer, value):
    payload = {"code": "2330", "bid_price": [100], "bid_volume": [value]}
    assert normalizer.normalize_bidask(payload) is None


def test_bidask_rejects_price_rounding_to_zero(normalizer):
    payload = {"code": "2330", "bid_price": [0.000001], "bid_volume": [1]}
    assert normalizer.normalize_bidask(payload) is None


@pytest.mark.parametrize(
    "field,value", [("buy_price", -1), ("buy_price", 0.000001), ("buy_volume", -1), ("buy_volume", 1.5)]
)
def test_snapshot_rejects_invalid_level(normalizer, field, value):
    payload = {"code": "2330", "buy_price": 100, "buy_volume": 1, field: value}
    assert normalizer.normalize_snapshot(payload) is None


@pytest.mark.parametrize("value", [-1, -0.5, 1.5])
@pytest.mark.parametrize("kind", ["tick", "bidask"])
def test_packed_ingest_rejects_invalid_quantity(value, kind):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    if kind == "tick":
        accepted = packer.push_tick("2330", 1_700_000_000_000_000_000, 100, value)
    else:
        accepted = packer.push_bidask("2330", 1_700_000_000_000_000_000, [100], [value], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


def test_packed_ingest_rejects_price_rounding_to_zero():
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    assert not packer.push_bidask("2330", 1_700_000_000_000_000_000, [0.000001], [1], [], [])
    assert ring.head() == 0


@pytest.mark.parametrize("prices,quantities", [([100, 99], [1]), ([100], [1, 2])])
@pytest.mark.parametrize("side", ["bid", "ask"])
def test_bidask_rejects_unpaired_price_and_quantity(normalizer, side, prices, quantities):
    payload = {"code": "2330", f"{side}_price": prices, f"{side}_volume": quantities}
    assert normalizer.normalize_bidask(payload) is None


@pytest.mark.parametrize("prices,quantities", [([100, 99], [1]), ([100], [1, 2])])
@pytest.mark.parametrize("side", ["bid", "ask"])
def test_packed_ingest_rejects_unpaired_price_and_quantity(side, prices, quantities):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    bid = (prices, quantities) if side == "bid" else ([], [])
    ask = (prices, quantities) if side == "ask" else ([], [])
    assert not packer.push_bidask("2330", 1_700_000_000_000_000_000, *bid, *ask)
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


@pytest.mark.parametrize("side", ["bid", "ask"])
@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
def test_bidask_rejects_nonfinite_price(normalizer, side, price):
    payload = {"code": "2330", f"{side}_price": [price], f"{side}_volume": [1]}
    assert normalizer.normalize_bidask(payload) is None


@pytest.mark.parametrize("side", ["bid", "ask"])
@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
def test_packed_ingest_rejects_nonfinite_price(side, price):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    bid = ([price], [1]) if side == "bid" else ([], [])
    ask = ([price], [1]) if side == "ask" else ([], [])
    assert not packer.push_bidask("2330", 1_700_000_000_000_000_000, *bid, *ask)
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


@pytest.mark.parametrize("side", ["bid", "ask"])
def test_bidask_rejects_more_than_five_priced_levels(normalizer, side):
    payload = {"code": "2330", f"{side}_price": [100] * 6, f"{side}_volume": [1] * 6}
    assert normalizer.normalize_bidask(payload) is None


def test_bidask_accepts_zero_padding_after_five_priced_levels(normalizer):
    payload = {"code": "2330", "bid_price": [100] * 5 + [0], "bid_volume": [1] * 6}
    event = normalizer.normalize_bidask(payload)
    assert event is not None
    assert len(event.bids) == 5


@pytest.mark.parametrize("field", ["volume", "total_volume"])
def test_tick_rejects_quantity_above_int64(normalizer, field):
    payload = {"code": "2330", "close": 100, "volume": 1, field: 1 << 63}
    assert normalizer.normalize_tick(payload) is None


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
def test_normalizer_accepts_max_int64_quantity(normalizer, kind):
    quantity = (1 << 63) - 1
    if kind == "tick":
        event = normalizer.normalize_tick({"code": "2330", "close": 100, "volume": quantity})
        assert event is not None and event.volume == quantity
    elif kind == "bidask":
        event = normalizer.normalize_bidask({"code": "2330", "bid_price": [100], "bid_volume": [quantity]})
        assert event is not None and event.bids[0][1] == quantity
    else:
        event = normalizer.normalize_snapshot({"code": "2330", "buy_price": 100, "buy_volume": quantity})
        assert event is not None and event.bids[0][1] == quantity


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
@pytest.mark.parametrize("field", ["price", "quantity"])
def test_normalizer_rejects_value_above_int64(normalizer, kind, field):
    price = 10**16 if field == "price" else 100
    quantity = 1 << 63 if field == "quantity" else 1
    if kind == "tick":
        event = normalizer.normalize_tick({"code": "2330", "close": price, "volume": quantity})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({"code": "2330", "bid_price": [price], "bid_volume": [quantity]})
    else:
        event = normalizer.normalize_snapshot({"code": "2330", "buy_price": price, "buy_volume": quantity})
    assert event is None


@pytest.mark.parametrize("kind", ["tick", "bidask"])
@pytest.mark.parametrize("field", ["price", "quantity"])
def test_packed_ingest_rejects_value_above_int64(kind, field):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    price = 10**16 if field == "price" else 100
    quantity = 1 << 63 if field == "quantity" else 1
    if kind == "tick":
        accepted = packer.push_tick("2330", 1_700_000_000_000_000_000, price, quantity)
    else:
        accepted = packer.push_bidask("2330", 1_700_000_000_000_000_000, [price], [quantity], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
def test_normalizer_rejects_negative_source_timestamp(normalizer, kind):
    if kind == "tick":
        event = normalizer.normalize_tick({"code": "2330", "ts": -1, "close": 100, "volume": 1})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({"code": "2330", "ts": -1, "bid_price": [100], "bid_volume": [1]})
    else:
        event = normalizer.normalize_snapshot({"code": "2330", "ts": -1, "buy_price": 100, "buy_volume": 1})
    assert event is None


@pytest.mark.parametrize("kind", ["tick", "bidask"])
def test_packed_ingest_rejects_negative_source_timestamp(kind):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    if kind == "tick":
        accepted = packer.push_tick("2330", -1, 100, 1)
    else:
        accepted = packer.push_bidask("2330", -1, [100], [1], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
def test_normalizer_rejects_source_timestamp_above_int64(normalizer, monkeypatch, kind):
    import hft_platform.feed_adapter.normalizer as norm

    monkeypatch.setattr(norm, "_TS_MAX_FUTURE_NS", 0)
    payload = {"code": "2330", "ts": 1 << 63}
    if kind == "tick":
        event = normalizer.normalize_tick({**payload, "close": 100, "volume": 1})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({**payload, "bid_price": [100], "bid_volume": [1]})
    else:
        event = normalizer.normalize_snapshot({**payload, "buy_price": 100, "buy_volume": 1})
    assert event is None


@pytest.mark.parametrize("kind", ["tick", "bidask"])
def test_packed_ingest_rejects_source_timestamp_above_int64(monkeypatch, kind):
    import hft_platform.feed_adapter.normalizer as norm
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    monkeypatch.setattr(norm, "_TS_MAX_FUTURE_NS", 0)
    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    if kind == "tick":
        accepted = packer.push_tick("2330", 1 << 63, 100, 1)
    else:
        accepted = packer.push_bidask("2330", 1 << 63, [100], [1], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


def test_source_timestamp_accepts_int64_maximum():
    from hft_platform.feed_adapter.normalizer import _extract_ts_ns

    assert _extract_ts_ns((1 << 63) - 1) == (1 << 63) - 1


@pytest.mark.parametrize(
    "value",
    [10**400, -(10**400), float("inf"), float("-inf"), float("nan")],
    ids=["huge_positive", "huge_negative", "inf", "negative_inf", "nan"],
)
@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
def test_normalizer_rejects_nonrepresentable_source_timestamp(normalizer, kind, value):
    payload = {"code": "2330", "ts": value}
    if kind == "tick":
        event = normalizer.normalize_tick({**payload, "close": 100, "volume": 1})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({**payload, "bid_price": [100], "bid_volume": [1]})
    else:
        event = normalizer.normalize_snapshot({**payload, "buy_price": 100, "buy_volume": 1})
    assert event is None


@pytest.mark.parametrize(
    "value",
    [10**400, -(10**400), float("inf"), float("-inf"), float("nan")],
    ids=["huge_positive", "huge_negative", "inf", "negative_inf", "nan"],
)
@pytest.mark.parametrize("kind", ["tick", "bidask"])
def test_packed_ingest_rejects_nonrepresentable_source_timestamp(kind, value):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    if kind == "tick":
        accepted = packer.push_tick("2330", value, 100, 1)
    else:
        accepted = packer.push_bidask("2330", value, [100], [1], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
def test_normalizer_rejects_negative_subnanosecond_timestamp(normalizer, kind):
    payload = {"code": "2330", "ts": -1e-12}
    if kind == "tick":
        event = normalizer.normalize_tick({**payload, "close": 100, "volume": 1})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({**payload, "bid_price": [100], "bid_volume": [1]})
    else:
        event = normalizer.normalize_snapshot({**payload, "buy_price": 100, "buy_volume": 1})
    assert event is None


@pytest.mark.parametrize("kind", ["tick", "bidask"])
def test_packed_ingest_rejects_negative_subnanosecond_timestamp(kind):
    from hft_platform.hotpath.ingest import QuotePacker
    from hft_platform.hotpath.layout import EVENT_WIDTH
    from hft_platform.hotpath.ring import SpscRing

    ring = SpscRing(8, EVENT_WIDTH)
    packer = QuotePacker(ring, {"2330": 0}, [10_000])
    if kind == "tick":
        accepted = packer.push_tick("2330", -1e-12, 100, 1)
    else:
        accepted = packer.push_bidask("2330", -1e-12, [100], [1], [], [])
    assert not accepted
    assert ring.head() == 0
    assert packer.counters.invalid_input == 1
