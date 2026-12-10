"""HFT-A004 (broker SDK outside feed_adapter/) and HFT-P005 (Decimal built on the hot path).

Both were prose in AGENTS.md ("Broker SDK imports live only in feed_adapter",
"Reject on sight: Decimal on the hot path"); the prose is gone and these
rules are the statement.
"""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_discipline", ROOT / "scripts/check_discipline.py")
cd = importlib.util.module_from_spec(_spec)
sys.modules["check_discipline"] = cd
_spec.loader.exec_module(cd)


def _rules(tmp_path: Path, rel: str, source: str) -> list[str]:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return [v.rule_id for v in cd.check_file(path)]


def test_broker_sdk_import_outside_feed_adapter_is_blocking(tmp_path):
    found = _rules(tmp_path, "src/hft_platform/risk/engine.py", "import shioaji as sj\n")
    assert "HFT-A004" in found
    assert "HFT-A004" in cd._BLOCKING_RULES


def test_broker_sdk_lazy_from_import_outside_feed_adapter_is_flagged(tmp_path):
    src = "def f():\n    from fubon_neo.sdk import FubonSDK\n    return FubonSDK\n"
    assert "HFT-A004" in _rules(tmp_path, "src/hft_platform/services/bootstrap.py", src)


def test_broker_sdk_import_inside_feed_adapter_is_allowed(tmp_path):
    assert "HFT-A004" not in _rules(tmp_path, "src/hft_platform/feed_adapter/shioaji/client.py", "import shioaji\n")


def test_module_named_like_an_sdk_prefix_is_not_flagged(tmp_path):
    assert "HFT-A004" not in _rules(tmp_path, "src/hft_platform/risk/x.py", "import shioaji_helpers\n")


def test_decimal_constructed_on_hot_path_is_blocking(tmp_path):
    src = "from decimal import Decimal\n\ndef px(x):\n    return Decimal(x) * 2\n"
    assert "HFT-P005" in _rules(tmp_path, "src/hft_platform/order/adapter.py", src)
    assert "HFT-P005" in cd._BLOCKING_RULES


def test_qualified_decimal_constructed_on_hot_path_is_flagged(tmp_path):
    src = "import decimal\n\ndef px(x):\n    return decimal.Decimal(x)\n"
    assert "HFT-P005" in _rules(tmp_path, "src/hft_platform/feed_adapter/normalizer.py", src)


def test_decimal_annotation_on_hot_path_is_allowed(tmp_path):
    src = "from decimal import Decimal\n\ndef px(x: int | Decimal) -> int:\n    return isinstance(x, Decimal)\n"
    assert "HFT-P005" not in _rules(tmp_path, "src/hft_platform/strategy/runner.py", src)


def test_decimal_off_hot_path_is_allowed(tmp_path):
    src = "from decimal import Decimal\nX = Decimal('1.5')\n"
    assert "HFT-P005" not in _rules(tmp_path, "src/hft_platform/backtest/report.py", src)


def test_float_money_message_no_longer_recommends_decimal(tmp_path):
    src = "class Fill:\n    price: float\n"
    msgs = [v.message for v in cd.check_file(_write(tmp_path, "src/hft_platform/execution/fill.py", src))]
    assert msgs and all("Decimal" not in m for m in msgs)


def _write(tmp_path: Path, rel: str, source: str) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path
