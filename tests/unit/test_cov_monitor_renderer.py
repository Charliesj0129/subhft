"""Rich renderer of the signal monitor: header, table rows, formatters, styles and labels."""

from __future__ import annotations

import types

import pytest
from rich.style import Style
from rich.text import Text

from hft_platform.monitor import _renderer as r
from hft_platform.monitor._types import (
    AlphaState,
    ColumnProfile,
    HeaderContext,
    MonitorConfig,
    MonitorState,
    Severity,
    SymbolState,
    Toast,
    WatchlistSymbol,
)

DIM = Style(dim=True)
WHITE = Style(color="white")
GREEN = Style(color="green")
RED = Style(color="red")
YELLOW = Style(color="yellow")
CYAN = Style(color="cyan")
BRIGHT_GREEN = Style(color="bright_green", bold=True)
BRIGHT_RED = Style(color="bright_red", bold=True)
ERROR = Style(color="red", bold=True)
GREEN_DIM = Style(color="green", dim=True)
RED_DIM = Style(color="red", dim=True)
FLASH_BOLD = Style(bold=True)
FLASH_BRIGHT = Style(color="bright_white")

SEC = 1_000_000_000
NAN = float("nan")


def spans(text: Text) -> list[tuple[str, Style]]:
    return [(text.plain[s.start : s.end], s.style) for s in text.spans]


def make_ctx(**overrides) -> HeaderContext:
    fields = {
        "state": MonitorState.LIVE,
        "session_display": "Day Session",
        "time_str": "10:00:00",
        "ch_status": "CH ok",
        "stale_symbols": [],
    }
    fields.update(overrides)
    return HeaderContext(**fields)


def make_symbol(code="TMFA6", name="tmf", product_type="future", alphas=(), **fields) -> SymbolState:
    ss = SymbolState(symbol=WatchlistSymbol(code=code, name=name, product_type=product_type, alpha_ids=tuple(alphas)))
    for key, value in fields.items():
        setattr(ss, key, value)
    return ss


def make_alpha(alpha_id: str, signal: float, z: float = 0.0, **fields) -> AlphaState:
    astate = AlphaState(alpha_id=alpha_id, signal=signal, z_score=z)
    for key, value in fields.items():
        setattr(astate, key, value)
    return astate


def make_config(**fields) -> MonitorConfig:
    values = {"symbols": (), "warmup_ticks": 10, "no_data_warn_s": 10.0}
    values.update(fields)
    return MonitorConfig(**values)


def cell_texts(table, row_index: int) -> list[str]:
    return [str(col._cells[row_index].plain) for col in table.columns]


FIXED_HEAD = ["#", "Symbol", "Name", "State", "Last", "Δ", "Sprd"]
FIXED_TAIL = ["Comp", "Str", "Agree", "Action", "Drivers", "Spark"]


