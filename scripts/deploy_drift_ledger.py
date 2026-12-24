"""Parse the host deploy ledger and decide which rows account for a file change.

The ledger (~/deploy_ledger.tsv on the host) is tab separated, one row per deploy batch, written after the
copy. Its columns drifted over time, so only the timestamp and a deploy marker are relied on. A row accounts for a
file whose modification time falls inside the window that ends at the row time.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

NON_DEPLOY_MARKERS = frozenset({"verify"})
MINUTE_GRANULARITY_SLACK_S = 60
MARKER_COLUMNS = (1, 2)


@dataclass(frozen=True)
class LedgerRow:
    line: int
    at: dt.datetime
    commit: str
    text: str

    @property
    def epoch(self) -> float:
        return self.at.timestamp()


@dataclass(frozen=True)
class Ledger:
    rows: tuple[LedgerRow, ...]
    skipped: tuple[tuple[int, str], ...]

    @property
    def first_epoch(self) -> float | None:
        return self.rows[0].epoch if self.rows else None

    @property
    def last_epoch(self) -> float | None:
        return self.rows[-1].epoch if self.rows else None

    def covering_row(self, mtime: float, window_s: float) -> LedgerRow | None:
        """The earliest row written no more than window_s after mtime (and not before it, minute rounding aside)."""
        for row in self.rows:
            if mtime - MINUTE_GRANULARITY_SLACK_S <= row.epoch <= mtime + window_s:
                return row
        return None

    def next_row_after(self, mtime: float) -> LedgerRow | None:
        for row in self.rows:
            if row.epoch >= mtime - MINUTE_GRANULARITY_SLACK_S:
                return row
        return None


def parse_timestamp(text: str) -> dt.datetime | None:
    """A timezone-aware ISO timestamp as UTC, or None. A naive timestamp is refused: its zone is unknown."""
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        moment = dt.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(dt.timezone.utc)


def parse_ledger(text: str) -> Ledger:
    rows: list[LedgerRow] = []
    skipped: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        columns = line.split("\t")
        moment = parse_timestamp(columns[0])
        if moment is None:
            skipped.append((number, "first column is not a timezone-aware timestamp"))
            continue
        if len(columns) < 2:
            skipped.append((number, "row has no commit column"))
            continue
        markers = {columns[i].strip().lower() for i in MARKER_COLUMNS if i < len(columns)}
        if markers & NON_DEPLOY_MARKERS:
            continue
        rows.append(LedgerRow(line=number, at=moment, commit=columns[1].strip(), text=line))
    rows.sort(key=lambda row: row.epoch)
    return Ledger(rows=tuple(rows), skipped=tuple(skipped))
