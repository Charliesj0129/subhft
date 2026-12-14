"""The ClickHouse kill query is a literal, and it selects the columns ``read_ch_kills`` zips onto each row."""

from __future__ import annotations

import re
import types

from research.registry import legacy_evidence


class _RecordingClient:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def query(self, sql: str, **_kwargs: object) -> types.SimpleNamespace:
        self.queries.append(sql)
        return types.SimpleNamespace(result_rows=[])


def test_ch_kill_query_selects_the_columns_the_row_is_read_by_in_order() -> None:
    match = re.fullmatch(
        r"SELECT (?P<columns>.+) FROM audit\.alpha_kill_ledger ORDER BY killed_at, kill_id",
        legacy_evidence._CH_KILL_QUERY,
    )
    assert match is not None
    assert tuple(match["columns"].split(", ")) == legacy_evidence._CH_KILL_COLUMNS


def test_read_ch_kills_sends_the_literal_query_constant() -> None:
    client = _RecordingClient()
    assert legacy_evidence.read_ch_kills(client, frozenset()) == []
    assert client.queries == [legacy_evidence._CH_KILL_QUERY]