class TestBuildHeader:
    def test_minimal_header_has_state_session_time_and_sort_mode(self):
        text = r.build_header(make_ctx())

        assert text.plain == "[LIVE] Day Session  |  10:00:00  |  CH ok  |  sorted: opportunity"
        assert spans(text)[0] == ("[LIVE]", BRIGHT_GREEN)

    def test_extra_text_precedes_the_time(self):
        text = r.build_header(make_ctx(extra="replay 3/5"))

        assert text.plain.startswith("[LIVE] Day Session  replay 3/5  |  10:00:00")
        assert ("replay 3/5  ", DIM) in spans(text)

    @pytest.mark.parametrize(
        ("age", "label", "style"),
        [
            (0.4, "0s", GREEN),
            (0.99, "1s", GREEN),
            (1.0, "1s", YELLOW),
            (2.9, "3s", YELLOW),
            (3.0, "3s", BRIGHT_RED),
            (12.0, "12s", BRIGHT_RED),
        ],
    )
    def test_heartbeat_colour_follows_poll_age(self, age, label, style):
        text = r.build_header(make_ctx(poll_count=7, poll_age_s=age))

        assert (f"  |  ● poll #7 {label} ago", style) in spans(text)

    def test_no_heartbeat_before_the_first_poll(self):
        assert "poll #" not in r.build_header(make_ctx(poll_count=0, poll_age_s=9.0)).plain

    def test_stale_symbols_are_listed_in_yellow(self):
        text = r.build_header(make_ctx(stale_symbols=["AAA", "BBB"]))

        assert ("  |  Stale: AAA, BBB", YELLOW) in spans(text)

    @pytest.mark.parametrize(
        ("label", "style"),
        [("CH", DIM), ("REDIS", CYAN), ("SHM+CH", YELLOW), ("OTHER", DIM)],
    )
    def test_source_badge_uses_its_own_style(self, label, style):
        text = r.build_header(make_ctx(source_label=label))

        assert (f"  |  src: {label}", style) in spans(text)

    def test_bad_data_summary_uses_the_given_style(self):
        text = r.build_header(make_ctx(bad_summary="3 bad rows", bad_style="bold red"))

        assert text.plain.endswith("sorted: opportunity | 3 bad rows")
        assert (" | 3 bad rows", Style(color="red", bold=True)) in spans(text)

    def test_bad_data_summary_without_style_is_dim(self):
        text = r.build_header(make_ctx(bad_summary="1 bad row"))

        assert (" | 1 bad row", DIM) in spans(text)

    def test_event_ticker_goes_on_a_second_line(self):
        text = r.build_header(make_ctx(event_ticker="AAA crossed 0"))

        assert text.plain.endswith("\nAAA crossed 0")


class TestBuildTable:
    def test_alpha_columns_derive_from_symbols_without_duplicates(self):
        states = [
            make_symbol("AAA", alphas=("sqrt_ofi", "qimmx")),
            make_symbol("BBB", alphas=("qimmx", "depth_depletion_asym")),
        ]

        table = r.build_table(states, make_config(), MonitorState.LIVE)

        assert [c.header for c in table.columns] == FIXED_HEAD + ["sOFI", "QIMMX", "DA"] + FIXED_TAIL

    def test_empty_symbol_list_has_only_fixed_columns(self):
        table = r.build_table([], make_config(), MonitorState.LIVE)

        assert [c.header for c in table.columns] == FIXED_HEAD + FIXED_TAIL
        assert table.row_count == 0

    def test_explicit_alpha_columns_override_derivation(self):
        states = [make_symbol("AAA", alphas=("sqrt_ofi",))]

        table = r.build_table(states, make_config(), MonitorState.LIVE, alpha_cols=["depth_depletion_asym"])

        assert [c.header for c in table.columns] == FIXED_HEAD + ["DA"] + FIXED_TAIL

    def test_selected_row_gets_background_style_and_others_do_not(self):
        states = [make_symbol("AAA"), make_symbol("BBB"), make_symbol("CCC")]

        table = r.build_table(states, make_config(), MonitorState.LIVE, selected_idx=1)

        assert [row.style for row in table.rows] == [None, Style(bgcolor="grey23"), None]
        assert [cell_texts(table, i)[1] for i in range(3)] == ["AAA", "BBB", "CCC"]

    def test_closed_symbols_collapse_into_one_summary_row(self):
        states = [
            make_symbol("AAA"),
            make_symbol("BBB", is_closed=True),
            make_symbol("CCC", is_closed=True),
        ]

        table = r.build_table(states, make_config(), MonitorState.LIVE, closed_collapsed=True)

        assert table.row_count == 2
        summary = cell_texts(table, 1)
        assert summary[1] == "[2 closed]"
        assert summary[2] == "press c"
        assert summary[0] == ""

    def test_expanded_closed_symbols_continue_the_ranking(self):
        states = [
            make_symbol("BBB", is_closed=True),
            make_symbol("AAA"),
        ]

        table = r.build_table(states, make_config(), MonitorState.LIVE, closed_collapsed=False)

        assert table.row_count == 2
        assert [cell_texts(table, i)[0] for i in range(2)] == ["1", "2"]
        assert cell_texts(table, 0)[1] == "AAA"
        assert cell_texts(table, 1)[1] == "BBB"
        assert cell_texts(table, 1)[3] == "---"

    def test_no_summary_row_when_nothing_is_closed(self):
        table = r.build_table([make_symbol("AAA")], make_config(), MonitorState.LIVE, closed_collapsed=True)

        assert table.row_count == 1


