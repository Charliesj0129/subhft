# diagnostics — Replay & Trace

> **Package**: `src/hft_platform/diagnostics/`
> **Files**: 3 direct `.py` (incl. `__init__.py`)

## Overview

Event replay for post-mortem analysis and decision trace sampling for debugging.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `replay.py` | `load_traces`, `filter_traces`, `summarize_trace`, `build_timeline`, `render_timeline_markdown` | Trace loading, filtering, and timelines (replay.py:12-82) |
| `trace.py` | `DecisionTraceSampler` | Decision trace sampling |

## Event Replay

The module exposes functions, not an `EventReplay` class. `load_traces(path)` (replay.py:12) loads records; the other functions are in the Files table. Argument lists beyond `load_traces(path)` are NOT VERIFIED in this pass.

## Decision Trace

`DecisionTraceSampler` (`trace.py:19`) and `get_trace_sampler()` (`trace.py:101`) sample decision traces. The recorded fields listed in the previous version are NOT VERIFIED in this pass.
