"""Shared plumbing for incident scenarios.

A scenario runs as its own process so that it imports exactly one source tree:
the working tree for the fixed side, an extracted pre-fix commit for the incident
side. It reports what it observed on the real platform code and never what it
expects; the harness compares that with the ground truth in the inventory.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

RESULT_MARKER = "INCIDENT_REPLAY_RESULT "


def pin_tree() -> Path:
    """Make the tree named by INCIDENT_REPLAY_TREE_SRC the only source of hft_platform.

    hft_platform is a namespace package, so a second tree on sys.path (the editable
    install) would silently supply any module the first tree lacks.
    """
    src = Path(os.environ["INCIDENT_REPLAY_TREE_SRC"]).resolve()
    kept = []
    for entry in sys.path:
        base = Path(entry or ".").resolve()
        if base != src and (base / "hft_platform").is_dir():
            continue
        kept.append(entry)
    sys.path[:] = [str(src), *kept]
    return src


class Chain:
    """Ordered causal steps that actually occurred, each recorded from an observation."""

    def __init__(self) -> None:
        self.steps: list[str] = []

    def mark(self, step: str, occurred: bool) -> bool:
        if occurred:
            self.steps.append(step)
        return bool(occurred)


def emit(src: Path, chain: Chain, end_state: dict[str, Any]) -> None:
    """Print the observation as the last stdout line, with the files that were imported."""
    files = sorted(
        {
            str(Path(module.__file__).resolve())
            for name, module in list(sys.modules.items())
            if name.startswith("hft_platform") and getattr(module, "__file__", None)
        }
    )
    outside = [path for path in files if not path.startswith(str(src))]
    payload = {
        "chain": chain.steps,
        "end_state": end_state,
        "provenance": {"tree_src": str(src), "modules_imported": len(files), "modules_outside_tree": outside},
    }
    sys.stdout.write("\n" + RESULT_MARKER + json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


def load_json(fixture_dir: Path, name: str) -> Any:
    return json.loads((fixture_dir / name).read_text(encoding="utf-8"))