class TestBuildSymbolRow:
    def test_fully_warm_row_renders_every_column(self):
        config = make_config(warmup_ticks=10)
        ss = make_symbol(
            alphas=("sqrt_ofi", "depth_depletion_asym", "qimmx"),
            tick_count=64,
            last_price=21000.4,
            prev_poll_price=20995.4,
            spread_bps=3.24,
            composite=2.4,
            alpha_states={
                "sqrt_ofi": make_alpha("sqrt_ofi", 0.6, 2.2),
                "depth_depletion_asym": make_alpha("depth_depletion_asym", 0.4, 1.1),
                "qimmx": make_alpha("qimmx", 0.2, 0.3),
            },
        )
        for price in (1.0, 2.0, 3.0):
            ss.price_sparkline_append(price)

        row = r._build_symbol_row(ss, 1, config, MonitorState.LIVE, list(ss.symbol.alpha_ids), 0)

        assert [cell.plain for cell in row] == [
            "1",
            "TMFA6",
            "微台指 01月",
            "✓",
            "21,000",
            "+5.0▲",
            "3.2",
            "+0.60",
            "+0.40",
            "+0.20",
            "+2.40",
            "2.4σ",
            "3/3 ▲",
            "BUY:all",
            "sOFI↑DA↑",
            "▁▄█",
        ]
        assert row[13].style == BRIGHT_GREEN

    def test_cold_row_shows_placeholders(self):
        ss = make_symbol("2330", name="tsmc", product_type="stock", alphas=("qimmx",))

        row = r._build_symbol_row(ss, 3, make_config(), MonitorState.LIVE, ["qimmx"], 0)

        assert [cell.plain for cell in row] == [
            "3",
            "2330",
            "tsmc",
            "WAIT",
            "--",
            "--",
            "--",
            "--",
            "--",
            "--",
            "--",
            "--",
            "--",
            "",
        ]

    @pytest.mark.parametrize(
        ("label", "severity", "expected"),
        [
            ("", Severity.INFO, "TMFA6"),
            ("[PRE]", Severity.INFO, "TMFA6 [PRE]"),
            ("", Severity.WARN, "TMFA6 ⚠"),
            ("", Severity.CRIT, "TMFA6 ✖"),
            ("[CLOSED]", Severity.CRIT, "TMFA6 [CLOSED] ✖"),
        ],
    )
    def test_symbol_cell_carries_session_and_severity_badges(self, label, severity, expected):
        ss = make_symbol(session_label=label, max_severity=severity)

        row = r._build_symbol_row(ss, 1, make_config(), MonitorState.LIVE, [], 0)

        assert row[1].plain == expected

    def test_severity_badge_colours(self):
        crit = r._build_symbol_row(make_symbol(max_severity=Severity.CRIT), 1, make_config(), MonitorState.LIVE, [], 0)
        warn = r._build_symbol_row(make_symbol(max_severity=Severity.WARN), 1, make_config(), MonitorState.LIVE, [], 0)

        assert spans(crit[1])[-1] == (" ✖", BRIGHT_RED)
        assert spans(warn[1])[-1] == (" ⚠", YELLOW)

    @pytest.mark.parametrize(
        ("prev", "last", "text", "style"),
        [
            (100.0, 102.0, "+2.0▲", GREEN),
            (100.0, 98.5, "-1.5▼", RED),
            (100.0, 100.0, "0", DIM),
            (0.0, 100.0, "--", DIM),
            (100.0, 0.0, "--", DIM),
        ],
    )
    def test_price_delta_column(self, prev, last, text, style):
        ss = make_symbol(prev_poll_price=prev, last_price=last)

        row = r._build_symbol_row(ss, 1, make_config(), MonitorState.LIVE, [], 0)

        assert row[5].plain == text
        assert row[5].style == style

    def test_spread_uses_the_row_style_when_positive(self):
        ss = make_symbol(spread_bps=12.345, is_stale=True)

        row = r._build_symbol_row(ss, 1, make_config(), MonitorState.LIVE, [], 0)

        assert row[6].plain == "12.3"
        assert row[6].style == YELLOW

    def test_row_flashes_for_a_fresh_event(self):
        ss = make_symbol(spread_bps=5.0, last_event_ns=10 * SEC)

        row = r._build_symbol_row(ss, 1, make_config(), MonitorState.LIVE, [], 11 * SEC)

        assert row[6].style == FLASH_BOLD


