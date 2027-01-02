"""Keep the harness ledgers: append-only files in which each entry carries the hash of the one before (task T05).

Usage: harness_ledger.py init                  create the store; refused when it or a backup of it exists
       harness_ledger.py append KIND           append the JSON object read from standard input
       harness_ledger.py verify                check every chain against its head record and the last backup
       harness_ledger.py backup                verify, then copy the store to a new backup folder
       harness_ledger.py restore DEST [NAME]   copy the last (or the named) backup to a new folder and verify it

Options: --store DIR and --archive DIR, both before the command. What this can and cannot refuse is in
docs/agent-harness/ledgers.md.

Exit 0 done; 1 refused or a chain is broken; 2 usage error, or the store or archive cannot be read or written.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, NoReturn

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from scripts.harness_snapshot import SECRET_LINE  # noqa: E402

DEFAULT_STORE = Path("/home/charlie/hft_harness_private")
DEFAULT_ARCHIVE = Path("/home/charlie/hft_archive/harness_ledgers")
SCHEMA = "harness_ledger.v1"
GENESIS = "0" * 64
AGENT_ENV = "CLAUDECODE"
OWNER_KIND = "decisions"
ENTRY_KEYS = frozenset({"schema", "kind", "seq", "at", "prev", "fields", "hash"})
BACKUP_NAME = re.compile(r"b(\d{6,})-\d{8}T\d{6}Z")


class LedgerError(Exception):
    """A refused write, or a store or backup that does not verify."""


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _text_or_empty(value: Any) -> bool:
    return isinstance(value, str)


def _texts(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(_text(item) for item in value)


def _texts_or_empty(value: Any) -> bool:
    return isinstance(value, list) and all(_text(item) for item in value)


def _flag(value: Any) -> bool:
    return isinstance(value, bool)


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _day(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _one_of(*allowed: str) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, str) and value in allowed


KINDS: dict[str, dict[str, Callable[[Any], bool]]] = {
    "tasks": {
        "task_id": _text,
        "state": _text,
        "level": _one_of("other", "operations", "data", "money"),
        "summary": _text,
    },
    "verdicts": {
        "task_id": _text,
        "by": _one_of("judge", "owner"),
        "verdict": _one_of("wrong", "unverified", "provisionally_correct", "correct"),
        "reasons": _texts,
    },
    OWNER_KIND: {"subject": _text, "decision": _text, "scope": _text, "replaces": _text_or_empty},
    "guards": {"guard": _text, "block_id": _text, "mark": _one_of("false_block", "correct_block"), "note": _text},
    "exposure": {"period_start": _day, "period_end": _day, "seen_by": _text, "purpose": _text},
    "cards": {
        "task_id": _text,
        "event": _one_of(
            "opened",
            "split",
            "frozen",
            "read",
            "answered",
            "approved",
            "vetoed",
            "recomputed",
            "submitted",
            "attacked",
            "sorted",
        ),
        "by": _one_of("owner", "model", "program", "agent"),
        "level": _one_of("other", "operations", "data", "money"),
        "judge": _flag,
        "text": _text_or_empty,
        "items": _texts_or_empty,
        "digest": _text_or_empty,
        "parent": _text_or_empty,
        "base": _text_or_empty,
        "max_minutes": _count,
        "max_thousand_tokens": _count,
    },
    "findings": {"task_id": _text, "finding": _text, "evidence": _text},
    "minutes": {"task_id": _text, "minutes": _positive},
}
OWNER_CARD_EVENTS = frozenset({"opened", "split", "approved", "vetoed"})

SENSITIVE_NAME = re.compile(
    r"(?i)(?<![a-z])(password|passwd|secret|token|api[_-]?key|credential|account([_-]?(id|no|number))?|person[_-]?id)"
    r"(?![a-z])"
)
SENSITIVE_VALUES = (
    SECRET_LINE,
    re.compile(r"sk-[A-Za-z0-9_-]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}"),
    re.compile(
        r"(?i)(password|passwd|secret|token|(api|access|private)[ _-]?key)([ _-]?(key|value|id))*(?-i:_[A-Z0-9_]+)?[\"']?\s*[:=]\s*[\"']?[^\s\"']{6,}"
    ),
    re.compile(r"(?i)\b(account|acct|person)([ _-]?(id|no|number))?\b\W{0,4}[A-Z]?\d{6,}"),
    re.compile(r"\b[A-Z][12]\d{8}\b"),
    re.compile(r"(?<![\w.])\d{7}(?![\w.])|\b\d[A-Z0-9]{3}-\d{7}\b"),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
)


def scan(payload: Any, field: str = "") -> None:
    """Refuse a payload that looks like a credential, token or account id, naming the field and no value."""
    if isinstance(payload, Mapping):
        for name, item in payload.items():
            label = SENSITIVE_NAME.search(str(name))
            if label:
                raise LedgerError(f"refused: a field named like {label.group(0)!r} may not be stored")
            if any(p.search(str(name)) for p in SENSITIVE_VALUES):
                raise LedgerError("refused: a field name looks like a credential or account id")
            scan(item, field or (str(name) if _known_field(name) else "(unlisted)"))
    elif isinstance(payload, list):
        for item in payload:
            scan(item, field)
    elif payload is not None and not isinstance(payload, bool):
        if any(p.search(str(payload)) for p in SENSITIVE_VALUES):
            raise LedgerError(f"refused: field {field!r} looks like a credential, token or account id")


def _known_field(name: object) -> bool:
    return any(name in fields for fields in KINDS.values())


def validate(kind: str, fields: Mapping[str, Any]) -> None:
    """Require exactly the fields of ``kind``, each with its type."""
    spec = KINDS[kind]
    missing = sorted(spec.keys() - fields.keys())
    if missing:
        raise LedgerError(f"{kind}: missing field(s) {', '.join(missing)}")
    if fields.keys() - spec.keys():
        raise LedgerError(f"{kind}: unlisted field(s), not echoed; the fields are {', '.join(spec)}")
    for name, check in spec.items():
        if not check(fields[name]):
            raise LedgerError(f"{kind}: field {name!r} has the wrong type or value")
    if kind == "exposure" and fields["period_start"] > fields["period_end"]:
        raise LedgerError("exposure: field 'period_end' is before 'period_start'")


def _canonical(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _digest(record: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical({k: v for k, v in record.items() if k != "hash"})).hexdigest()


@dataclass(frozen=True)
class Layout:
    base: Path

    @property
    def entries(self) -> Path:
        return self.base / "entries"

    @property
    def heads(self) -> Path:
        return self.base / "heads"

    def entry_file(self, kind: str) -> Path:
        return self.entries / f"{kind}.jsonl"

    def head_file(self, kind: str) -> Path:
        return self.heads / f"{kind}.json"


def store_layout(store: Path) -> Layout:
    return Layout(store / "ledgers")


@dataclass(frozen=True)
class Chain:
    data: bytes
    hashes: tuple[str, ...]
    head_behind: bool
    entry_missing: bool

    @property
    def last(self) -> str:
        return self.hashes[-1] if self.hashes else GENESIS


def read_chain(layout: Layout, kind: str) -> Chain:
    """The chain of ``kind`` when its entries and head record agree; raises LedgerError otherwise."""
    path = layout.entry_file(kind)
    try:
        data = path.read_bytes()
        head = json.loads(layout.head_file(kind).read_bytes())
        count, head_hash, pending = head["count"], head["hash"], head["pending"]
        if head.keys() != {"kind", "count", "hash", "pending"} or head["kind"] != kind:
            raise ValueError
    except FileNotFoundError as exc:
        raise LedgerError(f"{kind}: {exc.filename} is missing") from None
    except (ValueError, KeyError, TypeError):
        raise LedgerError(f"{kind}: the head record is damaged") from None
    if data and not data.endswith(b"\n"):
        raise LedgerError(f"{kind}: the last entry is truncated")
    hashes: list[str] = []
    for seq, line in enumerate(data.splitlines(keepends=True), start=1):
        where = f"{kind}: entry {seq}"
        try:
            entry = json.loads(line)
            intact = entry.keys() == ENTRY_KEYS and _canonical(entry) == line and entry["hash"] == _digest(entry)
        except (ValueError, AttributeError):
            intact = False
        if not intact:
            raise LedgerError(f"{where} was edited or is damaged")
        if (entry["schema"], entry["kind"], entry["seq"]) != (SCHEMA, kind, seq):
            raise LedgerError(f"{where} is out of place (removed, reordered or from another ledger)")
        if entry["prev"] != (hashes[-1] if hashes else GENESIS):
            raise LedgerError(f"{where} does not follow the entry before it")
        if not isinstance(entry["fields"], dict):
            raise LedgerError(f"{where} was edited or is damaged")
        validate(kind, entry["fields"])
        hashes.append(entry["hash"])
    if type(count) is not int or count < 0:
        raise LedgerError(f"{kind}: the head record is damaged")
    if len(hashes) < count:
        raise LedgerError(
            f"{kind}: entries were removed from the end; the head record has {count}, found {len(hashes)}"
        )
    if head_hash != (hashes[count - 1] if count else GENESIS):
        raise LedgerError(f"{kind}: the entries do not match the head record")
    behind = len(hashes) == count + 1 and hashes[-1] == pending
    if len(hashes) != count and not behind:
        raise LedgerError(f"{kind}: entries past the head record were not written by this program")
    return Chain(data, tuple(hashes), behind, pending is not None and not behind)


def backups(archive: Path) -> list[Path]:
    """The finished backups, oldest first; an archive that does not exist yet has none."""
    try:
        names = os.listdir(archive)
    except FileNotFoundError:
        return []
    found = [(int(match.group(1)), name) for name in names if (match := BACKUP_NAME.fullmatch(name))]
    return [archive / name for _, name in sorted(found)]


def _check_names(layout: Layout) -> None:
    beside = set(os.listdir(layout.base)) - {"entries", "heads", "lock"} if layout.base.is_dir() else set()
    if beside:
        raise LedgerError(f"{layout.base} holds {len(beside)} file(s) this program did not write")
    for folder, suffix, spare in ((layout.entries, ".jsonl", ""), (layout.heads, ".json", ".json.tmp")):
        allowed = {f"{kind}{end}" for kind in KINDS for end in (suffix, spare or suffix)}
        try:
            extra = set(os.listdir(folder)) - allowed
        except FileNotFoundError:
            raise LedgerError(
                f"{folder} is missing; restore a backup, or run init if there never was a store"
            ) from None
        if extra:
            raise LedgerError(f"{folder} holds {len(extra)} file(s) this program did not write")


def _check_against(layout: Layout, kind: str, chain: Chain, last_backup: Path | None) -> None:
    if last_backup is None:
        return
    try:
        saved = read_chain(Layout(last_backup), kind)
    except LedgerError as exc:
        raise LedgerError(f"backup {last_backup.name} does not verify: {exc}") from None
    if not chain.data.startswith(saved.data):
        raise LedgerError(
            f"{kind}: the store lost or changed entries held in backup {last_backup.name} "
            f"({len(saved.hashes)} there, {len(chain.hashes)} here)"
        )


def _check(layout: Layout, last_backup: Path | None) -> dict[str, Chain]:
    _check_names(layout)
    chains: dict[str, Chain] = {}
    problems: list[str] = []
    for kind in KINDS:
        try:
            chains[kind] = read_chain(layout, kind)
            _check_against(layout, kind, chains[kind], last_backup)
        except LedgerError as exc:
            problems.append(str(exc))
    if problems:
        raise LedgerError("\n".join(problems))
    return chains


def _last(archive: Path) -> Path | None:
    found = backups(archive)
    return found[-1] if found else None


@contextmanager
def _locked(layout: Layout) -> Iterator[None]:
    try:
        fd = os.open(layout.base / "lock", os.O_RDONLY)
    except FileNotFoundError:
        raise LedgerError(f"no ledger store at {layout.base}; restore a backup, or run init the first time") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        os.fchmod(handle.fileno(), 0o400)


def _head_bytes(kind: str, count: int, last: str, pending: str | None) -> bytes:
    return _canonical({"kind": kind, "count": count, "hash": last, "pending": pending})


def _write_head(layout: Layout, kind: str, count: int, last: str, pending: str | None) -> None:
    target = layout.head_file(kind)
    spare = target.with_name(target.name + ".tmp")
    os.chmod(layout.heads, 0o700)
    try:
        spare.unlink(missing_ok=True)
        _write_new(spare, _head_bytes(kind, count, last, pending))
        os.replace(spare, target)
        _fsync_dir(layout.heads)
    finally:
        os.chmod(layout.heads, 0o500)


def _append_line(path: Path, line: bytes) -> None:
    os.chmod(path, 0o600)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            start = os.fstat(fd).st_size
            try:
                written = 0
                while written < len(line):
                    written += os.write(fd, line[written:])
                os.fsync(fd)
            except BaseException:
                os.ftruncate(fd, start)
                os.fsync(fd)
                raise
        finally:
            os.close(fd)
    finally:
        os.chmod(path, 0o400)


def _build(base: Path, contents: Mapping[str, tuple[bytes, bytes]]) -> None:
    """Write a store or backup folder from each kind's entry and head bytes, read-only."""
    layout = Layout(base)
    layout.entries.mkdir(mode=0o700)
    layout.heads.mkdir(mode=0o700)
    for kind, (data, head) in contents.items():
        _write_new(layout.entry_file(kind), data)
        _write_new(layout.head_file(kind), head)
    _write_new(base / "lock", b"")
    for folder in (layout.entries, layout.heads, base):
        _fsync_dir(folder)
        os.chmod(folder, 0o500)


