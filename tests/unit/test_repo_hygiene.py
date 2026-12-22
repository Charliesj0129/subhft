"""The checkable half of docs/outputs_and_artifacts.md: what may be tracked, and for how long."""

import re
import subprocess
import tomllib
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAX_BYTES = 1_000_000

# Path prefix -> why a file over MAX_BYTES has to be tracked. Remove the entry when the reason ends.
LARGE_FILE_REASONS = {
    "tests/fixtures/q_hat_calibration/": "read by tests/integration/test_queue_calibration.py",
}

# Below this size a repeated file is boilerplate (package markers), not a second source of truth.
MIN_DUPLICATE_BYTES = 200

MARKDOWN_LINK = re.compile(r"\]\(([^)\s]+)\)")
FENCED_BLOCK = re.compile(r"```.*?```", re.DOTALL)


def _git_files(*args: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", *args], cwd=ROOT, check=True, capture_output=True, text=True)
    return [name for name in out.stdout.split("\0") if name and (ROOT / name).is_file()]


def _oversized(sizes: dict[str, int]) -> list[str]:
    return sorted(
        name for name, size in sizes.items() if size > MAX_BYTES and not name.startswith(tuple(LARGE_FILE_REASONS))
    )


def _broken_links(doc: Path) -> list[str]:
    text = FENCED_BLOCK.sub("", doc.read_text(encoding="utf-8"))
    targets = [t for t in MARKDOWN_LINK.findall(text) if not re.match(r"[a-z]+:|#", t)]
    return [t for t in targets if not (doc.parent / t.split("#")[0]).exists()]


def test_tracked_files_never_match_gitignore() -> None:
    assert _git_files("-ci", "--exclude-standard") == [], "tracked but ignored: untrack it or fix .gitignore"


def test_tracked_files_stay_under_the_size_limit() -> None:
    sizes = {name: (ROOT / name).stat().st_size for name in _git_files()}
    assert _oversized(sizes) == [], f"over {MAX_BYTES} bytes; see docs/outputs_and_artifacts.md"


def test_size_limit_rejects_an_unlisted_large_file() -> None:
    sizes = {"docs/big.bin": MAX_BYTES + 1, "docs/ok.bin": MAX_BYTES, "tests/fixtures/q_hat_calibration/x": 9**9}
    assert _oversized(sizes) == ["docs/big.bin"]


def test_large_file_reasons_still_match_a_large_file() -> None:
    large = [name for name in _git_files() if (ROOT / name).stat().st_size > MAX_BYTES]
    stale = [prefix for prefix in LARGE_FILE_REASONS if not any(name.startswith(prefix) for name in large)]
    assert stale == []


def test_file_content_is_tracked_once() -> None:
    by_hash = defaultdict(list)
    for name in _git_files():
        data = (ROOT / name).read_bytes()
        if len(data) >= MIN_DUPLICATE_BYTES and not name.startswith("tests/fixtures/"):
            by_hash[sha256(data).hexdigest()].append(name)
    assert [names for names in by_hash.values() if len(names) > 1] == []


def test_markdown_links_point_at_existing_files() -> None:
    broken = {name: bad for name in _git_files("*.md") if (bad := _broken_links(ROOT / name))}
    assert broken == {}


def test_broken_link_scan_reports_missing_target_only(tmp_path) -> None:
    doc = tmp_path / "a.md"
    doc.write_text("[x](gone.md) [ok](a.md#top) [web](https://x.test) [same](#here)\n```\n[code](gone2.md)\n```\n")
    assert _broken_links(doc) == ["gone.md"]


def test_research_archive_holds_only_manifests() -> None:
    names = {Path(name).name for name in _git_files("research/archive")}
    assert names == {"manifest.yaml", "killed_without_manifest.jsonl"}


def test_shioaji_golden_keeps_the_pinned_surface() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pinned = next(re.search(r"==([\d.]+)", dep)[1] for dep in project["dependencies"] if dep.startswith("shioaji"))
    surfaces = {Path(name).name for name in _git_files("tests/golden/shioaji_sdk/surface_*.json")}
    assert f"surface_{pinned}.json" in surfaces


def test_license_is_apache_2_everywhere() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    # sha256 of https://www.apache.org/licenses/LICENSE-2.0.txt: the text must stay unmodified.
    official = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
    assert project["license"] == "Apache-2.0"
    assert sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == official
