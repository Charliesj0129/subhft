"""Image scan: a Critical in a compose image fails unless an expiring, reasoned allowlist entry explains it.

docker-compose.yml ran alertmanager v0.27.0, prometheus v2.55.1, loki 3.0.0, node-exporter v1.8.2 and redis:7.4 with
fixable Critical vulnerabilities (Trivy, 2026-12-17) and nothing scanned them again. These tests hold
scripts/scan_images.py to failing on such a Critical, to a strict allowlist, and to failing closed when Trivy
cannot answer, and hold the workflow that runs it to pinned actions, minimal permissions and a pinned scanner.
"""

import datetime as dt
import importlib.util
import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/scan_images.py"
WORKFLOW = ROOT / ".github/workflows/image-scan.yml"
COMPOSE = ROOT / "docker-compose.yml"
SHIPPED_ALLOWLIST = ROOT / "scripts/image_scan_allowlist.toml"
PIPEFAIL_GATE = ROOT / "scripts/check_workflow_pipefail.py"
TODAY = dt.date(2026, 12, 17)
GOOD_REASON = "Debian will_not_fix and the vulnerable library is never loaded by this image"
FIXABLE_CRITICAL_TAGS = {
    "prom/alertmanager:v0.27.0",
    "prom/prometheus:v2.55.1",
    "grafana/loki:3.0.0",
    "prom/node-exporter:v1.8.2",
    "redis:7.4",
}


