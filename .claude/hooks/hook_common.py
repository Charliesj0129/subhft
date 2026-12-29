"""Shared helpers for Claude Code hooks. stdlib-only; never print secrets."""

import json
import os
import re
import shlex
import sys
from typing import Iterator

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*=")
# Wrapper commands, mapped to the options of theirs that take a SEPARATE value.
# Arity matters: `env -u GIT_CONFIG git commit` used to stop parsing at
# GIT_CONFIG and report no git invocation at all, which let a subagent run
# `timeout -s TERM 5 git reset --hard HEAD^` straight past the mutation guard.
# Skipping "anything that looks like a flag" is not enough -- the value is the
# token that does not look like one.
_WRAPPERS = {
    "command": {},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "time": {"-o", "--output", "-f", "--format"},
}
# Reserved words that can open a segment once a compound command is split on
# `;`, `&&`, `|` or a newline. The program is the token after them.
_SHELL_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{"})

# Interpreter forms whose real command lives inside a string argument.
# `bash -c 'git reset --hard HEAD^'` is THREE tokens after shlex, and the
# basename of each is "bash", "-c", and the entire payload -- so every parser
# below read it as a command that does not run git, and both the mutation guard
# and the review gate exited 0 on a destructive reset. The payload is re-parsed
# rather than pattern-matched, and a form whose payload cannot be located is
# reported unreadable instead of allowed.
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "ash", "busybox", "fish")
_SHELL_C = re.compile(r"^-[a-zA-Z]*c$")
_MAX_SHELL_DEPTH = 4
# `env -S '<cmd>'` is the same trick without a shell, and it was WORSE here:
# -S is genuinely an option-with-a-value, so the arity fix skipped its value
# correctly -- and the value is the entire command. `env -S 'git push'` reported
# no invocation AND no unreadable segment.
_PAYLOAD_OPTS = ("-S", "--split-string")


def read_event() -> dict:
    """The hook event, or {} when stdin is not a JSON object.

    Valid JSON that is not an object (`"not json at all"` parses to a str) got
    past the except: clause and every caller then died on `.get`. An unreadable
    event must degrade to "no event", not to a traceback -- a hook that crashes
    on its own input is a hook that gets uninstalled.
    """
    try:
        e = json.load(sys.stdin)
    except Exception:
        return {}
    return e if isinstance(e, dict) else {}


