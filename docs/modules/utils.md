# utils — Shared Utilities

> **Package**: `src/hft_platform/utils/`
> **Files**: 5 direct `.py` (incl. `__init__.py`)

## Overview

Shared utilities for structured logging and serialization.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `logging.py` | `configure_logging()`, `get_logger()` | structlog configuration and scrubbing (logging.py:204, :236) |
| `serialization.py` | `serialize()` | Recursive JSON-compatible conversion |
| `jsonfast.py` | `dumps()`, `dumps_sorted()`, `dumps_str()`, `loads()` | JSON codec built on `msgspec.json` (replaces orjson; no free-threaded wheel) |
| `sdk_stdout.py` | — | Keeps broker SDK native prints out of container logs |

## Logging

Platform code uses `structlog`; AGENTS.md rejects `print` on the hot path:

```python
from hft_platform.utils.logging import get_logger
logger = get_logger("module_name")
logger.info("event", symbol="TXFD6", price=195000000)
```

## Serialization

`serialize(obj)` converts dicts, lists/tuples, Enums, objects with `to_dict()`, `__slots__`, and `__dict__` into JSON-compatible values. It does not use orjson or stdlib json: the file imports only `enum` and `typing`. The JSON codec is `utils/jsonfast.py`.

```python
from hft_platform.utils.serialization import serialize
payload = serialize(obj)
```
