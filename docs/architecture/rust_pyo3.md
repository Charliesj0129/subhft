> 已移除（2026-11-23）：Rust 熱路徑已刪除，本文件保留為歷史設計，不代表現況。

# Rust-Python Boundary Map (PyO3, As-Built)

> Status: historical. The Rust/PyO3 layer was removed 2026-11-23; current code is Python only. Kept as design history.

Date: 2026-03-19
Scope: Actual boundary between Python runtime and Rust extensions in this repository.

## 1. Extension Modules

### 1.1 `rust_core` (from `rust_core/src/lib.rs`) — 36 pyclass + 22 pyfunction

#### Classes by Domain

**Event Routing (6)**:
- `FastRingBuffer` — Lock-free SPSC ring buffer
- `EventBus` — Event dispatching hub
- `FastTickRingBuffer` — Typed ring buffer for TickEvent
- `FastBidAskRingBuffer` — Typed ring buffer for BidAskEvent
- `FastLOBStatsRingBuffer` — Typed ring buffer for LOBStatsEvent
- `FastTypedRingBuffer` — Generic typed ring buffer

**LOB (3)**:
- `LimitOrderBook` — Full limit order book state
- `PriceLevel` — Single price level (price + qty)
- `RustBookState` — Compact book state snapshot

**Fused Normalizers (2)**:
- `RustNormalizerLobFused` — Fused normalizer + LOB pipeline
- `RustNormalizerFeatureFusedV1` — Fused normalizer + LOB + feature pipeline

**Feature Engine (3)**:
- `RustFeatureEngineV2` — 16-feature vector computation engine
- `LobFeatureKernelV1` — LOB feature kernel (stateless features)
- `RustFeaturePipelineV1` — End-to-end feature pipeline

**Risk / Safety (4)**:
- `FastGate` — Fast risk gate check
- `RustRiskValidator` — Risk validation engine
- `RustStormGuardValidator` — StormGuard FSM validator
- `RustCircuitBreaker` — Circuit breaker FSM

**Gateway (3)**:
- `RustExposureStore` — Exposure tracking with cardinality bound
- `RustGatewayFusedCheck` — Fused gateway check (dedup + exposure + risk)
- `RustDedupStore` — Order deduplication store

**Alpha (8)**:
- `AlphaDepthSlope` — Depth slope signal
- `AlphaOFI` — Order flow imbalance
- `AlphaRegimePressure` — Regime pressure detector
- `AlphaRegimeReversal` — Regime reversal detector
- `AlphaTransientReprice` — Transient reprice signal
- `AlphaMarkovTransition` — Markov LOB state transition
- `MatchedFilterTradeFlow` — Matched filter trade flow
- `MetaAlpha` — Meta-alpha combiner

**Strategy (1)**:
- `AlphaStrategy` — Rust-native strategy executor

**IPC / Shared Memory (5)**:
- `ShmRingBuffer` — Shared memory ring buffer for IPC
- `ShmSnapshotTable` — Shared memory snapshot table
- `SymbolInternTable` — Symbol string interning
- `RustColumnarBuffer` — Columnar storage buffer
- `RustMetricsSampler` — Metrics sampling

**Position (1)**:
- `RustPositionTracker` — O(1) position accounting

#### Functions (22)

**LOB Scaling / Stats**:
- `scale_book`, `scale_book_seq`, `scale_book_pair`, `scale_book_pair_stats`, `scale_book_pair_stats_np`
- `compute_book_stats`, `get_field`

**Normalization**:
- `normalize_tick_tuple`, `normalize_bidask_tuple`, `normalize_bidask_tuple_np`, `normalize_bidask_tuple_with_synth`

**Record Mapping / Backtest / Time Utilities**:
- Additional functions from `record_mapper.rs`, `backtest_kernels.rs`, `timeutil.rs`

## 2. Python Call Sites (as of 2026-03-19)

1. **Market data normalization path**
   - `src/hft_platform/feed_adapter/normalizer.py`
   - Uses Rust helpers for scaling and normalization when available.

2. **LOB statistics path**
   - `src/hft_platform/feed_adapter/lob_engine.py`
   - Uses `compute_book_stats` acceleration.

3. **Event bus implementation**
   - `src/hft_platform/engine/event_bus.py`
   - Uses `FastRingBuffer` when `HFT_RUST_ACCEL` and `HFT_BUS_RUST` are enabled.

4. **Position tracking path**
   - `src/hft_platform/execution/positions.py`
   - Uses `RustPositionTracker` when import succeeds.

5. **Strategy acceleration path**
   - `src/hft_platform/strategies/rust_alpha.py`
   - Uses `AlphaStrategy` in Rust extension.

6. **Feature engine path**
   - `src/hft_platform/feature/engine.py`
   - Uses `RustFeatureEngineV2` / `LobFeatureKernelV1` when `HFT_FEATURE_ENGINE_BACKEND=rust`.

7. **Risk validation path**
   - `src/hft_platform/risk/engine.py`
   - Uses `RustRiskValidator`, `RustStormGuardValidator` when available.

8. **Gateway path**
   - `src/hft_platform/gateway/service.py`
   - Uses `RustGatewayFusedCheck`, `RustExposureStore`, `RustDedupStore`.

9. **Fused normalizer path**
   - `src/hft_platform/services/market_data.py`
   - Uses `RustNormalizerLobFused` / `RustNormalizerFeatureFusedV1` for zero-copy pipeline.

10. **Monitor / IPC path**
    - `src/hft_platform/monitor/_data_source.py`
    - Uses `ShmSnapshotTable` for shared memory data reads.

## 3. Loading and Fallback Behavior (as of 2026-03-19)

1. Preferred import path
- `hft_platform.rust_core`

2. Fallback import path
- `rust_core`

3. Failure behavior
- Python modules keep pure-Python fallback paths when Rust module import fails.
- Some strategy paths (`rust_alpha`) explicitly require extension and raise if unavailable.

## 4. - 6. (Removed 2026-11-29)

The former sections "4. Build and Verification" (maturin build and import-check commands),
"5. Boundary Rules for This Repo" (prefer Rust for hot-path transforms) and
"6. Known Gaps" (current-state gaps and production-readiness claims) stated current Rust
practice as fact. They were removed because Rust was removed on 2026-11-23.

## 7. Boundary Extension: Feature Plane / FeatureEngine (historical plan, 2026-03-19)

Reference spec: `docs/architecture/feature-engine-lob-research-unification-spec.md`

Planned boundary goals:
1. Add a stable feature ABI (`FeatureUpdateFrameV1`) between Python runtime and future Rust feature kernels.
2. Preserve scaled-int semantics for price-derived feature outputs where exactness matters.
3. Support research replay / `hftbacktest` / live parity with the same feature-set versioning.
4. Avoid copy-heavy feature transport in hot paths (typed frames / packed buffers preferred).

Planned scope (initial):
1. Shared microstructure features after `LOBEngine` (spread/microprice/imbalance/OFI-like bounded-state kernels)
2. Python FeatureEngine wrapper first, Rust kernels promoted after parity validation
3. Feature registry + feature-set versioning for strategy/runtime compatibility

Non-goals (initial):
1. Moving strategy decision logic into Rust feature kernels
2. Replacing all strategy SDK event contracts in one step