def project_root(start: str | None = None) -> str:
    """Nearest ancestor of `start` (default: cwd) that is a git checkout, else `start`.

    A checkout has a `.git` file (a worktree) or a `.git` directory with a HEAD. An empty `/tmp/.git` once made
    every directory below /tmp look like part of one repository.

    Markers and checkers used to be opened relative to the process cwd, so a tool
    call issued from `tests/` saw no delegation window at all and the scope guard
    allowed every write. The repository root, not the cwd, owns those files.
    """
    cur = os.path.abspath(start or os.getcwd())
    probe = cur
    while True:
        marker = os.path.join(probe, ".git")
        if os.path.isfile(marker) or os.path.exists(os.path.join(marker, "HEAD")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return cur
        probe = parent


def event_cwd(event: dict) -> str:
    """The directory the tool call runs in: the event's `cwd`, else the process cwd."""
    cwd = event.get("cwd")
    return cwd if isinstance(cwd, str) and os.path.isdir(cwd) else os.getcwd()


def block(reason: str) -> None:
    """PreToolUse: exit 2 denies the call; stderr goes back to the model."""
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def warn(reason: str) -> None:
    """PostToolUse: exit 2 is non-blocking feedback to the model."""
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def is_subagent(event: dict) -> bool:
    """Probe verdict 2026-07-14 (variant a): subagent tool calls carry
    `agent_type` (e.g. "hft-docs") and `agent_id` in the hook input; main-session
    calls have neither. session_id is SHARED between a session and its subagents,
    so session-identity comparison (variant b) is not usable."""
    return bool(event.get("agent_type"))


#: Where `_segments` cuts a command. A lone `&` is deliberately not here: see
#: _unreadable_by_shape for why it is handled by blocking rather than cutting.
_OPERATORS = re.compile(r"(?:\|\||&&|;|\||\n|\$\(|`)")


def _segments(cmd: str, _depth: int = 0) -> Iterator[list[str]]:
    """Yield the token list of each shell segment of a command string.

    Splitting on shell operators is what lets `a && git push` be seen as a git
    invocation while `echo "git push"` is not -- shlex drops the quotes, so a
    quoted mention lands inside a single token rather than at position 0.
    """
    for seg in _OPERATORS.split(cmd):
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        if not toks:
            continue
        # `bash -c "..."` and `env -S "..."` are flattened into the segments they
        # would actually run, so every consumer sees the real program at position
        # 0. Bounded,
        # because `bash -c "bash -c ..."` nests; past the bound the segment is
        # yielded intact and reported unreadable by unattributed_segments.
        if _depth < _MAX_SHELL_DEPTH:
            hidden, payload = _string_command(toks)
            if hidden and payload is not None:
                yield from _segments(payload, _depth + 1)
                continue
        yield toks


def _string_command(toks: list[str]) -> tuple[bool, str | None]:
    """(does this segment hide its real command in a string argument, and that string).

    Two shapes do it: ``<shell> -c '<cmd>'`` and ``env -S '<cmd>'``. Both put an
    entire command inside ONE shlex token, where no basename check can see it.

    ``(True, None)`` is the fail-closed answer: the form was recognised but the
    payload is not where a payload belongs, so the caller must treat the segment
    as unreadable rather than as a command that runs nothing. The wrapper chain
    is walked, so ``timeout 5 env -S '...'`` is found too.
    """
    i = 0
    while i < len(toks):
        # Reserved words are skipped here as in _skip_prefix: `do bash -c '...'`
        # was otherwise never flattened, and the payload stayed one token that
        # no basename check could see.
        if _ENV_ASSIGN.match(toks[i]) or toks[i] in _SHELL_KEYWORDS:
            i += 1
            continue
        base = os.path.basename(toks[i])
        if base in _SHELLS:
            for j in range(i + 1, len(toks)):
                if not _SHELL_C.match(toks[j]):
                    continue
                # `bash -c -- '<cmd>'` and `bash -c -x '<cmd>'` both RUN the
                # quoted command -- verified against bash itself. Taking the
                # token immediately after `-c` selected `--`/`-x`, flattened to
                # a segment containing no git, and reported nothing at all.
                k = j + 1
                while k < len(toks) and (toks[k] == "--" or toks[k].startswith("-")):
                    k += 1
                return True, toks[k] if k < len(toks) else None
            return False, None
        wrapper = _WRAPPERS.get(base)
        if wrapper is None:
            return False, None
        i += 1
        while i < len(toks):
            tok = toks[i]
            if tok == "--":
                i += 1
                break
            if tok in _PAYLOAD_OPTS:
                return True, toks[i + 1] if i + 1 < len(toks) else None
            name, sep, val = tok.partition("=")
            if sep and name in _PAYLOAD_OPTS:
                return True, val
            if tok in wrapper:
                i += 2
                continue
            if tok.startswith("-") or tok.replace(".", "").isdecimal():
                i += 1
                continue
            break
    return False, None


def _skip_prefix(toks: list[str]) -> int:
    """Index of the program name, past env assignments and wrapper commands.

    Loops rather than unwrapping once: `env LANG=C git push` put a NAME=value
    operand where the old code expected a flag, so it stopped there and reported
    no git invocation at all -- a bypass of BOTH this gate and the subagent
    mutation guard. `timeout 5 env A=b git push` nests the same trap.

    Shell reserved words are skipped for the same reason: splitting
    `for c in a b; do git merge-base $c HEAD; done` on `;` leaves a segment that
    opens with `do`. Stopping there made every git or gh command in a loop or
    conditional body unattributable, so read-only loops were denied while the
    real subcommand was never looked at.
    """
    i = 0
    while i < len(toks):
        if _ENV_ASSIGN.match(toks[i]) or toks[i] in _SHELL_KEYWORDS:
            i += 1
            continue
        wrapper = _WRAPPERS.get(os.path.basename(toks[i]))
        if wrapper is not None:
            i += 1
            # The wrapper's own options, then `env -i` / `timeout 5` operands.
            # `--opt=value` carries its value inside the token; `--opt value`
            # does not, so the next token is consumed rather than inspected.
            while i < len(toks):
                tok = toks[i]
                if tok == "--":
                    i += 1
                    break
                if tok in wrapper:
                    i += 2
                    continue
                if tok.startswith("-") or tok.replace(".", "").isdecimal():
                    i += 1
                    continue
                break
            continue
        break
    return i
