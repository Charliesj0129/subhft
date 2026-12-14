#!/usr/bin/env python3
"""Inventory configured Prometheus rules and named test cases, not semantic coverage."""

from pathlib import Path

import yaml


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    config = yaml.safe_load((root / "config/monitoring/prometheus.yml").read_text())
    alert_dir = root / "config/monitoring/alerts"
    tests = yaml.safe_load((alert_dir / "rules_test.yaml").read_text())
    loaded_tests = set(tests["rule_files"])
    tested = {case["alertname"] for test in tests["tests"] for case in test.get("alert_rule_test", [])}
    rules: list[tuple[str, str, str]] = []
    for configured in config["rule_files"]:
        filename = Path(configured).name
        doc = yaml.safe_load((alert_dir / filename).read_text())
        for group in doc["groups"]:
            for rule in group["rules"]:
                kind = "alert" if "alert" in rule else "record"
                rules.append((filename, kind, rule[kind]))
    alerts = [(filename, name) for filename, kind, name in rules if kind == "alert"]
    named = [(filename, name) for filename, name in alerts if filename in loaded_tests and name in tested]
    expression_tests = sum(len(test.get("promql_expr_test", [])) for test in tests["tests"])
    print(f"configured_rules={len(rules)} alerts={len(alerts)} recording={len(rules) - len(alerts)}")
    print(f"alerts_named_in_loaded_test_files={len(named)}/{len(alerts)} promql_expression_tests={expression_tests}")
    print("untested_rule_files=" + ",".join(sorted({filename for filename, _, _ in rules} - loaded_tests)))
    print("Named cases are an upper bound, not proof of behavioral coverage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
