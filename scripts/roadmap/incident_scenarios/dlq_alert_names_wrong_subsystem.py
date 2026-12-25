"""DLQ alert routing: which alert pages for each dlq_size_total source.

Drives the three real producers of dlq_size_total (order DLQ add, recorder write_to_dlq,
loader cleanup_old_dlq_files) and reads the counter they actually moved. Those values become
a promtool timeline evaluated against the alert rules file of the tree under test, so the
observed alert routing comes from the rules as written in that tree.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import _rig
import yaml

SRC = _rig.pin_tree()

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.order.deadletter import DeadLetterQueue
from hft_platform.recorder import _loader_dlq

SOURCES = ("order", "recorder", "cleanup")
COUNTER_NAMES = ("dlq_size_total", "order_dlq_adds_total")
PROMTOOL_IMAGE_DEFAULT = "prom/prometheus:v2.55.1"
ALERT_LINE = re.compile(r'Labels:\{alertname="([^"]+)"')


def snapshot_counts(metrics: Any) -> dict[str, float]:
    """Every DLQ counter sample the real registry exposes, keyed by series text."""
    values: dict[str, float] = {}
    for family in [getattr(metrics, name) for name in COUNTER_NAMES if hasattr(metrics, name)]:
        for metric in family.collect():
            for sample in metric.samples:
                if sample.name.endswith("_total") and sample.name in COUNTER_NAMES:
                    values[series_text(sample.name, sample.labels)] = float(sample.value)
    return values


def series_text(name: str, labels: dict[str, str]) -> str:
    """Promtool series selector for one sample, e.g. dlq_size_total{source="order"}."""
    if not labels:
        return name
    inner = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    return f"{name}{{{inner}}}"


def drive_order_producer(metrics: Any, dlq_dir: Path) -> None:
    """One order-path dead letter through DeadLetterQueue.add (order/deadletter.py)."""
    queue = DeadLetterQueue(str(dlq_dir))
    asyncio.run(
        queue.add(
            order_id="incident-replay-order",
            strategy_id="replay",
            symbol="TXFR1",
            side="BUY",
            price=1,
            qty=1,
            reason="connection_error",
            error_message="replayed broker timeout",
        )
    )


def drive_recorder_producer(metrics: Any, dlq_dir: Path) -> None:
    """One failed ClickHouse batch through write_to_dlq (recorder/_loader_dlq.py)."""
    svc = SimpleNamespace(dlq_dir=str(dlq_dir), metrics=metrics)
    _loader_dlq.write_to_dlq(svc, "fills", [{"fill_id": "incident-replay-fill"}], "replayed insert error")


def drive_cleanup_producer(metrics: Any, dlq_dir: Path, archive_dir: Path) -> None:
    """One DLQ file older than retention through cleanup_old_dlq_files (archive path)."""
    old_file = dlq_dir / "fills_incident_replay_old.jsonl"
    old_file.write_text('{"_dlq_meta": true}\n', encoding="utf-8")
    thirty_days_ago = time.time() - 30 * 86400
    os.utime(old_file, (thirty_days_ago, thirty_days_ago))
    svc = SimpleNamespace(
        dlq_dir=str(dlq_dir),
        metrics=metrics,
        _last_dlq_cleanup_ts=0.0,
        _dlq_cleanup_interval_s=0.0,
        _dlq_archive_path=str(archive_dir),
        _dlq_retention_days=7,
    )
    _loader_dlq.cleanup_old_dlq_files(svc)


def tree_rules_path() -> Path:
    """The alert rules file of the tree under test (extracted next to src/ for past commits)."""
    return Path(os.environ["INCIDENT_REPLAY_TREE_SRC"]).parent / "config" / "monitoring" / "alerts" / "rules.yaml"


def dlq_alert_names(rules: dict[str, Any]) -> list[str]:
    """Alert names in this tree whose expression reads one of the DLQ counters."""
    names = []
    for group in rules.get("groups", []):
        for rule in group.get("rules", []):
            expr = str(rule.get("expr", ""))
            if rule.get("alert") and any(name in expr for name in COUNTER_NAMES):
                names.append(rule["alert"])
    return names


def timeline(delta: dict[str, float], keys: list[str], inputs: dict[str, Any]) -> list[dict[str, str]]:
    """One promtool series per counter sample: flat at zero, then the delta the producer left."""
    pre = int(inputs["pre_jump_samples"])
    post = int(inputs["series_samples"])
    blocks = []
    for key in keys:
        value = int(delta.get(key, 0.0))
        blocks.append({"series": key, "values": f"0x{pre} {value}x{post}"})
    return blocks


def promtool_fired(
    rules_path: Path, series: list[dict[str, str]], alert_names: list[str], inputs: dict[str, Any], workdir: Path
) -> list[str]:
    """Run promtool test rules; return the alert names firing at eval_time."""
    workdir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(rules_path, workdir / "rules.yaml")
    tests = [{"eval_time": inputs["eval_time"], "alertname": name, "exp_alerts": []} for name in alert_names]
    test_doc = {
        "rule_files": ["/work/rules.yaml"],
        "evaluation_interval": inputs["interval"],
        "tests": [{"interval": inputs["interval"], "input_series": series, "alert_rule_test": tests}],
    }
    (workdir / "test.yaml").write_text(yaml.safe_dump(test_doc, sort_keys=False), encoding="utf-8")
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "-v",
            f"{workdir}:/work:ro",
            "--entrypoint",
            "promtool",
            inputs.get("promtool_image", PROMTOOL_IMAGE_DEFAULT),
            "test",
            "rules",
            "/work/test.yaml",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = proc.stdout + proc.stderr
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"promtool exited {proc.returncode}: {output.strip()[-400:]}")
    fired = sorted({match.group(1) for match in ALERT_LINE.finditer(output)})
    if proc.returncode == 1 and not fired:
        raise RuntimeError("promtool failed without alert labels: " + output.strip()[-400:])
    return fired


def main(fixture_dir: Path) -> None:
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    metrics = MetricsRegistry.get()
    work = Path(tempfile.mkdtemp(prefix="incident_dlq_"))
    dlq_dir = work / "dlq"
    archive_dir = work / "archive"
    dlq_dir.mkdir(parents=True, exist_ok=True)
    chain = _rig.Chain()

    drivers = {
        "order": lambda: drive_order_producer(metrics, dlq_dir),
        "recorder": lambda: drive_recorder_producer(metrics, dlq_dir),
        "cleanup": lambda: drive_cleanup_producer(metrics, dlq_dir, archive_dir),
    }
    deltas: dict[str, dict[str, float]] = {}
    for source, drive in drivers.items():
        before = snapshot_counts(metrics)
        drive()
        after = snapshot_counts(metrics)
        deltas[source] = {key: after[key] - before.get(key, 0.0) for key in after}
    keys = sorted(set().union(*(set(delta) for delta in deltas.values())))
    chain.mark("order_dlq_grows", any(v > 0 for k, v in deltas["order"].items() if k.startswith("dlq_size_total")))

    rules_path = tree_rules_path()
    rules = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    alert_names = dlq_alert_names(rules)
    fired = {}
    for source in SOURCES:
        fired[source] = promtool_fired(
            rules_path, timeline(deltas[source], keys, inputs), alert_names, inputs, work / f"promtool_{source}"
        )

    chain.mark("recorder_alert_matches_order_source", "RecorderDeadLetterQueueGrowing" in fired["order"])
    _rig.emit(SRC, chain, {source: fired[source] for source in SOURCES})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
