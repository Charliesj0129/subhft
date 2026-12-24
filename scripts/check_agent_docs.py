"""Agent-docs consistency gate.

Governing agent documents (AGENTS.md and nested AGENTS.md, CLAUDE.md, .agent
rules and skills) have repeatedly drifted from the tree they describe, and every
instance was caught by hand. This gate makes the drift classes machine-checkable:

  Root documents — AGENTS.md contains shared rules and CLAUDE.md imports it first.
  A. path-refs   — every repo path referenced in backticks inside a governing
                   doc (including skill references/*.md) exists on disk.
  B. skills      — every `.agent/skills/<name>/SKILL.md` is natively
                   discoverable: line 1 is `---`, frontmatter parses, `name`
                   equals the directory name (`^[a-z0-9-]{1,64}$`), and
                   `description` is a single line without `<` or `>` (warning
                   above 300 characters, error above 1024); and the
                   `.claude/skills` and `.agents/skills` links resolve to
                   `.agent/skills`.
  Feature map    — docs/feature-map.md gets check A, and each `path.py::Name` on it
                   must still be defined in that file.
  C. memory-table — the routing table in `.agent/memory/README.md` and the
                   actual `.agent/memory/*.md` files match bidirectionally.

Scope note: `.agent/memory/*.md` bodies other than README.md are historical
records — their path claims are dated snapshots, deliberately NOT checked.
`.agent/rules/ecc/` and other DEPRECATED generations (see .agent/00-MANIFEST.md)
are excluded.

Known pre-existing drift is tolerated via .agent/agent-docs-known-drift.txt
(one `<check-id> <subject>` per line). The file is a ratchet: entries that no
longer match anything are reported as stale so the list only shrinks.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path

FEATURE_MAP = "docs/feature-map.md"
METRICS_FILE = "src/hft_platform/observability/metrics.py"
KNOWN_DRIFT_FILE = Path(".agent/agent-docs-known-drift.txt")

# A backtick token is treated as a repo path claim only when it is plainly
# path-shaped: safe charset, and anchored at a known repo root (or an exact
# well-known top-level file). Everything else (code, globs, placeholders,
# relative mentions) is ignored rather than guessed at.
_PATH_CHARSET = re.compile(r"^[A-Za-z0-9_.\-/]+$")
_PATH_ROOTS = (
    ".agent/",
    "config/",
    "docs/",
    "research/",
    "scripts/",
    "src/",
    "tests/",
)
_TOP_LEVEL_FILES = {
    "AGENTS.md",
    "CLAUDE.md",
    "Makefile",
    "pyproject.toml",
    ".importlinter",
    ".gitignore",
}
_BACKTICK_TOKEN = re.compile(r"`([^`\n]+)`")
_SKILL_NAME = re.compile(r"^[a-z0-9-]{1,64}$")
_DESCRIPTION_WARN = 300
_DESCRIPTION_MAX = 1024
_SKILL_LINKS = (".claude/skills", ".agents/skills")
_MEMORY_ROW_NAME = re.compile(r"^\|\s*`([A-Za-z0-9_.\-]+\.md)`\s*\|")


def governing_docs(root: Path) -> list[Path]:
    docs: list[Path] = []
    for name in ("CLAUDE.md", "AGENTS.md"):
        if (root / name).is_file():
            docs.append(root / name)
    for nested in ("tests", "research"):
        if (root / nested / "AGENTS.md").is_file():
            docs.append(root / nested / "AGENTS.md")
    manifest = root / ".agent/00-MANIFEST.md"
    if manifest.is_file():
        docs.append(manifest)
    docs.extend(sorted((root / ".agent/rules").glob("*.md")))
    skills = root / ".agent/skills"
    docs.extend(sorted(skills.glob("*/SKILL.md")))
    docs.extend(sorted(skills.glob("*/references/*.md")))
    docs.extend(sorted((root / "docs/agent-harness/candidate-skills").glob("*/SKILL.md")))
    for page in (".agent/memory/README.md", FEATURE_MAP):
        if (root / page).is_file():
            docs.append(root / page)
    return docs


def extract_path_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _BACKTICK_TOKEN.findall(text):
        token = raw.strip().rstrip(".,;:")
        # `file.py:32` style line refs: keep the path part only.
        if ":" in token:
            token = token.split(":", 1)[0]
        if not token or not _PATH_CHARSET.match(token):
            continue
        if token in _TOP_LEVEL_FILES:
            tokens.append(token)
        elif token.startswith(_PATH_ROOTS) and "/" in token:
            tokens.append(token)
    return tokens


def check_path_refs(root: Path, drift: set[str], errors: list[str], seen: set[str]) -> None:
    for doc in governing_docs(root):
        rel_doc = doc.relative_to(root)
        for token in extract_path_tokens(doc.read_text(encoding="utf-8")):
            target = root / token
            if target.exists():
                continue
            key = f"path {token}"
            if key in drift:
                seen.add(key)
                continue
            errors.append(f"path-refs: {rel_doc}: `{token}` does not exist")


def check_feature_map(root: Path, errors: list[str]) -> None:
    """Every `path.py::Name` on the map is still defined there; a bare `::name` follows the file before it in its cell."""
    page = root / FEATURE_MAP
    if not page.is_file():
        return
    for cell in re.split(r"[|\n]", page.read_text(encoding="utf-8")):
        source = METRICS_FILE
        for token in _BACKTICK_TOKEN.findall(cell):
            path, mark, name = token.partition("::")
            if path.endswith(".py"):
                source = path
            if not mark or not name or not (root / source).is_file():
                continue
            text = (root / source).read_text(encoding="utf-8")
            defined = r"\bself\.%s\s*[:=]" if source == METRICS_FILE else r"\b(?:def|class)\s+%s\b"
            for part in name.split("."):
                if not re.search(defined % re.escape(part), text):
                    errors.append(f"feature-map: `{part}` is not defined in {source}: update {FEATURE_MAP}")


def _split_frontmatter(text: str) -> tuple[str | None, str]:
    """Return (frontmatter body or None, error). Line 1 must be `---`."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, "line 1 is not `---` (frontmatter must come first)"
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx]), ""
    return None, "frontmatter is not closed with `---`"


