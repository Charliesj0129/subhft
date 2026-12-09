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
# Global options that take a separate value argument, per tool.
_GIT_OPTS_WITH_VALUE = {"-C", "-c", "--namespace", "--work-tree", "--git-dir", "--exec-path"}
_GH_OPTS_WITH_VALUE = {"-R", "--repo", "--hostname"}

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

# Options and environment variables that point git at ANOTHER repository. The
# gate resolves HEAD in the session's cwd, so a command carrying one of these
# publishes objects that were never the ones under review. `-C` is deliberately
# absent: its value is captured and honoured rather than refused.
_GIT_REPO_SELECTORS = ("--git-dir", "--work-tree", "--namespace")
_GIT_REPO_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_NAMESPACE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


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
    """Nearest ancestor of `start` (default: cwd) holding a `.git` entry, else `start`.

    Markers and checkers used to be opened relative to the process cwd, so a tool
    call issued from `tests/` saw no delegation window at all and the scope guard
    allowed every write. The repository root, not the cwd, owns those files.
    """
    cur = os.path.abspath(start or os.getcwd())
    probe = cur
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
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
    print(reason, file=sys.stderr)
    sys.exit(2)


def warn(reason: str) -> None:
    """PostToolUse: exit 2 is non-blocking feedback to the model."""
    print(reason, file=sys.stderr)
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
_GIT_OR_GH = re.compile(r"(?<![\w.-])(?:git|gh)(?![\w-])")
#: An `&` that is not part of `&&` or a redirection, read without regard to quotes.
_ANY_AMPERSAND = re.compile(r"(?<![&<>])&(?![&>])")


def _bare_ampersands(seg: str) -> list[int]:
    """Positions of each `&` in `seg` that bash would read as a background operator.

    Skipped: an `&` inside single quotes, double quotes or `$'...'`, an escaped
    one, and one that belongs to a redirection (`2>&1`, `>&2`, `<&3`, `&>file`,
    where the `<` or `>` is itself unquoted and unescaped). Parameter
    expansions such as `${x:-a&b}` are not modelled, so their `&` is listed.
    Only _unreadable_by_shape reads this, and a wrong answer there can only add or
    skip an extra block, never hide a command (see its docstring).
    """
    found: list[int] = []
    quote = ""
    dollar = redirect = -2
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == "\\" and quote != "'":
            i += 1
        elif quote:
            if c == quote[-1]:
                quote = ""
        elif c == "'":
            quote = "$'" if dollar == i - 1 else "'"
        elif c == '"':
            quote = c
        elif c == "$":
            dollar = i
        elif c in "<>":
            redirect = i
        elif c == "&" and redirect != i - 1 and not seg.startswith("&>", i):
            found.append(i)
        i += 1
    return found


def _unreadable_by_shape(cmd: str, _depth: int = 0) -> Iterator[str]:
    """Segments naming git or gh whose shape the parser cannot read, each with the reason.

    Two shapes, both found by the Codex review of PR #718:

    - Git or gh after a background operator (`a & git ...`). `_segments` reads
      `git status & git reset --hard` as one `git status` and never sees the
      reset. Cutting the segment at the `&` was tried and failed four review
      rounds in a row: every `&` the cut misread (quoted, after `\\>`, inside
      `${...}`) removed a git command from its segment, and an unseen command
      passes.
    - Quotes that do not balance around an `&`. `_segments` cuts on `;`, `|`
      and newlines without looking at quotes, so
      `git log --grep 'a;b' & git reset --hard` leaves the piece
      `b' & git reset --hard`, whose quote now opens instead of closing and
      hides the `&`. In such a piece any `&` before git or gh counts, quoted
      or not. An odd quote alone is not enough: `git grep "a|b"` leaves one in
      every piece, and 636 of 20,091 recorded commands had that shape. Only
      `&` needs this, because `;`, `|` and newlines are always cut.

    Nothing is cut here. `_segments` reads every segment as before, and this
    only adds reasons to call one unreadable, so a mistake here can add a block
    or miss an extra one but cannot make a blocked command pass. String
    commands (`bash -c '...'`) are followed the same way `_segments` follows
    them.
    """
    for seg in _OPERATORS.split(cmd):
        if not _GIT_OR_GH.search(seg):
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            # Any `&` at all: the odd quote makes the quote state unknowable.
            if any(_GIT_OR_GH.search(seg, m.end()) for m in _ANY_AMPERSAND.finditer(seg)):
                yield f"{seg.strip()}  [quotes do not balance around a background operator `&`]"
            continue
        amps = _bare_ampersands(seg)
        if amps and _GIT_OR_GH.search(seg, amps[0] + 1):
            yield f"{seg.strip()}  [git or gh after a background operator `&`]"
            continue
        if toks and _depth < _MAX_SHELL_DEPTH:
            hidden, payload = _string_command(toks)
            if hidden and payload is not None:
                yield from _unreadable_by_shape(payload, _depth + 1)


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
            if tok.startswith("-") or tok.replace(".", "").isdigit():
                i += 1
                continue
            break
    return False, None


