"""check_agent_docs accepts a repository with no project skills or memory notes.

Absent text is a valid outcome of the 2026-12-09 ablation; a dangling skill link
or notes without their routing table still fail.
"""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_agent_docs", ROOT / "scripts/check_agent_docs.py")
cad = importlib.util.module_from_spec(_spec)
sys.modules["check_agent_docs"] = cad
_spec.loader.exec_module(cad)


def test_agent_docs_check_passes_with_no_skills_and_no_memory(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# rules\n")
    assert cad.main(["--root", str(tmp_path)]) == 0


def test_agent_docs_check_fails_on_a_dangling_skill_link(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/skills").symlink_to("../.agent/skills")
    assert cad.main(["--root", str(tmp_path)]) == 1


def test_agent_docs_check_fails_on_memory_notes_without_a_routing_table(tmp_path):
    (tmp_path / ".agent/memory").mkdir(parents=True)
    (tmp_path / ".agent/memory/note.md").write_text("x\n")
    assert cad.main(["--root", str(tmp_path)]) == 1


def test_agent_docs_check_fails_on_a_path_that_does_not_exist(tmp_path):
    (tmp_path / "AGENTS.md").write_text("See `docs/nowhere.md`.\n")
    assert cad.main(["--root", str(tmp_path)]) == 1


def test_agent_docs_check_fails_when_the_root_file_outgrows_its_budget(tmp_path):
    (tmp_path / "AGENTS.md").write_text("x" * (cad.TEXT_BUDGET["AGENTS.md"] + 1))
    assert cad.main(["--root", str(tmp_path)]) == 1


def test_repository_project_skills_each_have_ablation_evidence():
    """A project skill comes back only with an ablation record that kept it (`skill-kept: <name>`)."""
    kept = set()
    for record in (ROOT / "docs/agent-harness").glob("*.md"):
        kept |= {
            line.split(":", 1)[1].strip() for line in record.read_text().splitlines() if line.startswith("skill-kept:")
        }
    skills = {p.parent.name for p in (ROOT / ".agent/skills").glob("*/SKILL.md")}
    assert sorted(skills - kept) == []


def test_agent_docs_check_repository_root_text_is_within_budget():
    assert cad.main(["--root", str(ROOT)]) == 0