def _parse_frontmatter(body: str) -> tuple[dict[str, object] | None, str]:
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML is a project dependency
        data: dict[str, object] = {}
        for line in body.split("\n"):
            if ":" in line and not line.startswith((" ", "\t")):
                key, _, value = line.partition(":")
                data[key.strip()] = value.strip().strip('"').strip("'")
        return data, ""
    try:
        loaded = yaml.safe_load(body)
    except yaml.YAMLError as exc:
        return None, f"frontmatter is not valid YAML ({str(exc).splitlines()[0]})"
    if not isinstance(loaded, dict):
        return None, "frontmatter is not a mapping"
    return loaded, ""


def _lint_skill_dir(skill_dir: Path, report: Callable[[str, str], None], warnings: list[str]) -> None:
    name = skill_dir.name
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        report(name, "has no SKILL.md")
        return
    body, problem = _split_frontmatter(skill_md.read_text(encoding="utf-8"))
    if body is None:
        report(name, problem)
        return
    meta, problem = _parse_frontmatter(body)
    if meta is None:
        report(name, problem)
        return
    declared = meta.get("name")
    if declared != name:
        report(name, f"frontmatter name {declared!r} must equal the directory name")
    if not isinstance(declared, str) or not _SKILL_NAME.match(declared):
        report(name, "name must match ^[a-z0-9-]{1,64}$")
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        report(name, "description is missing")
        return
    if "\n" in description.strip():
        report(name, "description must be a single line")
    if "<" in description or ">" in description:
        report(name, "description must not contain `<` or `>`")
    if len(description) > _DESCRIPTION_MAX:
        report(name, f"description is {len(description)} characters (max {_DESCRIPTION_MAX})")
    elif len(description) > _DESCRIPTION_WARN:
        warnings.append(
            f"skills: `{name}`: description is {len(description)} characters (aim for <= {_DESCRIPTION_WARN})"
        )


