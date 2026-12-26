"""CI-parity gate: a branch that is green locally must not be red in CI for want of a make target.

`make ci` is the local approximation of CI and it drifted. PR #764 was green locally and red in CI on
integration tests, alert-rules-test and the perf gate, because CI ran make targets that `make ci` never touched.
This gate compares the two mechanically.

  * CI side: every `make <target>` in a `run:` step of .github/workflows/ci.yml that runs on a pull_request.
    Job and step `if:` expressions are evaluated for that event; an expression this script cannot
    decide counts as running, so a gap can only widen the CI side, never hide.
  * Local side: the closure of `make pr-ready` in the Makefile: its prerequisites plus every
    `$(MAKE) <target>` in the recipes it reaches.
  * A CI target outside the closure must be listed, with a reason, in
    scripts/ci_local_parity_allowlist.toml. `make pr-ready` runs this script with --report-skipped, which
    prints one loud SKIPPED line per entry, so a target pr-ready does not run is never a silent pass.
  * An allowlist entry that CI no longer runs, or that pr-ready now reaches, is stale and fails the gate.

Exit 0 pass, 1 findings, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import yaml

WORKFLOW = Path(".github/workflows/ci.yml")
MAKEFILE = Path("Makefile")
ALLOWLIST = Path("scripts/ci_local_parity_allowlist.toml")
ROOT_TARGET = "pr-ready"
MIN_REASON_CHARS = 20
EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2
PULL_REQUEST_CONTEXT = {"github.event_name": "pull_request", "github.ref": "refs/pull/0/merge"}
REPORT_CALL = re.compile(r"check_ci_local_parity\.py\b.*--report-skipped")

HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIRECT = re.compile(r"^(?:\d*[<>]|&>)")
TARGET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+/-]*$")
LEADING_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "time", "{", "("}
MAKE_WORDS = {"make", "gmake", "$(MAKE)", "${MAKE}"}
FOREIGN_FLAGS = {"-C", "-f", "--directory", "--file"}
VALUE_FLAGS = FOREIGN_FLAGS | {"-I", "-o", "-W", "--include-dir", "--old-file", "--what-if"}
MAKEFILE_ASSIGN = re.compile(r"^(?:export\s+|override\s+)*([A-Za-z_][A-Za-z0-9_]*)\s*(\?=|::=|:=|\+=|=)\s*(.*)$")
MAKEFILE_RULE = re.compile(r"^([^\s#:=$][^:=#$]*?)\s*::?(?!=)\s*(.*)$")
TARGET_SPECIFIC_VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*(?:\?|:|\+)?=")
VARIABLE_REF = re.compile(r"\$\(([A-Za-z_][A-Za-z0-9_]*)\)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
DOLLAR_ESCAPE = "\x00"


def logical_lines(script: str, keep_tabs: bool = False) -> list[str]:
    lines: list[str] = []
    pending = ""
    heredoc = ""
    for raw in script.splitlines():
        if heredoc:
            if raw.strip() == heredoc:
                heredoc = ""
            continue
        if raw.endswith("\\"):
            pending += raw[:-1] + " "
            continue
        line = pending + raw
        pending = ""
        found = HEREDOC.search(line)
        if found and not keep_tabs:
            heredoc = found.group(2)
        lines.append(line)
    if pending:
        lines.append(pending)
    return lines


def closing_index(line: str, opener: int) -> int:
    open_ch = line[opener]
    close_ch = ")" if open_ch == "(" else "}"
    depth = 0
    for idx in range(opener, len(line)):
        if line[idx] == open_ch:
            depth += 1
        elif line[idx] == close_ch:
            depth -= 1
            if depth == 0:
                return idx + 1
    return len(line)


def split_commands(line: str) -> list[list[str]]:
    commands: list[list[str]] = []
    words: list[str] = []
    word: list[str] = []
    in_word = False
    quote = ""
    i = 0

    def end_word() -> None:
        nonlocal in_word
        if in_word:
            words.append("".join(word))
        word.clear()
        in_word = False

    def end_command() -> None:
        end_word()
        if words:
            commands.append(list(words))
        words.clear()

    while i < len(line):
        ch = line[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < len(line):
                i += 1
                word.append(line[i])
            else:
                word.append(ch)
        elif ch in "'\"":
            quote, in_word = ch, True
        elif ch == "\\" and i + 1 < len(line):
            i += 1
            word.append(line[i])
            in_word = True
        elif ch == "$" and line[i + 1 : i + 2] in ("(", "{"):
            end = closing_index(line, i + 1)
            word.append(line[i:end])
            in_word = True
            i = end - 1
        elif ch == "#" and not in_word:
            break
        elif ch in ";&|":
            end_command()
        elif ch.isspace():
            end_word()
        else:
            word.append(ch)
            in_word = True
        i += 1
    end_command()
    return commands


@dataclass
class MakeCall:
    targets: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    foreign: bool = False


def parse_make_args(args: list[str]) -> MakeCall:
    call = MakeCall()
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if REDIRECT.match(word):
            break
        if word in ("-j", "--jobs") and i < len(args) and args[i].isdecimal():
            i += 1
        elif word in VALUE_FLAGS:
            call.foreign = call.foreign or word in FOREIGN_FLAGS
            i += 1
        elif word.startswith(("--directory=", "--file=")) or (word.startswith(("-C", "-f")) and len(word) > 2):
            call.foreign = True
        elif word.startswith("-") or ASSIGNMENT.match(word):
            continue
        elif "$" in word or not TARGET.match(word):
            call.unresolved.append(word)
        else:
            call.targets.append(word)
    return call


def make_calls(line: str) -> list[MakeCall]:
    calls: list[MakeCall] = []
    for words in split_commands(line):
        i = 0
        while i < len(words) and (words[i] in LEADING_KEYWORDS or ASSIGNMENT.match(words[i])):
            i += 1
        if i < len(words) and words[i].lstrip("@-+(") in MAKE_WORDS:
            calls.append(parse_make_args(words[i + 1 :]))
    return calls


class Unsupported(Exception):
    pass


EXPR_TOKEN = re.compile(
    r"\s*(?:(&&|\|\||==|!=|<=|>=|<|>|!|\(|\)|,)|'((?:[^']|'')*)'|(\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z0-9_.*-]*))"
)


def strip_expression(text: str) -> str:
    text = text.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    if "${{" in text:
        raise Unsupported(text)
    return text.strip()


def tokenize_expression(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while text[pos:].strip():
        found = EXPR_TOKEN.match(text, pos)
        if not found:
            raise Unsupported(text[pos:])
        pos = found.end()
        op, string, number, name = found.groups()
        if op:
            tokens.append(("op", op))
        elif string is not None:
            tokens.append(("str", string.replace("''", "'")))
        elif number:
            tokens.append(("str", number))
        else:
            tokens.append(("name", name))
    return tokens


def truth(value: object) -> bool | None:
    return None if value is None else bool(value)


def normalize(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).lower()


class Evaluator:
    def __init__(self, tokens: list[tuple[str, str]], context: dict[str, str]) -> None:
        self.tokens = tokens
        self.context = context
        self.pos = 0

    def peek(self) -> tuple[str, str]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ("end", "")

    def accept(self, op: str) -> bool:
        if self.peek() == ("op", op):
            self.pos += 1
            return True
        return False

    def run(self) -> bool | None:
        value = truth(self.disjunction())
        if self.pos != len(self.tokens):
            raise Unsupported("trailing tokens")
        return value

    def disjunction(self) -> object:
        value = self.conjunction()
        while self.accept("||"):
            left, right = truth(value), truth(self.conjunction())
            value = True if (left is True or right is True) else (None if None in (left, right) else False)
        return value

    def conjunction(self) -> object:
        value = self.comparison()
        while self.accept("&&"):
            left, right = truth(value), truth(self.comparison())
            value = False if (left is False or right is False) else (None if None in (left, right) else True)
        return value

    def comparison(self) -> object:
        left = self.unary()
        kind, op = self.peek()
        if kind != "op" or op not in ("==", "!=", "<", ">", "<=", ">="):
            return left
        self.pos += 1
        right = self.unary()
        if left is None or right is None or op not in ("==", "!="):
            return None
        same = normalize(left) == normalize(right)
        return same if op == "==" else not same

    def unary(self) -> object:
        if self.accept("!"):
            value = truth(self.unary())
            return None if value is None else not value
        return self.primary()

    def primary(self) -> object:
        kind, text = self.peek()
        self.pos += 1
        if kind == "op" and text == "(":
            value = self.disjunction()
            if not self.accept(")"):
                raise Unsupported("missing )")
            return value
        if kind == "str":
            return text
        if kind != "name":
            raise Unsupported(text)
        if self.accept("("):
            return self.call(text)
        return self.lookup(text)

    def call(self, name: str) -> object:
        if not self.accept(")"):
            self.disjunction()
            while self.accept(","):
                self.disjunction()
            if not self.accept(")"):
                raise Unsupported("missing )")
        return True if name == "always" else None

    def lookup(self, name: str) -> object:
        literals: dict[str, object] = {"true": True, "false": False, "null": ""}
        if name in literals:
            return literals[name]
        if name in self.context:
            return self.context[name]
        if name.startswith("inputs."):
            return ""
        return None


def condition_may_run(condition: object) -> bool:
    if isinstance(condition, bool):
        return condition
    if not isinstance(condition, str):
        return True
    try:
        return Evaluator(tokenize_expression(strip_expression(condition)), PULL_REQUEST_CONTEXT).run() is not False
    except Unsupported:
        return True


@dataclass(frozen=True)
class CiMake:
    target: str
    where: str


def runs_on_pull_request(workflow: dict) -> bool:
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        return triggers == "pull_request"
    if isinstance(triggers, list):
        return "pull_request" in triggers
    return isinstance(triggers, dict) and "pull_request" in triggers


def ci_invocations(workflow: dict) -> tuple[list[CiMake], list[str]]:
    found: list[CiMake] = []
    problems: list[str] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict) or not condition_may_run(job.get("if", True)):
            continue
        for index, step in enumerate(job.get("steps") or []):
            if not isinstance(step, dict) or "run" not in step or not condition_may_run(step.get("if", True)):
                continue
            where = f"job {job_id}, step {step.get('name') or index + 1}"
            for line in logical_lines(str(step["run"])):
                for call in make_calls(line):
                    if call.foreign:
                        problems.append(f"{where}: make with -C/-f targets another makefile; compare it by hand")
                    problems.extend(f"{where}: cannot read make argument {word!r}" for word in call.unresolved)
                    found.extend(CiMake(target, where) for target in call.targets)
    return found, problems


@dataclass
class Rule:
    prereqs: list[str] = field(default_factory=list)
    recipe: list[str] = field(default_factory=list)


@dataclass
class Makefile:
    rules: dict[str, Rule] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)

    def expand(self, text: str, depth: int = 0) -> str:
        def substitute(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            if name not in self.variables or depth >= 10:
                return match.group(0)
            return self.expand(self.variables[name], depth + 1)

        return VARIABLE_REF.sub(substitute, text.replace("$$", DOLLAR_ESCAPE)).replace(DOLLAR_ESCAPE, "$")


def parse_makefile(text: str) -> Makefile:
    mk = Makefile()
    current: list[str] = []
    for line in logical_lines(text, keep_tabs=True):
        if line.startswith("\t"):
            for name in current:
                mk.rules[name].recipe.append(line[1:])
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        current = []
        assign = MAKEFILE_ASSIGN.match(stripped)
        if assign:
            name, op, value = assign.groups()
            value = re.split(r"\s#", value)[0].strip()
            if op == "?=" and name in mk.variables:
                continue
            mk.variables[name] = f"{mk.variables[name]} {value}" if op == "+=" and name in mk.variables else value
            continue
        rule = MAKEFILE_RULE.match(stripped)
        if not rule or TARGET_SPECIFIC_VAR.match(rule.group(2)):
            continue
        head, tail = rule.groups()
        names = [n for n in head.split() if not n.startswith(".") and "%" not in n]
        deps, _, inline = re.split(r"(?:^|\s)#", tail)[0].partition(";")
        prereqs = [p for p in deps.replace("|", " ").split() if p]
        for name in names:
            entry = mk.rules.setdefault(name, Rule())
            entry.prereqs.extend(prereqs)
            if inline.strip():
                entry.recipe.append(inline.strip())
        current = names
    return mk


@dataclass
class Closure:
    targets: set[str] = field(default_factory=set)
    recipes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def closure(mk: Makefile, root: str) -> Closure:
    out = Closure()
    stack = [root]
    while stack:
        name = stack.pop()
        if name in out.targets:
            continue
        out.targets.add(name)
        rule = mk.rules.get(name)
        if rule is None:
            continue
        for prereq in rule.prereqs:
            expanded = mk.expand(prereq).split()
            if any("$" in word for word in expanded):
                out.problems.append(f"make target {name}: cannot resolve prerequisite {prereq!r}")
            stack.extend(expanded)
        for recipe_line in rule.recipe:
            expanded_line = mk.expand(recipe_line)
            out.recipes.append(expanded_line)
            for call in make_calls(expanded_line):
                out.problems.extend(
                    f"make target {name}: cannot resolve $(MAKE) argument {word!r}" for word in call.unresolved
                )
                stack.extend(call.targets)
    return out


def load_allowlist(path: Path) -> tuple[dict[str, str], list[str]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    skip = data.get("skip", {})
    if not isinstance(skip, dict):
        raise ValueError(f"{path}: [skip] must be a table of [skip.<target>] entries")
    reasons: dict[str, str] = {}
    problems: list[str] = []
    for name, entry in sorted(skip.items()):
        reason = entry.get("reason") if isinstance(entry, dict) else None
        if not isinstance(reason, str) or len(reason.strip()) < MIN_REASON_CHARS:
            problems.append(
                f"allowlist entry {name!r} needs a reason of at least {MIN_REASON_CHARS} characters "
                "explaining why CI can run it and a local run cannot"
            )
            continue
        reasons[name] = " ".join(reason.split())
    return reasons, problems


def check(
    workflow_path: Path, makefile_path: Path, allowlist_path: Path, root: str = ROOT_TARGET
) -> tuple[list[str], str]:
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    if not isinstance(workflow, dict):
        raise ValueError(f"{workflow_path}: not a workflow mapping")
    mk = parse_makefile(makefile_path.read_text(encoding="utf-8"))
    allowed, findings = load_allowlist(allowlist_path)
    if not runs_on_pull_request(workflow):
        findings.append(f"{workflow_path} has no pull_request trigger, so there is nothing to compare {root} with")
        return findings, ""
    invocations, problems = ci_invocations(workflow)
    findings.extend(problems)
    ci_targets = sorted({inv.target for inv in invocations})
    first_use = {inv.target: inv.where for inv in reversed(invocations)}
    if root not in mk.rules:
        findings.append(f"{makefile_path} defines no {root} target")
        return findings, ""
    reached = closure(mk, root)
    findings.extend(reached.problems)
    if not any(REPORT_CALL.search(line) for line in reached.recipes):
        findings.append(
            f"make {root} never runs check_ci_local_parity.py --report-skipped, "
            "so allowlisted targets would be skipped silently"
        )
    for target in ci_targets:
        if target not in mk.rules:
            findings.append(f"CI runs make {target} ({first_use[target]}) but {makefile_path} defines no such target")
        elif target not in reached.targets and target not in allowed:
            findings.append(
                f"CI runs make {target} ({first_use[target]}) but make {root} never reaches it; "
                f"add it to {root}, or to {allowlist_path} with a reason if it cannot run locally"
            )
    for name in sorted(allowed):
        if name not in ci_targets:
            findings.append(f"allowlist entry {name!r} is stale: CI does not run make {name} on pull requests")
        elif name in reached.targets:
            findings.append(f"allowlist entry {name!r} is wrong: make {root} runs it, so it is not skipped")
    summary = (
        f"{len(ci_targets)} make targets run on pull requests, "
        f"{len([t for t in ci_targets if t in reached.targets])} reached by make {root}, "
        f"{len([t for t in ci_targets if t in allowed])} allowlisted"
    )
    return findings, summary


def report_skipped(allowlist_path: Path) -> int:
    allowed, problems = load_allowlist(allowlist_path)
    for problem in problems:
        print(f"ci-parity: {problem}", file=sys.stderr)
    if problems:
        return EXIT_FINDINGS
    if not allowed:
        print(f"pr-ready: every make target CI runs on pull requests is run here ({allowlist_path} is empty)")
        return EXIT_OK
    print(f"!!! pr-ready SKIPS {len(allowed)} target(s) CI runs on pull requests; a green pr-ready does NOT cover them")
    for name, reason in sorted(allowed.items()):
        print(f"!!! SKIPPED make {name} -- {reason}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument("--workflow", type=Path, default=WORKFLOW)
    parser.add_argument("--makefile", type=Path, default=MAKEFILE)
    parser.add_argument("--allowlist", type=Path, default=ALLOWLIST)
    parser.add_argument("--target", default=ROOT_TARGET, help="make target that must cover CI (default: pr-ready)")
    parser.add_argument(
        "--report-skipped", action="store_true", help="print a SKIPPED line per allowlisted target instead of checking"
    )
    args = parser.parse_args(argv)
    try:
        if args.report_skipped:
            return report_skipped(args.allowlist)
        findings, summary = check(args.workflow, args.makefile, args.allowlist, args.target)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"ci-parity: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for finding in findings:
        print(f"ci-parity: {finding}")
    if findings:
        print(f"ci-parity: {len(findings)} finding(s); a green local run would not prove a green CI run")
        return EXIT_FINDINGS
    print(f"ci-parity: OK - {summary}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