def _load():
    spec = importlib.util.spec_from_file_location("scan_images", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["scan_images"] = mod
    spec.loader.exec_module(mod)
    return mod


scan = _load()


def _vuln(vuln_id, severity="CRITICAL", fixed="1.2.4", status="fixed"):
    return {
        "VulnerabilityID": vuln_id,
        "PkgName": "stdlib",
        "InstalledVersion": "1.2.3",
        "FixedVersion": fixed,
        "Status": status,
        "Severity": severity,
    }


def _report(image, vulns=()):
    target = {"Target": f"{image} (alpine 3.20.3)", "Class": "os-pkgs", "Type": "alpine"}
    if vulns:
        target["Vulnerabilities"] = list(vulns)
    return {
        "SchemaVersion": 2,
        "ArtifactName": image,
        "Metadata": {"OS": {"Family": "alpine", "Name": "3.20.3"}},
        "Results": [target],
    }


def _write_allowlist(tmp_path, body=""):
    path = tmp_path / "allow.toml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _entry(image="vendor/app:1.0", vuln_id="CVE-2026-0001", reason=GOOD_REASON, expires="2027-01-15"):
    return f"""
    [[allow]]
    image = "{image}"
    id = "{vuln_id}"
    reason = "{reason}"
    expires = {expires}
    """


STUB = """\
import json, pathlib, sys

root = pathlib.Path(sys.argv[1])
image = sys.argv[-1]
with open(root / "calls.log", "a", encoding="utf-8") as log:
    log.write(" ".join(sys.argv[2:]) + "\\n")
if (root / "fail").exists():
    sys.stderr.write("db download failed")
    sys.exit(7)
reports = json.loads((root / "reports.json").read_text(encoding="utf-8"))
sys.stdout.write(reports.get(image, "not json"))
"""


def _stack(tmp_path, compose_images, reports, allowlist_body=""):
    stub = tmp_path / "stub.py"
    stub.write_text(STUB, encoding="utf-8")
    (tmp_path / "reports.json").write_text(
        json.dumps({image: json.dumps(doc) for image, doc in reports.items()}), encoding="utf-8"
    )
    compose = tmp_path / "docker-compose.yml"
    lines = ["services:"] + [f"  svc{i}:\n    image: {ref}" for i, ref in enumerate(compose_images)]
    compose.write_text("\n".join(lines) + "\n", encoding="utf-8")
    allowlist = _write_allowlist(tmp_path, allowlist_body)
    command = f"{sys.executable} {stub} {tmp_path}"
    return compose, allowlist, command


def _run(compose, allowlist, command, today=TODAY):
    return scan.run(compose, allowlist, command.split(), today)


def test_compose_images_lists_each_third_party_image_once_and_skips_variable_ones():
    text = textwrap.dedent(
        """\
        services:
          engine:
            image: ${HFT_IMAGE:-hft-platform:latest}
          cache:
            image: "redis:7.4.12-alpine3.22"  # pinned
          cache2:
            image: redis:7.4.12-alpine3.22
          metrics:
            image: prom/prometheus:v3.17.0
        """
    )
    images, skipped = scan.compose_images(text)
    assert images == ["redis:7.4.12-alpine3.22", "prom/prometheus:v3.17.0"]
    assert skipped == ["${HFT_IMAGE:-hft-platform:latest}"]


def test_compose_runs_none_of_the_images_that_carried_a_fixable_critical():
    images, _ = scan.compose_images(COMPOSE.read_text(encoding="utf-8"))
    assert images
    assert FIXABLE_CRITICAL_TAGS.isdisjoint(images)


def test_compose_redis_image_is_a_pinned_patch_on_alpine_because_the_debian_one_has_an_unfixable_critical():
    images, _ = scan.compose_images(COMPOSE.read_text(encoding="utf-8"))
    redis = [ref for ref in images if ref.startswith("redis:")]
    assert len(redis) == 1
    assert re.fullmatch(r"redis:\d+\.\d+\.\d+-alpine[\d.]*", redis[0])


def test_parse_trivy_counts_criticals_and_highs_and_keeps_the_fix_version():
    raw = json.dumps(
        _report(
            "vendor/app:1.0", [_vuln("CVE-1"), _vuln("CVE-2", "HIGH"), _vuln("CVE-3", fixed="", status="will_not_fix")]
        )
    )
    result = scan.parse_trivy("vendor/app:1.0", raw)
    assert [f.vuln_id for f in result.criticals] == ["CVE-1", "CVE-3"]
    assert result.criticals[0].fixed == "1.2.4"
    assert result.criticals[1].fixed == ""
    assert result.high_count == 1


def test_parse_trivy_accepts_a_scanned_target_that_lists_no_vulnerability():
    result = scan.parse_trivy("vendor/app:1.0", json.dumps(_report("vendor/app:1.0")))
    assert result.criticals == ()
    assert result.high_count == 0


def test_parse_trivy_accepts_a_go_binary_image_with_no_os_at_all():
    report = {
        "SchemaVersion": 2,
        "ArtifactName": "vendor/app:1.0",
        "Metadata": {},
        "Results": [
            {"Target": "bin/app", "Class": "lang-pkgs", "Type": "gobinary", "Vulnerabilities": [_vuln("CVE-1")]}
        ],
    }
    assert [f.vuln_id for f in scan.parse_trivy("vendor/app:1.0", json.dumps(report)).criticals] == ["CVE-1"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda doc: doc.update(Results=[]),
        lambda doc: doc.update(Results=None),
        lambda doc: doc.pop("Results"),
        lambda doc: doc.update(Results={"Target": "x"}),
    ],
    ids=["empty-list", "null", "missing", "not-a-list"],
)
def test_parse_trivy_rejects_a_report_that_analysed_nothing_instead_of_counting_zero_criticals(mutate):
    doc = _report("vendor/app:1.0")
    mutate(doc)
    with pytest.raises(scan.ScanError, match="no scan results"):
        scan.parse_trivy("vendor/app:1.0", json.dumps(doc))


def test_parse_trivy_rejects_an_os_whose_packages_were_not_scanned():
    doc = _report("vendor/app:1.0")
    doc["Metadata"]["OS"]["Family"] = "photon"
    doc["Results"] = [{"Target": "bin/app", "Class": "lang-pkgs", "Type": "gobinary"}]
    with pytest.raises(scan.ScanError, match="unsupported OS"):
        scan.parse_trivy("vendor/app:1.0", json.dumps(doc))


@pytest.mark.parametrize("raw", ["not json", "[]", "{}", json.dumps({"Results": []})])
def test_parse_trivy_rejects_output_that_is_not_an_image_report(raw):
    with pytest.raises(scan.ScanError):
        scan.parse_trivy("vendor/app:1.0", raw)


