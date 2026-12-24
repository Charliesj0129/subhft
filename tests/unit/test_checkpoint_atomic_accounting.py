"""The checkpoint's position state and portfolio totals must be one snapshot."""

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import PositionStore


def _fill(side: Side, price: int) -> FillEvent:
    return FillEvent("f", "account", "order", "strategy", "SYM", side, 1, price, 0, 0, 1, 1)


def test_checkpoint_snapshot_fill_between_copy_and_serialization(monkeypatch, tmp_path):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.on_fill(_fill(Side.BUY, 1_000_000))

    class FillAfterUnlock:
        def __init__(self, lock):
            self.lock = lock
            self.armed = True

        def __enter__(self):
            self.lock.acquire()
            return self

        def __exit__(self, *_args):
            self.lock.release()
            if self.armed:
                self.armed = False
                store.on_fill(_fill(Side.SELL, 1_100_000))

    store._fill_lock = FillAfterUnlock(store._fill_lock)
    path = str(tmp_path / "checkpoint.json")
    PositionCheckpointWriter(store, path=path).write_checkpoint()
    checkpoint = PositionCheckpointWriter.load_checkpoint(path)
    assert checkpoint is not None
    assert checkpoint["positions"]["account:strategy:SYM"]["net_qty"] == 1
    assert checkpoint["total_realized_pnl_scaled"] == 0
    assert store.total_pnl == 100_000
