"""The migration check catches the recorded rebuild from an old column list and does not pass what it cannot read."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_migrations", ROOT / "scripts/check_migrations.py")
assert _spec and _spec.loader
cm = importlib.util.module_from_spec(_spec)
sys.modules["check_migrations"] = cm
_spec.loader.exec_module(cm)

REAL = ROOT / cm.MIGRATIONS
REBUILD = "20260425_001_fills_replacing_merge_tree.sql"


def _write(tmp_path: Path, *statements: str) -> Path:
    for index, sql in enumerate(statements, 1):
        (tmp_path / f"2026010{index}_001_step.sql").write_text(f"-- Up\n{sql}\n", encoding="utf-8")
    return tmp_path


def test_todays_tree_passes_and_every_accepted_entry_still_matches() -> None:
    findings, accepted, _ = cm.evaluate(REAL)
    assert findings == []
    assert sorted(accepted) == sorted(cm.ACCEPTED)


def test_incident_20260821_rebuild_reverts_three_later_alters(tmp_path: Path) -> None:
    for path in REAL.glob("*.sql"):
        if path.name < "20260821":
            shutil.copy(path, tmp_path)
    findings = cm.evaluate(tmp_path)[0]
    for column in ("tax_scaled", "decision_price", "arrival_price", "instrument_type", "oc_type"):
        assert f"{REBUILD}: rebuild of hft.fills lost column {column}" in findings
    assert cm.main(["--dir", str(tmp_path)]) == 1


def test_dropped_column_and_changed_type_are_findings(tmp_path: Path) -> None:
    directory = _write(
        tmp_path,
        "CREATE TABLE d.t (a Int64 CODEC(DoubleDelta, LZ4), b String) ENGINE = MergeTree() ORDER BY a;",
        "ALTER TABLE d.t DROP COLUMN b, MODIFY COLUMN a UInt64;",
    )
    assert cm.evaluate(directory)[0] == [
        "20260102_001_step.sql: d.t dropped column b",
        "20260102_001_step.sql: d.t changed a from Int64 to UInt64",
    ]


def test_drop_and_create_with_fewer_columns_is_a_rebuild(tmp_path: Path) -> None:
    directory = _write(
        tmp_path,
        "CREATE TABLE d.t (a Int64, b String) ENGINE = MergeTree() ORDER BY a TTL a + 1;",
        "DROP TABLE d.t;\nCREATE TABLE d.t (a Int64) ENGINE = MergeTree() ORDER BY a;",
    )
    assert cm.evaluate(directory)[0] == [
        "20260102_001_step.sql: rebuild of d.t lost column b",
        "20260102_001_step.sql: rebuild of d.t lost its TTL",
    ]


def test_create_of_an_existing_table_with_other_columns_is_reported(tmp_path: Path) -> None:
    directory = _write(
        tmp_path,
        "CREATE TABLE d.t (a Int64) ENGINE = Memory;",
        "CREATE TABLE IF NOT EXISTS d.t (a Int64, b String) ENGINE = Memory;",
    )
    assert cm.evaluate(directory)[0] == ["20260102_001_step.sql: CREATE of existing d.t with other columns is ignored"]


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE d.t CLEAR COLUMN a;",
        "ALTER TABLE d.missing ADD COLUMN b String;",
        "GRANT SELECT ON d.t TO x;",
        "CREATE DICTIONARY d.x (a Int64) PRIMARY KEY a;",
    ],
)
def test_a_statement_that_cannot_be_parsed_is_a_finding(tmp_path: Path, statement: str) -> None:
    directory = _write(tmp_path, "CREATE TABLE d.t (a Int64) ENGINE = Memory;", statement)
    findings = cm.evaluate(directory)[0]
    assert len(findings) == 1
    assert findings[0].startswith("20260102_001_step.sql: statement 1 not parsed")


def test_server_export_is_compared_column_by_column(tmp_path: Path) -> None:
    directory = _write(tmp_path, "CREATE TABLE d.t (a Int64, b String) ENGINE = Memory;")
    export = tmp_path / "columns.tsv"
    export.write_text("d\tt\ta\tInt64\n", encoding="utf-8")
    assert cm.compare_server(directory, export) == ["d.t.b: migrations=String server=None"]


def test_two_files_with_one_version_are_a_finding(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / f"20270101_001_{name}.sql").write_text(f"-- Up\nCREATE TABLE d.{name} (x Int64) ENGINE = Log;\n")
    assert cm.evaluate(tmp_path)[0] == ["20270101_001: 20270101_001_a.sql and 20270101_001_b.sql share this version"]


def test_empty_directory_is_an_input_error(tmp_path: Path) -> None:
    assert cm.main(["--dir", str(tmp_path)]) == 2


FULL = "(a Int64, b String) ENGINE = MergeTree() ORDER BY a TTL a + INTERVAL 90 DAY;"


@pytest.mark.parametrize(
    "swap",
    [
        "RENAME TABLE d.t TO d.old, d.new TO d.t;",
        "RENAME TABLE d.t TO d.old;\nRENAME TABLE d.new TO d.t;",
        "DROP TABLE d.t;\nRENAME TABLE d.new TO d.t;",
    ],
)
def test_a_rebuild_by_rename_is_seen_however_it_is_split(tmp_path: Path, swap: str) -> None:
    create = "CREATE TABLE d.new (a Int64) ENGINE = MergeTree() ORDER BY a;"
    assert cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", f"{create}\n{swap}"))[0] == [
        "20260102_001_step.sql: rebuild of d.t lost column b",
        "20260102_001_step.sql: rebuild of d.t lost its TTL",
    ]


@pytest.mark.parametrize(("columns", "lost"), [("a Int64, b String", False), ("a Int64", True)])
def test_the_helper_table_of_an_exchange_is_not_a_lost_table(tmp_path: Path, columns: str, lost: bool) -> None:
    helper = f"CREATE TABLE d.new ({columns}) ENGINE = MergeTree() ORDER BY a TTL a + INTERVAL 90 DAY;"
    fill = "INSERT INTO d.new SELECT * FROM d.t;\nEXCHANGE TABLES d.t AND d.new;"
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", f"{helper}\n{fill}\nDROP TABLE d.new;"))[0]
    assert found == (["20260102_001_step.sql: rebuild of d.t lost column b"] if lost else [])


@pytest.mark.parametrize("back", ["b String", "b String DEFAULT 'x'", "b String CODEC(ZSTD(3))"])
@pytest.mark.parametrize(
    "loss",
    [
        "ALTER TABLE d.t DROP COLUMN b;",
        "CREATE TABLE d.new (a Int64) ENGINE = MergeTree() ORDER BY a;\nDROP TABLE d.t;\nRENAME TABLE d.new TO d.t;",
    ],
)
def test_a_column_is_repaired_only_with_its_default_and_codec(tmp_path: Path, loss: str, back: str) -> None:
    whole = "b String DEFAULT 'x' CODEC(ZSTD(3))"
    create = f"CREATE TABLE d.t (a Int64, {whole}) ENGINE = MergeTree() ORDER BY a;"

    assert cm.evaluate(_write(tmp_path, create, loss, f"ALTER TABLE d.t ADD COLUMN {whole};"))[0] == []
    (found,) = cm.evaluate(_write(tmp_path, create, loss, f"ALTER TABLE d.t ADD COLUMN {back};"))[0]
    assert found.endswith("column b")


def test_a_table_of_an_earlier_file_that_is_dropped_is_lost(tmp_path: Path) -> None:
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", "DROP TABLE d.t;"))[0]
    assert found == ["20260102_001_step.sql: table d.t dropped"]


@pytest.mark.parametrize(
    ("statement", "finding"),
    [
        ("ALTER TABLE d.t REMOVE TTL;", "d.t lost its TTL"),
        (
            "ALTER TABLE d.t MODIFY TTL a + INTERVAL 1 DAY;",
            "d.t changed its TTL from a + INTERVAL 90 DAY to a + INTERVAL 1 DAY",
        ),
        ("TRUNCATE TABLE d.t;", "d.t truncated"),
        ("TRUNCATE TABLE IF EXISTS d.t;", "d.t truncated"),
    ],
)
def test_statements_that_delete_or_stop_deleting_rows_are_findings(
    tmp_path: Path, statement: str, finding: str
) -> None:
    directory = _write(tmp_path, f"CREATE TABLE d.t {FULL}", statement)
    assert cm.evaluate(directory)[0] == [f"20260102_001_step.sql: {finding}"]


@pytest.mark.parametrize(
    ("steps", "finding"),
    [
        (["ALTER TABLE d.t REMOVE TTL;", "ALTER TABLE d.t MODIFY TTL a + INTERVAL 1 DAY;"], "gained the TTL"),
        (["ALTER TABLE d.t REMOVE TTL;", "ALTER TABLE d.t MODIFY TTL a + INTERVAL 1 DAY;"], "d.t lost its TTL"),
        (["ALTER TABLE d.t MODIFY COLUMN b String TTL a + INTERVAL 1 DAY;"], "values of d.t.b now expire"),
        (["RENAME TABLE d.t TO d.x;"], "table d.t renamed to d.x and nothing took its name"),
        (["CREATE MATERIALIZED VIEW d.v AS SELECT 1;", "DROP VIEW d.v;"], "view d.v dropped"),
    ],
)
def test_a_loss_that_a_second_look_used_to_hide_is_a_finding(tmp_path: Path, steps: list[str], finding: str) -> None:
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", *steps))[0]
    assert any(finding in text for text in found), found


def test_a_loss_that_is_put_back_and_a_mention_of_ttl_in_a_comment_are_not_findings(tmp_path: Path) -> None:
    steps = (
        "ALTER TABLE d.t REMOVE TTL;",
        "ALTER TABLE d.t MODIFY TTL a + INTERVAL 90 DAY;",
        "RENAME TABLE d.t TO d.x;\nRENAME TABLE d.x TO d.t;",
        "ALTER TABLE d.t MODIFY COLUMN b String COMMENT 'no TTL here';",
    )
    findings = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", *steps))[0]
    assert [f for f in findings if "gained" not in f] == []


def test_a_third_file_with_an_accepted_version_is_a_finding(tmp_path: Path) -> None:
    for path in REAL.glob("*.sql"):
        shutil.copy(path, tmp_path)
    (tmp_path / "20260505_001_zzz.sql").write_text("-- Up\nSELECT 1;\n", encoding="utf-8")
    assert any("20260505_001_zzz.sql share this version" in text for text in cm.evaluate(tmp_path)[0])


def test_a_new_file_that_sorts_before_one_on_main_is_a_finding(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "-C", str(tmp_path), *who, *args], check=True, capture_output=True)

    _write(tmp_path, "SELECT 1;", "SELECT 1;")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert cm.late_files(tmp_path) == []

    (tmp_path / "20260101_002_late.sql").write_text("-- Up\nSELECT 1;\n", encoding="utf-8")
    (tmp_path / "20260103_001_next.sql").write_text("-- Up\nSELECT 1;\n", encoding="utf-8")

    assert [text.split(":")[0] for text in cm.late_files(tmp_path)] == ["20260101_002_late.sql"]


@pytest.mark.parametrize(
    "first", ["a Int64 COMMENT '1) key'", "a String DEFAULT ':)'", "a Enum8('x)' = 1, 'it\\'s (' = 2)"]
)
def test_a_bracket_inside_a_string_does_not_end_the_column_list(tmp_path: Path, first: str) -> None:
    engine = "ENGINE = MergeTree() ORDER BY a"
    rebuild = f"DROP TABLE d.t;\nCREATE TABLE d.t ({first}) {engine};"
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t ({first}, b String) {engine};", rebuild))[0]
    assert found == ["20260102_001_step.sql: rebuild of d.t lost column b"]


@pytest.mark.parametrize(
    "steps",
    [
        [f"DROP TABLE d.t;\nCREATE TABLE d.t {FULL}\nDROP TABLE d.t;"],
        ["DROP TABLE d.t;", f"CREATE TABLE d.t {FULL}\nDROP TABLE d.t;"],
    ],
)
def test_a_table_that_is_made_again_and_dropped_again_is_lost(tmp_path: Path, steps: list[str]) -> None:
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {FULL}", *steps))[0]
    assert [text.partition(": ")[2] for text in found] == ["table d.t dropped"]


STORED = "(a Int64, b String DEFAULT 'x, (', c Int64 CODEC(Delta, LZ4)) ENGINE = MergeTree() ORDER BY a"


@pytest.mark.parametrize(
    ("alter", "rebuilt", "finding"),
    [
        (
            "MODIFY SETTING non_replicated_deduplication_window = 10000",
            STORED,
            "lost setting non_replicated_deduplication_window 10000",
        ),
        ("MODIFY COLUMN a Int64 DEFAULT 7", STORED, "lost a default DEFAULT 7"),
        ("MODIFY COLUMN b REMOVE DEFAULT", STORED.replace(" DEFAULT 'x, ('", ""), None),
        ("RESET SETTING s", STORED.replace("DEFAULT 'x, ('", "DEFAULT 'y'"), "changed b default from"),
        ("RESET SETTING s", STORED.replace(" CODEC(Delta, LZ4)", ""), "lost c codec CODEC(DELTA,LZ4)"),
        ("RESET SETTING s", STORED.replace("MergeTree()", "ReplacingMergeTree()"), "changed ENGINE from MergeTree to"),
        ("RESET SETTING s", STORED.replace("BY a", "BY (a, b)"), "changed ORDER BY from a to (a,b)"),
        ("RESET SETTING s", STORED + " SETTINGS index_granularity = 8192", None),
    ],
)
def test_a_rebuild_from_an_older_definition_is_seen_beyond_the_columns(
    tmp_path: Path, alter: str, rebuilt: str, finding: str | None
) -> None:
    swap = f"CREATE TABLE d.n {rebuilt};\nRENAME TABLE d.t TO d.old, d.n TO d.t;"
    found = cm.evaluate(_write(tmp_path, f"CREATE TABLE d.t {STORED};", f"ALTER TABLE d.t {alter};", swap))[0]
    assert len(found) == (finding is not None), found
    assert finding is None or finding in found[0]


def test_a_removed_default_changes_no_type_and_a_copy_keeps_the_definition(tmp_path: Path) -> None:
    copy = "CREATE TABLE d.n AS d.t;\nRENAME TABLE d.t TO d.old, d.n TO d.t;"
    directory = _write(
        tmp_path, f"CREATE TABLE d.t {STORED} SETTINGS s = 1;", "ALTER TABLE d.t MODIFY COLUMN b REMOVE DEFAULT;", copy
    )
    assert cm.evaluate(directory)[0] == []