def test_a_critical_nobody_explained_fails_and_names_image_id_and_fix(tmp_path, capsys):
    compose, allowlist, command = _stack(
        tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-2026-0001")])}
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "CRITICAL vendor/app:1.0: CVE-2026-0001 stdlib 1.2.3, fixed in 1.2.4" in out


def test_a_clean_image_passes(tmp_path):
    compose, allowlist, command = _stack(
        tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-9", "HIGH")])}
    )
    assert _run(compose, allowlist, command) == scan.EXIT_OK


def test_a_critical_with_a_valid_allowlist_entry_passes(tmp_path):
    compose, allowlist, command = _stack(
        tmp_path,
        ["vendor/app:1.0"],
        {"vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-2026-0001", fixed="", status="will_not_fix")])},
        _entry(),
    )
    assert _run(compose, allowlist, command) == scan.EXIT_OK


def test_an_entry_for_one_image_does_not_cover_the_same_id_in_another_image(tmp_path, capsys):
    compose, allowlist, command = _stack(
        tmp_path,
        ["vendor/app:1.0", "vendor/other:2.0"],
        {
            "vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-2026-0001")]),
            "vendor/other:2.0": _report("vendor/other:2.0", [_vuln("CVE-2026-0001")]),
        },
        _entry(),
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "CRITICAL vendor/other:2.0: CVE-2026-0001" in out
    assert "CRITICAL vendor/app:1.0" not in out


def test_an_expired_entry_fails_and_stops_covering_its_finding(tmp_path, capsys):
    compose, allowlist, command = _stack(
        tmp_path,
        ["vendor/app:1.0"],
        {"vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-2026-0001")])},
        _entry(expires="2026-12-16"),
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "expired on 2026-12-16" in out
    assert "CRITICAL vendor/app:1.0: CVE-2026-0001" in out


