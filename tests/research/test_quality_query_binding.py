"""Every SQL string ``quality.py`` sends with ``parameters=`` must survive clickhouse_connect binding.

clickhouse_connect renders client-side parameters with ``query % params`` (see
``clickhouse_connect.driver.binding.bind_query``, which ``client.query`` calls through
``QueryContext``), so a literal percent sign in such SQL must be written ``%%``. The fake clients
in ``test_data_quality_audit.py`` never call the binder, which is how ``LIKE 'TXO%'`` and
``% 86400`` shipped and crashed the deep audit against a real server.

Invoke explicitly (the coverage gate is bypassed for this tree):
    uv run pytest tests/research/test_quality_query_binding.py --no-cov -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.binding import bind_query

from research.data_pipeline import quality

DATE_FROM = "2026-10-01"
DATE_TO = "2026-10-02"

_RANGE_QUERIES = {
    name: value for name, value in vars(quality).items() if name.endswith("_QUERY") and isinstance(value, str)
}


def _render(query: str, parameters: dict[str, Any] | None) -> str:
    """The SQL the server would receive, produced by the binder ``client.query`` really calls."""
    rendered, _ = bind_query(query, parameters)
    return str(rendered)


def _like(prefix: str) -> str:
    return f"LIKE '{prefix}%'"


class _Result:
    def __init__(self, rows: list[list[object]]) -> None:
        self.result_rows = rows


class _RecordingClient:
    """Records every (query, parameters) pair the audit sends; claims the trade_direction column exists."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def query(self, query: str, parameters: dict[str, str] | None = None, settings: object = None) -> _Result:
        self.calls.append((query, dict(parameters) if parameters else None))
        if "system.columns" in query:
            return _Result([[1]])
        return _Result([])


class TestBindingContract:
    """Pins the clickhouse_connect behaviour the escaping in quality.py relies on."""

    def test_doubled_percent_renders_as_one_percent_when_parameters_are_bound(self) -> None:
        rendered = _render("SELECT 1 WHERE s LIKE 'TXO%%' AND (x %% 86400) = %(n)s", {"n": 7})

        assert rendered == "SELECT 1 WHERE s LIKE 'TXO%' AND (x % 86400) = 7"

    def test_single_percent_literal_is_rejected_when_parameters_are_bound(self) -> None:
        with pytest.raises(ValueError, match="unsupported format character"):
            _render("SELECT 1 WHERE s LIKE 'TXO%' AND n = %(n)s", {"n": 7})

    def test_query_without_parameters_is_sent_verbatim(self) -> None:
        query = "SELECT 1 WHERE s LIKE 'TXO%'"

        assert _render(query, None) == query


class TestRangeQueryConstants:
    def test_every_known_range_query_is_discovered(self) -> None:
        assert set(_RANGE_QUERIES) >= {
            "DAY_STATS_QUERY",
            "MONTH_FIELD_QUERY",
            "CONTENT_DUP_QUERY",
            "CLAMP_QUERY",
            "GAP_QUERY",
            "EXCH_DATE_QUERY",
            "CHAIN_QUERY",
            "FUTURES_REF_QUERY",
        }

    @pytest.mark.parametrize("name", sorted(_RANGE_QUERIES))
    def test_range_query_binds_without_error_and_leaves_no_doubled_percent(self, name: str) -> None:
        parameters = quality._range_parameters(DATE_FROM, DATE_TO)

        rendered = _render(_RANGE_QUERIES[name], parameters)

        assert "%%" not in rendered
        assert "%(" not in rendered

    @pytest.mark.parametrize("name", sorted(_RANGE_QUERIES))
    def test_range_query_receives_the_chunk_bounds_as_datetime_literals(self, name: str) -> None:
        parameters = quality._range_parameters(DATE_FROM, DATE_TO)

        rendered = _render(_RANGE_QUERIES[name], parameters)

        assert "toDateTime64('2026-10-01 00:00:00', 9, 'Asia/Taipei')" in rendered
        assert "toDateTime64('2026-10-03 00:00:00', 9, 'Asia/Taipei')" in rendered

    def test_clamp_query_keeps_every_symbol_prefix_wildcard(self) -> None:
        rendered = _render(quality.CLAMP_QUERY, quality._range_parameters(DATE_FROM, DATE_TO))

        for prefix in (*quality.GAP_FAMILIES, "TXO", "EXF", "FXF"):
            assert _like(prefix) in rendered

    def test_gap_query_keeps_family_wildcards_and_the_second_of_day_modulo(self) -> None:
        rendered = _render(quality.GAP_QUERY, quality._range_parameters(DATE_FROM, DATE_TO))

        for family in quality.GAP_FAMILIES:
            assert _like(family) in rendered
        assert "(intDiv(exch_ts, 1000000000) + 28800) % 86400)" in rendered
        assert rendered.count("% 86400") == quality.GAP_QUERY.count("%% 86400")
        assert quality.GAP_QUERY.count("%% 86400") > 0

    def test_option_chain_query_keeps_the_txo_wildcard(self) -> None:
        rendered = _render(quality.CHAIN_QUERY, quality._range_parameters(DATE_FROM, DATE_TO))

        assert "symbol LIKE 'TXO%' AND length(symbol) = 10" in rendered

    def test_futures_reference_query_keeps_the_txf_wildcard(self) -> None:
        rendered = _render(quality.FUTURES_REF_QUERY, quality._range_parameters(DATE_FROM, DATE_TO))

        assert "symbol LIKE 'TXF%' AND length(symbol) = 5" in rendered


