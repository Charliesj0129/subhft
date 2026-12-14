import pytest

import hft_platform.feed_adapter.normalizer as norm


@pytest.mark.parametrize("kind", ["tick", "bidask", "snapshot"])
@pytest.mark.parametrize("offset", [-20_000_000_000, 100, 20_000_000_000])
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Raw timestamps require a safe downstream and packed-ingest migration",
)
def test_normalizer_preserves_source_and_ingestion_timestamps(tmp_path, monkeypatch, kind, offset):
    config = tmp_path / "symbols.yaml"
    config.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    normalizer = norm.MarketDataNormalizer(str(config))
    local_ns = 1_700_000_000_000_000_000
    source_ns = local_ns + offset
    monkeypatch.setattr(norm, "_RETURN_TUPLE", False)
    monkeypatch.setattr(norm, "_TS_MAX_LAG_NS", 1_000_000_000)
    monkeypatch.setattr(norm, "_TS_MAX_FUTURE_NS", 1_000_000_000)
    monkeypatch.setattr(norm.timebase, "now_ns", lambda: local_ns)
    payload = {"code": "2330", "ts": source_ns}
    if kind == "tick":
        event = normalizer.normalize_tick({**payload, "close": 100, "volume": 1})
    elif kind == "bidask":
        event = normalizer.normalize_bidask({**payload, "bid_price": [100], "bid_volume": [1]})
    else:
        event = normalizer.normalize_snapshot({**payload, "buy_price": 100, "buy_volume": 1})
    assert event is not None
    assert event.meta.source_ts == source_ns
    assert event.meta.local_ts == local_ns
