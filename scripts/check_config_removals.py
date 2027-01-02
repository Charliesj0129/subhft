#!/usr/bin/env python3
"""Compare two versions of the trading configuration and report what the new one removes.

The old version is a git ref (`--base`, default origin/main: pass the deployed commit) or a directory
(`--base-dir`); the new one is the working tree. Every removed key is listed. The check fails when a
removal leaves a component without its data: an enabled strategy that is removed or loses its last symbol,
a contract family whose root or continuous code (TMF with R1 is TMFR1) no symbol has or whose entry leaves
`config/symbols.list`, a symbol tag no symbol has, a symbol a strategy still names, or a configuration file that
is gone. Left out because nothing reads them: `config/loops/*.symbols.yaml` and `config/risk.yaml`. Also left out
is `config/symbols.yaml`: the compose files point the engine at `config/base/symbols.yaml`. `--accept` records
that the owner has read one finding.

Exit 0 pass, 1 findings, 2 usage or input error.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
STRATEGIES = "config/live/strategies.yaml"
SYMBOLS = "config/base/symbols.yaml"
FILES = (
    STRATEGIES,
    SYMBOLS,
    "config/base/strategy_limits.yaml",
    "config/base/order_adapter.yaml",
    "config/base/main.yaml",
    "config/base/session_governor.yaml",
    "config/live/hotpath.yaml",
)
PATTERNS = ("config/loops/*.yaml", "config/base/fees/*.yaml")
UNREAD = ".symbols.yaml"
SYMBOL_LIST = "config/symbols.list"
_KEYS = ("id", "code", "name", "root", "strategy_id")

Loader = Callable[[str], str | None]
Lister = Callable[[str], list[str]]


def _label(child: dict[str, Any], index: int) -> Any:
    """A list item's name; contract families share a root, so theirs is product, root and family."""
    key = next((k for k in _KEYS if k in child), None)
    if key == "root":
        return ":".join(str(child[k]) for k in ("product", "root", "family") if k in child)
    return index if key is None else child[key]


def flatten(value: Any, prefix: str = "") -> set[str]:
    """Key paths; list items are named by their id or code, plain list values are members."""
    if isinstance(value, dict):
        found = set()
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found |= {path} | flatten(child, path)
        return found
    if isinstance(value, list):
        found = set()
        seen: Counter[str] = Counter()
        for index, child in enumerate(value):
            if isinstance(child, dict):
                label = str(_label(child, index))
                seen[label] += 1
                if seen[label] > 1:
                    label = f"{label}#{seen[label]}"
                found |= {f"{prefix}[{label}]"} | flatten(child, f"{prefix}[{label}]")
            else:
                found.add(f"{prefix}[{child}]")
        return found
    return set()


def _strategies(document: Any) -> dict[str, dict[str, Any]]:
    return {s["id"]: s for s in (document or {}).get("strategies") or []}


def _codes(document: Any) -> set[str]:
    return {str(s["code"]) for s in (document or {}).get("symbols", []) if isinstance(s, dict) and "code" in s}


def _static(strategy: dict[str, Any]) -> set[str]:
    params = strategy.get("params") or {}
    values = [strategy.get("symbols"), strategy.get("symbol_tags")]
    values += [params.get(name) for name in ("targets", "subscribe_symbols", "symbols")]
    items = [item for value in values if value for item in (value if isinstance(value, list) else [value])]
    return {str(item) for item in items if item is not None and str(item).strip()}


def _named(value: Any) -> set[str]:
    """Every word in the values of a strategy's entry: parameters such as `trade_symbol` name symbols too."""
    if isinstance(value, dict):
        return {word for child in value.values() for word in _named(child)}
    if isinstance(value, list):
        return {word for child in value for word in _named(child)}
    return set(re.split(r"[|,\s]+", str(value)))


def _words(value: Any) -> list[str]:
    if isinstance(value, str):
        return [w for w in re.split(r"[|,]", value) if w.strip()]
    return [str(w) for w in value or []]


def _tags(strategy: dict[str, Any]) -> set[str]:
    """Symbol tags a strategy selects by: `symbol_tags`, and `tag:` entries in `symbols`."""
    named = _words(strategy.get("symbol_tags"))
    for item in _words(strategy.get("symbols")) if isinstance(strategy.get("symbols"), list) else []:
        if item.lower().startswith("tag:"):
            named += _words(item[4:])
    return {tag.strip().lower() for tag in named}


