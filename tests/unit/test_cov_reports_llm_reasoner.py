"""Coverage tests for LLM reasoner payload validation and the follow-up entry point."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.reports import llm_reasoner
from hft_platform.reports.llm_models import EvidenceRef, LLMDecisionReport, LLMDossier, TradePlan
from hft_platform.reports.llm_reasoner import LLMReportReasoner, answer_followup_question


class _Client:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.prompts: list[str] = []

    async def complete_json(self, prompt: str) -> object:
        self.prompts.append(prompt)
        return self.payload


def _dossier() -> LLMDossier:
    return LLMDossier(
        symbol="TXF",
        session="day",
        date="2026-04-07",
        evidence={"flow.session_ud": "1.18", "levels.R1": "22,100"},
        narrative=("Opening flow stayed net positive.",),
    )


def _plan_payload() -> dict[str, str]:
    return {
        "stance": "long",
        "premise": "Buyers hold initiative.",
        "trigger": "Break above R1",
        "execution_style": "breakout",
        "stop": "Below VWAP",
        "target_1": "R2",
        "target_2": "R3",
        "risk_note": "Abort if delta fades.",
    }


def _generate_payload() -> dict[str, object]:
    return {
        "market_verdict": "Bullish while flow holds above R1.",
        "intraday_plan": _plan_payload(),
        "swing_plan": _plan_payload(),
        "key_levels": ["R1 22,100"],
        "invalidations": ["Lose S1"],
        "counter_case": "Rejection at R1 twice.",
        "execution_notes": ["Confirmed breakouts only."],
        "confidence": 70,
        "evidence_refs": [{"key": "levels.R1", "detail": "Breakout pivot."}],
    }


def _decision() -> LLMDecisionReport:
    plan = TradePlan(
        stance="bullish",
        premise="p",
        trigger="t",
        execution_style="e",
        stop="s",
        target_1="1",
        target_2="2",
        risk_note="r",
    )
    return LLMDecisionReport(
        market_verdict="Bullish above R1.",
        intraday_plan=plan,
        swing_plan=plan,
        key_levels=("R1 22,100",),
        invalidations=("Lose S1",),
        counter_case="Rejection.",
        execution_notes=("Confirmed only.",),
        confidence=70,
        evidence_refs=(EvidenceRef(key="levels.R1", detail="pivot"),),
    )


@pytest.mark.asyncio
async def test_generate_accepts_a_valid_payload() -> None:
    report = await LLMReportReasoner(_Client(_generate_payload())).generate(_dossier())

    assert report.confidence == 70
    assert report.evidence_refs == (EvidenceRef(key="levels.R1", detail="Breakout pivot."),)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (["not", "a", "mapping"], "payload must be an object"),
        ("text", "payload must be an object"),
        ({1: "x"}, "payload must use string keys"),
    ],
    ids=["list", "string", "int-key"],
)
@pytest.mark.asyncio
async def test_generate_rejects_non_mapping_or_non_string_keyed_payload(payload: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        await LLMReportReasoner(_Client(payload)).generate(_dossier())


@pytest.mark.parametrize("bad", [5, None, {"a": 1}], ids=["int", "none", "mapping"])
@pytest.mark.asyncio
async def test_generate_rejects_array_fields_that_are_not_sequences(bad: object) -> None:
    payload = _generate_payload()
    payload["key_levels"] = bad

    with pytest.raises(ValueError, match="key_levels must be a JSON array"):
        await LLMReportReasoner(_Client(payload)).generate(_dossier())


@pytest.mark.asyncio
async def test_generate_rejects_scalar_string_for_array_field() -> None:
    payload = _generate_payload()
    payload["invalidations"] = "Lose S1"

    with pytest.raises(ValueError, match="invalidations must be a JSON array"):
        await LLMReportReasoner(_Client(payload)).generate(_dossier())


@pytest.mark.asyncio
async def test_generate_rejects_evidence_ref_not_in_dossier() -> None:
    payload = _generate_payload()
    payload["evidence_refs"] = [{"key": "levels.R9", "detail": "made up"}]

    with pytest.raises(ValueError, match="unknown evidence refs: levels.R9"):
        await LLMReportReasoner(_Client(payload)).generate(_dossier())


@pytest.mark.asyncio
async def test_followup_rejects_blank_question_without_calling_client() -> None:
    client = _Client({"answer": "x", "evidence_refs": ["levels.R1"]})

    with pytest.raises(ValueError, match="question must be non-empty"):
        await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "  \n\t ")

    assert client.prompts == []


@pytest.mark.asyncio
async def test_followup_returns_stripped_answer_and_sends_stripped_question() -> None:
    client = _Client({"answer": "  Hold above R1.  ", "evidence_refs": ["levels.R1"]})

    answer = await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "  Where is risk?  ")

    assert answer == "Hold above R1."
    assert "Question: Where is risk?\n" in client.prompts[0]


@pytest.mark.parametrize("answer", ["", "   ", "\n"])
@pytest.mark.asyncio
async def test_followup_rejects_blank_answer(answer: str) -> None:
    client = _Client({"answer": answer, "evidence_refs": ["levels.R1"]})

    with pytest.raises(ValueError, match="answer must be non-empty"):
        await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "q")


@pytest.mark.asyncio
async def test_followup_rejects_empty_evidence_refs() -> None:
    client = _Client({"answer": "ok", "evidence_refs": []})

    with pytest.raises(ValueError, match="evidence_refs must be non-empty"):
        await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "q")


@pytest.mark.asyncio
async def test_followup_rejects_unknown_evidence_refs() -> None:
    client = _Client({"answer": "ok", "evidence_refs": ["levels.R1", "levels.Z9"]})

    with pytest.raises(ValueError, match="unknown evidence refs: levels.Z9"):
        await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "q")


@pytest.mark.asyncio
async def test_followup_rejects_non_string_answer() -> None:
    client = _Client({"answer": 42, "evidence_refs": ["levels.R1"]})

    with pytest.raises(ValueError, match="answer must be a string"):
        await LLMReportReasoner(client).answer_followup(_dossier(), _decision(), "q")


@pytest.mark.parametrize(
    "context",
    [
        SimpleNamespace(),
        SimpleNamespace(dossier=None, decision=_decision()),
        SimpleNamespace(dossier=_dossier(), decision=None),
    ],
    ids=["no-attrs", "no-dossier", "no-decision"],
)
@pytest.mark.asyncio
async def test_answer_followup_question_requires_dossier_and_decision(context: object) -> None:
    with pytest.raises(ValueError, match="report context must include dossier and decision"):
        await answer_followup_question(context, "q")


@pytest.mark.parametrize(("model_env", "expected_model"), [("vendor/model-x", "vendor/model-x"), (None, "")])
@pytest.mark.asyncio
async def test_answer_followup_question_builds_client_from_env_model(
    monkeypatch: pytest.MonkeyPatch, model_env: str | None, expected_model: str
) -> None:
    built: list[_Client] = []

    class _FakeOpenRouter(_Client):
        def __init__(self, model: str) -> None:
            super().__init__({"answer": "Stay long above R1.", "evidence_refs": ["flow.session_ud"]})
            self.model = model
            built.append(self)

    monkeypatch.setattr(llm_reasoner, "OpenRouterClient", _FakeOpenRouter)
    if model_env is None:
        monkeypatch.delenv("HFT_LLM_MODEL", raising=False)
    else:
        monkeypatch.setenv("HFT_LLM_MODEL", model_env)
    context = SimpleNamespace(dossier=_dossier(), decision=_decision())

    answer = await answer_followup_question(context, "Is it still long?")

    assert answer == "Stay long above R1."
    assert len(built) == 1
    assert built[0].model == expected_model
    assert "Question: Is it still long?" in built[0].prompts[0]
