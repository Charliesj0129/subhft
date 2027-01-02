#!/usr/bin/env python3
"""Apply the ClickHouse migrations to an in-memory model of the schema and report what they lose.

No server is used. Statements are split by the migration runner's own splitter and applied in the runner's
order. Reported: columns, their defaults and codecs, the engine, keys, settings or a TTL lost by a table rebuild,
a removed or changed TTL, dropped columns and tables, truncated tables, changed types, a CREATE that is ignored
because the table exists, and two files with one version. A loss that a later
migration restores is listed as repaired. A statement the model cannot parse is a finding, never skipped.

Data is not modelled: rows lost by a rebuild that keeps every column are not seen. A table that one file creates and
drops again is a helper of that file; what an EXCHANGE through it loses is reported at the exchange.

Exit 0 pass, 1 findings, 2 usage or input error.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from hft_platform.recorder.schema import _extract_up_statements

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = "src/hft_platform/migrations/clickhouse"

_AUDIT = "DROP and CREATE replaced columns no producer wrote; the file records the tables as empty"
_RETYPED = "same DROP and CREATE: String became LowCardinality(String), same values"
_REKEYED = "same DROP and CREATE: the sort key follows the renamed time column"
_VIEW = "20260312 replaced the summing table with a view over hft.ohlcv_1m_state"
_FIRST_TTL = "the table's first TTL, in the repository before this check looked for one"
_DAY = "toDate(toDateTime({} / 1000000000)) + INTERVAL {} DAY"
_AUDIT_TTL = _DAY.format("ts", 730)
ACCEPTED = {
    **{
        f"{file}: {table} gained the TTL {ttl}, so rows start to be deleted": _FIRST_TTL
        for file, table, ttl in (
            ("20260302_001_add_ttl_policies.sql", "hft.orders", _DAY.format("ingest_ts", 365)),
            ("20260302_001_add_ttl_policies.sql", "hft.trades", _DAY.format("match_ts", 365)),
            ("20260302_001_add_ttl_policies.sql", "audit.orders_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "audit.risk_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "audit.guardrail_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "audit.alpha_gate_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "audit.alpha_promotion_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "audit.alpha_canary_log", _AUDIT_TTL),
            ("20260302_001_add_ttl_policies.sql", "hft.backtest_runs", "toDate(created_at) + INTERVAL 90 DAY"),
            ("20260405_001_add_ttl_latency_ohlcv.sql", "hft.latency_spans", _DAY.format("ingest_ts", 90)),
            ("20260405_001_add_ttl_latency_ohlcv.sql", "hft.ohlcv_1m_state", "toDate(bucket) + INTERVAL 365 DAY"),
        )
    },
    "20260312_001_fix_ohlcv_aggregation.sql: table hft.ohlcv_1m dropped": _VIEW,
    **{
        f"20260425_001_fills_replacing_merge_tree.sql: rebuild of hft.fills changed {change}": (
            "the purpose of the file: a replayed fill replaces its copy, and fill_id tells fills apart"
        )
        for change in (
            "ENGINE from MergeTree to ReplacingMergeTree",
            "ORDER BY from (strategy_id,symbol,ts_exchange) to (strategy_id,symbol,ts_exchange,fill_id)",
        )
    },
    **{
        f"20260427_001_audit_schema_alignment.sql: rebuild of audit.{table} changed ORDER BY from {old} to {new}": (
            _REKEYED
        )
        for table, old, new in (
            ("risk_log", "(strategy_id,ts)", "(strategy_id,ts_ns,symbol)"),
            ("guardrail_log", "(ts,strategy_id)", "(ts_ns)"),
            ("orders_log", "(strategy_id,ts,symbol)", "(strategy_id,ts_ns,symbol)"),
        )
    },
    "20260425_001_fills_replacing_merge_tree.sql: rebuild of hft.fills lost its TTL": (
        "the owner agreed on 2026-12-26 at 18:20 (Taipei) to the advice to keep fills without a limit, on purpose"
    ),
    **{
        f"20260427_001_audit_schema_alignment.sql: rebuild of audit.{table} changed its TTL from "
        "toDate(toDateTime(ts / 1000000000)) + INTERVAL 730 DAY to "
        f"toDateTime(ts_ns / 1000000000) + INTERVAL {days} DAY DELETE": (
            f"the file gives no reason for {days} days; 20261226_001_restore_audit_ttl_730_days.sql put 730 back"
        )
        for table, days in {"risk_log": 90, "guardrail_log": 365, "orders_log": 180}.items()
    },
    **{
        f"20261226_001_restore_audit_ttl_730_days.sql: audit.{table} changed its TTL from "
        f"toDateTime(ts_ns / 1000000000) + INTERVAL {days} DAY DELETE to "
        "toDateTime(ts_ns / 1000000000) + INTERVAL 730 DAY DELETE": (
            "the purpose of the file: rows are kept longer again, for the 730 days that 20260302 set"
        )
        for table, days in {"risk_log": 90, "guardrail_log": 365, "orders_log": 180}.items()
    },
    "20260505_001: 20260505_001_add_audit_columns_to_orders.sql and 20260505_001_create_alpha_kill_ledger.sql share "
    "this version": (
        "both are applied in production (read 2026-12-26); a new pair is a finding, because the runner records "
        "one version for both and can skip the second"
    ),
    **{
        f"20260427_001_audit_schema_alignment.sql: rebuild of audit.{table} lost column {column}": _AUDIT
        for table, columns in {
            "guardrail_log": "pnl_drawdown strategy_id ts",
            "orders_log": "action broker_msg intent_id latency_us order_id status ts",
            "risk_log": "check_name intent_id reason threshold ts value",
        }.items()
        for column in columns.split()
    },
    **{
        f"20260427_001_audit_schema_alignment.sql: rebuild of audit.{name} changed {column} "
        "from String to LowCardinality(String)": _RETYPED
        for name, column in (
            ("risk_log", "strategy_id"),
            ("orders_log", "strategy_id"),
            ("orders_log", "symbol"),
            ("orders_log", "side"),
        )
    },
    (
        "20261029_001_add_shortlisted_to_research_alpha_candidates.sql: research.alpha_candidates changed status "
        "from Enum8('NEW'=1,'INVALID'=2,'COMPILED'=3,'EVALUATED'=4,'REJECTED'=5,'WATCHLIST'=6,'PROMOTED'=7) "
        "to Enum8('NEW'=1,'INVALID'=2,'COMPILED'=3,'EVALUATED'=4,'REJECTED'=5,'WATCHLIST'=6,'PROMOTED'=7,"
        "'SHORTLISTED'=8)"
    ): "additive: the Enum gained a value, no stored value changes",
}

_NAME = r"(`[^`]+`|[\w.]+)"
_FLAGS = re.IGNORECASE | re.DOTALL
_COLUMN_END = {"DEFAULT", "CODEC", "MATERIALIZED", "ALIAS", "COMMENT", "TTL", "EPHEMERAL", "AFTER", "FIRST"}
_IGNORED = re.compile(r"(CREATE\s+DATABASE|INSERT\s+INTO|OPTIMIZE\s+TABLE|SYSTEM\s|SET\s)", _FLAGS)


class Unparsed(Exception):
    pass


@dataclass
class Table:
    columns: dict[str, str] = field(default_factory=dict)
    ttl: str = ""
    column_ttls: dict[str, str] = field(default_factory=dict)
    properties: dict[str, str] = field(default_factory=dict)


def copy_table(table: Table) -> Table:
    return Table(dict(table.columns), table.ttl, dict(table.column_ttls), dict(table.properties))


@dataclass
class Loss:
    key: str
    table: str
    column: str = ""
    kind: str = ""
    properties: dict[str, str] = field(default_factory=dict)


@dataclass
class Schema:
    tables: dict[str, Table] = field(default_factory=dict)
    views: set[str] = field(default_factory=set)
    views_dropped_by: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, Table] = field(default_factory=dict)
    moved: dict[str, Table] = field(default_factory=dict)
    dropped_by: dict[str, str] = field(default_factory=dict)
    moved_by: dict[str, str] = field(default_factory=dict)
    created_by: dict[str, str] = field(default_factory=dict)
    losses: list[tuple[Loss, str]] = field(default_factory=list)

    def lose(self, source: str, text: str, table: str, column: str = "", kind: str = "") -> None:
        self.losses.append((Loss(f"{source}: {text}", table, column, kind), source))

    def lose_column(self, source: str, text: str, name: str, column: str, old: Table) -> None:
        """A column is back only with the default and the codec it had."""
        had = {key: value for key, value in old.properties.items() if key.startswith(f"{column} ")}
        self.losses.append((Loss(f"{source}: {text}", name, column, old.columns[column], had), source))

    def compare(self, source: str, name: str, old: Table, new: Table) -> None:
        for column, old_type in old.columns.items():
            if column not in new.columns:
                self.lose_column(source, f"rebuild of {name} lost column {column}", name, column, old)
            elif new.columns[column] != old_type:
                text = f"rebuild of {name} changed {column} from {old_type} to {new.columns[column]}"
                self.lose(source, text, name, column, old_type)
        for column in old.columns.keys() & new.columns.keys():
            self.compare_column_ttl(source, name, column, old, new.column_ttls.get(column, ""))
        gone = tuple(f"{column} " for column in old.columns.keys() - new.columns.keys())
        for key, value in old.properties.items():
            now = new.properties.get(key, "")
            if now != value and not (gone and key.startswith(gone)):
                change = f"changed {key} from {value} to {now}" if now else f"lost {key} {value}"
                self.lose(source, f"rebuild of {name} {change}", name, key, f"property:{value}")
        self.compare_ttl(source, f"rebuild of {name}", name, old.ttl, new.ttl)

    def compare_column_ttl(self, source: str, name: str, column: str, old: Table, new: str) -> None:
        if new and new != old.column_ttls.get(column, ""):
            self.lose(source, f"values of {name}.{column} now expire after {new}", name, column, "rows")

    def compare_ttl(self, source: str, actor: str, name: str, old: str, new: str) -> None:
        if old and not new:
            self.lose(source, f"{actor} lost its TTL", name, old, "ttl")
        elif new and not old:
            self.lose(source, f"{actor} gained the TTL {new}, so rows start to be deleted", name, old, "ttl")
        elif old and old != new:
            self.lose(source, f"{actor} changed its TTL from {old} to {new}", name, old, "ttl")

    def fill(self, source: str, name: str, table: Table) -> None:
        """Put a table under a name; if another table had that name before, this is a rebuild."""
        old = self.dropped.pop(name, None) or self.moved.pop(name, None)
        if old is not None and old is not table:
            self.compare(source, name, old, table)
        self.tables[name] = table


def _clean(statement: str) -> str:
    """The statement without comments, outside string literals."""
    pattern = r"('(?:[^'\\]|\\.)*')|--[^\n]*|/\*.*?\*/"
    return re.sub(pattern, lambda m: m[1] or " ", statement, flags=re.DOTALL).strip().rstrip(";").strip()


def _masked(text: str) -> str:
    """The text at the same positions, with the inside of every string literal blanked."""
    return re.sub(r"'((?:[^'\\]|\\.)*)'", lambda m: f"'{'_' * len(m[1])}'", text, flags=re.DOTALL)


def _split(text: str) -> list[str]:
    """Split at commas that are outside brackets and quotes."""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(_masked(text)):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _column(definition: str) -> tuple[str, str]:
    match = re.match(rf"{_NAME}\s+(.+)$", definition, _FLAGS)
    if not match:
        raise Unparsed
    words, depth, kept = re.findall(r"'(?:[^'\\]|\\.)*'|[^\s()']+|[()]|\s+", match[2]), 0, []
    for word in words:
        depth += {"(": 1, ")": -1}.get(word, 0)
        if depth == 0 and word.upper() in _COLUMN_END:
            break
        kept.append(word)
    kind = re.sub(r"\s+", "", "".join(kept))
    if not kind:
        raise Unparsed
    return match[1].strip("`"), kind


def _column_properties(definition: str) -> dict[str, str]:
    """The default and the codec of a column definition, under `<column> default` and `<column> codec`."""
    name, clauses, depth, current = _column(definition)[0], {}, 0, ""
    for word in re.findall(r"'(?:[^'\\]|\\.)*'|[^\s()']+|[()]|\s+", definition.split(None, 1)[1]):
        if depth == 0 and word.upper() in _COLUMN_END:
            current = word.upper()
        depth += {"(": 1, ")": -1}.get(word, 0)
        clauses[current] = clauses.get(current, "") + word
    kinds = ("DEFAULT", "MATERIALIZED", "ALIAS", "EPHEMERAL")
    default = next((" ".join(clauses[kind].split()) for kind in kinds if kind in clauses), "")
    codec = re.sub(r"\s+", "", clauses.get("CODEC", "")).upper()
    return {f"{name} {key}": value for key, value in (("default", default), ("codec", codec)) if value}


_STORAGE = re.compile(r"\b(ENGINE|PARTITION\s+BY|PRIMARY\s+KEY|ORDER\s+BY|SAMPLE\s+BY|TTL|SETTINGS|COMMENT)\b", _FLAGS)


def _settings(text: str) -> dict[str, str]:
    """Settings by name, without the one that only repeats the server's default."""
    pairs = (part.partition("=") for part in _split(text))
    found = {f"setting {name.strip()}": value.strip() for name, _, value in pairs}
    return {key: value for key, value in found.items() if (key, value) != ("setting index_granularity", "8192")}