class TestFormatters:
    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (21456.4, "21,456"),
            (1000.0, "1,000"),
            (999.6, "1000"),
            (123.6, "124"),
            (100.0, "100"),
            (99.94, "99.9"),
            (5.0, "5.0"),
        ],
    )
    def test_format_price(self, price, expected):
        assert r._format_price(price) == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(NAN, "--"), (0.0, "+0.00"), (1.234, "+1.23"), (-0.5, "-0.50")],
    )
    def test_format_signal(self, value, expected):
        assert r._format_signal(value) == expected

    @pytest.mark.parametrize(
        ("value", "style"),
        [
            (NAN, DIM),
            (0.51, BRIGHT_GREEN),
            (0.5, GREEN),
            (0.21, GREEN),
            (0.2, WHITE),
            (0.0, WHITE),
            (-0.2, WHITE),
            (-0.21, RED),
            (-0.5, RED),
            (-0.51, BRIGHT_RED),
        ],
    )
    def test_signal_style(self, value, style):
        assert r._signal_style(value) == style

    @pytest.mark.parametrize(
        ("sigma", "style"),
        [(2.01, BRIGHT_GREEN), (2.0, GREEN), (1.01, GREEN), (1.0, WHITE), (0.0, WHITE)],
    )
    def test_signal_style_sigma(self, sigma, style):
        assert r._signal_style_sigma(sigma) == style

    @pytest.mark.parametrize(
        ("z", "style"),
        [
            (2.5, BRIGHT_GREEN),
            (2.0, BRIGHT_GREEN),
            (1.5, GREEN),
            (1.0, GREEN),
            (0.7, GREEN_DIM),
            (0.5, GREEN_DIM),
            (0.3, WHITE),
            (0.0, WHITE),
            (-0.3, WHITE),
            (-0.5, RED_DIM),
            (-0.9, RED_DIM),
            (-1.0, RED),
            (-1.9, RED),
            (-2.0, BRIGHT_RED),
            (-4.0, BRIGHT_RED),
        ],
    )
    def test_z_score_style(self, z, style):
        assert r._z_score_style(z) == style

    @pytest.mark.parametrize(
        ("alpha_id", "expected"),
        [("sqrt_ofi", "sOFI"), ("depth_depletion_asym", "DA"), ("fancy_alpha", "FANCY")],
    )
    def test_short_alpha_label(self, alpha_id, expected):
        assert r._short_alpha_label(alpha_id) == expected


class TestAlphaCell:
    def test_missing_alpha_is_dash(self):
        cell = r._render_alpha_cell(None, 64, 10)

        assert (cell.plain, cell.style) == ("--", DIM)

    def test_nan_signal_after_warmup_is_dash(self):
        cell = r._render_alpha_cell(make_alpha("qi", NAN), 64, 10)

        assert (cell.plain, cell.style) == ("--", DIM)

    @pytest.mark.parametrize(
        ("signal", "z", "text", "style"),
        [(0.456, 2.5, "+0.46", BRIGHT_GREEN), (-0.1, -1.2, "-0.10", RED), (0.0, 0.0, "+0.00", WHITE)],
    )
    def test_live_signal_is_coloured_by_z_score(self, signal, z, text, style):
        cell = r._render_alpha_cell(make_alpha("qi", signal, z), 64, 10)

        assert (cell.plain, cell.style) == (text, style)


