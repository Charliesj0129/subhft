"""Tests for scripts/harness_ledger.py. Every store and archive here is a temporary directory."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import harness_ledger as ledger

SCRIPT = Path(ledger.__file__)
TASK = {"task_id": "T05", "state": "open", "level": "operations", "summary": "ledgers"}
EXAMPLES = {
    "tasks": TASK,
    "verdicts": {"task_id": "T05", "by": "judge", "verdict": "unverified", "reasons": ["no replay"]},
    "decisions": {"subject": "store", "decision": "private folder", "scope": "T05", "replaces": ""},
    "guards": {"guard": "scope", "block_id": "g-1", "mark": "false_block", "note": "quoted pipe"},
    "exposure": {"period_start": "2026-01-01", "period_end": "2026-02-01", "seen_by": "agent", "purpose": "explore"},
    "cards": {
        "task_id": "T07",
        "event": "opened",
        "by": "owner",
        "level": "operations",
        "judge": False,
        "text": "write the card",
        "items": ["scripts/harness_card.py"],
        "digest": "",
        "parent": "",
        "base": "",
        "max_minutes": 0,
        "max_thousand_tokens": 0,
    },
    "findings": {"task_id": "T07", "finding": "stale table", "evidence": "docs/a.md:3"},
    "minutes": {"task_id": "T07", "minutes": 12},
}


def _writable(root: Path) -> None:
    for folder, _, files in os.walk(root):
        os.chmod(folder, 0o700)
        for name in files:
            os.chmod(os.path.join(folder, name), 0o600)


@pytest.fixture
def box(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    store, archive = tmp_path / "store", tmp_path / "archive"
    ledger.init(store, archive)
    yield store, archive
    _writable(tmp_path)


def _add(box: tuple[Path, Path], count: int = 1) -> None:
    for index in range(count):
        ledger.append(*box, "tasks", {**TASK, "task_id": f"task-{index}"})


def _entries(store: Path, kind: str = "tasks") -> Path:
    return ledger.store_layout(store).entry_file(kind)


def _tamper(path: Path, data: bytes) -> None:
    os.chmod(path, 0o600)
    path.write_bytes(data)


def _lines(path: Path) -> list[bytes]:
    return path.read_bytes().splitlines(keepends=True)


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_each_kind_appends_its_fields_and_verifies(
    box: tuple[Path, Path], kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ledger.AGENT_ENV, raising=False)

    first = ledger.append(*box, kind, EXAMPLES[kind])
    second = ledger.append(*box, kind, EXAMPLES[kind])

    assert second["prev"] == first["hash"]
    assert f"{kind}: 2 entries, chain intact" in ledger.verify(*box)


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("tasks", {"level": "huge"}),
        ("tasks", {"task_id": 5}),
        ("tasks", {"extra": "x"}),
        ("verdicts", {"reasons": []}),
        ("verdicts", {"by": "agent"}),
        ("exposure", {"period_end": "2025-01-01"}),
        ("exposure", {"period_start": "2026-13-01"}),
    ],
)
def test_wrong_fields_are_refused(box: tuple[Path, Path], kind: str, change: dict[str, object]) -> None:
    with pytest.raises(ledger.LedgerError):
        ledger.append(*box, kind, {**EXAMPLES[kind], **change})

    assert _entries(box[0], kind).read_bytes() == b""


def test_missing_field_is_refused_by_name(box: tuple[Path, Path]) -> None:
    with pytest.raises(ledger.LedgerError, match="missing field.*summary"):
        ledger.append(*box, "tasks", {k: v for k, v in TASK.items() if k != "summary"})


def _edit(lines: list[bytes]) -> list[bytes]:
    return [lines[0].replace(b"ledgers", b"Ledgers"), *lines[1:]]


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_edit, "entry 1 was edited"),
        (lambda lines: [lines[0].replace(b'":', b'": ', 1), *lines[1:]], "entry 1 was edited"),
        (lambda lines: [lines[0], lines[2]], "entry 2 is out of place"),
        (lambda lines: [lines[1], lines[0], lines[2]], "entry 1 is out of place"),
        (lambda lines: [*lines[:2], lines[2][:-20]], "truncated"),
        (lambda lines: lines[:2], "removed from the end"),
        (lambda lines: [], "removed from the end"),
    ],
    ids=["edited", "respaced", "removed", "reordered", "truncated", "last-removed", "emptied"],
)
def test_damage_fails_verify_and_stops_appends_and_backup(box: tuple[Path, Path], damage, message: str) -> None:
    _add(box, 3)
    path = _entries(box[0])
    _tamper(path, b"".join(damage(_lines(path))))
    damaged = path.read_bytes()

    with pytest.raises(ledger.LedgerError, match=message):
        ledger.verify(*box)
    with pytest.raises(ledger.LedgerError):
        _add(box)
    with pytest.raises(ledger.LedgerError):
        ledger.backup(*box)

    assert path.read_bytes() == damaged
    assert ledger.backups(box[1]) == []


def test_entry_chained_by_something_else_fails_verify(box: tuple[Path, Path]) -> None:
    _add(box)
    path = _entries(box[0])
    forged = json.loads(_lines(path)[0])
    forged.update(seq=2, prev=forged["hash"])
    forged["hash"] = ledger._digest(forged)
    _tamper(path, path.read_bytes() + ledger._canonical(forged))

    with pytest.raises(ledger.LedgerError, match="not written by this program"):
        ledger.verify(*box)


def test_cutting_entries_and_head_together_is_caught_by_the_last_backup(box: tuple[Path, Path]) -> None:
    _add(box, 3)
    saved = ledger.backup(*box)
    layout = ledger.store_layout(box[0])
    kept = _lines(_entries(box[0]))[:2]
    _tamper(_entries(box[0]), b"".join(kept))
    head = {"kind": "tasks", "count": 2, "hash": json.loads(kept[-1])["hash"], "pending": None}
    _tamper(layout.head_file("tasks"), ledger._canonical(head))

    with pytest.raises(ledger.LedgerError, match=f"lost or changed entries held in backup {saved.name}"):
        ledger.verify(*box)
    with pytest.raises(ledger.LedgerError):
        ledger.backup(*box)

    assert ledger.backups(box[1]) == [saved]


@pytest.mark.parametrize("target", ["entry_file", "head_file"])
def test_missing_file_fails_verify(box: tuple[Path, Path], target: str) -> None:
    path = getattr(ledger.store_layout(box[0]), target)("guards")
    os.chmod(path.parent, 0o700)
    path.unlink()

    with pytest.raises(ledger.LedgerError, match="missing"):
        ledger.verify(*box)


def test_foreign_file_in_the_store_fails_verify(box: tuple[Path, Path]) -> None:
    folder = ledger.store_layout(box[0]).entries
    os.chmod(folder, 0o700)
    (folder / "other.jsonl").write_text("")

    with pytest.raises(ledger.LedgerError, match="did not write"):
        ledger.verify(*box)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_file_modes_block_plain_writes_removal_and_new_files(box: tuple[Path, Path]) -> None:
    _add(box)
    layout = ledger.store_layout(box[0])

    for path in (_entries(box[0]), layout.head_file("tasks")):
        with pytest.raises(PermissionError):
            path.open("ab")
        with pytest.raises(PermissionError):
            path.unlink()
    with pytest.raises(PermissionError):
        (layout.entries / "new").touch()
    with pytest.raises(PermissionError):
        layout.entries.rename(layout.base / "moved")


def test_loosened_mode_is_reported(box: tuple[Path, Path]) -> None:
    os.chmod(_entries(box[0]), 0o600)

    assert "warning: tasks: the file mode allows writing" in ledger.verify(*box)


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "a1" * 15,
        "sk-ant-" + "Zz9_" * 8,
        "AKIA" + "ABCD1234" * 2,
        "password=" + "hunter2hunter2",
        "SHIOAJI_SECRET_KEY=" + "Ab3dEf6hIj9kLm2nOp5q",
        "secret_key: " + "Hunter2xyz",
        "secretKey: " + "Hunter2xyz",
        "secret key: " + "Hunter2xyz",
        "SECRET_KEY_ID=" + "Hunter2xyz",
        "DB_PASSWORD_PROD=" + "Hunter2xyz",
        "A" + "123456789",
        "account " + "9876543",
        "-----BEGIN " + "PRIVATE KEY-----",
        "postgres://user:" + "pw123456@host/db",
    ],
)
def test_secret_in_a_value_is_refused_by_field_name_and_not_echoed(box: tuple[Path, Path], secret: str) -> None:
    with pytest.raises(ledger.LedgerError, match="field 'summary'") as caught:
        ledger.append(*box, "tasks", {**TASK, "summary": f"see {secret} here"})

    assert secret not in str(caught.value)
    assert _entries(box[0]).read_bytes() == b""


@pytest.mark.parametrize(
    "payload",
    [
        {**TASK, "account_id": "x"},
        {**TASK, "api_key": "x"},
        {**TASK, "ghp_" + "b2" * 15: "x"},
        {**TASK, "notes": {"deep": ["ghp_" + "b2" * 15]}},
    ],
)
def test_secret_names_and_nested_values_are_refused(box: tuple[Path, Path], payload: dict[str, object]) -> None:
    with pytest.raises(ledger.LedgerError, match="refused") as caught:
        ledger.append(*box, "tasks", payload)

    assert "ghp_" not in str(caught.value)


def test_hashes_commits_and_dates_are_not_taken_for_secrets(box: tuple[Path, Path]) -> None:
    summary = "commit ec91f1c54 sha " + "0f" * 32 + " on 2026-12-26, 20261226, 41000 tokens"

    assert ledger.append(*box, "tasks", {**TASK, "summary": summary})["seq"] == 1


def test_owner_decision_is_refused_inside_an_agent_session(
    box: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ledger.AGENT_ENV, "")

    with pytest.raises(ledger.LedgerError, match="agent session"):
        ledger.append(*box, "decisions", EXAMPLES["decisions"])

    assert _entries(box[0], "decisions").read_bytes() == b""


@pytest.mark.parametrize("fail_on", [1, 2], ids=["before-the-entry", "between-entry-and-head"])
def test_crash_during_append_is_recovered(
    box: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fail_on: int
) -> None:
    _add(box)
    calls = []
    real_write_head, real_append = ledger._write_head, ledger._append_line

    def crash_head(*args: object) -> None:
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        real_write_head(*args)

    def crash_append(*args: object) -> None:
        raise KeyboardInterrupt

    if fail_on == 1:
        monkeypatch.setattr(ledger, "_append_line", crash_append)
    else:
        monkeypatch.setattr(ledger, "_write_head", crash_head)
    with pytest.raises(KeyboardInterrupt):
        _add(box)
    monkeypatch.setattr(ledger, "_write_head", real_write_head)
    monkeypatch.setattr(ledger, "_append_line", real_append)

    warnings = [line for line in ledger.verify(*box) if "interrupted" in line]
    _add(box)

    assert len(warnings) == 1 and ("announced but is not there" in warnings[0]) == (fail_on == 1)
    assert f"tasks: {fail_on + 1} entries, chain intact" in ledger.verify(*box)
    assert not any("interrupted" in line for line in ledger.verify(*box))


def test_two_concurrent_writers_keep_one_chain(box: tuple[Path, Path]) -> None:
    store, archive = box
    program = (
        "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
        "from scripts import harness_ledger as h; sys.stdin.read(); "
        f"[h.append(Path(sys.argv[2]), Path(sys.argv[3]), 'tasks', {TASK!r}) for _ in range(25)]"
    )
    args = [sys.executable, "-c", program, str(ledger.ROOT), str(store), str(archive)]
    writers = [subprocess.Popen(args, stdin=subprocess.PIPE) for _ in range(2)]
    for writer in writers:
        assert writer.stdin is not None
        writer.stdin.close()

    assert [writer.wait(timeout=120) for writer in writers] == [0, 0]
    assert "tasks: 50 entries, chain intact" in ledger.verify(*box)


def test_backups_never_overwrite_and_restore_into_a_new_folder(box: tuple[Path, Path], tmp_path: Path) -> None:
    store, archive = box
    _add(box, 2)
    first = ledger.backup(*box)
    first_bytes = _entries_of(first)
    _add(box)
    second = ledger.backup(*box)

    used = ledger.restore(archive, tmp_path / "restored")
    ledger.restore(archive, tmp_path / "older", first.name)

    assert first != second
    assert _entries_of(first) == first_bytes
    assert used == second
    assert _entries(tmp_path / "restored").read_bytes() == _entries(store).read_bytes()
    assert _entries(tmp_path / "older").read_bytes() == first_bytes
    assert "tasks: 3 entries, chain intact" in ledger.verify(tmp_path / "restored", archive)


def _entries_of(backup: Path) -> bytes:
    return ledger.Layout(backup).entry_file("tasks").read_bytes()


def test_restore_refuses_an_existing_folder_and_a_damaged_backup(box: tuple[Path, Path], tmp_path: Path) -> None:
    _add(box, 2)
    saved = ledger.backup(*box)
    (tmp_path / "taken").mkdir()

    with pytest.raises(ledger.LedgerError, match="new folder"):
        ledger.restore(box[1], tmp_path / "taken")
    path = ledger.Layout(saved).entry_file("tasks")
    _tamper(path, _lines(path)[0])
    with pytest.raises(ledger.LedgerError, match="removed from the end"):
        ledger.restore(box[1], tmp_path / "fresh")
    with pytest.raises(ledger.LedgerError, match="does not verify"):
        ledger.verify(*box)

    assert not (tmp_path / "fresh").exists()


def test_lost_store_is_an_error_and_is_not_started_again(box: tuple[Path, Path]) -> None:
    store, archive = box
    ledger.backup(*box)
    _writable(store)
    shutil.rmtree(store)

    with pytest.raises(ledger.LedgerError, match="no ledger store"):
        ledger.verify(*box)
    with pytest.raises(ledger.LedgerError, match="holds backups"):
        ledger.init(store, archive)


def test_init_refuses_an_existing_store(box: tuple[Path, Path]) -> None:
    with pytest.raises(ledger.LedgerError, match="already exists"):
        ledger.init(*box)


def _run(box: tuple[Path, Path], *args: str, stdin: str = "") -> int:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stdin", io.StringIO(stdin))
        return ledger.main(["--store", str(box[0]), "--archive", str(box[1]), *args])


def test_command_line_exit_codes(box: tuple[Path, Path], tmp_path: Path) -> None:
    assert _run(box, "append", "tasks", stdin=json.dumps(TASK)) == 0
    assert _run(box, "append", "tasks", stdin="not json") == 1
    assert _run(box, "backup") == 0
    assert _run(box, "restore", str(tmp_path / "back")) == 0
    assert _run(box, "verify") == 0
    _tamper(_entries(box[0]), b"")
    assert _run(box, "verify") == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unreadable_store_is_an_error(box: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    os.chmod(_entries(box[0]), 0)

    assert _run(box, "verify") == 2
    assert "cannot read" in capsys.readouterr().err


def test_bad_arguments_are_not_echoed(box: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    secret = "ghp_" + "c3" * 15

    with pytest.raises(SystemExit) as caught:
        _run(box, "append", "tasks", secret)

    assert caught.value.code == 2
    assert secret not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("kind", "change"),
    [("minutes", {}), *(("cards", {"event": event}) for event in sorted(ledger.OWNER_CARD_EVENTS))],
)
def test_owner_entries_are_refused_inside_an_agent_session(
    box: tuple[Path, Path], kind: str, change: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ledger.AGENT_ENV, "1")

    with pytest.raises(ledger.LedgerError, match="agent session"):
        ledger.append(*box, kind, {**EXAMPLES[kind], **change})

    assert _entries(box[0], kind).read_bytes() == b""


def test_entries_returns_the_fields_of_a_verified_chain(box: tuple[Path, Path]) -> None:
    _add(box, 2)

    assert [e["task_id"] for e in ledger.entries(*box, "tasks")] == ["task-0", "task-1"]

    _tamper(_entries(box[0]), b"".join(_lines(_entries(box[0]))[:1]))
    with pytest.raises(ledger.LedgerError, match="removed from the end"):
        ledger.entries(*box, "tasks")


@pytest.mark.parametrize("change", [{"kind": "guards"}, {"extra": 1}, {"count": True}])
def test_a_head_record_of_another_shape_fails_verify(box: tuple[Path, Path], change: dict[str, object]) -> None:
    _add(box)
    path = ledger.store_layout(box[0]).head_file("tasks")
    os.chmod(path.parent, 0o700)
    os.chmod(path, 0o600)
    path.write_bytes(ledger._canonical({**json.loads(path.read_bytes()), **change}))

    with pytest.raises(ledger.LedgerError, match="tasks: the head record is damaged"):
        ledger.verify(*box)


def test_a_field_given_twice_is_refused(box: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    store, archive = box
    text = json.dumps(TASK)[:-1] + ', "level": "other"}'
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))

    assert ledger.main(["--store", str(store), "--archive", str(archive), "append", "tasks"]) == 1
    assert ledger.verify(store, archive)[0] == "tasks: 0 entries, chain intact"


@pytest.mark.parametrize("name", ["tasks.jsonl.old", "entries.bak/decisions.jsonl"])
def test_a_foreign_file_beside_the_folders_fails_verify(box: tuple[Path, Path], name: str) -> None:
    store, archive = box
    base = ledger.store_layout(store).base
    os.chmod(base, 0o700)
    (base / name).parent.mkdir(exist_ok=True)
    (base / name).write_text("{}")

    with pytest.raises(ledger.LedgerError, match="did not write"):
        ledger.verify(store, archive)


def test_backup_says_what_verify_warns_about(box: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    store, archive = box
    _add(box)
    os.chmod(ledger.store_layout(store).entry_file("tasks"), 0o600)

    assert ledger.main(["--store", str(store), "--archive", str(archive), "backup"]) == 0
    assert "warning: tasks: the file mode allows writing" in capsys.readouterr().out
