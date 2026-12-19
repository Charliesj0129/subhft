#!/usr/bin/env python3
"""Scan the third-party images in docker-compose.yml with Trivy and fail on a Critical nobody has explained.

Every `image:` line of the compose file without a ${...} reference is scanned (the platform image is built by the
Dockerfile and is not this script's business). A Critical finding fails the run unless
scripts/image_scan_allowlist.toml lists that exact image and vulnerability id with a reason and an expiry date.
Unfixed Criticals count: an image with a Critical nobody can fix is listed, with the reason, until the date.

The allowlist is held to the same standard as the scan:
  * an entry needs image, id, reason (at least 20 characters) and expires (a TOML date);
  * an expired entry fails, and no longer covers its finding;
  * an expiry more than 90 days away fails, so an entry cannot quietly become permanent;
  * an entry that matches no Critical of a scanned image is stale and fails: the list only shrinks.

Trivy runs through --trivy-command, a command prefix that is followed by `image ...`: `trivy` by default, or
`docker run --rm -v trivy-cache:/root/.cache/trivy aquasec/trivy@sha256:...` so the scanner is pinned by digest.

Exit 0 pass, 1 findings, 2 usage or environment error (Trivy failed or answered with something that is not a scan).
A scan that cannot be read is never a pass, and neither is one that analysed nothing: a report with no Results, or one
that names an OS but carries no os-pkgs result for it (an unsupported OS), is an error and not zero Criticals.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2
DEFAULT_COMPOSE = Path("docker-compose.yml")
DEFAULT_ALLOWLIST = Path("scripts/image_scan_allowlist.toml")
MIN_REASON_CHARS = 20
MAX_ALLOW_DAYS = 90
SCAN_TIMEOUT_SECONDS = 1200
IMAGE_LINE = re.compile(r"^\s+image:\s*(?P<ref>[^#]*?)\s*(?:#.*)?$")
ALLOW_FIELDS = ("image", "id", "reason", "expires")


def say(text: str, *, error: bool = False) -> None:
    (sys.stderr if error else sys.stdout).write(text + "\n")


class ScanError(Exception):
    """A scan could not be run or its answer could not be read."""


@dataclass(frozen=True)
class Finding:
    image: str
    vuln_id: str
    package: str
    installed: str
    fixed: str
    status: str


@dataclass(frozen=True)
class ImageScan:
    image: str
    criticals: tuple[Finding, ...]
    high_count: int


@dataclass(frozen=True)
class AllowEntry:
    image: str
    vuln_id: str
    reason: str
    expires: dt.date


def compose_images(text: str) -> tuple[list[str], list[str]]:
    """Return (images to scan, image references skipped because they hold a variable), each once, in file order."""
    scan: list[str] = []
    skipped: list[str] = []
    for line in text.splitlines():
        found = IMAGE_LINE.match(line)
        if not found:
            continue
        ref = found.group("ref").strip().strip("'\"")
        if not ref:
            continue
        target = skipped if "${" in ref else scan
        if ref not in target:
            target.append(ref)
    return scan, skipped


def parse_trivy(image: str, raw: str) -> ImageScan:
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScanError(f"{image}: Trivy output is not JSON ({exc.msg})") from exc
    if not isinstance(doc, dict) or "ArtifactName" not in doc or "SchemaVersion" not in doc:
        raise ScanError(f"{image}: Trivy output is not an image report")
    results = doc.get("Results")
    if not isinstance(results, list) or not results:
        raise ScanError(f"{image}: Trivy reported no scan results, so nothing was analysed (unsupported OS?)")
    os_family = ((doc.get("Metadata") or {}).get("OS") or {}).get("Family")
    if os_family and not any(isinstance(result, dict) and result.get("Class") == "os-pkgs" for result in results):
        raise ScanError(f"{image}: Trivy detected OS {os_family} but scanned none of its packages (unsupported OS)")
    criticals: list[Finding] = []
    high = 0
    for result in results:
        for vuln in result.get("Vulnerabilities") or []:
            severity = vuln.get("Severity")
            if severity == "HIGH":
                high += 1
            elif severity == "CRITICAL":
                criticals.append(
                    Finding(
                        image=image,
                        vuln_id=str(vuln.get("VulnerabilityID", "")),
                        package=str(vuln.get("PkgName", "")),
                        installed=str(vuln.get("InstalledVersion", "")),
                        fixed=str(vuln.get("FixedVersion") or ""),
                        status=str(vuln.get("Status", "")),
                    )
                )
    return ImageScan(image=image, criticals=tuple(criticals), high_count=high)


def scan_image(image: str, trivy_command: list[str]) -> ImageScan:
    command = [
        *trivy_command,
        "image",
        "--quiet",
        "--scanners",
        "vuln",
        "--image-src",
        "remote",
        "--severity",
        "CRITICAL,HIGH",
        "--format",
        "json",
        image,
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=SCAN_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanError(f"{image}: could not run Trivy ({exc})") from exc
    if done.returncode != 0:
        raise ScanError(f"{image}: Trivy exited {done.returncode}: {done.stderr.strip()[-400:]}")
    return parse_trivy(image, done.stdout)


def load_allowlist(path: Path, today: dt.date) -> tuple[list[AllowEntry], list[str]]:
    """Return the well-formed entries and one problem line per malformed, expired or too-distant entry."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ScanError(f"{path}: cannot read the allowlist ({exc})") from exc
    entries: list[AllowEntry] = []
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for position, raw in enumerate(doc.get("allow", []), start=1):
        label = f"{path} allow #{position}"
        missing = [name for name in ALLOW_FIELDS if not raw.get(name)]
        if missing:
            problems.append(f"{label}: missing {', '.join(missing)}")
            continue
        image, vuln_id, reason, expires = (raw[name] for name in ALLOW_FIELDS)
        if not isinstance(expires, dt.date) or isinstance(expires, dt.datetime):
            problems.append(f"{label}: expires must be a TOML date such as 2027-01-31, not {expires!r}")
            continue
        if "*" in image or "*" in vuln_id:
            problems.append(f"{label}: image and id must be exact, wildcards are not accepted")
            continue
        if len(str(reason).strip()) < MIN_REASON_CHARS:
            problems.append(f"{label} ({image} {vuln_id}): reason needs at least {MIN_REASON_CHARS} characters")
            continue
        if expires < today:
            problems.append(f"{label} ({image} {vuln_id}): expired on {expires}, remove it or fix the image")
            continue
        if (expires - today).days > MAX_ALLOW_DAYS:
            problems.append(f"{label} ({image} {vuln_id}): expires {expires}, more than {MAX_ALLOW_DAYS} days away")
            continue
        if (image, vuln_id) in seen:
            problems.append(f"{label}: {image} {vuln_id} is listed twice")
            continue
        seen.add((image, vuln_id))
        entries.append(AllowEntry(image=image, vuln_id=vuln_id, reason=str(reason).strip(), expires=expires))
    return entries, problems