class TestAgreementAndAction:
    @pytest.mark.parametrize(
        ("pos", "neg", "total", "ticks", "expected"),
        [
            (3, 1, 4, 5, ("--", DIM)),
            (0, 0, 0, 64, ("--", DIM)),
            (3, 1, 4, 64, ("3/4 ▲", GREEN)),
            (1, 3, 4, 64, ("3/4 ▼", RED)),
            (4, 0, 4, 64, ("4/4 ▲", GREEN)),
            (2, 1, 3, 64, ("2/3 ▲", YELLOW)),
            (1, 2, 3, 64, ("2/3 ▼", YELLOW)),
            (2, 2, 4, 64, ("2/4 ▲", YELLOW)),
        ],
    )
    def test_format_agreement(self, pos, neg, total, ticks, expected):
        assert r._format_agreement(pos, neg, total, ticks, 10) == expected

    def test_compute_agreement_counts_directions_from_alpha_states(self):
        ss = make_symbol(
            tick_count=64,
            alpha_states={
                "a": make_alpha("a", 0.5),
                "b": make_alpha("b", 0.2),
                "c": make_alpha("c", -0.1),
            },
        )

        assert r._compute_agreement(ss, ["a", "b", "c"], 10) == ("2/3 ▲", YELLOW)

    def test_action_before_warmup_is_dash(self):
        ss = make_symbol(tick_count=3, composite=3.0)

        assert r._format_action(ss, 3, 0, 3, 10) == ("--", DIM)

    def test_action_without_active_alphas_is_dash(self):
        ss = make_symbol(tick_count=64, composite=3.0)

        assert r._format_action(ss, 0, 0, 0, 10) == ("--", DIM)

    def test_action_is_mixed_when_directions_split(self):
        ss = make_symbol(tick_count=64, composite=3.0)

        assert r._format_action(ss, 1, 1, 3, 10) == ("mixed", YELLOW)

    @pytest.mark.parametrize(
        ("composite", "pos", "neg", "total", "expected"),
        [
            (2.5, 4, 0, 4, ("BUY", BRIGHT_GREEN)),
            (-2.5, 0, 4, 4, ("SELL", BRIGHT_RED)),
            (2.0, 3, 1, 4, ("BUY", BRIGHT_GREEN)),
            (1.7, 4, 0, 4, ("buy", GREEN)),
            (-1.7, 0, 4, 4, ("sell", RED)),
            (1.5, 3, 1, 4, ("buy", GREEN)),
            (1.2, 4, 0, 4, ("lean", GREEN)),
            (-1.2, 0, 4, 4, ("lean", RED)),
            (1.0, 3, 1, 4, ("lean", GREEN)),
            (0.9, 4, 0, 4, ("--", WHITE)),
            (2.5, 3, 2, 5, ("--", WHITE)),
            (1.7, 3, 2, 5, ("--", WHITE)),
            (1.2, 3, 2, 5, ("--", WHITE)),
        ],
    )
    def test_action_thresholds_without_alpha_names(self, composite, pos, neg, total, expected):
        ss = make_symbol(tick_count=64, composite=composite)

        assert r._format_action(ss, pos, neg, total, 10) == expected

    def test_action_appends_dominant_alpha_names(self):
        ss = make_symbol(
            tick_count=64,
            composite=-2.5,
            alpha_states={
                "sqrt_ofi": make_alpha("sqrt_ofi", -0.5, -2.0),
                "depth_depletion_asym": make_alpha("depth_depletion_asym", -0.3, -1.0),
            },
        )

        assert r._format_action(ss, 0, 2, 2, 10) == ("SELL:sOFI+DA", BRIGHT_RED)