def _storage(text: str) -> tuple[dict[str, str], str]:
    """The engine, keys and settings behind the column list, and the TTL."""
    masked = _masked(text)
    marks = [m for m in _STORAGE.finditer(masked) if masked.count("(", 0, m.start()) == masked.count(")", 0, m.start())]
    found, ttl = {}, ""
    ends = [*(m.start() for m in marks[1:]), len(text)]
    for mark, after in zip(marks, ends, strict=False):
        kind, value = " ".join(mark[1].upper().split()), text[mark.end() : after]
        if kind == "TTL":
            ttl = " ".join(value.split())
        elif kind == "SETTINGS":
            found |= _settings(value)
        elif kind != "COMMENT":
            found[kind] = re.sub(r"\s+|\(\)", "", value.strip().lstrip("="))
    return found, ttl


def _column_ttl(definition: str) -> str:
    found = re.search(r"\bTTL\b(.+)$", re.sub(r"'(?:[^'\\]|\\.)*'", "''", definition), _FLAGS)
    return " ".join(found[1].split()) if found else ""


def _closing(text: str, opening: int) -> int:
    depth, text = 0, _masked(text)
    for index in range(opening, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return index
    raise Unparsed


def _create(schema: Schema, source: str, statement: str) -> bool:
    if view := re.match(rf"CREATE\s+(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}", statement, _FLAGS):
        schema.views.add(view[1])
        schema.views_dropped_by.pop(view[1], None)
        return True
    head = re.match(rf"CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?{_NAME}\s*", statement, _FLAGS)
    if not head:
        return False
    name, rest = head[2], statement[head.end() :]
    if copy := re.match(rf"AS\s+{_NAME}", rest, _FLAGS):
        if copy[1] not in schema.tables:
            raise Unparsed
        table = copy_table(schema.tables[copy[1]])
        storage, ttl = _storage(rest[copy.end() :])
        if "ENGINE" in storage:
            columns = {key: value for key, value in table.properties.items() if key.endswith((" default", " codec"))}
            table.properties, table.ttl = columns | storage, ttl
    else:
        if not rest.startswith("("):
            raise Unparsed
        end = _closing(rest, 0)
        table = Table()
        for part in _split(rest[1:end]):
            if not re.match(r"(INDEX|PROJECTION|CONSTRAINT|PRIMARY\s+KEY)\b", part, re.IGNORECASE):
                column, kind = _column(part)
                table.columns[column] = kind
                table.column_ttls[column] = _column_ttl(part)
                table.properties |= _column_properties(part)
        storage, table.ttl = _storage(rest[end + 1 :])
        table.properties |= storage
    if name in schema.tables:
        if not head[1]:
            raise Unparsed
        if schema.tables[name].columns != table.columns:
            schema.lose(source, f"CREATE of existing {name} with other columns is ignored", name, kind="ignored")
        return True
    if name not in schema.dropped and name not in schema.moved:
        schema.created_by[name] = source
    schema.fill(source, name, table)
    return True


def _alter_one(schema: Schema, source: str, name: str, command: str) -> None:
    table = schema.tables[name]
    if added := re.match(r"ADD\s+COLUMN\s+(IF\s+NOT\s+EXISTS\s+)?(.+)$", command, _FLAGS):
        column, kind = _column(added[2])
        if column not in table.columns:
            table.columns[column] = kind
            table.column_ttls[column] = _column_ttl(added[2])
            table.properties |= _column_properties(added[2])
        elif not added[1]:
            raise Unparsed
        elif table.columns[column] != kind:
            schema.lose(source, f"ADD of existing {name}.{column} as {kind} is ignored", name, column, "ignored")
    elif dropped := re.match(rf"DROP\s+COLUMN\s+(IF\s+EXISTS\s+)?{_NAME}$", command, _FLAGS):
        column = dropped[2].strip("`")
        if column in table.columns:
            schema.lose_column(source, f"{name} dropped column {column}", name, column, table)
            del table.columns[column]
            for key in (f"{column} default", f"{column} codec"):
                table.properties.pop(key, None)
        elif not dropped[1]:
            raise Unparsed
    elif renamed := re.match(rf"RENAME\s+COLUMN\s+(IF\s+EXISTS\s+)?{_NAME}\s+TO\s+{_NAME}$", command, _FLAGS):
        old, new = renamed[2].strip("`"), renamed[3].strip("`")
        if old in table.columns:
            kind = table.columns.pop(old)
            table.columns[new] = kind
            for key in ("default", "codec"):
                if (value := table.properties.pop(f"{old} {key}", None)) is not None:
                    table.properties[f"{new} {key}"] = value
            schema.lose(source, f"{name} renamed column {old} to {new}", name, old, kind)
        elif not renamed[1]:
            raise Unparsed
    elif removed := re.match(
        rf"MODIFY\s+COLUMN\s+(IF\s+EXISTS\s+)?{_NAME}\s+REMOVE\s+"
        r"(DEFAULT|MATERIALIZED|ALIAS|CODEC|COMMENT|TTL|SETTINGS)$",
        command,
        _FLAGS,
    ):
        column = removed[2].strip("`")
        if column not in table.columns:
            if not removed[1]:
                raise Unparsed
            return
        what = removed[3].upper()
        if what == "TTL":
            table.column_ttls[column] = ""
        elif what not in ("COMMENT", "SETTINGS"):
            table.properties.pop(f"{column} {'codec' if what == 'CODEC' else 'default'}", None)
    elif modified := re.match(r"MODIFY\s+COLUMN\s+(IF\s+EXISTS\s+)?(.+)$", command, _FLAGS):
        column, kind = _column(modified[2])
        if column not in table.columns:
            if not modified[1]:
                raise Unparsed
            return
        if ttl := _column_ttl(modified[2]):
            schema.compare_column_ttl(source, name, column, table, ttl)
            table.column_ttls[column] = ttl
        table.properties |= _column_properties(modified[2])
        if table.columns[column] != kind:
            old = table.columns[column]
            table.columns[column] = kind
            schema.lose(source, f"{name} changed {column} from {old} to {kind}", name, column, old)
    elif new_ttl := re.match(r"MODIFY\s+TTL\s+(.+)$", command, _FLAGS):
        old, table.ttl = table.ttl, "" if new_ttl[1].strip() == "''" else " ".join(new_ttl[1].split())
        schema.compare_ttl(source, name, name, old, table.ttl)
    elif re.match(r"REMOVE\s+TTL$", command, re.IGNORECASE):
        schema.compare_ttl(source, name, name, table.ttl, "")
        table.ttl = ""
    elif setting := re.match(r"MODIFY\s+SETTING\s+(.+)$", command, _FLAGS):
        table.properties |= _settings(setting[1])
    elif reset := re.match(r"RESET\s+SETTING\s+(\w+)$", command, _FLAGS):
        table.properties.pop(f"setting {reset[1]}", None)
    elif not re.match(r"(ADD|DROP|MATERIALIZE)\s+INDEX\b", command, _FLAGS):
        raise Unparsed


def apply(schema: Schema, source: str, statement: str) -> None:
    """Change the model as one statement would; raise Unparsed for anything not understood."""
    text = _clean(statement)
    if _IGNORED.match(text) or _create(schema, source, text):
        return
    if drop := re.match(rf"DROP\s+(TABLE|VIEW)\s+(IF\s+EXISTS\s+)?{_NAME}$", text, _FLAGS):
        name = drop[3]
        if name in schema.tables:
            table = schema.tables.pop(name)
            if schema.created_by.get(name) != source:
                schema.dropped[name] = table
                schema.dropped_by[name] = source
        elif name in schema.views:
            schema.views.discard(name)
            schema.views_dropped_by[name] = source
        elif not drop[2]:
            raise Unparsed
    elif rename := re.match(r"(RENAME|EXCHANGE)\s+TABLES?\s+(.+)$", text, _FLAGS):
        for pair in _split(rename[2]):
            match = re.match(rf"{_NAME}\s+(?:TO|AND)\s+{_NAME}$", pair, _FLAGS)
            if not match or match[1] not in schema.tables:
                raise Unparsed
            old, new = match[1], match[2]
            if rename[1].upper() == "EXCHANGE":
                first, second = schema.tables[old], schema.tables.get(new)
                if second is None:
                    raise Unparsed
                schema.tables[old], schema.tables[new] = second, first
                schema.compare(source, old, first, second)
                schema.compare(source, new, second, first)
            elif new in schema.tables:
                raise Unparsed
            else:
                table = schema.tables.pop(old)
                schema.moved[old] = copy_table(table)
                if new not in schema.dropped and new not in schema.moved:
                    schema.moved_by[old] = f"{source}: table {old} renamed to {new}"
                schema.fill(source, new, table)
    elif truncate := re.match(rf"TRUNCATE\s+(?:TABLE\s+)?(?:IF\s+EXISTS\s+)?{_NAME}$", text, _FLAGS):
        schema.lose(source, f"{truncate[1]} truncated", truncate[1], kind="rows")
    elif alter := re.match(rf"ALTER\s+TABLE\s+{_NAME}\s+(.+)$", text, _FLAGS):
        if alter[1] not in schema.tables:
            raise Unparsed
        for command in _split(alter[2]):
            _alter_one(schema, source, alter[1], command)
    else:
        raise Unparsed


def replay(directory: Path) -> tuple[Schema, list[str], list[str]]:
    """The final model, the statements not parsed, and the duplicate version findings."""
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise ValueError(f"no .sql files in {directory}")
    schema, unparsed, versions = Schema(), [], {}
    for path in files:
        versions.setdefault("_".join(path.stem.split("_")[:2]), []).append(path.name)
        for number, statement in enumerate(_extract_up_statements(path.read_text(encoding="utf-8")), 1):
            try:
                apply(schema, path.name, statement)
            except Unparsed:
                unparsed.append(
                    f"{path.name}: statement {number} not parsed: {' '.join(_clean(statement).split())[:80]}"
                )
    for name, source in schema.dropped_by.items():
        if name in schema.dropped:
            schema.lose(source, f"table {name} dropped", name, kind="table")
    for name, text in schema.moved_by.items():
        if name in schema.moved:
            source, _, what = text.partition(": ")
            schema.lose(source, f"{what} and nothing took its name", name, kind="table")
    for name, source in schema.views_dropped_by.items():
        schema.lose(source, f"view {name} dropped", name, kind="table")
    duplicates = [
        f"{version}: {' and '.join(names)} share this version" for version, names in versions.items() if names[1:]
    ]
    return schema, unparsed, duplicates


def _repaired(schema: Schema, loss: Loss) -> bool:
    table = schema.tables.get(loss.table)
    if table is None or loss.kind in {"ignored", "table", "rows"}:
        return False
    if loss.kind == "ttl":
        return table.ttl == loss.column
    if loss.kind.startswith("property:"):
        return table.properties.get(loss.column) == loss.kind.removeprefix("property:")
    same = all(table.properties.get(key) == value for key, value in loss.properties.items())
    return same and table.columns.get(loss.column) == loss.kind


def evaluate(directory: Path) -> tuple[list[str], list[str], list[str]]:
    """(findings, accepted findings, repaired losses)."""
    schema, unparsed, duplicates = replay(directory)
    repaired = [loss.key for loss, _ in schema.losses if _repaired(schema, loss)]
    open_losses = [loss.key for loss, _ in schema.losses if not _repaired(schema, loss)] + duplicates
    accepted = [key for key in open_losses if key in ACCEPTED]
    return unparsed + [key for key in open_losses if key not in ACCEPTED], accepted, repaired


def late_files(directory: Path) -> list[str]:
    """New files that sort before a migration origin/main already has: the model applies them in their place, the
    runner after everything it has recorded."""
    command = ["git", "-C", str(directory), "ls-tree", "--name-only", "origin/main", "./"]
    done = subprocess.run(command, capture_output=True, text=True)
    known = {name for name in done.stdout.split() if name.endswith(".sql")}
    if not known:
        print("migration-check: not compared with origin/main", file=sys.stderr)
        return []
    last = max(known)
    late = sorted(p.name for p in directory.glob("*.sql") if p.name not in known and p.name < last)
    return [
        f"{name}: sorts before {last}, which is already on origin/main, but the runner applies it later"
        for name in late
    ]


def compare_server(directory: Path, tsv: Path) -> list[str]:
    """Differences between the model and a `database<TAB>table<TAB>column<TAB>type` export of system.columns."""
    schema = replay(directory)[0]
    server: dict[str, dict[str, str]] = {}
    for line in tsv.read_text(encoding="utf-8").splitlines():
        if line.strip():
            database, table, column, kind = line.split("\t")
            server.setdefault(f"{database}.{table}", {})[column] = re.sub(r"\s+", "", kind.replace("\\'", "'"))
    found = []
    for name, table in sorted(schema.tables.items()):
        live = server.get(name)
        if live is None:
            found.append(f"server has no table {name}")
            continue
        for column in sorted(set(table.columns) | set(live)):
            if table.columns.get(column) != live.get(column):
                found.append(f"{name}.{column}: migrations={table.columns.get(column)} server={live.get(column)}")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--dir", type=Path, default=ROOT / MIGRATIONS, help="migration directory")
    parser.add_argument("--columns-tsv", type=Path, help="also compare with an export of the server's system.columns")
    args = parser.parse_args(argv)
    try:
        findings, accepted, repaired = evaluate(args.dir)
        findings += late_files(args.dir)
        if args.columns_tsv:
            findings += compare_server(args.dir, args.columns_tsv)
    except (OSError, ValueError) as exc:
        print(f"migration-check: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for key in repaired:
        print(f"REPAIRED {key}")
    for key in accepted:
        print(f"ACCEPTED {key} ({ACCEPTED[key]})")
    for key in findings:
        print(f"FINDING {key}")
    print(f"migration-check: {len(findings)} findings, {len(accepted)} accepted, {len(repaired)} repaired")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
