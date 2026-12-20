"""Coverage tests for the Layer 2 reasoners: zero-strength merging, down trend, zero prev close."""

from __future__ import annotations

import pytest

from hft_platform.reports.models import (
    BiasJudgment,
    ChipFacts,
    CrossDayFacts,
    DaySnapshot,
    EnrichedLevel,
    Evidence,
    FactReport,
    FlowBar,
    FlowFacts,
    PriceLevel,
    SessionData,
    StructureFacts,
    VolatilityFacts,
)
from hft_platform.reports.reasoner import BiasReasoner, LevelReasoner, NarrativeReasoner, ScenarioReasoner

CLOSE = 200_000_000
ATR = 400_000


def _flow_bar() -> FlowBar:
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


def _snapshot(close: int = CLOSE) -> DaySnapshot:
    return DaySnapshot(
        date="2026-03-26",
        session="day",
        open=close,
        high=close + 1_000_000,
        low=close - 1_000_000,
        close=close,
        volume=1_000,
        ud_ratio=1.0,
        net_flow=0,
    )


def _structure(high: PriceLevel, low: PriceLevel) -> StructureFacts:
    return StructureFacts(
        double_bottoms=[],
        double_tops=[],
        failed_breakouts=[],
        round_numbers=[],
        session_high=high,
        session_low=low,
    )


def _cross_day(trend: str, prev_days: list[DaySnapshot]) -> CrossDayFacts:
    return CrossDayFacts(
        prev_days=prev_days,
        volume_change_pct=0.0,
        price_position="inside_range",
        trend_direction=trend,
        flow_reversal=False,
    )


def _facts(
    *,
    structure: StructureFacts | None = None,
    cross_day: CrossDayFacts | None = None,
    open_: int = CLOSE,
) -> FactReport:
    session = SessionData(
        session="day",
        symbol="TXFD6",
        date="2026-03-27",
        open=open_,
        high=CLOSE + 2_000_000,
        low=CLOSE - 2_000_000,
        close=CLOSE,
        volume=1_000,
        tick_count=500,
        bars_5m=[],
        flow_5m=[],
        large_trades=[],
        spread_dist={},
        depth_imbalance=[],
    )
    default_structure = _structure(
        PriceLevel(price=CLOSE + 2_000_000, strength=0.5, reason="high"),
        PriceLevel(price=CLOSE - 2_000_000, strength=0.5, reason="low"),
    )
    return FactReport(
        session_data=session,
        segments=[],
        chips=ChipFacts(
            clusters=[],
            vap_peaks=[],
            buy_zone=None,
            sell_zone=None,
            total_buy_volume=0,
            total_sell_volume=0,
            net_ratio=0.5,
        ),
        flow=FlowFacts(
            session_ud=1.0,
            session_net_flow=0,
            strongest_buy_bar=_flow_bar(),
            strongest_sell_bar=_flow_bar(),
            sustained_runs=[],
            volume_spikes=[],
            eod_ud=1.0,
            eod_drift=0.0,
        ),
        structure=structure or default_structure,
        volatility=VolatilityFacts(atr_5m=ATR, session_range=4_000_000, range_atr_ratio=10.0, atr_session=ATR),
        cross_day=cross_day or _cross_day("sideways", []),
    )


def _bias(direction: str, confidence: float) -> BiasJudgment:
    return BiasJudgment(bias=direction, confidence=confidence, evidences=[], summary="s")


def test_level_with_only_zero_strength_sources_uses_the_lowest_price_of_the_group() -> None:
    structure = _structure(
        PriceLevel(price=CLOSE + 30_000, strength=0.0, reason="high"),
        PriceLevel(price=CLOSE + 20_000, strength=0.0, reason="low"),
    )

    levels = LevelReasoner().analyze(_facts(structure=structure))

    assert levels == [
        EnrichedLevel(
            price=CLOSE + 20_000,
            side="pivot",
            strength=0.0,
            sources=["low", "high"],
            confluence_count=2,
        )
    ]