class TestDrivers:
    def test_only_strong_alphas_are_listed_with_direction_arrows(self):
        ss = make_symbol(
            tick_count=64,
            alpha_states={
                "sqrt_ofi": make_alpha("sqrt_ofi", 0.5, 2.0),
                "qimmx": make_alpha("qimmx", -0.3, -1.5),
                "weak": make_alpha("weak", 0.9, 0.4),
                "off": make_alpha("off", 0.9, 3.0, disabled=True),
                "nan": make_alpha("nan", NAN, 3.0),
                "unlisted": make_alpha("unlisted", 0.9, 3.0),
            },
        )

        text = r._format_drivers(ss, ["sqrt_ofi", "qimmx", "weak", "off", "nan", "missing"], 10)

        assert text.plain == "sOFI↑QI↓"
        assert spans(text) == [("sOFI↑", GREEN), ("QI↓", RED)]

    def test_no_strong_alpha_shows_dash(self):
        ss = make_symbol(tick_count=64, alpha_states={"weak": make_alpha("weak", 0.9, 0.4)})

        text = r._format_drivers(ss, ["weak"], 10)

        assert (text.plain, spans(text)) == ("--", [("--", DIM)])

    def test_drivers_are_dashes_during_warmup(self):
        ss = make_symbol(tick_count=2, alpha_states={"a": make_alpha("a", 0.9, 3.0)})

        assert r._format_drivers(ss, ["a"], 10).plain == "--"


class TestSuggestion:
    @pytest.mark.parametrize(
        ("pos", "neg", "total", "composite", "ticks", "expected"),
        [
            (3, 0, 3, 2.5, 5, ("--", DIM)),
            (0, 0, 0, 2.5, 64, ("flat", DIM)),
            (1, 1, 3, 2.5, 64, ("mixed", YELLOW)),
            (3, 0, 3, 2.5, 64, ("BUY↑↑", BRIGHT_GREEN)),
            (0, 3, 3, -2.5, 64, ("SELL↓↓", BRIGHT_RED)),
            (3, 0, 3, 1.7, 64, ("BUY↑", GREEN)),
            (0, 3, 3, -1.7, 64, ("SELL↓", RED)),
            (3, 0, 3, 1.2, 64, ("lean↑", GREEN)),
            (0, 3, 3, -1.2, 64, ("lean↓", RED)),
            (3, 0, 3, 0.4, 64, ("flat", WHITE)),
            (3, 2, 5, 2.5, 64, ("flat", WHITE)),
        ],
    )
    def test_format_suggestion(self, pos, neg, total, composite, ticks, expected):
        assert r._format_suggestion(pos, neg, total, composite, ticks, 10) == expected

    def test_compute_suggestion_counts_alpha_directions(self):
        ss = make_symbol(
            tick_count=64,
            composite=1.7,
            alpha_states={"a": make_alpha("a", 0.5), "b": make_alpha("b", 0.4), "c": make_alpha("c", 0.1)},
        )

        assert r._compute_suggestion(ss, ["a", "b", "c"], 10) == ("BUY↑", GREEN)


class TestSparkline:
    def test_flat_series_renders_mid_level_blocks(self):
        assert r._render_sparkline([5.0, 5.0, 5.0]) == "▄▄▄"

    def test_series_is_scaled_between_min_and_max(self):
        assert r._render_sparkline([0.0, 1.0, 7.0]) == "▁▂█"

    def test_empty_series_is_empty_string(self):
        assert r._render_sparkline([]) == ""