def test_an_entry_expiring_today_still_covers(tmp_path):
    compose, allowlist, command = _stack(
        tmp_path,
        ["vendor/app:1.0"],
        {"vendor/app:1.0": _report("vendor/app:1.0", [_vuln("CVE-2026-0001")])},
        _entry(expires="2026-12-17"),
    )
    assert _run(compose, allowlist, command) == scan.EXIT_OK


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (_entry(reason="too short"), "reason needs at least 20 characters"),
        (_entry(expires="2027-06-30"), "more than 90 days away"),
        (_entry(expires='"2027-01-15"'), "expires must be a TOML date"),
        (_entry(vuln_id="CVE-2026-*"), "wildcards are not accepted"),
        (_entry() + _entry(), "listed twice"),
        ('[[allow]]\nimage = "vendor/app:1.0"\nid = "CVE-2026-0001"\n', "missing reason, expires"),
    ],
)
def test_a_malformed_allowlist_entry_fails_even_when_the_scan_is_clean(tmp_path, capsys, body, fragment):
    compose, allowlist, command = _stack(
        tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0")}, body
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    assert fragment in capsys.readouterr().out


def test_a_stale_entry_whose_critical_is_gone_fails(tmp_path, capsys):
    compose, allowlist, command = _stack(
        tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0")}, _entry()
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    assert (
        "STALE allowlist entry vendor/app:1.0 CVE-2026-0001: the image no longer has this Critical"
        in capsys.readouterr().out
    )


def test_an_entry_for_an_image_the_compose_file_no_longer_runs_fails(tmp_path, capsys):
    compose, allowlist, command = _stack(
        tmp_path, ["vendor/new:2.0"], {"vendor/new:2.0": _report("vendor/new:2.0")}, _entry(image="vendor/app:1.0")
    )
    assert _run(compose, allowlist, command) == scan.EXIT_FINDINGS
    assert "the compose file runs no such image" in capsys.readouterr().out


def test_a_trivy_failure_is_a_usage_error_and_never_a_pass(tmp_path, capsys):
    compose, allowlist, command = _stack(tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0")})
    (tmp_path / "fail").write_text("", encoding="utf-8")
    assert _run(compose, allowlist, command) == scan.EXIT_USAGE
    assert "Trivy exited 7: db download failed" in capsys.readouterr().err


def test_a_report_with_no_results_is_a_usage_error_and_never_a_clean_pass(tmp_path, capsys):
    empty = _report("vendor/app:1.0")
    empty["Results"] = []
    compose, allowlist, command = _stack(tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": empty})
    assert _run(compose, allowlist, command) == scan.EXIT_USAGE
    assert "no scan results" in capsys.readouterr().err


def test_an_unsupported_os_is_a_usage_error_and_never_a_clean_pass(tmp_path, capsys):
    unsupported = _report("vendor/app:1.0")
    unsupported["Results"] = [{"Target": "bin/app", "Class": "lang-pkgs", "Type": "gobinary"}]
    compose, allowlist, command = _stack(tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": unsupported})
    assert _run(compose, allowlist, command) == scan.EXIT_USAGE
    assert "unsupported OS" in capsys.readouterr().err


def test_an_unparseable_trivy_answer_is_a_usage_error(tmp_path):
    compose, allowlist, command = _stack(tmp_path, ["vendor/app:1.0"], {})
    assert _run(compose, allowlist, command) == scan.EXIT_USAGE


def test_a_missing_trivy_binary_is_a_usage_error(tmp_path):
    compose, allowlist, _ = _stack(tmp_path, ["vendor/app:1.0"], {})
    assert scan.run(compose, allowlist, [str(tmp_path / "no-such-trivy")], TODAY) == scan.EXIT_USAGE


def test_a_compose_file_with_no_scannable_image_is_a_usage_error_not_a_pass(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  engine:\n    image: ${HFT_IMAGE:-x}\n", encoding="utf-8")
    allowlist = _write_allowlist(tmp_path)
    assert scan.run(compose, allowlist, ["trivy"], TODAY) == scan.EXIT_USAGE


def test_an_unreadable_allowlist_is_a_usage_error(tmp_path):
    compose, _, command = _stack(tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0")})
    broken = _write_allowlist(tmp_path, "[[allow]\n")
    assert _run(compose, broken, command) == scan.EXIT_USAGE


def test_trivy_is_asked_for_critical_and_high_from_the_registry_with_the_image_last(tmp_path):
    compose, allowlist, command = _stack(tmp_path, ["vendor/app:1.0"], {"vendor/app:1.0": _report("vendor/app:1.0")})
    _run(compose, allowlist, command)
    call = (tmp_path / "calls.log").read_text(encoding="utf-8").strip()
    assert (
        call == "image --quiet --scanners vuln --image-src remote --severity CRITICAL,HIGH --format json vendor/app:1.0"
    )


def test_the_shipped_allowlist_is_well_formed_and_every_entry_has_an_expiry():
    entries, problems = scan.load_allowlist(SHIPPED_ALLOWLIST, TODAY)
    assert problems == []
    assert all(entry.expires >= TODAY for entry in entries)


def test_main_exits_two_for_an_unknown_flag():
    done = subprocess.run([sys.executable, str(SCRIPT), "--nope"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_runs_on_a_schedule_and_by_hand_only():
    doc = _workflow()
    triggers = doc.get("on", doc.get(True))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert re.fullmatch(r"\d+ \d+ \* \* \*", triggers["schedule"][0]["cron"])


def test_workflow_grants_nothing_beyond_reading_contents():
    doc = _workflow()
    assert doc["permissions"] == {"contents": "read"}
    for job in doc["jobs"].values():
        assert job["permissions"] == {"contents": "read"}


def test_workflow_pins_every_action_by_full_commit_sha():
    uses = [step["uses"] for job in _workflow()["jobs"].values() for step in job["steps"] if "uses" in step]
    assert uses
    assert all(re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref) for ref in uses), uses


def test_workflow_pins_the_scanner_image_by_digest():
    command = _workflow()["env"]["TRIVY_COMMAND"]
    assert re.search(r"aquasec/trivy:[\d.]+@sha256:[0-9a-f]{64}$", command)
    assert "latest" not in command


def test_workflow_runs_the_script_without_swallowing_its_exit_status():
    job = next(iter(_workflow()["jobs"].values()))
    assert isinstance(job["timeout-minutes"], int)
    steps = [step for step in job["steps"] if "run" in step]
    assert len(steps) == 1
    assert "scripts/scan_images.py" in steps[0]["run"]
    assert not job.get("continue-on-error")
    assert not steps[0].get("continue-on-error")
    assert "||" not in steps[0]["run"]


def test_workflow_passes_the_pipefail_gate():
    done = subprocess.run(
        [sys.executable, str(PIPEFAIL_GATE), str(WORKFLOW)], capture_output=True, text=True, timeout=60, cwd=ROOT
    )
    assert done.returncode == 0, done.stdout + done.stderr
