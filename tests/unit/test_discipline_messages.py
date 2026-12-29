"""Every custom rule says what is wrong, why, and what to use; a new silently dropped error blocks, an old one does not."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import check_discipline as cd

ROOT = Path(__file__).resolve().parents[2]
SILENT = "def f():\n    try:\n        g()\n    except KeyError:\n        pass\n"
BROAD = "def f():\n    try:\n        g()\n    except Exception:\n        x = 1\n"
LOGGED = BROAD.replace("x = 1", "logger.warning('lost')")
CASES = [
    ("risk/a.py", SILENT, "HFT-D001", "contextlib.suppress"),
    ("risk/a.py", BROAD, "HFT-D003", "Name the errors you expect"),
    ("risk/a.py", "import sys\nX = 'pytest' in sys.modules\n", "HFT-D002", "fake it in the test"),
    ("services/a.py", "import shioaji\n", "HFT-A004", "BrokerClientProtocol"),
    ("contracts/a.py", "from hft_platform.risk import engine\n", "HFT-A002", "Move the shared type into contracts"),
    ("events.py", "from hft_platform.execution import router\n", "HFT-A003", "plain data"),
    ("risk/a.py", "import time\nT = time.time()\n", "HFT-P001", "timebase.now_ns()"),
    ("risk/a.py", "from datetime import datetime\nT = datetime.now()\n", "HFT-P001", "timebase.now_ns()"),
    ("risk/a.py", "import pandas\n", "HFT-P002", "numpy"),
    ("risk/a.py", "import requests\nR = requests.get('x')\n", "HFT-P003", "async with a timeout"),
    ("risk/a.py", "def f(price: float) -> None: ...\n", "HFT-P004", "scaled x10000"),
    ("risk/a.py", "from decimal import Decimal\nD = Decimal('1')\n", "HFT-P005", "scaled x10000"),
    ("risk/a.py", "from prometheus_client import Counter\nC = Counter('a', 'b')\n", "HFT-O001", "MetricsRegistry"),
    ("risk/a.py", "def f(x):\n    return int(x) if x.isdigit() else 0\n", "HFT-D005", "isdecimal()"),
    ("risk/a.py", "def f(x):\n    return x.isnumeric() or all(map(str.isdecimal, x))\n", "HFT-D005", "isdecimal()"),
    ("risk/a.py", "def f(x):\n    return all(map(str.isdigit, x))\n", "HFT-D005", "isdecimal()"),
]


def _findings(tmp_path: Path, name: str, source: str) -> list[cd.Violation]:
    path = tmp_path / "src/hft_platform" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return cd.check_file(path)


@pytest.mark.parametrize(("name", "source", "rule", "remedy"), CASES, ids=[f"{c[2]}-{n}" for n, c in enumerate(CASES)])
def test_a_finding_names_the_reason_and_the_remedy(tmp_path, name, source, rule, remedy):
    messages = [v.message for v in _findings(tmp_path, name, source) if v.rule_id == rule]
    assert messages and all(remedy in message and len(message) > 80 for message in messages)


def test_names_that_the_messages_point_to_exist():
    assert "class BrokerClientProtocol" in (ROOT / "src/hft_platform/feed_adapter/protocol.py").read_text()
    assert "def now_ns" in (ROOT / "src/hft_platform/core/timebase.py").read_text()
    assert (ROOT / "src/hft_platform/core/pricing.py").is_file()


@pytest.mark.parametrize(("source", "rule"), [(SILENT, "HFT-D001"), (BROAD, "HFT-D003")])
def test_one_silent_except_more_than_the_baseline_blocks(tmp_path, source, rule):
    found = _findings(tmp_path, "risk/a.py", source)
    key = f"{rule} src/hft_platform/risk/a.py"
    assert not cd.should_fail(cd.block_new_silent(found, {key: 1}))
    blocked = cd.block_new_silent(found, {})
    assert cd.should_fail(blocked)
    assert "may have 0" in blocked[0].message


def test_a_logged_broad_except_stays_advice_because_thread_loops_need_one(tmp_path):
    assert not cd.should_fail(cd.block_new_silent(_findings(tmp_path, "risk/a.py", LOGGED), {}))