class TestRowStyle:
    def test_disconnected_state_dims_everything(self):
        assert r._get_row_style(make_symbol(), MonitorState.DISCONNECTED, 5 * SEC) == DIM

    def test_closed_symbol_is_dim(self):
        assert r._get_row_style(make_symbol(is_closed=True), MonitorState.LIVE, 5 * SEC) == DIM

    @pytest.mark.parametrize(
        ("age_s", "expected"),
        [(0.5, FLASH_BOLD), (1.99, FLASH_BOLD), (2.0, FLASH_BRIGHT), (4.9, FLASH_BRIGHT), (5.0, WHITE), (60.0, WHITE)],
    )
    def test_recent_event_flashes(self, age_s, expected):
        ss = make_symbol(last_event_ns=100 * SEC)

        assert r._get_row_style(ss, MonitorState.LIVE, int(100 * SEC + age_s * SEC)) == expected

    def test_stale_symbol_without_flash_is_yellow(self):
        assert r._get_row_style(make_symbol(is_stale=True), MonitorState.LIVE, 5 * SEC) == YELLOW

    def test_event_is_ignored_without_a_clock_reading(self):
        ss = make_symbol(last_event_ns=100 * SEC)

        assert r._get_row_style(ss, MonitorState.LIVE) == WHITE


class TestSymbolStatus:
    def status(self, ss, state=MonitorState.LIVE, now_ns=100 * SEC, **config):
        return r._render_symbol_status(ss, make_config(**config), state, now_ns)

    def test_disconnected(self):
        assert self.status(make_symbol(), MonitorState.DISCONNECTED) == ("!CH", ERROR)

    def test_closed(self):
        assert self.status(make_symbol(is_closed=True)) == ("---", DIM)

    def test_pre_market(self):
        assert self.status(make_symbol(session_label="[PRE]")) == ("PRE", DIM)

    def test_stale_shows_age_in_seconds(self):
        ss = make_symbol(is_stale=True, last_update_ns=90 * SEC)

        assert self.status(ss) == ("S10s", Style(color="yellow", bold=True))

    def test_stale_age_never_negative(self):
        ss = make_symbol(is_stale=True, last_update_ns=130 * SEC)

        assert self.status(ss)[0] == "S0s"

    def test_stale_age_falls_back_to_timebase_clock(self, monkeypatch):
        monkeypatch.setattr(r, "timebase", types.SimpleNamespace(now_ns=lambda: 150 * SEC))
        ss = make_symbol(is_stale=True, last_update_ns=120 * SEC)

        assert r._render_symbol_status(ss, make_config(), MonitorState.LIVE)[0] == "S30s"

    def test_stale_without_update_time_falls_through_to_warmup_state(self):
        ss = make_symbol(is_stale=True, last_update_ns=0, tick_count=3)

        assert self.status(ss) == ("W3/10", CYAN)

    def test_warm_symbol_is_checked(self):
        assert self.status(make_symbol(tick_count=10)) == ("✓", GREEN)

    def test_warming_shows_progress(self):
        assert self.status(make_symbol(tick_count=4)) == ("W4/10", CYAN)

    def test_active_session_with_critical_problem_and_no_ticks(self):
        ss = make_symbol(session_active=True, max_severity=Severity.CRIT)

        assert self.status(ss) == ("✖L1", BRIGHT_RED)

    def test_active_session_with_warning_and_no_ticks(self):
        ss = make_symbol(session_active=True, max_severity=Severity.WARN)

        assert self.status(ss) == ("⚠L1", YELLOW)

    @pytest.mark.parametrize(
        ("started_ns", "expected"),
        [(80 * SEC, ("NO DATA", YELLOW)), (90 * SEC, ("NO DATA", YELLOW)), (95 * SEC, ("WAIT", DIM))],
    )
    def test_no_data_warning_after_the_configured_silence(self, started_ns, expected):
        ss = make_symbol(session_active=True, session_started_ns=started_ns)

        assert self.status(ss, no_data_warn_s=10.0) == expected

    def test_no_data_age_falls_back_to_timebase_clock(self, monkeypatch):
        monkeypatch.setattr(r, "timebase", types.SimpleNamespace(now_ns=lambda: 200 * SEC))
        ss = make_symbol(session_active=True, session_started_ns=100 * SEC)

        assert r._render_symbol_status(ss, make_config(), MonitorState.LIVE) == ("NO DATA", YELLOW)

    def test_inactive_session_just_waits(self):
        assert self.status(make_symbol(session_active=False, session_started_ns=1)) == ("WAIT", DIM)

    def test_active_session_without_start_time_just_waits(self):
        assert self.status(make_symbol(session_active=True, session_started_ns=0)) == ("WAIT", DIM)