def evaluate(scans: list[ImageScan], entries: list[AllowEntry]) -> list[str]:
    """Return one finding line per Critical no entry covers and per entry that covers no Critical."""
    findings: list[str] = []
    allowed = {(entry.image, entry.vuln_id) for entry in entries}
    present = {(finding.image, finding.vuln_id) for scan in scans for finding in scan.criticals}
    for scan in scans:
        for finding in scan.criticals:
            if (finding.image, finding.vuln_id) in allowed:
                continue
            fix = f"fixed in {finding.fixed}" if finding.fixed else f"no fix ({finding.status})"
            findings.append(f"CRITICAL {finding.image}: {finding.vuln_id} {finding.package} {finding.installed}, {fix}")
    scanned = {scan.image for scan in scans}
    for entry in entries:
        if entry.image not in scanned:
            findings.append(f"STALE allowlist entry {entry.image} {entry.vuln_id}: the compose file runs no such image")
        elif (entry.image, entry.vuln_id) not in present:
            findings.append(
                f"STALE allowlist entry {entry.image} {entry.vuln_id}: the image no longer has this Critical"
            )
    return findings


def run(compose: Path, allowlist: Path, trivy_command: list[str], today: dt.date) -> int:
    try:
        text = compose.read_text(encoding="utf-8")
    except OSError as exc:
        say(f"scan_images: cannot read {compose}: {exc}", error=True)
        return EXIT_USAGE
    images, skipped = compose_images(text)
    if not images:
        say(f"scan_images: no scannable image: line found in {compose}", error=True)
        return EXIT_USAGE
    try:
        entries, problems = load_allowlist(allowlist, today)
        scans = [scan_image(image, trivy_command) for image in images]
    except ScanError as exc:
        say(f"scan_images: {exc}", error=True)
        return EXIT_USAGE
    for scan in scans:
        say(f"{scan.image}: critical={len(scan.criticals)} high={scan.high_count}")
    for ref in skipped:
        say(f"skipped (variable image, built elsewhere): {ref}")
    findings = problems + evaluate(scans, entries)
    for line in findings:
        say(line)
    if findings:
        say(f"scan_images: {len(findings)} finding(s)")
        return EXIT_FINDINGS
    say(f"scan_images: {len(scans)} image(s), no unexplained Critical")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--compose", type=Path, default=DEFAULT_COMPOSE)
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    parser.add_argument("--trivy-command", default="trivy", help="command prefix placed before 'image ...'")
    parser.add_argument("--today", type=dt.date.fromisoformat, default=None, help="override today's date (tests)")
    args = parser.parse_args(argv)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    return run(args.compose, args.allowlist, shlex.split(args.trivy_command), today)


if __name__ == "__main__":
    sys.exit(main())
