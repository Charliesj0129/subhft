from pathlib import Path

import yaml


def test_wal_corruption_alert_uses_first_scrape_counter_value():
    root = Path(__file__).resolve().parents[2]
    rules = yaml.safe_load((root / "config/monitoring/alerts/rules.yaml").read_text())
    rule = next(
        rule for group in rules["groups"] for rule in group["rules"] if rule.get("alert") == "WALCorruptionDetected"
    )
    assert rule["expr"] == 'wal_corrupt_files_total{job="wal-loader"} > 0'
    assert rule["for"] == "0s"
    assert rule["labels"]["severity"] == "critical"
