#!/usr/bin/env python3
"""PreToolUse[Bash|Read|Grep|Glob|Edit|Write|NotebookEdit]: the two red lines that
remain after the 2026-12-09 autonomy change -- live trading and secrets.

Applies to EVERY session, main and subagent alike: these are the only actions
the owner reserved, so no role bypasses them. Everything else (git, prod host,
Do-NOT-Edit paths) is governed by CI gates and review, not by this hook.

A floor, not a sandbox: it reads the raw command text and the shell segments
that hook_common can attribute, and blocks on sight. A quoted mention
(`echo "hft run live"`) is blocked too -- a false positive here costs a
rephrase, a false negative costs real money or a leaked credential.
"""

import os
import re
import sys

from hook_common import _segments, _skip_prefix, block, read_event

# --- live trading ------------------------------------------------------------
_LIVE_CMD = re.compile(
    r"(?:\b(?:HFT_ORDER_MODE|HFT_MODE)\s*[=:]\s*[\"']?live\b)"
    r"|(?:\bhft(?:_platform)?\s+run\s+(?:[^|;&\n]*\s)?live\b)"
    r"|(?:\bhft(?:_platform)?\s+run\s+[^|;&\n]*--mode[ =]live\b)",
    re.IGNORECASE,
)
# Files whose CONTENT can arm live trading. Docs (.md) may describe the command.
_LIVE_CONFIG_SUFFIXES = (".yaml", ".yml", ".toml", ".sh", ".env", ".service", ".json", ".cfg", ".ini")
_LIVE_CONTENT = re.compile(
    r"(?:\b(?:HFT_ORDER_MODE|HFT_MODE)\s*[=:]\s*[\"']?live\b)|(?:^\s*order_mode\s*:\s*[\"']?live\b)",
    re.IGNORECASE | re.MULTILINE,
)

# --- secrets -----------------------------------------------------------------
_SECRET_FILE = re.compile(r"(?:^|/)\.env(?:\.(?!example\b|sample\b|template\b)[\w.-]+)?$|(?:^|/)config/settings\.py$")
_SECRET_TOKEN = re.compile(
    r"(?:^|[\s'\"=<>|;&(/])\.env(?:\.(?!example\b|sample\b|template\b)[\w.-]+)?(?=$|[\s'\"|;&)<>])"
    r"|config/settings\.py"
    r"|/proc/(?:\d+|self|\$\$?\w*)/environ"
    r"|\.Config\.Env"
)
_SECRET_VAR = re.compile(
    r"\$\{?(?:SHIOAJI_|HFT_FUBON_|HFT_)\w*(?:KEY|SECRET|PASS|PASSWORD|TOKEN|CERT|PERSON_ID|ACCOUNT)\w*"
)
_ENV_DUMPERS = {"env", "printenv", "export", "declare", "set", "compgen"}


def _dumps_environment(toks: list[str]) -> bool:
    """`env`, `printenv`, `export -p`, `set` with nothing to run: prints every variable."""
    i = _skip_prefix(toks)
    if i >= len(toks):
        # _skip_prefix consumed everything: a bare `env` / `env -0` lands here.
        return bool(toks) and os.path.basename(toks[0]) == "env"
    prog = os.path.basename(toks[i])
    rest = toks[i + 1 :]
    if prog == "printenv":
        return True
    if prog in ("export", "declare", "compgen"):
        return any(a in ("-p", "-x", "-e", "-v") for a in rest) or not rest
    if prog == "set":
        return not rest
    if prog in ("docker", "kubectl", "podman", "ssh"):
        return any(os.path.basename(t) in ("env", "printenv") for t in rest)
    return False


def _check_bash(cmd: str) -> None:
    if _LIVE_CMD.search(cmd):
        block(
            "[red-line] live trading is reserved for the owner: this command arms or starts live order "
            "flow (HFT_ORDER_MODE=live / hft run live). Ask the user to run it themselves."
        )
    if _SECRET_TOKEN.search(cmd) or _SECRET_VAR.search(cmd):
        block(
            "[red-line] secrets are reserved: this command reads a secret file (.env*, config/settings.py, "
            "/proc/*/environ, container env) or expands a credential variable. Use .env.example for names."
        )
    for toks in _segments(cmd):
        if _dumps_environment(toks) or (toks and os.path.basename(toks[0]) == "env" and len(toks) == 1):
            block(
                "[red-line] secrets are reserved: dumping the environment prints credentials. "
                "Name the one non-secret variable you need."
            )


def _path_of(ti: dict) -> str:
    return str(ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or "")


def main() -> None:
    e = read_event()
    tool = e.get("tool_name") or ""
    ti = e.get("tool_input") or {}
    if tool == "Bash":
        _check_bash(str(ti.get("command") or ""))
        sys.exit(0)
    path = _path_of(ti).replace("\\", "/")
    pattern = str(ti.get("pattern") or ti.get("glob") or "")
    if (path and _SECRET_FILE.search(path.rstrip("/"))) or (tool == "Glob" and _SECRET_FILE.search(pattern)):
        block(f"[red-line] secrets are reserved: {tool} on {path or pattern!r} would expose credentials.")
    if tool in ("Edit", "Write", "NotebookEdit") and path.endswith(_LIVE_CONFIG_SUFFIXES + ("Dockerfile",)):
        body = str(ti.get("content") or ti.get("new_string") or ti.get("new_source") or "")
        if _LIVE_CONTENT.search(body):
            block(f"[red-line] live trading is reserved: this write sets live order mode in {path}.")
    sys.exit(0)


main()