def _tagged(document: Any) -> set[str]:
    symbols = (document or {}).get("symbols") or []
    return {tag.strip().lower() for s in symbols if isinstance(s, dict) for tag in _words(s.get("tags"))}


def _rooted(codes: set[str], root: str) -> bool:
    """Whether a code belongs to the root: `TMFR1`, `TMFF6`, `TXO40900U6`; `TMFR1` is not of root `TM`."""
    return any(re.fullmatch(re.escape(root) + r"\d*[A-Z]\d{1,2}", code) for code in codes)


def _roots(strategy: dict[str, Any]) -> set[str]:
    return {str(f["root"]).upper() for f in strategy.get("contract_families") or [] if f.get("root")}


def _entries(document: Any) -> set[str]:
    return {re.split(r"[\s,]", str(line), maxsplit=1)[0].upper() for line in document or []}


def _listed(document: Any, root: str) -> bool:
    """Whether the symbol list, from which the engine builds its symbols, has an entry of this root."""
    names = {name for code in _entries(document) for name in code.removeprefix("OPT@").split("@")[:1]}
    return root in names or _rooted(names, root)


def _month_listed(document: Any, code: str) -> bool:
    """Whether the symbol list has the month of a continuous code: `TMF@front` is the month of `TMFR1`."""
    month = {"R1": "@FRONT", "R2": "@NEXT"}.get(code[-2:], "")
    return bool(_entries(document) & {code, code[:-2] + month})


def _plain_codes(strategy: dict[str, Any]) -> set[str]:
    """The entries of `symbols` that are codes, not tags, rules or patterns."""
    named = strategy.get("symbols")
    items = named if isinstance(named, list) else _words(named)
    return {str(item).strip() for item in items if re.fullmatch(r"\s*[A-Za-z0-9]+\s*", str(item)) and item is not None}


def _continuous(strategy: dict[str, Any]) -> dict[str, str]:
    """The continuous code of each futures family, such as `TMFR1`, and its root. Options have no such code."""
    return {
        f"{f['root']}{f['family']}".upper(): str(f["root"]).upper()
        for f in strategy.get("contract_families") or []
        if f.get("root") and f.get("family") and str(f.get("product", "FUTURE")).upper() in ("FUTURE", "FUT")
    }