class TestCostSection:
    def test_header_is_prepended_without_touching_the_input(self):
        lines = ["TMF  12.0", "TXF  3.0"]

        section = r.build_cost_section(lines, width=120)

        assert section == ["Cost Attribution:", "TMF  12.0", "TXF  3.0"]
        assert lines == ["TMF  12.0", "TXF  3.0"]

    def test_empty_cost_lines_still_have_a_header(self):
        assert r.build_cost_section([], width=80) == ["Cost Attribution:"]


class TestHeaderWithToast:
    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch):
        monkeypatch.setattr(r, "timebase", types.SimpleNamespace(now_ns=lambda: 1_000))

    def test_without_toast_it_is_the_plain_header(self):
        ctx = make_ctx()

        assert r.build_header_with_toast(ctx, None).plain == r.build_header(ctx).plain

    def test_active_toast_is_appended_with_its_style(self):
        ctx = make_ctx()
        toast = Toast(message="Reconnected", style="bold green", expire_ns=2_000)

        text = r.build_header_with_toast(ctx, toast)

        assert text.plain == r.build_header(ctx).plain + "   Reconnected "
        assert spans(text)[-1] == (" Reconnected ", Style(color="green", bold=True))

    @pytest.mark.parametrize("expire_ns", [1_000, 999, 0])
    def test_expired_toast_is_not_shown(self, expire_ns):
        ctx = make_ctx()
        toast = Toast(message="Old", style="bold red", expire_ns=expire_ns)

        assert r.build_header_with_toast(ctx, toast).plain == r.build_header(ctx).plain


class TestTruncateDisplay:
    @pytest.mark.parametrize(
        ("text", "width", "expected"),
        [
            ("", 5, ""),
            ("abc", 5, "abc"),
            ("abcde", 5, "abcde"),
            ("abcdef", 5, "abcd…"),
            ("微台指期貨", 10, "微台指期貨"),
            ("微台指期貨小", 10, "微台指期…"),
            ("a微台指期貨", 6, "a微台…"),
        ],
    )
    def test_cjk_aware_truncation(self, text, width, expected):
        assert r.truncate_display(text, width) == expected


class TestContractName:
    @pytest.mark.parametrize(
        ("code", "raw", "expected"),
        [
            ("TXFA6", "raw", "台指期 01月"),
            ("MXFL6", "raw", "小台指 12月"),
            ("TXF", "short code name", "short cod…"),
            ("TXFZ6", "raw name", "raw name"),
            ("ABCA6", "raw name", "raw name"),
        ],
    )
    def test_format_contract_name(self, code, raw, expected):
        assert r.format_contract_name(code, raw) == expected


class TestColumnProfile:
    @pytest.mark.parametrize(
        ("width", "expected"),
        [
            (80, ColumnProfile(name_width=8, show_drivers=False, show_spark=False, spark_width=0)),
            (119, ColumnProfile(name_width=8, show_drivers=False, show_spark=False, spark_width=0)),
            (120, ColumnProfile(name_width=10, show_drivers=True, show_spark=True, spark_width=20)),
            (180, ColumnProfile(name_width=10, show_drivers=True, show_spark=True, spark_width=20)),
            (181, ColumnProfile(name_width=20, show_drivers=True, show_spark=True, spark_width=30)),
        ],
    )
    def test_compute_column_profile(self, width, expected):
        assert r.compute_column_profile(width) == expected