class TestQueriesActuallySent:
    """Drives the real fetch functions so a query added without escaping fails here."""

    def _official_root(self, tmp_path: Path) -> Path:
        folder = tmp_path / "parsed" / "fut_ticks"
        folder.mkdir(parents=True)
        summary = [
            {"product": "TX", "expiry": "202610", "session": "day", "spread": False, "contracts": 10, "trades": 1}
        ]
        (folder / f"{DATE_FROM}.summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return tmp_path

    def _run_full_audit(self, tmp_path: Path) -> _RecordingClient:
        client = _RecordingClient()
        quality.run_audit(
            client,
            date_from=DATE_FROM,
            date_to=DATE_TO,
            use_calendar=False,
            deep_checks=True,
            official_root=self._official_root(tmp_path),
        )
        return client

    def test_full_audit_sends_every_known_query_shape(self, tmp_path: Path) -> None:
        client = self._run_full_audit(tmp_path)

        sent = {query for query, _ in client.calls}
        assert set(_RANGE_QUERIES.values()) <= sent
        assert any("system.columns" in query for query in sent)
        assert any("system.parts" in query for query in sent)
        assert any("symbol = %(symbol)s" in query for query in sent)

    def test_full_audit_sends_only_bind_safe_sql(self, tmp_path: Path) -> None:
        client = self._run_full_audit(tmp_path)

        offenders: list[str] = []
        for query, parameters in client.calls:
            label = " ".join(query.split())[:70]
            if not parameters:
                if "%%" in query or "%(" in query:
                    offenders.append(f"verbatim query carries a bind marker: {label}")
                continue
            try:
                rendered = _render(query, parameters)
            except (ValueError, KeyError, TypeError) as exc:
                offenders.append(f"{type(exc).__name__}: {exc} :: {label}")
                continue
            if "%%" in rendered or "%(" in rendered:
                offenders.append(f"rendered SQL still carries a bind marker :: {label}")

        assert offenders == []

    def test_unparameterised_partition_query_is_sent_verbatim_without_doubled_percent(self) -> None:
        client = _RecordingClient()

        quality.fetch_local_partitions(client)

        ((query, parameters),) = client.calls
        assert parameters is None
        assert "%%" not in query
        assert _render(query, parameters) == query

    def test_official_volume_query_binds_symbol_and_session_bounds(self, tmp_path: Path) -> None:
        client = _RecordingClient()

        rows = quality.fetch_official_volume(client, DATE_FROM, DATE_TO, self._official_root(tmp_path))

        assert rows is not None
        assert [row.symbol for row in rows] == ["TXFJ6"]
        ((query, parameters),) = client.calls
        rendered = _render(query, parameters)
        assert "symbol = 'TXFJ6'" in rendered
        assert "toDateTime64('2026-10-01 08:45:00', 9, 'Asia/Taipei')" in rendered
        assert "toDateTime64('2026-10-01 13:45:00', 9, 'Asia/Taipei')" in rendered
        assert "%" not in rendered

    def test_trade_direction_probe_binds_database_and_table(self) -> None:
        client = _RecordingClient()

        present = quality.has_trade_direction_column(client)

        ((query, parameters),) = client.calls
        rendered = _render(query, parameters)
        assert present is True
        assert "database = 'hft' AND table = 'market_data'" in rendered
        assert "%" not in rendered