def _predecessors(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Each new strategy's old entry, and the enabled ids that are gone. A new id of the same class is a rename."""
    previous = {name: before[name] for name in after if name in before}
    gone = []
    for name, old in before.items():
        if name in after or not old.get("enabled", True):
            continue
        kind = (old.get("module"), old.get("class"))
        successor = next(
            (
                new
                for new, strategy in after.items()
                if new not in previous
                and all(kind)
                and strategy.get("enabled", True)
                and (strategy.get("module"), strategy.get("class")) == kind
            ),
            None,
        )
        if successor is None:
            gone.append(name)
        else:
            previous[successor] = old
    return previous, gone


def orphaned(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Components the new version leaves without data; `old` and `new` map file paths to documents."""
    found = [f"{name}: the file is removed" for name in old if name not in new]
    before, after = _strategies(old.get(STRATEGIES)), _strategies(new.get(STRATEGIES))
    old_codes, new_codes = _codes(old.get(SYMBOLS)), _codes(new.get(SYMBOLS))
    old_tags, new_tags = _tagged(old.get(SYMBOLS)), _tagged(new.get(SYMBOLS))
    predecessors, gone = _predecessors(before, after)
    if STRATEGIES in new:
        found += [f"strategy {name}: the enabled strategy is removed from {STRATEGIES}" for name in gone]
    for name, strategy in after.items():
        if not strategy.get("enabled", True):
            continue
        previous = predecessors.get(name, {})
        families = _roots(strategy)
        if _static(previous) and not _static(strategy):
            bound = "; its contract family has no symbol until it binds" if families else ""
            found.append(f"strategy {name}: the last static symbol is removed{bound}")
        if previous.get("contract_families") and not families and not _static(strategy):
            found.append(f"strategy {name}: the last contract family is removed and no symbol is left")
        for root in sorted(families):
            if not _rooted(new_codes, root) and (_rooted(old_codes, root) or root not in _roots(previous)):
                found.append(f"strategy {name}: contract family {root} has no symbol left in {SYMBOLS}")
            if _listed(old.get(SYMBOL_LIST), root) and SYMBOL_LIST in new and not _listed(new[SYMBOL_LIST], root):
                found.append(f"strategy {name}: contract family {root} has no entry left in {SYMBOL_LIST}")
        if SYMBOL_LIST in new:
            for code, root in sorted(_continuous(strategy).items()):
                gone_month = _month_listed(old.get(SYMBOL_LIST), code) and not _month_listed(new[SYMBOL_LIST], code)
                if gone_month and _listed(new[SYMBOL_LIST], root):
                    found.append(f"strategy {name}: the month of {code} has no entry left in {SYMBOL_LIST}")
        if SYMBOLS in new:
            known = new_codes | old_codes | _entries(new.get(SYMBOL_LIST))
            for code in sorted(_plain_codes(strategy) - _plain_codes(previous) - known):
                found.append(f"strategy {name}: names {code}, which is in no symbols file")
        for code, root in sorted(_continuous(strategy).items()):
            bound_here = code in old_codes or code not in _continuous(previous)
            if code not in new_codes and bound_here and _rooted(new_codes, root):
                found.append(
                    f"strategy {name}: {code}, the continuous code of its contract family, is not in {SYMBOLS}; "
                    "the month it binds to takes its exchange, product type and point value from that entry"
                )
        if SYMBOLS in new:
            for tag in sorted(_tags(strategy) - new_tags):
                if tag in old_tags or tag not in _tags(previous):
                    found.append(f"strategy {name}: no symbol in {SYMBOLS} has the tag {tag}")
        for code in sorted(_named(strategy) & (old_codes - new_codes)):
            found.append(f"strategy {name}: still names {code}, which is removed from {SYMBOLS}")
    return found


def _git_loader(root: Path, ref: str) -> tuple[Loader, Lister]:
    subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{ref}^{{commit}}"], check=True, capture_output=True
    )

    def load(name: str) -> str | None:
        run = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{name}"], capture_output=True, text=True)
        return run.stdout if run.returncode == 0 else None

    def listing(pattern: str) -> list[str]:
        command = ["git", "-C", str(root), "ls-tree", "--name-only", ref, "--", os.path.dirname(pattern) + "/"]
        run = subprocess.run(command, capture_output=True, text=True, check=True)
        return fnmatch.filter(run.stdout.splitlines(), pattern)

    return load, listing


def _dir_loader(root: Path) -> tuple[Loader, Lister]:
    def load(name: str) -> str | None:
        return (root / name).read_text(encoding="utf-8") if (root / name).is_file() else None

    return load, lambda pattern: [path.relative_to(root).as_posix() for path in root.glob(pattern)]


def _list_lines(load: Loader, name: str, seen: set[str]) -> list[str] | None:
    """The entries of a symbols list, with the files it includes read in place."""
    text = None if name in seen else load(name)
    if text is None:
        return None
    seen.add(name)
    lines: list[str] = []
    for raw in text.splitlines():
        words = raw.split("#", 1)[0].split()
        if not words:
            continue
        if words[0] in ("@include", "include") and len(words) > 1:
            target = os.path.normpath(os.path.join(os.path.dirname(name), words[1]))
            lines += _list_lines(load, target, seen) or []
        else:
            lines.append(" ".join(words))
    return lines


def _documents(source: tuple[Loader, Lister]) -> dict[str, Any]:
    load, listing = source
    found = sorted(name for pattern in PATTERNS for name in listing(pattern) if not name.endswith(UNREAD))
    texts = {name: load(name) for name in (*FILES, *found)}
    documents = {name: yaml.safe_load(text) for name, text in texts.items() if text is not None}
    lines = _list_lines(load, SYMBOL_LIST, set())
    if lines is not None:
        documents[SYMBOL_LIST] = lines
    return documents


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="tree holding the new version")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--base", default="origin/main", help="git ref of the deployed version")
    source.add_argument("--base-dir", type=Path, help="directory holding the deployed version")
    parser.add_argument("--accept", action="append", default=[], help="a finding the owner accepts, verbatim")
    args = parser.parse_args(argv)
    try:
        source = _dir_loader(args.base_dir) if args.base_dir else _git_loader(args.root, args.base)
        old, new = _documents(source), _documents(_dir_loader(args.root))
        if not old:
            raise ValueError("the old version has none of the configuration files")
        removed = [f"{name}: {path}" for name in old for path in sorted(flatten(old[name]) - flatten(new.get(name)))]
        findings = [f for f in orphaned(old, new) if f not in args.accept]
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        yaml.YAMLError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"config-removal-check: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for line in removed:
        print(f"REMOVED {line}")
    for finding in findings:
        print(f"FINDING {finding}")
    print(f"config-removal-check: {len(removed)} removed, {len(findings)} findings")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
