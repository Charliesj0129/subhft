"""Residual coverage for hft_platform.backtest.risk_evaluator validator wiring."""

from __future__ import annotations

import pytest
import yaml

from hft_platform.backtest.risk_evaluator import BacktestRiskConfig, BacktestRiskEvaluator
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side

_FLAGS = ("price_band", "max_notional", "per_symbol_notional", "position_limit", "daily_loss_limit")
_CLASS_BY_FLAG = {
    "price_band": "PriceBandValidator",
    "max_notional": "MaxNotionalValidator",
    "per_symbol_notional": "PerSymbolNotionalValidator",
    "position_limit": "PositionLimitValidator",
    "daily_loss_limit": "DailyLossLimitValidator",
}


def _intent() -> OrderIntent:
    return OrderIntent(
        intent_id=7,
        strategy_id="S1",
        symbol="TMFD6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=220_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )


class _Recorder:
    def __init__(self) -> None:
        self.constructed: list[tuple[str, tuple, dict]] = []
        self.checked: list[str] = []

    def make_class(self, name: str, verdict: tuple[bool, str] = (True, "OK")):
        recorder = self

        class _Fake:
            def __init__(self, *args, **kwargs) -> None:
                recorder.constructed.append((name, args, kwargs))

            def check(self, intent):
                recorder.checked.append(name)
                return verdict

        return _Fake


def _install(monkeypatch, recorder: _Recorder, verdicts: dict[str, tuple[bool, str]] | None = None) -> None:
    verdicts = verdicts or {}
    for cls_name in _CLASS_BY_FLAG.values():
        monkeypatch.setattr(
            f"hft_platform.backtest.risk_evaluator.{cls_name}",
            recorder.make_class(cls_name, verdicts.get(cls_name, (True, "OK"))),
        )


def _config(tmp_path, **overrides) -> BacktestRiskConfig:
    path = tmp_path / "risk.yaml"
    path.write_text(yaml.dump({"global_defaults": {"max_position_lots": 4}}))
    return BacktestRiskConfig(config_path=str(path), **overrides)


@pytest.mark.parametrize("enabled_flag", _FLAGS)
def test_only_the_enabled_validator_is_built_and_it_decides(tmp_path, monkeypatch, enabled_flag):
    recorder = _Recorder()
    cls_name = _CLASS_BY_FLAG[enabled_flag]
    _install(monkeypatch, recorder, {cls_name: (False, f"REJECT_{enabled_flag}")})
    flags = {flag: flag == enabled_flag for flag in _FLAGS}
    evaluator = BacktestRiskEvaluator(_config(tmp_path, **flags), position_provider=lambda sym, sid: 0)
    decision = evaluator.evaluate(_intent())

    assert [name for name, _args, _kwargs in recorder.constructed] == [cls_name]
    assert recorder.checked == [cls_name]
    assert decision.approved is False
    assert decision.reason_code == f"REJECT_{enabled_flag}"
    assert evaluator.rejection_count == 1
    assert evaluator.rejection_breakdown == {f"REJECT_{enabled_flag}": 1}


def test_all_validators_are_built_in_order_with_config_and_provider_and_all_must_pass(tmp_path, monkeypatch):
    recorder = _Recorder()
    provider_marker = object()

    def position_provider(symbol: str, strategy_id: str) -> int:
        return 3

    _install(monkeypatch, recorder)
    evaluator = BacktestRiskEvaluator(
        _config(tmp_path, daily_loss_limit=True),
        position_provider=position_provider,
        price_scale_provider=provider_marker,
    )
    decision = evaluator.evaluate(_intent())

    names = [name for name, _args, _kwargs in recorder.constructed]
    assert names == list(_CLASS_BY_FLAG.values())
    assert recorder.checked == names
    for name, args, kwargs in recorder.constructed:
        assert args[0] == {"global_defaults": {"max_position_lots": 4}}
        assert args[1] is provider_marker
        if name == "PositionLimitValidator":
            assert kwargs == {"position_provider": position_provider}
        else:
            assert kwargs == {}
    assert decision.approved is True
    assert decision.reason_code == "OK"
    assert evaluator.rejection_count == 0


def test_first_failing_validator_short_circuits_the_chain(tmp_path, monkeypatch):
    recorder = _Recorder()
    _install(monkeypatch, recorder, {"MaxNotionalValidator": (False, "MAX_NOTIONAL_EXCEEDED")})
    evaluator = BacktestRiskEvaluator(_config(tmp_path, daily_loss_limit=True), position_provider=lambda sym, sid: 0)
    first = evaluator.evaluate(_intent())
    second = evaluator.evaluate(_intent())

    assert recorder.checked == ["PriceBandValidator", "MaxNotionalValidator"] * 2
    assert first.approved is False
    assert first.reason_code == "MAX_NOTIONAL_EXCEEDED"
    assert second.reason_code == "MAX_NOTIONAL_EXCEEDED"
    assert evaluator.rejection_count == 2
    assert evaluator.rejection_breakdown == {"MAX_NOTIONAL_EXCEEDED": 2}


def test_rejection_breakdown_is_a_copy(tmp_path):
    evaluator = BacktestRiskEvaluator(
        BacktestRiskConfig(
            price_band=False,
            max_notional=False,
            per_symbol_notional=False,
            position_limit=False,
            config_path=str(tmp_path / "missing.yaml"),
        ),
        position_provider=lambda sym, sid: 0,
    )
    bad = _intent()
    object.__setattr__(bad, "price", 1.5)

    assert evaluator.evaluate(bad).reason_code == "FLOAT_PRICE"
    snapshot = evaluator.rejection_breakdown
    snapshot["FLOAT_PRICE"] = 99

    assert evaluator.rejection_breakdown == {"FLOAT_PRICE": 1}
    assert evaluator.evaluate(_intent()).approved is True
