# feature — LOB Feature Engine

> **Package**: `src/hft_platform/feature/`
> **Runtime Plane**: Feature
> **Hot-Path**: `FeatureEngine.process_lob_stats()` (engine.py:514), `FeatureEngine.on_tick()` (engine.py:1087)

## Overview

Versioned LOB feature engine with a Python kernel, profile-based configuration, and rollout state for A/B testing. The Rust kernel was removed on 2026-11-23.

The former `kernel.py` and `burst_detector.py` are not in `feature/` (see the file list below). Their sections were removed.

## Files

8 Python files: `__init__.py`, `boundary.py`, `compat.py`, `engine.py` (1,373 lines), `parity.py`, `profile.py`, `registry.py`, `rollout.py` (from `ls src/hft_platform/feature` and `wc -l`).

| File | Key Exports | Purpose |
|------|-------------|---------|
| `engine.py` | `FeatureEngine` (line 210) | Stateful computation; `get_feature` (538), `get_feature_tuple` (553), `process_lob_stats` (514), `on_tick` (1087) |
| `registry.py` | `FeatureSpec` (13), `FeatureSet` (31), `FeatureRegistry` (45) | Feature-set definitions; `FEATURE_SET_VERSION = "lob_shared_v3"` (line 120) |
| `profile.py` | `FeatureProfile` (12), `FeatureProfileRegistry` (35) | Parameter profiles, loaded from YAML |
| `rollout.py` | `FeatureRolloutAssignment` (16), `FeatureRolloutController` (41) | Rollout assignment state |
| `boundary.py` | `TypedFeatureFrameV1` (10) | Typed feature-frame helpers |
| `compat.py` | `FeatureCompatibilityIssue` (11), `check_feature_profile_compat` (17), `check_runtime_feature_engine_compat` (51) | Compatibility checks |
| `parity.py` | `LobInputFrame` (57), `FrameResult` (82), `Divergence` (97), `ParityReport` (125), `RecordingFeatureSink` (294) | Parity report types (purpose beyond the class names: NOT VERIFIED) |

## Feature sets

Set IDs in `registry.py`: `lob_shared_v1` (line 131), `lob_shared_v2` (190), `lob_shared_v3` (246). The active version is `lob_shared_v3` (line 120).

The per-set feature counts and the feature-index table from the old text are NOT VERIFIED in this pass. Read `registry.py` for the authoritative list.

## Key APIs

```python
engine = FeatureEngine(..., kernel_backend="python")   # kernel_backend read at engine.py:302
event = engine.process_lob_stats(lob_stats_event)       # FeatureUpdateEvent | None (engine.py:514)
engine.on_tick(...)                                     # argument list NOT VERIFIED
val = engine.get_feature("TXFD6", "toxicity_ema50_x1000")
tup = engine.get_feature_tuple("TXFD6")
```

Other accessors: `get_feature_by_index` (engine.py:547), `get_feature_view` (559).

## BurstDetector

Not in `feature/`. The nearest actual class is `DriftBurstDetector` in `risk/drift_burst_detector.py`, imported by `risk/storm_guard.py` and constructed in `services/bootstrap.py`; its API is NOT VERIFIED here.

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `HFT_FEATURE_ENGINE_ENABLED` | `1` | Enable/disable FeatureEngine |
| `HFT_FEATURE_ENGINE_BACKEND` | `python` | Kernel backend. Only `python` exists; any other value logs `feature_backend_retired` and still runs Python |
| `HFT_FEATURE_ENGINE_EMIT_EVENTS` | `1` | Emit FeatureUpdateEvent to bus |
| `HFT_FEATURE_PROFILE_ID` | — | Override active profile |
| `HFT_FEATURE_PROFILES_CONFIG` | `config/feature_profiles.yaml` | Profile registry path |
| `HFT_FEATURE_ROLLOUT_STATE_PATH` | `outputs/feature_rollout_state.json` | Rollout state path |
| `HFT_FEATURE_EVICTION_TTL_S` | `3600` | Seconds before idle symbol feature state is evicted (`0` disables) |

## Quality flags

From `engine.py:108-116`:

| Flag | Bit | Constant |
|------|-----|----------|
| GAP | 0 | `QUALITY_FLAG_GAP = 1 << 0` |
| STATE_RESET | 1 | `QUALITY_FLAG_STATE_RESET = 1 << 1` |
| STALE_INPUT | 2 | `QUALITY_FLAG_STALE_INPUT = 1 << 2` |
| OUT_OF_ORDER | 3 | `QUALITY_FLAG_OUT_OF_ORDER = 1 << 3` |
| PARTIAL | 4 | `QUALITY_FLAG_PARTIAL = 1 << 4` |