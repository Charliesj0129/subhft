# Eval: Feed Normalizer

**Component**: `src/hft_platform/feed_adapter/normalizer.py`

## Capability

### C1: Quote Normalization
- Converts raw broker quote payload (Shioaji format) to internal `TickEvent` or `BidAskEvent` (`src/hft_platform/events.py`).
- Prices are scaled to integers (`price * scale`; per-symbol `price_scale`, default x10000, Law 4), never stored as float.
- Volumes are preserved as integers.

### C2: One-Sided Book Handling
- If only bid side is present (ask is empty/None), produce a valid quote with empty ask array.
- If only ask side is present (bid is empty/None), produce a valid quote with empty bid array.
- Never crash or raise on missing sides.

### C3: Zero/Negative Price Filtering
- Prices <= 0 are filtered out before normalization.
- Corresponding volumes are also removed.

## Regression

### R1: Latency
- **Python path**: < 50us mean for a 5-level book.
- Benchmark: `tests/benchmark/micro_bench_normalizer.py`

### R2: Allocation
- Python path: pre-allocated numpy arrays only, no list comprehensions in hot loop.

### R3: Throughput
- Must sustain > 100,000 normalizations/second (Python).
