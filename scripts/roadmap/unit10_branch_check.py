"""Count safety branches in the full local coverage.py XML report, without rounding."""

import argparse
import re
import sys
from pathlib import Path

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

SOURCE = Path(__file__).resolve().parents[2] / "src/hft_platform"
DOMAINS = ("execution", "gateway", "order", "risk")


def count_branches(report: Path, source: Path) -> dict[str, tuple[int, int]]:
    root = ET.parse(report).getroot()
    expected = {p.relative_to(source).as_posix() for domain in DOMAINS for p in (source / domain).rglob("*.py")}
    counts = dict.fromkeys(DOMAINS, (0, 0))
    covered = total = 0
    for module in root.iter("class"):
        path = module.attrib["filename"].removeprefix("src/").removeprefix("hft_platform/")
        domain = path.split("/")[0]
        if domain in counts:
            if path not in expected:
                raise ValueError(f"unexpected or duplicate module {path}")
            expected.remove(path)
        for line in module.findall("./lines/line[@branch='true']"):
            match = re.fullmatch(r"[0-9]+% \(([0-9]+)/([1-9][0-9]*)\)", line.get("condition-coverage", ""))
            if not match:
                raise ValueError(f"invalid branch counts in {path}")
            hits, possible = map(int, match.groups())
            if hits > possible or (hits == possible and line.get("missing-branches")):
                raise ValueError(f"inconsistent branch counts in {path}")
            covered += hits
            total += possible
            if domain in counts:
                a, b = counts[domain]
                counts[domain] = (a + hits, b + possible)
                if hits < possible:
                    sys.stderr.write(f"{path}:{line.attrib['number']} missing {line.get('missing-branches', '?')}\n")
    if expected:
        raise ValueError(f"missing safety modules {sorted(expected)}")
    if any(not n for _, n in counts.values()):
        raise ValueError("missing branch instrumentation")
    if (covered, total) != (int(root.attrib["branches-covered"]), int(root.attrib["branches-valid"])):
        raise ValueError("report totals disagree with per-line counts")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        counts = count_branches(args.report, SOURCE)
    except (OSError, DefusedXmlException, ET.ParseError, ValueError, KeyError) as exc:
        sys.stderr.write(f"Invalid coverage evidence: {exc}\n")
        return 2
    for name, (hits, n) in counts.items():
        sys.stdout.write(f"{name} {hits}/{n}\n")
    covered = sum(hits for hits, _ in counts.values())
    total = sum(n for _, n in counts.values())
    sys.stdout.write(f"safety {covered}/{total}, missing {total - covered}\n")
    return int(covered != total)


if __name__ == "__main__":
    raise SystemExit(main())
