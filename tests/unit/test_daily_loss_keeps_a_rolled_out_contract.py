"""A contract the universe roll removes keeps its point value: a lot still held in it must not lose its loss.

The roll after settlement drops the settled month. Its point value then read as 1, so a TMF loss of 4,000 counted as
400 in the unrealized PnL and in the daily loss, without a word about the multiplier.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.mtm import MarkToMarketCalculator
from hft_platform.execution.positions import PositionStore
from hft_platform.feed_adapter.normalizer import SymbolMetadata

HELD, NEXT = "TMFA7", "TMFB7"
ENTRY, LOWER = 230_000_000, 226_000_000


def _month(code: str, **extra: object) -> dict[str, object]:
    return {
        "code": code,
        "exchange": "FUT",
        "product_type": "future",
        "point_value": 10,
        "price_scale": 10_000,
        **extra,
    }


@pytest.fixture
def metadata(tmp_path: Path) -> SymbolMetadata:
    path = tmp_path / "symbols.yaml"
    path.write_text("symbols: []\n")
    built = SymbolMetadata(str(path))
    built.apply_runtime_overlay([_month(HELD), _month(NEXT)])
    return built


def _store(metadata: SymbolMetadata) -> PositionStore:
    store = PositionStore()
    store.metadata = metadata
    return store


def _fill(number: int, side: Side, price: int) -> FillEvent:
    return FillEvent(f"F{number}", "A", f"O{number}", "S", HELD, side, 1, price, 0, 0, number, number)


def test_the_open_loss_keeps_its_size_after_the_roll(metadata: SymbolMetadata) -> None:
    store = _store(metadata)
    store.on_fill(_fill(1, Side.BUY, ENTRY))
    marks = MarkToMarketCalculator(
        store, mid_price_fn=lambda _symbol: LOWER, multiplier_fn=metadata.contract_multiplier
    )
    before = marks.snapshot().total_scaled
    metadata.apply_runtime_overlay([_month(NEXT)])
    assert marks.snapshot().total_scaled == before == (LOWER - ENTRY) * 10


def test_a_late_closing_fill_books_the_whole_loss_after_the_roll(metadata: SymbolMetadata) -> None:
    store = _store(metadata)
    store.on_fill(_fill(1, Side.BUY, ENTRY))
    metadata.apply_runtime_overlay([_month(NEXT)])
    assert store.on_fill(_fill(2, Side.SELL, LOWER)).realized_pnl == (LOWER - ENTRY) * 10


def test_the_roll_still_removes_the_contract_from_the_universe(metadata: SymbolMetadata) -> None:
    metadata.apply_runtime_overlay([_month(NEXT)])
    assert HELD not in metadata.meta
    assert metadata.exchange(HELD) == ""


def test_a_corrected_point_value_replaces_the_remembered_one(metadata: SymbolMetadata) -> None:
    metadata.apply_runtime_overlay([_month(HELD, point_value=50)])
    metadata.apply_runtime_overlay([_month(NEXT)])
    assert metadata.contract_multiplier(HELD) == 50


def test_a_code_never_described_is_still_valued_at_one(metadata: SymbolMetadata) -> None:
    assert metadata.contract_multiplier("2330") == 1
