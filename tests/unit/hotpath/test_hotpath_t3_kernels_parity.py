"""Normalization, fill, Greeks and ring kernels against the Python paths they port."""

from __future__ import annotations

import collections
import threading
from decimal import Decimal
from typing import Any

import numpy as np
import pytest
from numba import njit

from hft_platform.core.pricing import FixedPriceScaleProvider, PriceCodec
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.feed_adapter import normalizer as normalizer_mod
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer, _scale_book_compiled, _scale_book_levels
from hft_platform.hotpath import exec_normalize as X
from hft_platform.hotpath import greeks as G
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import md_normalize as N
from hft_platform.hotpath import ring as R
from hft_platform.options.greeks import compute_greeks

NOW = 1_800_000_000_000_000_000
pytestmark = pytest.mark.timeout(600, func_only=True)


def _python_book(bp: Any, bv: Any, ap: Any, av: Any, scale: int) -> Any:
    try:
        return _scale_book_levels(bp, bv, scale).tolist(), _scale_book_levels(ap, av, scale).tolist()
    except (TypeError, ValueError, OverflowError):
        return None


def _random_price(rng: np.random.Generator) -> Any:
    draw = rng.random()
    if draw < 0.02:
        return float(rng.choice([0.0, -1.0, float("nan"), float("inf"), 1e300, 1e-9]))
    ticks = int(rng.integers(1, 4_000_000))
    if draw < 0.5:
        return Decimal(ticks) / 100
    if draw < 0.6:
        return ticks / 20_000
    return ticks / 100


@pytest.mark.parametrize("scale", [1, 100, 10_000])
def test_compiled_book_scaling_equals_python_or_defers_to_it(scale: int) -> None:
    rng = np.random.default_rng(scale)
    seen: collections.Counter[str] = collections.Counter()
    for _ in range(20_000):
        nb, na = int(rng.integers(0, 7)), int(rng.integers(0, 7))
        bp, ap = [_random_price(rng) for _ in range(nb)], [_random_price(rng) for _ in range(na)]
        bv, av = rng.integers(0, 500, nb).tolist(), rng.integers(0, 500, na).tolist()
        if rng.random() < 0.03 and nb:
            bv[0] = [-1, 2.5, "7", None, 1 << 70, True][int(rng.integers(0, 6))]
        if rng.random() < 0.02:
            av.append(1)
        want = _python_book(bp, bv, ap, av, scale)
        got = _scale_book_compiled(N.scale_book, bp, bv, ap, av, scale)
        if got is None:
            seen["deferred_ok" if want is not None else "refused"] += 1
            continue
        assert want == (got[0].tolist(), got[1].tolist()), (bp, bv, ap, av)
        assert all(side.dtype == np.int64 and side.ndim == 2 and side.shape[1] == 2 for side in got)
        seen["compiled"] += 1
    assert seen["compiled"] > 10_000 and seen["refused"] > 1_000


