"""Coverage tests for dossier building when optional fact sections are absent."""

from __future__ import annotations

import dataclasses

import pytest

from hft_platform.reports.llm_dossier import build_llm_dossier
from hft_platform.reports.models import (
    BiasJudgment,
    ChipFacts,
    CrossDayFacts,
    EnrichedLevel,
    FactReport,
    FlowBar,
    FlowFacts,
    NarrativeReport,
    PriceLevel,
    ReasoningReport,
    SegmentFact,
    SessionData,
    StructureFacts,
    VolatilityFacts,
)


def _bar(ts: str) -> FlowBar:
    return FlowBar(
        ts=ts,
        ticks=4,
        total_vol=40,
        uptick_vol=25,
        downtick_vol=15,
        flat_vol=0,
        ud_ratio=1.5,
        net_flow=10,
    )


def _segment(name: str) -> SegmentFact:
    return SegmentFact(
        name=name,
        time_range="08:45-09:30",
        ud_ratio=1.25,
        net_flow=7,
        volume=100,
        volume_pct=0.5,
        large_buy_count=1,
        large_sell_count=0,
        high=200_100_000,
        low=199_900_000,
        dominant_side="bull",
    )


def _facts(
    *, segments: list[SegmentFact], buy_zone: tuple[int, int] | None, sell_zone: tuple[int, int] | None
) -> FactReport:
    session = SessionData(
        session="day",
        symbol="TXFD6",
        date="2026-03-28",
        open=200_000_000,
        high=201_000_000,
        low=199_000_000,
        close=200_500_000,
        volume=1_000,
        tick_count=500,
        bars_5m=[],
        flow_5m=[],
        large_trades=[],
        spread_dist={},
        depth_imbalance=[],
    )
    return FactReport(
        session_data=session,
        segments=segments,
        chips=ChipFacts(
            clusters=[],
            vap_peaks=[],
            buy_zone=buy_zone,
            sell_zone=sell_zone,
            total_buy_volume=10,
            total_sell_volume=5,
            net_ratio=0.5,
        ),
        flow=FlowFacts(
            session_ud=1.2,
            session_net_flow=30,
            strongest_buy_bar=_bar("2026-03-28 09:00:00"),
            strongest_sell_bar=_bar("2026-03-28 10:00:00"),
            sustained_runs=[],
            volume_spikes=[],
            eod_ud=1.1,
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
        cross_day=CrossDayFacts(
            prev_days=[],
            volume_change_pct=0.0,
            price_position="inside",
            trend_direction="flat",
            flow_reversal=False,
        ),
    )


def _reasoning(levels: list[EnrichedLevel] | None = None) -> ReasoningReport:
    return ReasoningReport(
        bias=BiasJudgment(bias="neutral", confidence=0.5, evidences=[], summary="s"),
        levels=levels or [],
        scenarios=[],
        narrative=NarrativeReport(storyline=["flat session"], turning_points=[], conclusion="c"),
    )


def test_missing_closing_segment_omits_segment_evidence() -> None:
    facts = _facts(segments=[_segment("opening"), _segment("midday")], buy_zone=None, sell_zone=None)

    dossier = build_llm_dossier(facts, _reasoning())

    assert "segments.closing" not in dossier.evidence
    assert "chips.buy_zone" not in dossier.evidence
    assert "chips.sell_zone" not in dossier.evidence
    assert dossier.evidence["flow.eod_drift"] == "0"
    assert dossier.evidence["structure.failed_breakouts"] == "0"
    assert dossier.narrative == ("flat session",)


def test_empty_segments_list_has_no_closing_segment_evidence() -> None:
    dossier = build_llm_dossier(_facts(segments=[], buy_zone=None, sell_zone=None), _reasoning())

    assert not [key for key in dossier.evidence if key.startswith("segments.")]


def test_closing_segment_present_is_rendered_even_when_not_last() -> None:
    facts = _facts(segments=[_segment("closing"), _segment("opening")], buy_zone=None, sell_zone=None)

    dossier = build_llm_dossier(facts, _reasoning())

    assert dossier.evidence["segments.closing"] == "bull|ud=1.25|net=7"


def test_only_one_chip_zone_present_renders_only_that_zone() -> None:
    facts = _facts(segments=[], buy_zone=None, sell_zone=(200_800_000, 201_200_000))

    dossier = build_llm_dossier(facts, _reasoning())

    assert "chips.buy_zone" not in dossier.evidence
    assert dossier.evidence["chips.sell_zone"] == "20,080-20,120"


def test_levels_on_the_wrong_side_of_close_are_not_labelled() -> None:
    levels = [
        EnrichedLevel(price=199_000_000, side="resistance", strength=0.5, sources=["x"], confluence_count=1),
        EnrichedLevel(price=202_000_000, side="support", strength=0.5, sources=["y"], confluence_count=1),
    ]

    dossier = build_llm_dossier(_facts(segments=[], buy_zone=None, sell_zone=None), _reasoning(levels))

    assert not [key for key in dossier.evidence if key.startswith("levels.")]


def test_blank_only_storyline_fails_dossier_validation() -> None:
    reasoning = dataclasses.replace(
        _reasoning(),
        narrative=NarrativeReport(storyline=["  "], turning_points=[], conclusion="c"),
    )

    with pytest.raises(ValueError, match="narrative must be non-empty"):
        build_llm_dossier(_facts(segments=[], buy_zone=None, sell_zone=None), reasoning)
