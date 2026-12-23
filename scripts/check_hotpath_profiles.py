"""Refuse shipped hot-path profiles that cannot pair the R47 lockstep (see hft_platform.hotpath.profile_guard).

For every compose service that sets HFT_ORDER_MODE, the effective hot-path mode (a literal HFT_HOTPATH_MODE in
the service, else config/live/hotpath.yaml) is checked against every order mode that service can run with.
A value written as ${VAR:-default} or ${VAR} is operator-selectable, so all of sim, live and disabled are
checked: a shipped active hot path must hold whatever the operator picks. The yaml alone is also checked
with the default order mode sim against the live strategy registry.

--env-file checks one deployment environment (only HFT_ORDER_MODE, HFT_HOTPATH_MODE, HFT_MD_WORKERS and
HFT_BROKER are read; no value is printed). --order-mode/--hotpath-mode/--md-workers/--broker override it.

Exit 0 = no findings, 1 = findings, 2 = usage or unreadable input.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hft_platform.hotpath.profile_guard import (
    ORDER_MODES,
    hotpath_profile_problems,
    r47_pairable_ids,
)

KEYS = ("HFT_ORDER_MODE", "HFT_HOTPATH_MODE", "HFT_MD_WORKERS", "HFT_BROKER", "HFT_MODE")
_EXPANSION = re.compile(r"^\$\{(?P<var>[A-Z0-9_]+)(?::?-(?P<default>[^}]*))?\}$")


class InputError(Exception):
    pass


def _load_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise InputError(f"{path}: {exc}") from exc


def hotpath_yaml_mode(path: Path) -> str:
    if not path.exists():
        return "off"
    data = _load_yaml(path) or {}
    if not isinstance(data, dict):
        raise InputError(f"{path} must hold a mapping")
    return str(data.get("mode", "off"))


def registry_ids(path: Path) -> list[str]:
    data = _load_yaml(path) or {}
    entries = data.get("strategies", []) if isinstance(data, dict) else []
    return r47_pairable_ids(entries if isinstance(entries, list) else [])


def _environment(service: dict) -> dict[str, str]:
    raw = service.get("environment") or {}
    env: dict[str, str] = {}
    if isinstance(raw, dict):
        env = {str(k): "" if v is None else str(v) for k, v in raw.items()}
    elif isinstance(raw, list):
        for item in raw:
            key, _, value = str(item).partition("=")
            env[key.strip()] = value.strip()
    return env


def _choices(value: str | None, allowed: tuple[str, ...], unset: str) -> list[str]:
    """The values a compose entry can take: a literal is fixed, an expansion is operator-selectable."""
    if value is None:
        return [unset]
    match = _EXPANSION.match(value)
    if match is None:
        return [value]
    return sorted({*(allowed or ()), match.group("default") or unset} - {""}) or [unset]


def compose_findings(compose: Path, yaml_mode: str, ids: list[str]) -> list[str]:
    data = _load_yaml(compose) or {}
    services = data.get("services", {}) if isinstance(data, dict) else {}
    findings = []
    for name, service in sorted((services or {}).items()):
        if not isinstance(service, dict):
            continue
        env = _environment(service)
        if "HFT_ORDER_MODE" not in env:
            continue
        hot_modes = _choices(env.get("HFT_HOTPATH_MODE"), (), yaml_mode)
        workers = _choices(env.get("HFT_MD_WORKERS"), (), "0")
        brokers = _choices(env.get("HFT_BROKER"), (), "shioaji")
        hft_modes = _choices(env.get("HFT_MODE"), ("sim", "real", "live"), "")
        for hot in hot_modes:
            for order in _choices(env["HFT_ORDER_MODE"], ORDER_MODES, "sim"):
                for worker in workers:
                    for broker in brokers:
                        for hft_mode in hft_modes:
                            for problem in hotpath_profile_problems(
                                hotpath_mode=hot,
                                order_mode=order,
                                strategy_ids=ids,
                                md_workers=_int(worker),
                                broker=broker,
                                hft_mode=hft_mode,
                            ):
                                findings.append(f"{compose.name}:{name}: {problem}")
    return findings


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


def read_env_file(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise InputError(f"{path}: {exc}") from exc
    env = {}
    for line in lines:
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() in KEYS:
            env[key.strip()] = value.strip().strip("'\"")
    return env


def check(args: argparse.Namespace) -> list[str]:
    root = Path(args.root)
    hotpath_path = root / args.hotpath_config
    yaml_mode = hotpath_yaml_mode(hotpath_path)
    ids = registry_ids(root / args.strategies)
    findings = [
        f"{args.hotpath_config}: {p}"
        for p in hotpath_profile_problems(hotpath_mode=yaml_mode, order_mode="sim", strategy_ids=ids)
    ]
    composes = [root / c for c in args.compose] if args.compose else sorted(root.glob("docker-compose*.yml"))
    for compose in composes:
        findings.extend(compose_findings(compose, yaml_mode, ids))
    env = read_env_file(Path(args.env_file)) if args.env_file else {}
    overrides = {
        "HFT_ORDER_MODE": args.order_mode,
        "HFT_HOTPATH_MODE": args.hotpath_mode,
        "HFT_MD_WORKERS": args.md_workers,
        "HFT_BROKER": args.broker,
    }
    env.update({k: v for k, v in overrides.items() if v is not None})
    if env:
        for problem in hotpath_profile_problems(
            hotpath_mode=env.get("HFT_HOTPATH_MODE") or yaml_mode,
            order_mode=env.get("HFT_ORDER_MODE") or "sim",
            strategy_ids=ids,
            md_workers=_int(env.get("HFT_MD_WORKERS") or "0"),
            broker=env.get("HFT_BROKER") or "shioaji",
            hft_mode=env.get("HFT_MODE") or "",
        ):
            findings.append(f"deployment environment: {problem}")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(ROOT), help="repository root holding the profiles")
    parser.add_argument("--hotpath-config", default="config/live/hotpath.yaml")
    parser.add_argument("--strategies", default="config/live/strategies.yaml")
    parser.add_argument("--compose", action="append", help="compose file relative to --root (default: all)")
    parser.add_argument("--env-file", help="deployment env file; only the four HFT_ keys above are read")
    parser.add_argument("--order-mode")
    parser.add_argument("--hotpath-mode")
    parser.add_argument("--md-workers")
    parser.add_argument("--broker")
    args = parser.parse_args(argv)
    try:
        findings = check(args)
    except InputError as exc:
        sys.stderr.write(f"check_hotpath_profiles: {exc}\n")
        return 2
    for finding in findings:
        sys.stdout.write(f"HOTPATH-PROFILE: {finding}\n")
    if findings:
        sys.stdout.write(f"{len(findings)} invalid hot-path combination(s)\n")
        return 1
    sys.stdout.write("hot-path profiles OK\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