def check_skills(root: Path, drift: set[str], errors: list[str], warnings: list[str], seen: set[str]) -> None:
    skills = root / ".agent/skills"
    if not skills.is_dir():
        # No project skills is a valid state; a link left pointing at nothing is not.
        for link in _SKILL_LINKS:
            if (root / link).is_symlink():
                errors.append(f"skills: `{link}` links to a missing .agent/skills")
        return

    def report(name: str, message: str) -> None:
        key = f"skill {name}"
        if key in drift:
            seen.add(key)
            return
        errors.append(f"skills: `{name}`: {message}")

    for skill_dir in sorted(p for p in skills.iterdir() if p.is_dir()):
        _lint_skill_dir(skill_dir, report, warnings)

    for link in _SKILL_LINKS:
        path = root / link
        if not path.exists():
            errors.append(f"skills: `{link}` is missing (must link to .agent/skills)")
        elif path.resolve() != skills.resolve():
            errors.append(f"skills: `{link}` does not resolve to .agent/skills")


def check_memory_table(root: Path, drift: set[str], errors: list[str], seen: set[str]) -> None:
    memory = root / ".agent/memory"
    readme = memory / "README.md"
    if not readme.is_file():
        # No memory notes at all is valid; notes without the routing table are not.
        if any(memory.glob("*.md")):
            errors.append("memory-table: .agent/memory/README.md is missing")
        return
    listed: set[str] = set()
    for line in readme.read_text(encoding="utf-8").splitlines():
        match = _MEMORY_ROW_NAME.match(line.strip())
        if match:
            listed.add(match.group(1))
    on_disk = {p.name for p in memory.glob("*.md")} - {"README.md"}
    for name in sorted(on_disk - listed):
        key = f"memory-unlisted {name}"
        if key in drift:
            seen.add(key)
            continue
        errors.append(f"memory-table: file `{name}` is not in the README routing table")
    for name in sorted(listed - on_disk):
        key = f"memory-phantom {name}"
        if key in drift:
            seen.add(key)
            continue
        errors.append(f"memory-table: README routing table lists `{name}` which does not exist")


#: Context budget for always-loaded agent text (bytes). The 2026-12-09 ablation
#: (docs/agent-harness/ablation-2026-12-09.md) found no measurable gain from
#: 14.7 KB of root rules plus 30 skills over the minimal root file. Raising a
#: budget or adding a skill needs a new ablation that clears the pre-registered
#: rule, not a larger number here.
TEXT_BUDGET = {"AGENTS.md": 2500, "CLAUDE.md": 300}


def check_project_docs(root: Path, errors: list[str]) -> None:
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = root / name
        if not path.is_file():
            errors.append(f"missing required document {name}")
            continue
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            errors.append(f"{name} is empty")
        elif name == "CLAUDE.md" and text.splitlines()[0].rstrip() != "@AGENTS.md":
            errors.append("CLAUDE.md must import @AGENTS.md on the first line")


def check_text_budget(root: Path, errors: list[str]) -> None:
    for name, limit in TEXT_BUDGET.items():
        path = root / name
        if path.is_file() and path.stat().st_size > limit:
            errors.append(f"budget: {name} is {path.stat().st_size} bytes (budget {limit}); see the ablation record")


def load_known_drift(root: Path) -> set[str]:
    path = root / KNOWN_DRIFT_FILE
    if not path.is_file():
        return set()
    entries: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.add(line)
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Repo root to check (default: current directory)",
    )
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    drift = load_known_drift(root)
    seen: set[str] = set()
    errors: list[str] = []
    warnings: list[str] = []
    check_path_refs(root, drift, errors, seen)
    check_feature_map(root, errors)
    check_skills(root, drift, errors, warnings, seen)
    check_memory_table(root, drift, errors, seen)
    check_project_docs(root, errors)
    check_text_budget(root, errors)

    for line in errors:
        sys.stdout.write(f"ERROR {line}\n")
    for line in warnings:
        sys.stdout.write(f"WARN {line}\n")
    stale = sorted(drift - seen)
    for entry in stale:
        sys.stdout.write(f"WARN stale known-drift entry (fixed or gone — remove it): {entry}\n")

    tolerated = len(seen)
    sys.stdout.write(
        f"agent-docs-check: {len(errors)} error(s), {tolerated} tolerated known-drift, "
        f"{len(stale)} stale baseline entr(ies)\n"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
