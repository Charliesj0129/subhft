"""Static probe: every production caller of write_contract_cache passes the configured symbols as protected_codes.

The behavioural tests cover the guard itself; this one covers the wiring, which a guard-only fix leaves out.
"""

from __future__ import annotations

import ast
from pathlib import Path

# The runtime contract refresh; the offline CLI rebuild (cli/_symbols.py) has no configured symbols to protect.
ROOT = Path(__file__).resolve().parents[2] / "src" / "hft_platform" / "feed_adapter"


def _calls():
    for path in ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name == "write_contract_cache":
                    yield path, node


def test_the_contract_refresh_passes_protected_codes_to_the_cache_writer():
    calls = list(_calls())
    assert calls, "no production caller of write_contract_cache"
    missing = [f"{p.name}:{n.lineno}" for p, n in calls if not any(k.arg == "protected_codes" for k in n.keywords)]
    assert missing == []