def test_single_zero_strength_levels_are_filtered_out() -> None:
    structure = _structure(
        PriceLevel(price=CLOSE + 5_000_000, strength=0.0, reason="high"),
        PriceLevel(price=CLOSE - 5_000_000, strength=0.0, reason="low"),
    )

    assert LevelReasoner().analyze(_facts(structure=structure)) == []


def test_group_by_proximity_of_no_levels_is_empty() -> None:
    assert LevelReasoner._group_by_proximity([], 50_000) == []


@pytest.mark.parametrize(
    ("trend", "bias", "expected_target", "expected_stop"),
    [
        ("up", "bullish", CLOSE + int(1.5 * ATR), CLOSE - ATR // 2),
        ("down", "bearish", CLOSE - int(1.5 * ATR), CLOSE + ATR // 2),
    ],
)
def test_trend_continue_scenario_targets_follow_the_trend_direction(
    trend: str, bias: str, expected_target: int, expected_stop: int
) -> None:
    facts = _facts(cross_day=_cross_day(trend, [_snapshot(), _snapshot()]))

    scenarios = ScenarioReasoner().generate(facts, _bias(bias, 0.8), [])

    assert [s.id for s in scenarios] == ["trend_continue"]
    scenario = scenarios[0]
    assert scenario.target == expected_target
    assert scenario.probability == "高"
    assert scenario.description == f"趨勢延續，目標 {expected_target}，停損 {expected_stop}。"


def test_trend_continue_requires_bias_to_agree_with_trend_and_two_days() -> None:
    down_with_bullish_bias = _facts(cross_day=_cross_day("down", [_snapshot(), _snapshot()]))
    down_with_one_day = _facts(cross_day=_cross_day("down", [_snapshot()]))

    assert ScenarioReasoner().generate(down_with_bullish_bias, _bias("bullish", 0.8), []) == []
    assert ScenarioReasoner().generate(down_with_one_day, _bias("bearish", 0.8), []) == []


def test_zero_previous_close_means_no_gap_scenario_and_no_division() -> None:
    facts = _facts(cross_day=_cross_day("sideways", [_snapshot(close=0)]), open_=CLOSE)

    assert ScenarioReasoner().generate(facts, _bias("bullish", 0.5), []) == []


def test_non_zero_previous_close_with_wide_gap_produces_gap_fill() -> None:
    facts = _facts(cross_day=_cross_day("sideways", [_snapshot(close=CLOSE - 2_000_000)]), open_=CLOSE)

    scenarios = ScenarioReasoner().generate(facts, _bias("bullish", 0.5), [])

    assert [s.id for s in scenarios] == ["gap_fill"]
    assert scenarios[0].target == CLOSE - 2_000_000


@pytest.mark.parametrize("seg", ["opening", None, 5, {"name": "opening"}])
def test_segment_paragraph_rejects_anything_but_a_segment_fact(seg: object) -> None:
    with pytest.raises(TypeError, match="Expected SegmentFact"):
        NarrativeReasoner._segment_paragraph(seg)


def test_segment_paragraph_without_argument_is_rejected() -> None:
    with pytest.raises(TypeError, match="Expected SegmentFact"):
        NarrativeReasoner._segment_paragraph()


class _FixedEvidenceBias(BiasReasoner):
    def __init__(self, evidences: list[Evidence]) -> None:
        self._evidences = evidences

    def _collect_evidences(self, fr: FactReport) -> list[Evidence]:
        return self._evidences


def test_evidence_with_unknown_direction_adds_no_weight_to_bias_or_confidence() -> None:
    evidences = [
        Evidence(source="x.unknown", fact_value="?", direction="mixed", weight=0.50),
        Evidence(source="x.bull", fact_value="1", direction="bull", weight=0.20),
    ]

    judgment = _FixedEvidenceBias(evidences).judge(_facts())

    assert judgment.bias == "bullish"
    assert judgment.confidence == 1.0
    assert judgment.evidences == evidences


def test_all_unknown_evidence_yields_neutral_bias_with_zero_confidence() -> None:
    evidences = [Evidence(source="x.unknown", fact_value="?", direction="mixed", weight=0.50)]

    judgment = _FixedEvidenceBias(evidences).judge(_facts())

    assert judgment.bias == "neutral"
    assert judgment.confidence == 0.0
