#!/usr/bin/env python3
"""Every GitHub Actions run step that pipes must fail when any command in the pipe fails.

GitHub runs a step with no shell set as `bash -e {0}`: no pipefail. In
`make gate 2>&1 | tee gate.log` the exit status is tee's, so a red gate leaves the job
green (CI run 49147685826 logged "2 failed, 2 passed" and the job passed). A run step
that contains a pipeline is rejected unless its effective shell guarantees pipefail:

  * the step, job or workflow `shell:` (first one set wins) is `bash` (GitHub expands it
    to `bash --noprofile --norc -eo pipefail {0}`) or a template with `-o pipefail` or
    `-eo pipefail`, or
  * the script runs `set -o pipefail` / `set -euo pipefail` before the pipe.

Pipelines are found with a shell-aware scan. Quoted text, comments, heredoc bodies, `||`,
`>|`, case patterns, `[[ ]]` and `${...}` are not pipes; `$(...)`, backticks and
`( ... )` are scanned. Steps whose shell is not a POSIX shell (pwsh, powershell, cmd,
python, node, ruby, perl) and Windows-runner steps with no shell are skipped. A shell
given by an expression is treated as not guaranteeing pipefail. A command handed to another
interpreter as one quoted string (ssh host '...', bash -c '...') is not analysed.

Scans .github/workflows/*.yml|yaml and .github/actions/*/action.yml|yaml, or the files
named. Exit 0 pass, 1 findings, 2 usage error or unreadable or invalid YAML.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_EXPR = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_PIPEFAIL_TEMPLATE = re.compile(r"(?:^|\s)-[A-Za-z]*o\s+pipefail\b")
_SET_FLAGS = re.compile(r"[-+][A-Za-z]*o")
_NOT_POSIX = frozenset({"pwsh", "powershell", "cmd", "python", "python3", "node", "ruby", "perl"})
_LEADING = frozenset({"if", "then", "else", "elif", "do", "while", "until", "{", "!", "time"})
_WORD_END = " \t\n;&|()<>"
_HANDLERS = {
    "\\": "escape",
    "'": "single_quoted",
    '"': "double_quoted_word",
    "`": "backtick",
    "$": "dollar",
    "#": "hash",
    "\n": "newline",
    " ": "blank",
    "\t": "blank",
    "\r": "blank",
    ";": "semicolon",
    "&": "ampersand",
    "|": "bar",
    "<": "angle",
    ">": "angle",
    "(": "open_paren",
    ")": "close_paren",
}
_WORKFLOW_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml")
_ACTION_GLOBS = (".github/actions/*/action.yml", ".github/actions/*/action.yaml")


class Text(str):
    """A YAML scalar that remembers its 1-based line and whether it is a block scalar."""

    line: int
    literal: bool


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    pos: int
    quoted: bool = False


class Frame:
    """The word being built at one nesting level of the scan."""

    def __init__(self, closer: str | None, start: int) -> None:
        self.closer = closer
        self.start = start
        self.buf: list[str] = []
        self.quoted = False


class Scanner:
    """Tokenise a bash script just far enough to find pipes and `set -o pipefail`."""

    def __init__(self, text: str) -> None:
        self.s = text
        self.n = len(text)
        self.i = 0
        self.tokens: list[Token] = []
        self.heredocs: list[tuple[str, bool]] = []
        self.case_depth = 0
        self.pattern = False
        self.pending_case = False
        self.stmt_start = True
        self.in_dbl = False

    def scan(self) -> list[Token]:
        self.run(None)
        return self.tokens

    def emit(self, kind: str, text: str, pos: int, quoted: bool = False) -> None:
        self.tokens.append(Token(kind, text, pos, quoted))

    def end_statement(self) -> None:
        self.emit("sep", ";", self.i)
        self.stmt_start = True
        self.pending_case = False

    def flush(self, f: Frame) -> None:
        if f.buf or f.quoted:
            self.word("".join(f.buf), f.quoted, f.start)
        f.buf = []
        f.quoted = False

    def word(self, text: str, quoted: bool, pos: int) -> None:
        if self.pattern:
            if text == "esac" and not quoted:
                self.case_depth = max(0, self.case_depth - 1)
                self.pattern = False
                self.stmt_start = False
            return
        keyword = not quoted and self.stmt_start
        if keyword and text == "[[":
            self.in_dbl = True
        elif not quoted and text == "]]":
            self.in_dbl = False
        if keyword and text == "case":
            self.pending_case = True
        elif not quoted and self.pending_case and text == "in":
            self.pending_case = False
            self.case_depth += 1
            self.pattern = True
            self.stmt_start = False
            return
        elif keyword and text == "esac":
            self.case_depth = max(0, self.case_depth - 1)
        self.emit("word", text, pos, quoted)
        if not (keyword and text in _LEADING):
            self.stmt_start = False

    def nested(self, closer: str) -> None:
        saved = (self.case_depth, self.pattern, self.pending_case, self.stmt_start, self.in_dbl)
        self.case_depth, self.pattern, self.pending_case, self.stmt_start, self.in_dbl = 0, False, False, True, False
        self.emit("open", closer, self.i)
        self.run(closer)
        self.emit("close", closer, self.i)
        self.case_depth, self.pattern, self.pending_case, self.stmt_start, self.in_dbl = saved

    def skip_heredoc_bodies(self) -> None:
        for delim, strip in self.heredocs:
            while self.i < self.n:
                eol = self.s.find("\n", self.i)
                end = self.n if eol < 0 else eol
                line = self.s[self.i : end].rstrip("\r")
                self.i = end + 1 if eol >= 0 else self.n
                if (line.lstrip("\t") if strip else line) == delim:
                    break
        self.heredocs = []

    def read_heredoc_delim(self) -> None:
        s = self.s
        strip = s.startswith("-", self.i)
        self.i += strip
        while self.i < self.n and s[self.i] in " \t":
            self.i += 1
        out: list[str] = []
        while self.i < self.n and s[self.i] not in _WORD_END:
            c = s[self.i]
            if c in "'\"":
                end = s.find(c, self.i + 1)
                end = self.n - 1 if end < 0 else end
                out.append(s[self.i + 1 : end])
                self.i = end + 1
            elif c == "\\":
                out.append(s[self.i + 1 : self.i + 2])
                self.i += 2
            else:
                out.append(c)
                self.i += 1
        self.heredocs.append(("".join(out), strip))

    def skip_balanced(self, open_ch: str, close_ch: str) -> None:
        s = self.s
        depth = 1
        while self.i < self.n and depth:
            c = s[self.i]
            if c == "\\":
                self.i += 2
                continue
            if c in "'\"":
                end = s.find(c, self.i + 1)
                self.i = self.n if end < 0 else end + 1
                continue
            depth += (c == open_ch) - (c == close_ch)
            self.i += 1

    def double_quoted(self) -> None:
        s = self.s
        self.i += 1
        while self.i < self.n:
            c = s[self.i]
            if c == "\\":
                self.i += 2
            elif c == '"':
                self.i += 1
                return
            elif s.startswith("$((", self.i):
                self.i += 3
                self.skip_balanced("(", ")")
            elif s.startswith("$(", self.i):
                self.i += 2
                self.nested(")")
            elif s.startswith("${", self.i):
                self.i += 2
                self.skip_balanced("{", "}")
            elif c == "`":
                self.i += 1
                self.nested("`")
            else:
                self.i += 1

    def dollar(self, f: Frame, c: str) -> bool:
        s = self.s
        nxt = s[self.i + 1 : self.i + 2]
        if s.startswith("$((", self.i):
            self.i += 3
            self.skip_balanced("(", ")")
        elif nxt == "(":
            self.i += 2
            self.nested(")")
        elif nxt == "{":
            self.i += 2
            self.skip_balanced("{", "}")
        elif nxt == "'":
            end = self.i + 2
            while end < self.n and s[end] != "'":
                end += 2 if s[end] == "\\" else 1
            self.i = end + 1
        else:
            f.buf.append("$")
            self.i += 1
            return False
        f.quoted = True
        return False

    def newline(self, f: Frame, c: str) -> bool:
        self.flush(f)
        self.i += 1
        self.skip_heredoc_bodies()
        self.end_statement()
        return False

    def semicolon(self, f: Frame, c: str) -> bool:
        self.flush(f)
        if self.s.startswith(";;&", self.i):
            self.i += 3
            self.pattern = self.case_depth > 0
        elif self.s.startswith((";;", ";&"), self.i):
            self.i += 2
            self.pattern = self.case_depth > 0
        else:
            self.i += 1
        self.end_statement()
        return False

    def ampersand(self, f: Frame, c: str) -> bool:
        self.flush(f)
        if self.s.startswith("&>>", self.i):
            self.i += 3
        elif self.s.startswith("&>", self.i):
            self.i += 2
        else:
            self.i += 2 if self.s.startswith("&&", self.i) else 1
            self.end_statement()
        return False

    def bar(self, f: Frame, c: str) -> bool:
        self.flush(f)
        if self.s.startswith("||", self.i):
            self.i += 2
            self.end_statement()
        elif self.pattern or self.in_dbl:
            self.i += 1
        else:
            self.emit("pipe", "|", self.i)
            self.i += 2 if self.s.startswith("|&", self.i) else 1
            self.stmt_start = True
            self.pending_case = False
        return False

    def angle(self, f: Frame, c: str) -> bool:
        self.flush(f)
        if self.s.startswith("<<<", self.i):
            self.i += 3
        elif self.s.startswith("<<", self.i):
            self.i += 2
            self.read_heredoc_delim()
        elif self.s.startswith(c + "(", self.i):
            self.i += 2
            self.nested(")")
        else:
            self.i += 1
            if self.s[self.i : self.i + 1] in (">", "&", "|", "<"):
                self.i += 1
        return False

    def open_paren(self, f: Frame, c: str) -> bool:
        self.flush(f)
        if self.pattern:
            self.i += 1
        elif self.s.startswith("((", self.i) and self.stmt_start:
            self.i += 2
            self.skip_balanced("(", ")")
        else:
            self.i += 1
            self.nested(")")
        return False

    def close_paren(self, f: Frame, c: str) -> bool:
        self.flush(f)
        self.i += 1
        if self.pattern:
            self.pattern = False
            self.stmt_start = True
            return False
        return f.closer == ")"

    def hash(self, f: Frame, c: str) -> bool:
        if f.buf or f.quoted:
            f.buf.append(c)
            self.i += 1
            return False
        eol = self.s.find("\n", self.i)
        self.i = self.n if eol < 0 else eol
        return False

    def blank(self, f: Frame, c: str) -> bool:
        self.flush(f)
        self.i += 1
        return False

    def plain(self, f: Frame, c: str) -> bool:
        f.buf.append(c)
        self.i += 1
        return False

    def double_quoted_word(self, f: Frame, c: str) -> bool:
        self.double_quoted()
        f.quoted = True
        return False

    def backtick(self, f: Frame, c: str) -> bool:
        self.i += 1
        if f.closer == "`":
            self.flush(f)
            return True
        self.nested("`")
        f.quoted = True
        return False

    def escape(self, f: Frame, c: str) -> bool:
        if self.s.startswith("\n", self.i + 1):
            self.i += 2
            return False
        f.buf.append(self.s[self.i + 1 : self.i + 2])
        f.quoted = True
        self.i += 2
        return False

    def single_quoted(self, f: Frame, c: str) -> bool:
        end = self.s.find("'", self.i + 1)
        end = self.n - 1 if end < 0 else end
        f.buf.append(self.s[self.i + 1 : end])
        f.quoted = True
        self.i = end + 1
        return False

    def run(self, closer: str | None) -> None:
        f = Frame(closer, self.i)
        while self.i < self.n:
            c = self.s[self.i]
            if not f.buf and not f.quoted:
                f.start = self.i
            if getattr(self, _HANDLERS.get(c, "plain"))(f, c):
                return
        self.flush(f)


def _sets_pipefail(words: list[Token], current: bool) -> bool:
    texts = [w.text for w in words if not w.quoted]
    while texts and texts[0] in _LEADING:
        texts = texts[1:]
    if not texts or texts[0] != "set":
        return current
    args = texts[1:]
    state = current
    j = 0
    while j < len(args):
        if _SET_FLAGS.fullmatch(args[j]) and j + 1 < len(args):
            if args[j + 1] == "pipefail":
                state = args[j].startswith("-")
            j += 2
        else:
            j += 1
    return state


def pipe_offsets(script: str, guaranteed: bool = False) -> list[int]:
    """Character offsets of every pipe in script that runs with pipefail off."""
    state = guaranteed
    stack: list[bool] = []
    stmt: list[Token] = []
    found: list[int] = []
    for tok in Scanner(_EXPR.sub("__EXPR__", script)).scan():
        if tok.kind == "word":
            stmt.append(tok)
            continue
        state = _sets_pipefail(stmt, state)
        stmt = []
        if tok.kind == "open":
            stack.append(state)
        elif tok.kind == "close":
            state = stack.pop() if stack else state
        elif tok.kind == "pipe" and not state:
            found.append(tok.pos)
    return found


def shell_guarantees_pipefail(shell: str | None, runs_on: str | None = None) -> bool | None:
    """True: pipefail is on. False: off. None: not a POSIX shell, nothing to check."""
    if shell is None:
        return None if runs_on and "windows" in runs_on.lower() else False
    parts = shell.split()
    if not parts or "${{" in shell:
        return False
    name = parts[0].rsplit("/", 1)[-1]
    if name in _NOT_POSIX:
        return None
    if name == "bash" and len(parts) == 1:
        return True
    return bool(_PIPEFAIL_TEMPLATE.search(shell))


def _plain(node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        out = Text(node.value)
        out.line = node.start_mark.line + 1
        out.literal = node.style in ("|", ">")
        return out
    if isinstance(node, yaml.SequenceNode):
        return [_plain(n) for n in node.value]
    if isinstance(node, yaml.MappingNode):
        return {key.value: _plain(value) for key, value in node.value if isinstance(key, yaml.ScalarNode)}
    return None


def _default_shell(container: dict[str, Any]) -> str | None:
    defaults = container.get("defaults")
    run = defaults.get("run") if isinstance(defaults, dict) else None
    shell = run.get("shell") if isinstance(run, dict) else None
    return None if shell is None else str(shell)


def _runs_on(job: dict[str, Any]) -> str | None:
    value = job.get("runs-on")
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    if isinstance(value, dict):
        return " ".join(str(v) for v in value.values())
    return None if value is None else str(value)


def _step_findings(
    path: Path, where: str, step: Any, inherited: str | None, runs_on: str | None
) -> tuple[int, list[str]]:
    if not isinstance(step, dict) or "run" not in step:
        return 0, []
    run = step["run"]
    shell = str(step["shell"]) if step.get("shell") is not None else inherited
    verdict = shell_guarantees_pipefail(shell, runs_on)
    if verdict is None:
        return 1, []
    name = step.get("name") or step.get("id")
    label = f"{where} ({str(name)!r})" if name else where
    script = str(run)
    lines = sorted({script.count("\n", 0, off) + 1 for off in pipe_offsets(script, verdict)})
    base = run.line if getattr(run, "literal", False) else run.line - 1
    shown = shell or "bash -e {0}"
    return 1, [
        f"{path.as_posix()}:{base + n}: {label}: pipeline runs without pipefail (shell {shown!r})" for n in lines
    ]


def check_file(path: Path) -> tuple[int, list[str]]:
    """Return (run steps checked, findings) for one workflow or composite action file."""
    node = yaml.compose(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
    doc = _plain(node) if node is not None else None
    if not isinstance(doc, dict):
        raise ValueError("not a YAML mapping")
    checked = 0
    findings: list[str] = []
    jobs = doc.get("jobs")
    for job_id, job in jobs.items() if isinstance(jobs, dict) else []:
        if not isinstance(job, dict):
            continue
        inherited = _default_shell(job) or _default_shell(doc)
        steps = job.get("steps")
        for idx, step in enumerate(steps if isinstance(steps, list) else []):
            n, bad = _step_findings(path, f"job {job_id!r} step {idx + 1}", step, inherited, _runs_on(job))
            checked += n
            findings += bad
    runs = doc.get("runs")
    for idx, step in enumerate(runs.get("steps") or [] if isinstance(runs, dict) else []):
        n, bad = _step_findings(path, f"composite step {idx + 1}", step, None, None)
        checked += n
        findings += bad
    return checked, findings


def discover(root: Path) -> list[Path]:
    return sorted({p for pattern in (*_WORKFLOW_GLOBS, *_ACTION_GLOBS) for p in root.glob(pattern)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", type=Path, help="workflow or action files (default: all under --root)")
    parser.add_argument("--root", type=Path, default=Path("."), help="repository root to scan (default: .)")
    args = parser.parse_args(argv)
    files = args.files or discover(args.root)
    if not files:
        print(
            f"workflow-pipefail: no workflow files under {args.root.resolve()}; run from the repo root", file=sys.stderr
        )
        return 2
    checked = 0
    findings: list[str] = []
    for path in files:
        try:
            n, bad = check_file(path)
        except (OSError, yaml.YAMLError, ValueError) as exc:
            print(f"workflow-pipefail: cannot read {path}: {exc}", file=sys.stderr)
            return 2
        checked += n
        findings += bad
    for line in findings:
        print(line)
    if findings:
        print(
            "fix: set 'defaults: run: shell: bash -eo pipefail {0}' on the workflow, or 'set -o pipefail' before the pipe"
        )
    print(
        f"workflow-pipefail: {checked} run steps in {len(files)} files, {len(findings)} pipeline line(s) without pipefail"
    )
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
