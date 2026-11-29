# Module: main

## Purpose

Process entry point for the HFT runtime. `main()` builds `HFTSystem` from settings (`main.py:42`, `:62`). Signal-handler and event-loop details are NOT VERIFIED in this pass.

## Contents

- `main.py` — boot orchestration.
- `__main__.py` — enables `python -m hft_platform`.

## Used By

- CLI: `hft run sim|live` → `cli/__init__.py` → `cli/_run.py` (imports `HFTSystem` from `hft_platform.main`, `_run.py:101`).
- Direct invocation: `python -m hft_platform` runs `hft_platform.cli.main` (`src/hft_platform/__main__.py`). Subcommand pass-through NOT VERIFIED.

## Flow

1. Load config: call site NOT VERIFIED in this pass (`config/loader.py` exists).
2. Build `HFTSystem` (`services/system.py`; imported at `main.py:10`, constructed at `main.py:62`).
3. `HFTSystem.run()` (`services/system.py:963`).
4. Shutdown behavior: NOT VERIFIED in this pass.

## Notes

Never hold blocking work here. All orchestration lives in `services/`.
