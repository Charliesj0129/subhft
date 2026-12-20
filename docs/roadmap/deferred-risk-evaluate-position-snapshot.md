# Deferred: read the position once per RiskEngine.evaluate()

Status: **deferred by the owner on 2026-12-15**. Do not implement before it is handed to Codex
(planned after its quota resets on 2026-12-19). It is in the order/risk lane.

## Problem

`RiskEngine.evaluate()` reads the strategy/symbol net position **4 times per NEW order**:
the exit allowance in MaxNotional and PerSymbolNotional (`src/hft_platform/risk/validators.py`
around lines 160-176), the reducing-order checks, and PositionLimit (`validators.py` around
404-427). With a `PositionStore` each read goes through
`RiskEngine._current_strategy_symbol_net_position` (`src/hft_platform/risk/engine.py` around
line 353): it takes the store's `_fill_lock` (non-blocking) and scans **every** position. Cost
therefore grows with the number of open positions.

## Measured (2026-12-15, origin/main 4b4e869b0, pinned CPU, --no-cov, 30k calls)

| Position source                 | median  | P99     |
|---------------------------------|---------|---------|
| callable returning 0            | 6.5 us  | 24.5 us |
| PositionStore, 0 positions      | 7.8 us  | 25.8 us |
| PositionStore, 10 positions     | 9.3 us  | 28.6 us |
| PositionStore, 100 positions    | 20.7 us | 65.0 us |
| 100 positions + per-order memo  | 10.3 us | 31.0 us |
| 10 positions + per-order memo   | 7.5 us  | -       |

The memo halves the 100-position case (P99 65 -> 31 us). On the latency gate's own fixture
(empty store) it changes nothing measurable.

## Prototype (runtime monkeypatch only, never committed, no tests)

A dict keyed by `(symbol, strategy_id)` holds either the value or the exception of the first read;
it is cleared at the start of every `evaluate()`. Each validator's `_position_provider` and the
engine's reads go through it, so one order sees one snapshot. A failed read is memoized as the
exception, so every check still fails closed exactly as before.

```python
orig = eng._current_strategy_symbol_net_position
memo = {}
def mp(symbol, sid):
    key = (symbol, sid)
    r = memo.get(key)
    if r is None:
        try:
            r = (orig(symbol, sid), None)
        except Exception as e:
            r = (None, e)
        memo[key] = r
    if r[1] is not None:
        raise r[1]
    return r[0]
for v in eng.validators:
    if getattr(v, "_position_provider", None) is not None:
        v._position_provider = mp
```

## What the real change must prove

- It is a semantic change: 4 independent reads become 1 consistent snapshot per order. A fill
  landing mid-evaluate is no longer seen by the later checks; decide and document that this is
  acceptable (it is arguably more correct: all checks judge the same position).
- Decisions are identical to today on the existing risk tests, plus a targeted test: provider
  failure still rejects with POSITION_UNAVAILABLE on every path, and the memo cannot leak across
  orders (cleared per call, including when evaluate raises).
- Benchmark before/after with `tests/bench` (which since this change times the approval path),
  threshold 50 us unchanged, plus a 100-position case.

## Related decision (2026-12-15)

The Latency Regression Gate is **not** a required status check: its P99 varies 3-4x between runs
and would block PRs at random. Revisit after the benchmark measures the approval path and the job
has been stable for a full week.