def _repo_selectors(toks: list[str], i: int) -> list[str]:
    """Tokens in this segment that aim git at a repository other than `cwd`.

    Only the GLOBAL option span is scanned -- the tokens between the program and
    the subcommand. `git rev-parse --git-dir` is a read of this repository and
    must stay allowed; `git --git-dir=/other push` is a publish from another one
    and must not.
    """
    found = [t for t in toks[:i] if _ENV_ASSIGN.match(t) and t.split("=", 1)[0] in _GIT_REPO_ENV]
    j = i + 1
    while j < len(toks) and toks[j].startswith("-"):
        if toks[j].split("=", 1)[0] in _GIT_REPO_SELECTORS:
            found.append(toks[j])
        j += 2 if toks[j] in _GIT_OPTS_WITH_VALUE else 1
    return found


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
                if tok.startswith("-") or tok.replace(".", "").isdigit():
                    i += 1
                    continue
                break
            continue
        break
    return i


def unattributed_segments(cmd: str) -> list[str]:
    """Segments naming git/gh somewhere that the parser could not attribute.

    The parser is a floor, not a sandbox, and its docstring says so. But there
    is a difference between "this command does not run git" and "this command
    runs git in a shape I could not read", and returning an empty iterator for
    both is what turned an arity bug into a silent bypass. Callers decide what
    to do; both of ours block, because not knowing what is about to run is the
    state that must not pass.
    """
    out = list(_unreadable_by_shape(cmd))
    for toks in _segments(cmd):
        # A string-command form reaching here is one _segments could not flatten.
        if _string_command(toks)[0]:
            out.append(" ".join(toks))
            continue
        i = _skip_prefix(toks)
        if i < len(toks) and os.path.basename(toks[i]) == "git":
            selectors = _repo_selectors(toks, i)
            if selectors:
                out.append(f"{' '.join(toks)}  [aims git elsewhere: {' '.join(selectors)}]")
            continue
        if i < len(toks) and os.path.basename(toks[i]) == "gh":
            continue
        if any(os.path.basename(t) in ("git", "gh") for t in toks[i:]):
            out.append(" ".join(toks))
    return out


def _skip_global_options(toks: list[str], i: int, with_value: set[str]) -> tuple[int, str | None]:
    """(index of the first non-option token, value of a -C/--repo style option).

    The `-C <dir>` value is returned rather than discarded: a push resolved in
    the session's cwd while git publishes another worktree's HEAD would attest
    the wrong objects entirely.
    """
    cwd: str | None = None
    while i < len(toks) and toks[i].startswith("-"):
        if toks[i] == "-C" and i + 1 < len(toks):
            cwd = toks[i + 1]
        elif toks[i].startswith("-C") and len(toks[i]) > 2:
            cwd = toks[i][2:]
        i += 2 if toks[i] in with_value else 1
    return i, cwd


def flag_value(toks: list[str], names: tuple[str, ...]) -> str | None:
    """Value of the first of `names` found ANYWHERE in `toks`.

    Positional-then-option is a valid gh form (`gh pr merge 460 --repo o/n`), so
    the repository cannot be recovered by walking leading options alone -- which
    is how `--repo` came back None from a command that plainly carried one.
    """
    for j, tok in enumerate(toks):
        if tok in names and j + 1 < len(toks):
            return toks[j + 1]
        for n in names:
            if tok.startswith(f"{n}="):
                return tok.split("=", 1)[1]
    return None


def git_invocations(cmd: str) -> Iterator[tuple[str, list[str], str | None]]:
    """Yield (subcommand, rest_tokens, cwd_override) for each git invocation.

    Global options are skipped, so `git -C /repo push` and `git -c k=v push`
    both yield a "push" -- a raw `\\bgit\\s+push\\b` regex sees neither. `-C`'s
    value comes back with it, because the directory git operates on decides
    which HEAD is being published.

    This is a floor, not a sandbox: indirection like `g=git; $g push` is out of
    scope. The orchestrator reviews diffs regardless.
    """
    for toks in _segments(cmd):
        i = _skip_prefix(toks)
        if i >= len(toks) or os.path.basename(toks[i]) != "git":
            continue
        i, cwd = _skip_global_options(toks, i + 1, _GIT_OPTS_WITH_VALUE)
        if i < len(toks):
            yield toks[i], toks[i + 1 :], cwd


def gh_invocations(cmd: str) -> Iterator[tuple[str, str, list[str], str | None]]:
    """Yield (group, subcommand, rest_tokens, repo) for each `gh` invocation.

    `gh --repo owner/name pr merge 460` yields ("pr", "merge", ["460"],
    "owner/name"). A bare `gh pr` with no subcommand yields ("pr", "", [], None).

    The repository is RETURNED, not discarded. `gh` acts server-side on whatever
    `--repo` names, while the gate resolves the PR head in the session's cwd: a
    discarded `--repo` let a reviewed PR in this repository authorize the merge
    of an entirely different, unreviewed PR somewhere else.
    """
    for toks in _segments(cmd):
        i = _skip_prefix(toks)
        if i >= len(toks) or os.path.basename(toks[i]) != "gh":
            continue
        repo = flag_value(toks[i + 1 :], ("-R", "--repo"))
        i, _ = _skip_global_options(toks, i + 1, _GH_OPTS_WITH_VALUE)
        if i >= len(toks):
            continue
        group = toks[i]
        j, _ = _skip_global_options(toks, i + 1, _GH_OPTS_WITH_VALUE)
        sub = toks[j] if j < len(toks) else ""
        yield group, sub, toks[j + 1 :], repo
