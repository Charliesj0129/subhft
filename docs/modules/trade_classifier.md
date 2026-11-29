# Module: trade_classifier

## Purpose

Classifies each tick by aggressor side using bid/ask context (`TradeClassifier`, `trade_classifier.py:50`; counters for at-quote, inside, tick-rule, and unknown).
Used by the normalizer to attach aggressor side to `TickEvent`.

## Contents

- `trade_classifier.py` (single file, package root) — `TradeClassifier`. The Lee–Ready label is NOT VERIFIED; the source uses a tick-rule fallback at the midpoint.

## Used By

- `feed_adapter/normalizer.py` — invoked per tick during normalization.

## Notes

Allocation-free and pre-allocated-buffer claims are NOT VERIFIED in this pass. Edge cases: `.agent/memory/module_gotchas.md`.
