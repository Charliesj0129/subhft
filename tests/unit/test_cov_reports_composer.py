"""Coverage tests for the report composer: bar thresholds, message splitting, optional sections."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from hft_platform.reports import composer
from hft_platform.reports.composer import TELEGRAM_MAX_LEN, ReportComposer, _median_spread, _split_message, _ud_bar
from hft_platform.reports.models import (
    BiasJudgment,
    ChipFacts,
    CrossDayFacts,
    DaySnapshot,
    EnrichedLevel,
    FactReport,
    FlowBar,
    FlowFacts,
    NarrativeReport,
    PriceLevel,
    ReasoningReport,
    Scenario,
    SessionData,
    StructureFacts,
    VolatilityFacts,
)


def _bar() -> FlowBar:
    return FlowBar(
        ts="2026-03-27 09:00:00",
        ticks=2,
        total_vol=20,
        uptick_vol=10,
        downtick_vol=10,
        flat_vol=0,
        ud_ratio=1.0,
        net_flow=0,
    )


def _facts(*, chips: ChipFacts | None = None, cross_day: CrossDayFacts | None = None) -> FactReport:
    session = SessionData(
        session="day",
        symbol="TXFD6",
        date="2026-03-27",
        open=200_000_000,
        high=201_000_000,
        low=199_000_000,
        close=200_500_000,
        volume=1_000,
        tick_count=500,
        bars_5m=[],
        flow_5m=[],
        large_trades=[],
        spread_dist={1: 5},
        depth_imbalance=[],
    )
    return FactReport(
        session_data=session,
        segments=[],
        chips=chips
        or ChipFacts(
            clusters=[],
            vap_peaks=[],
            buy_zone=None,
            sell_zone=None,
            total_buy_volume=50,
            total_sell_volume=50,
            net_ratio=0.5,
        ),
        flow=FlowFacts(
            session_ud=1.0,
            session_net_flow=0,
            strongest_buy_bar=_bar(),
            strongest_sell_bar=_bar(),
            sustained_runs=[],
            volume_spikes=[],
            eod_ud=1.0,
            eod_drift=0.0,
        ),
        structure=StructureFacts(
            double_bottoms=[],
            double_tops=[],
            failed_breakouts=[],
            round_numbers=[],
            session_high=PriceLevel(price=201_000_000, strength=0.5, reason="high"),
            session_low=PriceLevel(price=199_000_000, strength=0.5, reason="low"),
        ),
        volatility=VolatilityFacts(atr_5m=1, session_range=2, range_atr_ratio=1.0, atr_session=3),
        cross_day=cross_day
        or CrossDayFacts(
            prev_days=[],
            volume_change_pct=0.0,
            price_position="inside_range",
            trend_direction="sideways",
            flow_reversal=False,
        ),
    )


def _reasoning(
    *, levels: list[EnrichedLevel] | None = None, scenarios: list[Scenario] | None = None
) -> ReasoningReport:
    return ReasoningReport(
        bias=BiasJudgment(bias="neutral", confidence=0.5, evidences=[], summary="s"),
        levels=levels or [],
        scenarios=scenarios or [],
        narrative=NarrativeReport(storyline=["story"], turning_points=[], conclusion="done"),
    )


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (3.0, "█████ 強多"),
        (2.0, "█████ 強多"),
        (1.99, "████░ 多"),
        (1.5, "████░ 多"),
        (1.49, "███░░ 偏多"),
        (1.1, "███░░ 偏多"),
        (1.09, "██░░░ 平衡"),
        (0.9, "██░░░ 平衡"),
        (0.89, "█░░░░ 偏空"),
        (0.67, "█░░░░ 偏空"),
        (0.66, "▌░░░░ 空"),
        (0.5, "▌░░░░ 空"),
        (0.49, "░░░░░ 強空"),
        (0.0, "░░░░░ 強空"),
    ],
)
def test_ud_bar_thresholds(ratio: float, expected: str) -> None:
    assert _ud_bar(ratio) == expected


@pytest.mark.parametrize(
    ("dist", "expected"),
    [
        ({}, 0),
        ({1: 5, 2: 5}, 1),
        ({1: 1, 2: 3}, 2),
        ({3: 10}, 3),
    ],
)
def test_median_spread_is_the_weighted_median_bucket(dist: dict[int, int], expected: int) -> None:
    assert _median_spread(dist) == expected


def test_median_spread_falls_back_to_zero_when_counts_never_reach_half_the_total() -> None:
    """Negative counts are corrupt data; the median helper must still return a number."""
    assert _median_spread({1: -4}) == 0


def test_short_message_is_a_single_part_with_the_requested_tier() -> None:
    parts = _split_message("hello", "paid")

    assert [(p.kind, p.content, p.min_tier) for p in parts] == [("text", "hello", "paid")]


def test_message_exactly_at_the_limit_is_not_split() -> None:
    assert len(_split_message("x" * TELEGRAM_MAX_LEN, "free")) == 1


def test_long_message_without_newline_is_hard_cut_at_the_limit() -> None:
    parts = _split_message("x" * 5000, "free")

    assert [len(p.content) for p in parts] == [TELEGRAM_MAX_LEN, 5000 - TELEGRAM_MAX_LEN]
    assert "".join(p.content for p in parts) == "x" * 5000


def test_long_message_with_only_a_leading_newline_is_hard_cut() -> None:
    content = "\n" + "x" * 5000

    parts = _split_message(content, "free")

    assert parts[0].content == content[:TELEGRAM_MAX_LEN]
    assert parts[1].content == "x" * (5001 - TELEGRAM_MAX_LEN)


def test_long_message_is_cut_at_the_last_newline_before_the_limit() -> None:
    content = "a" * 3000 + "\n" + "b" * 3000

    parts = _split_message(content, "paid")

    assert [p.content for p in parts] == ["a" * 3000, "b" * 3000]
    assert all(p.min_tier == "paid" for p in parts)


def test_trailing_newlines_after_the_cut_do_not_produce_an_empty_part() -> None:
    content = "x" * 4000 + "\n" * 200

    parts = _split_message(content, "free")

    assert [p.content for p in parts] == ["x" * 4000 + "\n" * 95]


def test_summary_mentions_flow_reversal_against_the_previous_day() -> None:
    previous = DaySnapshot(
        date="2026-03-26",
        session="day",
        open=1,
        high=2,
        low=1,
        close=2,
        volume=1,
        ud_ratio=1.2,
        net_flow=0,
    )
    cross_day = CrossDayFacts(
        prev_days=[previous],
        volume_change_pct=0.0,
        price_position="above_prev_high",
        trend_direction="up",
        flow_reversal=True,
    )

    summary = ReportComposer()._compose_summary(_facts(cross_day=cross_day), _reasoning())

    lines = summary.split("\n")
    assert "vs 前日：收盤高於前日高點，流向反轉" in lines
    assert "vs 前 3 日：連續上漲" in lines


def test_summary_without_reversal_has_no_reversal_suffix() -> None:
    previous = DaySnapshot(
        date="2026-03-26",
        session="day",
        open=1,
        high=2,
        low=1,
        close=2,
        volume=1,
        ud_ratio=1.0,
        net_flow=0,
    )
    cross_day = CrossDayFacts(
        prev_days=[previous],
        volume_change_pct=0.0,
        price_position="inside_range",
        trend_direction="sideways",
        flow_reversal=False,
    )

    summary = ReportComposer()._compose_summary(_facts(cross_day=cross_day), _reasoning())

    assert "vs 前日：收盤在前日區間內" in summary.split("\n")
    assert "流向反轉" not in summary


def test_chips_with_equal_buy_and_sell_volume_are_balanced() -> None:
    text = ReportComposer()._compose_chips(_facts())

    assert "▎大單: 買 50 口 / 賣 50 口 (淨均衡)" in text.split("\n")
    assert "▎買方活動區: 無明顯集中" in text.split("\n")
    assert "▎賣方活動區: 無明顯集中" in text.split("\n")


@pytest.mark.parametrize(
    ("buy", "sell", "expected"),
    [(80, 50, "買超 30 口"), (50, 80, "賣超 30 口")],
)
def test_chips_net_description_names_the_larger_side(buy: int, sell: int, expected: str) -> None:
    chips = ChipFacts(
        clusters=[],
        vap_peaks=[],
        buy_zone=None,
        sell_zone=None,
        total_buy_volume=buy,
        total_sell_volume=sell,
        net_ratio=0.5,
    )

    text = ReportComposer()._compose_chips(_facts(chips=chips))

    assert f"(淨{expected})" in text


def _level(price: int, side: str, strength: float) -> EnrichedLevel:
    return EnrichedLevel(price=price, side=side, strength=strength, sources=["src"], confluence_count=1)


def test_levels_without_supports_omit_the_support_section_and_map_strength_to_stars() -> None:
    levels = [
        _level(202_000_000, "resistance", 0.9),
        _level(201_000_000, "resistance", 0.6),
        _level(200_500_000, "pivot", 0.2),
    ]

    text = ReportComposer()._compose_levels(_reasoning(levels=levels))

    assert text.split("\n") == [
        "🎯 關鍵點位",
        "",
        "▎壓力:",
        "  R1 20,200 ★★★ src",
        "  R2 20,100 ★★☆ src",
        "",
        "▎攻防關鍵:",
        "  P1 20,050 ★☆☆ src",
    ]


def test_scenario_without_a_positive_target_has_no_target_line() -> None:
    scenarios = [
        Scenario(id="a", label="no target", probability="low", condition="c1", target=0, description="d1"),
        Scenario(id="b", label="with target", probability="high", condition="c2", target=201_000_000, description="d2"),
    ]

    text = ReportComposer()._compose_scenarios(_reasoning(scenarios=scenarios))

    assert text.split("\n") == [
        "📋 情境規劃",
        "",
        "【情境 A】no target — 機率low",
        "  觸發: c1",
        "  d1",
        "",
        "【情境 B】with target — 機率high",
        "  觸發: c2",
        "  → 目標 20,100",
        "  d2",
    ]


def test_compose_has_no_image_part_when_the_session_has_no_flow_data() -> None:
    report = ReportComposer().compose(_facts(), _reasoning())

    assert [m.kind for m in report.messages] == ["text"] * len(report.messages)
    assert report.messages[0].min_tier == "free"
    assert report.messages[-1].content.startswith("⚠️")


def test_compose_skips_the_heatmap_when_its_module_cannot_be_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(composer, "log", SimpleNamespace(warning=warnings.append, info=lambda *a, **k: None))
    monkeypatch.setitem(sys.modules, "hft_platform.reports.heatmap", None)

    report = ReportComposer().compose(_facts(), _reasoning())

    assert warnings == ["heatmap module unavailable; skipping"]
    assert all(m.kind == "text" for m in report.messages)


def test_compose_appends_the_heatmap_image_between_paid_text_and_disclaimer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hft_platform.reports.heatmap.generate_heatmap", lambda sd: b"PNGDATA")

    report = ReportComposer().compose(_facts(), _reasoning())

    image = report.messages[-2]
    assert (image.kind, image.image, image.caption, image.min_tier) == ("image", b"PNGDATA", "流向熱力圖", "paid")
    assert report.messages[-1].min_tier == "free"