def test_normalizer_backend_is_opt_in_and_gives_the_same_events(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    config = tmp_path / "symbols.yaml"
    config.write_text("symbols:\n  - {code: '2330', exchange: TSE, price_scale: 10000}\n", encoding="utf-8")
    monkeypatch.setattr(normalizer_mod.timebase, "now_ns", lambda: NOW)
    monkeypatch.delenv("HFT_NORMALIZER_BACKEND", raising=False)
    ref = MarketDataNormalizer(str(config))
    assert ref._book_scaler is None
    monkeypatch.setenv("HFT_NORMALIZER_BACKEND", "typo")
    assert MarketDataNormalizer(str(config))._book_scaler is None
    monkeypatch.setenv("HFT_NORMALIZER_BACKEND", "numba")
    new = MarketDataNormalizer(str(config))
    assert new._book_scaler is N.scale_book
    rng = np.random.default_rng(1)
    for i in range(2_000):
        nb, na = int(rng.integers(0, 7)), int(rng.integers(0, 6))
        payload = {
            "code": "2330",
            "ts": NOW - int(rng.integers(0, 10**9)),
            "bid_price": [_random_price(rng) for _ in range(nb)],
            "bid_volume": rng.integers(0, 500, nb).tolist(),
            "ask_price": [_random_price(rng) for _ in range(na)],
            "ask_volume": rng.integers(0, 500, na).tolist(),
        }
        a, b = ref.normalize_bidask(payload), new.normalize_bidask(payload)
        assert (a is None) == (b is None), i
        if a is not None and b is not None:
            assert (a.meta, a.symbol, a.bids.tolist(), a.asks.tolist()) == (
                b.meta,
                b.symbol,
                b.bids.tolist(),
                b.asks.tolist(),
            )


def _raw_row(
    kind: int, stamp: int, local: int, bp: Any, bv: Any, ap: Any, av: Any, last: float, last_qty: int
) -> np.ndarray:
    raw = np.zeros(N.RAW_WIDTH, dtype=np.int64)
    real = raw.view(np.float64)
    raw[[N.RAW_KIND, N.RAW_N_BID, N.RAW_N_ASK, N.RAW_TS, N.RAW_LOCAL]] = kind, len(bp), len(ap), stamp, local
    real[N.RAW_BID_PX : N.RAW_BID_PX + len(bp)] = [float(p) for p in bp]
    raw[N.RAW_BID_QTY : N.RAW_BID_QTY + len(bv)] = bv
    real[N.RAW_ASK_PX : N.RAW_ASK_PX + len(ap)] = [float(p) for p in ap]
    raw[N.RAW_ASK_QTY : N.RAW_ASK_QTY + len(av)] = av
    real[N.RAW_LAST_PX] = last
    raw[N.RAW_LAST_QTY] = last_qty
    return raw


def test_raw_row_kernel_matches_the_normalizer(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    config = tmp_path / "symbols.yaml"
    config.write_text("symbols:\n  - {code: '2330', exchange: TSE, price_scale: 10000}\n", encoding="utf-8")
    monkeypatch.delenv("HFT_NORMALIZER_BACKEND", raising=False)
    monkeypatch.setattr(normalizer_mod.timebase, "now_ns", lambda: NOW)
    ref = MarketDataNormalizer(str(config))
    limits = normalizer_mod._TS_MAX_FUTURE_NS, normalizer_mod._TS_MAX_LAG_NS
    rng = np.random.default_rng(2)
    seen: collections.Counter[str] = collections.Counter()
    out = np.full(L.EVENT_WIDTH, -7, dtype=np.int64)
    units = [1, 1_000, 1_000_000, 1_000_000_000]
    for i in range(12_000):
        offset = int(rng.choice([-20, -6, -1, 0, 1, 4, 30])) * 1_000_000_000 + int(rng.integers(0, 1000))
        stamp = 0 if rng.random() < 0.02 else (NOW + offset) // units[int(rng.integers(0, 4))]
        nb, na = int(rng.integers(0, 6)), int(rng.integers(0, 6))
        bp, ap = [_random_price(rng) for _ in range(nb)], [_random_price(rng) for _ in range(na)]
        bv, av = rng.integers(-1 if rng.random() < 0.02 else 0, 500, nb).tolist(), rng.integers(0, 500, na).tolist()
        last, qty = float(_random_price(rng)), int(rng.integers(0, 50))
        tick = rng.random() < 0.3
        raw = _raw_row(L.KIND_TICK if tick else L.KIND_BIDASK, stamp, NOW, bp, bv, ap, av, last, qty)
        status = int(N.normalize_row(raw, np.array([10_000]), *limits, out))
        if tick:
            event: Any = ref.normalize_tick({"code": "2330", "ts": stamp, "close": last, "volume": qty})
        else:
            book = {"bid_price": bp, "bid_volume": bv, "ask_price": ap, "ask_volume": av}
            event = ref.normalize_bidask({"code": "2330", "ts": stamp, **book})
        if status != N.NORM_OK:
            seen["refused" if event is None else "deferred_ok"] += 1
            assert event is None or stamp * 10 ** (19 - len(str(stamp))) > NOW + limits[0], (i, event)
            continue
        assert event is not None, (i, raw)
        assert (int(out[L.EV_EXCH_TS]), int(out[L.EV_LOCAL_TS])) == (event.meta.source_ts, event.meta.local_ts), i
        if tick:
            assert (int(out[L.EV_LAST_PX]), int(out[L.EV_LAST_QTY])) == (event.price, event.volume)
        else:
            for side, n_at, px, q in (
                (event.bids, L.EV_N_BID, L.EV_BID_PX, L.EV_BID_QTY),
                (event.asks, L.EV_N_ASK, L.EV_ASK_PX, L.EV_ASK_QTY),
            ):
                n = int(out[n_at])
                assert np.column_stack((out[px : px + n], out[q : q + n])).tolist() == side.tolist()
                assert not out[px + n : px + L.MAX_LEVELS].any() and not out[q + n : q + L.MAX_LEVELS].any()
        seen["tick" if tick else "book"] += 1
    assert min(seen["tick"], seen["book"], seen["refused"]) > 300, seen


class _Ids:
    def __init__(self) -> None:
        self.names: list[str] = []

    def of(self, name: str) -> int:
        if name not in self.names:
            self.names.append(name)
        return self.names.index(name)


def _packed(text: Any) -> tuple[int, int]:
    return X.pack_id(text) if text else (0, 0)


def test_fill_kernel_matches_the_execution_normalizer() -> None:
    rng = np.random.default_rng(3)
    live = {f"R47:{i}" for i in range(0, 60, 2)} | {"S2:9"}
    ref = ExecutionNormalizer(order_id_map={})
    ref.price_codec = PriceCodec(FixedPriceScaleProvider(10_000))
    ref.order_id_resolver.is_live = live.__contains__
    symbols, orders = X.new_table(16), X.new_table(256)
    keys, strategies = _Ids(), _Ids()
    codes = ["TMFL6", "2330", "TXO23000L6"]
    for i, code in enumerate(codes):
        assert X.table_put(symbols, *X.pack_id(code), i, 10_000, 1)
    mapping = {f"vA{i:03d}": f"R47:{i}" for i in range(60)} | {f"seq{i}": f"R47:{i}" for i in range(20)}
    mapping |= {f"oid{i}": f"S2:{i}" for i in range(20)} | {"vA0": "S2:9", "cust": "S2:9"}
    for name, key in mapping.items():
        ref.order_id_map[name] = key
        assert X.table_put(orders, *X.pack_id(name), keys.of(key), strategies.of(key.split(":")[0]), int(key in live))
    out = np.zeros(X.OUT_WIDTH, dtype=np.int64)
    seen: collections.Counter[str] = collections.Counter()
    for i in range(20_000):
        price: Any = int(rng.integers(0, 9_000_000)) / int(rng.choice([1, 2, 4, 100, 10_000, 3, 7]))
        ts: Any = (NOW + int(rng.integers(0, 10**15))) / float(rng.choice([1e9, 1e6, 1e3, 1.0]))
        if rng.random() < 0.3:
            ts = int(NOW + rng.integers(0, 10**15)) // int(rng.choice([1, 1_000, 1_000_000, 1_000_000_000]))
        data = {
            "ordno": str(
                rng.choice([f"vA{int(rng.integers(0, 70)):03d}", f"vA{int(rng.integers(0, 70)):03d}71S", "zz9", ""])
            ),
            "seqno": str(rng.choice([f"seq{int(rng.integers(0, 25))}", f"n{i}"])),
            "id": str(rng.choice([f"oid{int(rng.integers(0, 25))}", "", "q"])),
            "custom_field": str(rng.choice(["cust", "R47", ""])),
            "code": str(rng.choice(codes)),
            "action": "Buy" if rng.random() < 0.5 else "Sell",
            "price": price,
            "quantity": int(rng.integers(0, 50)),
            "account_id": "synthetic",
            "ts": ts,
        }
        row = np.zeros(X.IN_WIDTH, dtype=np.int64)
        row[X.IN_QTY], row[X.IN_SIDE], row[X.IN_INGEST] = data["quantity"], int(data["action"] == "Sell"), 77
        row.view(np.float64)[X.IN_PRICE] = price
        row[X.IN_TS_IS_INT] = int(type(ts) is int)
        if type(ts) is int:
            row[X.IN_TS] = ts
        else:
            row.view(np.float64)[X.IN_TS] = ts
        for at, name in (
            (X.IN_SYMBOL, "code"),
            (X.IN_ORDER, "ordno"),
            (X.IN_SEQ, "seqno"),
            (X.IN_OTHER, "id"),
            (X.IN_CUSTOM, "custom_field"),
            (X.IN_ACCOUNT, "account_id"),
        ):
            row[at : at + 2] = _packed(data[name])
        status = int(X.normalize_fill_row(row, symbols, orders, out))
        fill = ref.normalize_fill(RawExecEvent("deal", data, 77))
        if status != X.FILL_OK:
            seen["refused" if fill is None else "deferred"] += 1
            continue
        assert fill is not None, data
        strategy = int(out[X.OUT_STRATEGY])
        named = {X.STRATEGY_FROM_CUSTOM: data["custom_field"], X.STRATEGY_UNKNOWN: "UNKNOWN"}
        got_strategy = named[strategy] if strategy < 0 else strategies.names[strategy]
        key = int(out[X.OUT_ORDER_KEY])
        assert (
            codes[int(out[X.OUT_SYMBOL])],
            int(out[X.OUT_SIDE]),
            int(out[X.OUT_QTY]),
            int(out[X.OUT_PRICE]),
            int(out[X.OUT_MATCH_TS]),
            got_strategy,
            "" if key < 0 else keys.names[key],
        ) == (
            fill.symbol,
            int(fill.side),
            fill.qty,
            fill.price,
            fill.match_ts_ns,
            fill.strategy_id,
            fill.client_order_id,
        ), data
        assert out[X.OUT_FILL : X.OUT_FILL + 2].tolist() == list(X.pack_id(fill.fill_id))
        seen["ok"] += 1
        seen["custom" if strategy == X.STRATEGY_FROM_CUSTOM else "mapped"] += 1
    assert seen["ok"] > 12_000 and min(seen["refused"], seen["custom"], seen["mapped"]) > 200, seen


def test_fill_identifiers_that_do_not_fit_are_refused() -> None:
    for text in ("", "x" * 17, " a", "a b"):
        with pytest.raises(ValueError, match="identifier"):
            X.pack_id(text)
    table = X.new_table(4)
    assert [bool(X.table_put(table, i, 0, i, i, 1)) for i in range(1, 5)] == [True, True, True, False]
    assert int(X.table_find(table, 99, 0)) == -1


def test_greeks_kernel_matches_the_scipy_reference() -> None:
    rng = np.random.default_rng(4)
    n = 5_000
    rows = np.zeros((n, G.IN_WIDTH))
    rows[:, G.IN_FUTURE] = rng.uniform(15_000, 25_000, n)
    rows[:, G.IN_STRIKE] = rows[:, G.IN_FUTURE] * rng.uniform(0.5, 1.6, n)
    rows[:, G.IN_YEARS] = rng.choice([0.0, 1e-4, 1 / 365, 0.1, 1.0, 2.0], n)
    rows[:, G.IN_VOL] = rng.choice([0.0, 0.03, 0.15, 0.5, 2.0], n)
    rows[:, G.IN_RATE] = rng.uniform(-0.01, 0.05, n)
    rows[:, G.IN_CALL] = rng.integers(0, 2, n)
    rows[:20, G.IN_FUTURE] = rng.choice([0.0, -5.0], 20)
    out = np.empty((n, G.GREEKS_WIDTH))
    G.greeks_batch(rows, out)
    for i in range(n):
        f, k, t, v, r, call = rows[i].tolist()
        want = compute_greeks(f, k, t, v, r, "C" if call else "P")
        expected = [want.delta, want.gamma, want.theta, want.vega, want.rho]
        np.testing.assert_allclose(out[i], expected, rtol=1e-10, atol=1e-10, err_msg=str(rows[i]))
        if i < 50:
            assert G.compute(f, k, t, v, r, "C" if call else "P") == tuple(out[i].tolist())
    with pytest.raises(ValueError, match="cp must be"):
        G.compute(1.0, 1.0, 1.0, 1.0, 0.0, "x")


@njit(nogil=True)
def _put_stream(slots, cursors, mask, n, batch):
    rows = np.zeros((batch, slots.shape[1]), dtype=np.int64)
    sent = 0
    while sent < n:
        m = min(batch, n - sent)
        for i in range(m):
            rows[i, :] = (sent + i) * 7 + 1
        done = 0
        while done < m:
            if batch == 1:
                done += int(R.ring_put(slots, cursors, mask, rows[0]))
            else:
                done += R.ring_put_many(slots, cursors, mask, rows[done:m])
        sent += m


@njit(nogil=True)
def _take_stream(slots, cursors, mask, n, batch):
    rows = np.zeros((batch, slots.shape[1]), dtype=np.int64)
    got = 0
    bad = 0
    while got < n:
        if batch == 1:
            m = int(R.ring_take(slots, cursors, mask, rows[0]))
        else:
            m = R.ring_take_many(slots, cursors, mask, rows)
        for i in range(m):
            for j in range(rows.shape[1]):
                bad += rows[i, j] != (got + i) * 7 + 1
        got += m
    return bad


@pytest.mark.parametrize("batch", [1, 16])
@pytest.mark.parametrize("width", [8, 32])
def test_copying_ring_calls_deliver_every_row_once_in_order(batch: int, width: int) -> None:
    ring = R.SpscRing(64, width)
    assert ring.slots.ctypes.data % 64 == 0 and ring.cursors.ctypes.data % 64 == 0
    n = 100_000
    producer = threading.Thread(target=_put_stream, args=(ring.slots, ring.cursors, ring.mask, n, batch), daemon=True)
    producer.start()
    assert int(_take_stream(ring.slots, ring.cursors, ring.mask, n, batch)) == 0
    producer.join(30)
    assert ring.head() == ring.tail() == n


def test_copying_ring_calls_refuse_a_full_and_an_empty_ring() -> None:
    ring = R.SpscRing(4, 8)
    args = ring.slots, ring.cursors, ring.mask
    rows = np.arange(48, dtype=np.int64).reshape(6, 8)
    out = np.zeros((6, 8), dtype=np.int64)
    assert not R.ring_take(*args, out[0]) and R.ring_take_many(*args, out) == 0
    assert (
        R.ring_put_many(*args, rows) == 4 and not R.ring_put(*args, rows[4]) and R.ring_put_many(*args, rows[4:]) == 0
    )
    assert R.ring_take(*args, out[0]) and R.ring_put(*args, rows[4]) and not R.ring_put(*args, rows[5])
    assert R.ring_take_many(*args, out[1:]) == 4
    assert out[:5].tolist() == rows[:5].tolist() and ring.depth() == 0