def _copy_of(layout: Layout, chains: Mapping[str, Chain]) -> dict[str, tuple[bytes, bytes]]:
    return {kind: (chain.data, layout.head_file(kind).read_bytes()) for kind, chain in chains.items()}


def init(store: Path, archive: Path) -> Path:
    """Create an empty store. A store that was backed up before is restored, never started again."""
    layout = store_layout(store)
    if backups(archive):
        raise LedgerError(f"refused: {archive} holds backups; restore one instead of starting an empty store")
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        layout.base.mkdir(mode=0o700)
    except FileExistsError:
        raise LedgerError(f"refused: {layout.base} already exists") from None
    _build(layout.base, {kind: (b"", _head_bytes(kind, 0, GENESIS, None)) for kind in KINDS})
    return layout.base


def append(store: Path, archive: Path, kind: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Scan, type-check and append one entry, under the store's lock, to a chain that verifies.

    The head record first names the entry about to be written, so that a crash before it is updated
    is told apart from an entry something else added.
    """
    if kind not in KINDS:
        raise LedgerError(f"unknown kind; the kinds are {', '.join(KINDS)}")
    if kind == OWNER_KIND and AGENT_ENV in os.environ:
        raise LedgerError(f"refused: owner decisions are not written inside an agent session ({AGENT_ENV} is set)")
    scan(fields)
    validate(kind, fields)
    owners_entry = (
        kind == "minutes"
        or (kind == "cards" and fields["event"] in OWNER_CARD_EVENTS)
        or (kind == "verdicts" and fields["by"] == "owner")
    )
    if owners_entry and AGENT_ENV in os.environ:
        raise LedgerError(f"refused: this entry is the owner's, not an agent session's ({AGENT_ENV} is set)")
    layout = store_layout(store)
    with _locked(layout):
        _check_names(layout)
        chain = read_chain(layout, kind)
        _check_against(layout, kind, chain, _last(archive))
        entry: dict[str, Any] = {
            "schema": SCHEMA,
            "kind": kind,
            "seq": len(chain.hashes) + 1,
            "at": datetime.now(tz=UTC).isoformat(),
            "prev": chain.last,
            "fields": dict(fields),
        }
        entry["hash"] = _digest(entry)
        _write_head(layout, kind, len(chain.hashes), chain.last, entry["hash"])
        _append_line(layout.entry_file(kind), _canonical(entry))
        _write_head(layout, kind, entry["seq"], entry["hash"], None)
    return entry


def entries(store: Path, archive: Path, kind: str) -> list[dict[str, Any]]:
    """The fields of every entry of ``kind``, oldest first, from a chain that verifies."""
    return [record["fields"] for record in records(store, archive, kind)]


def records(store: Path, archive: Path, kind: str) -> list[dict[str, Any]]:
    """Every entry of ``kind`` with its number and time, oldest first, from a chain that verifies."""
    layout = store_layout(store)
    with _locked(layout):
        _check_names(layout)
        chain = read_chain(layout, kind)
        _check_against(layout, kind, chain, _last(archive))
    return [json.loads(line) for line in chain.data.splitlines()]


def _warnings(layout: Layout, chains: Mapping[str, Chain]) -> list[str]:
    """What a store that verifies still has to say."""
    found = [
        f"warning: {kind}: an append was interrupted before the head record was updated"
        for kind, chain in chains.items()
        if chain.head_behind
    ]
    found += [
        f"warning: {kind}: an entry was announced but is not there; its append was interrupted or it was removed"
        for kind, chain in chains.items()
        if chain.entry_missing
    ]
    found += [
        f"warning: {kind}: the file mode allows writing"
        for kind in KINDS
        if stat.S_IMODE(layout.entry_file(kind).stat().st_mode) & 0o222
    ]
    return found


def verify(store: Path, archive: Path) -> list[str]:
    """One line per ledger, then warnings; raises LedgerError naming every broken chain."""
    layout = store_layout(store)
    with _locked(layout):
        last_backup = _last(archive)
        chains = _check(layout, last_backup)
        report = [f"{kind}: {len(chain.hashes)} entries, chain intact" for kind, chain in chains.items()]
        report += _warnings(layout, chains)
    if last_backup is None:
        report.append(f"warning: no backup under {archive}, so nothing was compared with one")
    else:
        report.append(f"compared with backup {last_backup.name}")
    return report


def backup(store: Path, archive: Path, warnings: list[str] | None = None) -> Path:
    """Verify, then copy the store into a new numbered folder under ``archive``; ``warnings`` gets those of verify."""
    layout = store_layout(store)
    with _locked(layout):
        last_backup = _last(archive)
        chains = _check(layout, last_backup)
        if warnings is not None:
            warnings += _warnings(layout, chains)
        previous = BACKUP_NAME.fullmatch(last_backup.name) if last_backup else None
        number = int(previous[1]) + 1 if previous else 1
        archive.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial = archive / f".partial-{number:06d}-{os.getpid()}"
        partial.mkdir(mode=0o700)
        _build(partial, _copy_of(layout, chains))
        target = archive / f"b{number:06d}-{datetime.now(tz=UTC):%Y%m%dT%H%M%SZ}"
        os.rename(partial, target)
        _fsync_dir(archive)
        _check(Layout(target), None)
    return target


def restore(archive: Path, dest: Path, name: str | None = None) -> Path:
    """Copy a backup into ``dest``, which must not exist and then serves as a store, and verify it there."""
    found = backups(archive)
    if name is not None:
        found = [path for path in found if path.name == name]
    if not found:
        raise LedgerError(f"no such backup under {archive}")
    source = Layout(found[-1])
    chains = _check(source, None)
    try:
        dest.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise LedgerError(f"refused: {dest} exists; a restore goes to a new folder") from None
    layout = store_layout(dest)
    layout.base.mkdir(mode=0o700)
    _build(layout.base, _copy_of(source, chains))
    _check(layout, found[-1])
    return found[-1]


class _QuietParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "harness_ledger: bad arguments (not echoed); entries are read from standard input\n")


def _parser() -> argparse.ArgumentParser:
    parser = _QuietParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("append").add_argument("kind", choices=tuple(KINDS))
    commands.add_parser("verify")
    commands.add_parser("backup")
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("dest", type=Path)
    restore_parser.add_argument("name", nargs="?")
    return parser


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise LedgerError("refused: a field is given twice (not echoed)")
    return dict(pairs)


def _read_payload() -> Mapping[str, Any]:
    try:
        payload = json.loads(sys.stdin.read(), object_pairs_hook=_once)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise LedgerError("refused: standard input is not one JSON object (not echoed)")
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            lines = [f"created {init(args.store, args.archive)}"]
        elif args.command == "append":
            entry = append(args.store, args.archive, args.kind, _read_payload())
            lines = [f"{args.kind}: entry {entry['seq']} {entry['hash']}"]
        elif args.command == "verify":
            lines = verify(args.store, args.archive)
        elif args.command == "backup":
            warnings: list[str] = []
            target = backup(args.store, args.archive, warnings)
            lines = [*warnings, f"backed up to {target}"]
        else:
            used = restore(args.archive, args.dest, args.name)
            lines = [f"restored {used.name} to {args.dest}; every chain verifies there"]
    except LedgerError as exc:
        sys.stderr.write(f"harness_ledger: {exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"harness_ledger: cannot read or write: {exc.strerror}: {exc.filename}\n")
        return 2
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
