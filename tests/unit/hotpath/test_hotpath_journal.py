"""Hot-path ledger journal: ring append, sticky refusal, drainer, recovery and replay."""

from __future__ import annotations

import importlib
import mmap
import os
import random
import select
import signal
import sys
import time

import numba
import numpy as np
import pytest
from structlog.testing import capture_logs

import hft_platform.hotpath as package
from hft_platform.hotpath import journal as J
from hft_platform.risk.ledger_journal import JournalCorruptError

pytestmark = pytest.mark.timeout(60, func_only=True)


@pytest.fixture(scope="module", autouse=True)
def warm_journal_kernels():
    """Compile the journal kernels once, outside the per-test timeout."""
    ctl = np.zeros(J.HEADER_WORDS, dtype=np.int64)
    recs = np.zeros(4 * J.REC_WORDS, dtype=np.int64)
    ctl[J.J_NEXT] = 1
    J.journal_append(ctl, recs, 3, J.OP_ADMIT, 1, 0, 1, 1, 1)
    J.journal_append_rows(ctl, recs, 3, np.zeros((1, 6), dtype=np.int64), 0, np.zeros(1, dtype=np.int64))
    J.journal_bench(ctl, recs, 3, 1, np.zeros(1, dtype=np.int64))
    J.journal_full(ctl)
    assert J.pack_scope(1, 2, 1) == (1 << 32) | (2 << 16) | 1


class _Child:
    def __init__(self) -> None:
        self.values: list[tuple[str, float]] = []

    def set(self, value: float) -> None:
        self.values.append(("set", value))

    def inc(self, value: float = 1) -> None:
        self.values.append(("inc", value))


class _Metric:
    def __init__(self) -> None:
        self.children: dict[tuple, _Child] = {}

    def labels(self, **labels: str) -> _Child:
        return self.children.setdefault(tuple(sorted(labels.items())), _Child())


class _Metrics:
    def __init__(self) -> None:
        self.circuit_breaker_state = _Metric()
        self.risk_reject_total = _Metric()

    def breaker(self) -> _Child:
        return self.circuit_breaker_state.labels(component=J.METRIC_COMPONENT)

    def rejects(self) -> _Child:
        return self.risk_reject_total.labels(reason=J.METRIC_REASON, strategy=J.METRIC_STRATEGY)


@pytest.fixture
def paths(tmp_path):
    return str(tmp_path / "j.ring"), str(tmp_path / "seg")


def _open(paths, **kwargs) -> J.HotpathJournal:
    kwargs.setdefault("mlock_policy", J.MLOCK_WARN)
    return J.HotpathJournal(paths[0], paths[1], **kwargs)


def _wait(predicate, timeout_s: float = 10.0) -> bool:
    """Poll a condition with 1 ms waits up to a deadline (the drainer is a real thread)."""
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.001)
    return True


def _segments(seg_dir: str) -> list[str]:
    return sorted(os.path.join(seg_dir, n) for n in os.listdir(seg_dir) if n.endswith(".seg"))


def test_append_writes_spec_layout_and_commit_word_last(paths):
    journal = _open(paths, capacity=8)
    packed = int(J.pack_scope(3, 7, J.SIDE_SELL))
    seq = journal.append(J.OP_ADMIT, 42, packed, -5, 201_230_000, 123_456)
    row = journal.recs[:8].copy()
    assert seq == 1
    assert row.tolist() == [1, J.OP_ADMIT, 42, packed, -5, 201_230_000, 123_456, 1 ^ J.COMMIT_XOR]
    assert J.unpack_scope(packed) == (3, 7, J.SIDE_SELL)
    assert journal.last_seq == 1 and journal.released_seq == 0
    journal.close()


def test_append_refuses_when_ring_full_and_refusal_is_sticky(paths):
    journal = _open(paths, capacity=4)
    for i in range(4):
        assert journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i) == i + 1
    with pytest.raises(J.JournalFullError):
        journal.append(J.OP_ADMIT, 5, 0, 1, 10_000, 5)
    assert journal.full
    assert J.journal_full(journal.ctl) == 1
    journal.ctl[J.J_RELEASED] = 4
    with pytest.raises(J.JournalFullError):
        journal.append(J.OP_ADMIT, 5, 0, 1, 10_000, 5)
    assert journal.refused == 2
    assert journal.recs[0] == 1 and journal.recs[2] == 1
    assert journal.last_seq == 4
    journal.close()


def test_drainer_clears_full_at_half_capacity_and_reports_metrics(paths, monkeypatch):
    metrics = _Metrics()
    monkeypatch.setattr(J, "get_metrics", lambda: metrics)
    journal = _open(paths, capacity=8)
    assert metrics.breaker().values == [("set", 0)]
    assert metrics.rejects().values == [("inc", 0)]
    for i in range(8):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    with pytest.raises(J.JournalFullError):
        journal.append(J.OP_ADMIT, 9, 0, 1, 10_000, 9)
    journal.start()
    assert _wait(lambda: not journal.full)
    assert journal.released_seq == 8
    assert journal.append(J.OP_ADMIT, 9, 0, 1, 10_000, 9) == 9
    assert metrics.breaker().values == [("set", 0), ("set", 1), ("set", 0)]
    assert ("inc", 1) in metrics.rejects().values
    journal.close()
    assert J.read_segments(paths[1], 1).records[:, 0].tolist() == list(range(1, 10))


def test_drainer_rotates_segments_with_one_fdatasync_per_batch(paths, monkeypatch):
    calls: list[int] = []
    real = os.fdatasync
    monkeypatch.setattr(J, "_fdatasync", lambda fd: (calls.append(fd), real(fd)))
    journal = _open(paths, capacity=64, segment_records=10)
    journal.start()
    for i in range(30):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    assert _wait(lambda: journal.released_seq == 31)
    stats = journal.sync_stats()
    journal.close()
    assert len(_segments(paths[1])) == 4
    assert stats["batches"] >= 1 and stats["p99_us"] >= stats["p50_us"] > 0
    assert len(calls) >= stats["batches"]
    scan = J.read_segments(paths[1], 1)
    assert scan.records[:, 0].tolist() == list(range(1, 32))
    assert not scan.torn_tail


def test_drainer_fdatasync_error_keeps_records_in_ring_and_trips_breaker(paths, monkeypatch):
    metrics = _Metrics()
    monkeypatch.setattr(J, "get_metrics", lambda: metrics)

    def failing(fd: int) -> None:
        raise OSError(5, "EIO")

    journal = _open(paths, capacity=16)
    monkeypatch.setattr(J, "_fdatasync", failing)
    journal.fsync = True
    # Commit both rows before the drainer can trip on the epoch alone.
    assert journal.append(J.OP_EPOCH_START, 0, journal.epoch, 0, 0, time.monotonic_ns()) == 1
    assert journal.append(J.OP_ADMIT, 1, 0, 1, 10_000, 1) == 2
    journal.start()
    assert _wait(lambda: journal.drainer_error is not None)
    assert journal.released_seq == 0
    assert metrics.breaker().values[-1] == ("set", 1)
    journal.close(drain=False)
    recovered = J.recover(paths[0], paths[1])
    assert recovered.last_seq == 2
    assert recovered.records[1, 1] == J.OP_ADMIT


def test_a_dead_drainer_latches_the_journal_full_and_refuses_new_records(paths, monkeypatch):
    def failing(fd: int) -> None:
        raise OSError(5, "EIO")

    journal = _open(paths, capacity=16)
    monkeypatch.setattr(J, "_fdatasync", failing)
    journal.fsync = True
    assert journal.append(J.OP_EPOCH_START, 0, journal.epoch, 0, 0, time.monotonic_ns()) == 1
    journal.start()
    assert _wait(lambda: journal.drainer_error is not None)
    assert journal.full
    with pytest.raises(J.JournalFullError):
        journal.append(J.OP_ADMIT, 1, 0, 1, 10_000, 1)
    assert journal.refused == 1
    journal.close(drain=False)


def test_recover_process_crash_takes_undrained_records_from_ring(paths):
    journal = _open(paths, capacity=64)
    journal.start()
    for i in range(20):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    assert _wait(lambda: journal.released_seq == 21)
    journal.kill_drainer()
    for i in range(20, 30):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    journal.close(drain=False)
    recovered = J.recover(paths[0], paths[1])
    assert recovered.last_seq == 31
    assert recovered.disk_last_seq == 21
    assert recovered.source == "ring+disk"
    assert recovered.gap == 0
    assert recovered.records[:, 0].tolist() == list(range(1, 32))


def test_recover_os_crash_truncated_segment_returns_synced_prefix_and_gap(paths):
    journal = _open(paths, capacity=64)
    journal.start()
    for i in range(20):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    assert _wait(lambda: journal.released_seq == 21)
    journal.kill_drainer()
    for i in range(20, 30):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    journal.fsync = False
    journal._drain_once()
    writer_last = journal.last_seq
    journal.close(drain=False)
    os.unlink(paths[0])
    last = _segments(paths[1])[-1]
    os.truncate(last, J.REC_BYTES * (1 + 21) + 37)
    recovered = J.recover(None, paths[1], epoch=1, expected_last_seq=writer_last)
    assert recovered.last_seq == 21
    assert recovered.torn_tail
    assert recovered.gap == writer_last - 21 == 10
    assert recovered.source == "disk"
    unknown = J.recover(None, paths[1], epoch=1)
    assert unknown.gap is None


def _drained_journal(paths, n: int = 30, **kwargs) -> None:
    journal = _open(paths, **kwargs)
    journal.start()
    for i in range(n):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    assert _wait(lambda: journal.released_seq == n + 1)
    journal.close()


def test_read_segments_rejects_corrupt_record_before_the_end(paths):
    _drained_journal(paths)
    path = _segments(paths[1])[0]
    data = bytearray(open(path, "rb").read())
    data[J.REC_BYTES * 5 + 56] ^= 0xFF
    open(path, "wb").write(bytes(data))
    with pytest.raises(JournalCorruptError):
        J.read_segments(paths[1], 1)


def test_read_segments_accepts_uncommitted_final_record_as_torn_tail(paths):
    _drained_journal(paths)
    path = _segments(paths[1])[-1]
    data = bytearray(open(path, "rb").read())
    data[-8:] = bytes(8)
    open(path, "wb").write(bytes(data))
    scan = J.read_segments(paths[1], 1)
    assert scan.torn_tail
    assert scan.records.shape[0] == 30


def test_read_segments_rejects_missing_middle_segment(paths):
    _drained_journal(paths, segment_records=8)
    files = _segments(paths[1])
    assert len(files) == 4
    os.unlink(files[1])
    with pytest.raises(JournalCorruptError):
        J.read_segments(paths[1], 1)


def _ring_after_crash(paths, n: int, capacity: int = 16) -> J.HotpathJournal:
    journal = _open(paths, capacity=capacity)
    for i in range(n):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    return journal


def test_read_ring_accepts_torn_slot_of_next_sequence(paths):
    journal = _ring_after_crash(paths, 5)
    base = 5 * J.REC_WORDS
    journal.recs[base] = 6
    journal.recs[base + 1] = J.OP_ACK
    journal.close(drain=False)
    scan = J.read_ring(paths[0])
    assert scan.torn_slot
    assert scan.records[:, 0].tolist() == [1, 2, 3, 4, 5]


def test_read_ring_rejects_uncommitted_slot_inside_the_run(paths):
    journal = _ring_after_crash(paths, 6)
    journal.recs[2 * J.REC_WORDS + 7] = 0
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.read_ring(paths[0])


def test_read_ring_rejects_record_in_wrong_slot(paths):
    journal = _ring_after_crash(paths, 4)
    journal.recs[1 * J.REC_WORDS] = 3
    journal.recs[1 * J.REC_WORDS + 7] = 3 ^ J.COMMIT_XOR
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.read_ring(paths[0])


def test_read_ring_wrapped_run_returns_last_capacity_records(paths):
    journal = _ring_after_crash(paths, 0, capacity=4)
    for i in range(10):
        journal.ctl[J.J_RELEASED] = max(0, i - 3)
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    journal.close(drain=False)
    scan = J.read_ring(paths[0])
    assert scan.records[:, 0].tolist() == [7, 8, 9, 10]


def test_recover_rejects_ring_and_disk_disagreement(paths):
    journal = _open(paths, capacity=64)
    journal.start()
    for i in range(5):
        journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
    assert _wait(lambda: journal.released_seq == 6)
    journal.kill_drainer()
    journal.recs[2 * J.REC_WORDS + 4] = 99
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.recover(paths[0], paths[1])


def test_mlock_failure_refuses_under_refuse_policy(paths, monkeypatch):
    monkeypatch.setattr(J, "_mlock", lambda addr, length: 12)
    with pytest.raises(J.JournalMlockError):
        J.HotpathJournal(paths[0], paths[1], capacity=8, mlock_policy=J.MLOCK_REFUSE)
    assert not os.path.exists(paths[0])


def test_mlock_failure_warns_and_continues_under_warn_policy(paths, monkeypatch):
    monkeypatch.setattr(J, "_mlock", lambda addr, length: 12)
    with capture_logs() as logs:
        journal = J.HotpathJournal(paths[0], paths[1], capacity=8, mlock_policy=J.MLOCK_WARN)
    assert not journal.mlocked
    assert journal.append(J.OP_ADMIT, 1, 0, 1, 10_000, 1) == 1
    warning = [entry for entry in logs if entry["event"] == "hotpath_journal_mlock_failed"]
    assert warning and warning[0]["errno"] == 12 and "page fault" in warning[0]["risk"]
    journal.close()


def test_default_mlock_policy_refuses_in_live_and_warns_otherwise(monkeypatch):
    monkeypatch.delenv("HFT_JOURNAL_MLOCK", raising=False)
    monkeypatch.setenv("HFT_ORDER_MODE", "live")
    assert J.default_mlock_policy() == J.MLOCK_REFUSE
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")
    assert J.default_mlock_policy() == J.MLOCK_WARN
    monkeypatch.setenv("HFT_JOURNAL_MLOCK", J.MLOCK_REFUSE)
    assert J.default_mlock_policy() == J.MLOCK_REFUSE


def test_existing_ring_file_is_not_overwritten(paths):
    journal = _ring_after_crash(paths, 3)
    journal.close(drain=False)
    with pytest.raises(FileExistsError):
        _open(paths, capacity=16)
    assert J.read_ring(paths[0]).records.shape[0] == 3


def _load_interpreted():
    """Load journal with JIT disabled and plain-Python intrinsics, then restore the import."""
    name = "hft_platform.hotpath.journal"
    original = sys.modules.get(name)
    attribute = getattr(package, "journal", None)
    old_jit = numba.config.DISABLE_JIT
    try:
        numba.config.DISABLE_JIT = 1
        sys.modules.pop(name, None)
        module = importlib.import_module(name)
        module.load_acquire = lambda a, i: a[i]
        module.store_release = lambda a, i, value: a.__setitem__(i, value)
        module.fence_release = lambda: None
        module.rdtsc = lambda: 1
    finally:
        numba.config.DISABLE_JIT = old_jit
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original
        setattr(package, "journal", attribute)
    return module


def test_interpreted_append_matches_compiled_append_byte_for_byte():
    interpreted = _load_interpreted()
    assert interpreted.journal_append is not J.journal_append
    rng = random.Random(7)
    rows = np.array(
        [
            [rng.randint(1, 17), rng.randint(0, 99), rng.randint(0, 1 << 40), rng.randint(-9, 9), 10_000, i]
            for i in range(40)
        ],
        dtype=np.int64,
    )
    results = []
    for module in (J, interpreted):
        ctl = np.zeros(J.HEADER_WORDS, dtype=np.int64)
        recs = np.zeros(16 * J.REC_WORDS, dtype=np.int64)
        witness = np.zeros(1, dtype=np.int64)
        ctl[J.J_NEXT] = 1
        stopped = module.journal_append_rows(ctl, recs, 15, rows, 0, witness)
        ctl[J.J_RELEASED] = 8
        refused_again = module.journal_append(ctl, recs, 15, 1, 1, 0, 1, 1, 1)
        results.append((int(stopped), int(refused_again), int(witness[0]), ctl.copy(), recs.copy()))
    compiled, plain = results
    assert compiled[:3] == plain[:3] == (16, 0, 16)
    assert np.array_equal(compiled[3], plain[3])
    assert np.array_equal(compiled[4], plain[4])


def _lifecycle_rows() -> np.ndarray:
    buy = int(J.pack_scope(0, 0, J.SIDE_BUY))
    sell = int(J.pack_scope(0, 1, J.SIDE_SELL))
    seed0 = int(J.pack_scope(0, 0, 0))
    seed1 = int(J.pack_scope(0, 1, 0))
    rows = [
        (1, J.OP_EPOCH_START, 0, 1, 0, 0, 0),
        (2, J.OP_SEED_POSITION, 0, seed0, 2, 0, 1),
        (3, J.OP_SEED_POSITION, 0, seed1, 0, 0, 2),
        (4, J.OP_ADMIT, 101, buy, 3, 200_000_000, 3),
        (5, J.OP_MARK_SENT, 101, 0, 0, 0, 4),
        (6, J.OP_ADMIT, 102, sell, 2, 201_000_000, 5),
        (7, J.OP_REJECT_UNSENT, 102, 0, 0, 0, 6),
        (8, J.OP_ACK, 101, 0, J.NO_CUMULATIVE, 0, 7),
        (9, J.OP_ACK, 101, 0, 1, 0, 8),
        (10, J.OP_ACK, 101, 0, 1, 0, 9),
        (11, J.OP_CHECKPOINT, 0, 77, 10, 0, 10),
        (12, J.OP_ADMIT, 103, sell, 1, 201_000_000, 11),
        (13, J.OP_MARK_SENT, 103, 0, 0, 0, 12),
        (14, J.OP_TERMINAL, 101, 0, 2, 0, 13),
    ]
    out = np.zeros((len(rows), 8), dtype=np.int64)
    out[:, :7] = rows
    out[:, 7] = out[:, 0] ^ J.COMMIT_XOR
    return out


def test_ledger_replay_of_recovered_records_matches_direct_ledger_state():
    from hft_platform.risk.pending_exposure import MAX_QTY, PendingExposureLedger

    records = _lifecycle_rows()
    recovery = J.JournalRecovery(records, 14, 14, 0, 0, "disk", False, 0)
    replayed = J.replay_pending_ledger(recovery, account="A", strategies=("r47",), symbols=("TMFL6", "TXFL6"))
    direct = PendingExposureLedger()
    for symbol, qty in (("TMFL6", 2), ("TXFL6", 0)):
        direct.set_strategy_position("r47", symbol, qty)
        direct.set_position("A", "r47", symbol, qty)
    k1 = ("A", "r47", "TMFL6", "BUY", direct.admit(("A", "r47", "TMFL6", "BUY"), 3, MAX_QTY, MAX_QTY)["order_id"])
    direct.mark_sent(k1)
    k2 = ("A", "r47", "TXFL6", "SELL", direct.admit(("A", "r47", "TXFL6", "SELL"), 2, MAX_QTY, MAX_QTY)["order_id"])
    direct.reject_unsent(k2)
    direct.ack(k1, None, None, None)
    direct.ack(k1, None, 1, None)
    k3 = ("A", "r47", "TXFL6", "SELL", direct.admit(("A", "r47", "TXFL6", "SELL"), 1, MAX_QTY, MAX_QTY)["order_id"])
    direct.mark_sent(k3)
    direct.terminal(k1, 2)

    def view(ledger):
        return sorted((k, o.q, o.w, o.c, o.state) for k, o in ledger.orders.items()), [
            ledger.total_sums("r47", s, side) for s in ("TMFL6", "TXFL6") for side in ("BUY", "SELL")
        ]

    assert view(replayed) == view(direct)
    assert replayed.seq == direct.seq == 13
    assert view(replayed)[1] == [(0, 2), (0, 0), (0, 0), (1, 0)]


def test_ledger_records_rejects_ops_without_ledger_mapping():
    records = _lifecycle_rows()[:5].copy()
    records[4, 1] = J.OP_OBSERVE_DEAL
    with pytest.raises(J.JournalReplayError):
        J.ledger_records(records, account="A", strategies=("r47",), symbols=("TMFL6", "TXFL6"))


def test_ledger_records_rejects_op_for_unknown_order():
    records = _lifecycle_rows()[:5].copy()
    records[4, 2] = 999
    with pytest.raises(J.JournalReplayError):
        J.ledger_records(records, account="A", strategies=("r47",), symbols=("TMFL6", "TXFL6"))


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_sigkill_during_append_bursts_recovers_every_published_record(tmp_path):
    """Twenty forked writers killed at random points; the 10,000-trial run is scripts/roadmap/journal_crash_probe.py.

    The pytest process has threads, so fork() warns; the child only touches its own
    journal and compiled kernels, and a child that hangs before signalling ready
    is killed after 10 s and fails the test instead of hanging it.
    """
    rows = np.zeros((3000, 6), dtype=np.int64)
    rows[:, 0] = J.OP_ADMIT
    rows[:, 1] = np.arange(1, 3001)
    rows[:, 3] = 1
    rows[:, 5] = np.arange(3000)
    witness_map = mmap.mmap(-1, 4096, flags=mmap.MAP_SHARED)
    witness = np.frombuffer(witness_map, dtype=np.int64)
    rng = random.Random(11)
    checked = 0
    for trial in range(20):
        ring = str(tmp_path / f"r{trial}.ring")
        seg = str(tmp_path / f"s{trial}")
        witness[0] = 0
        ready_r, ready_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            code = 0
            try:
                journal = J.HotpathJournal(ring, seg, capacity=128, segment_records=100, mlock_policy="warn")
                journal.start()
                os.write(ready_w, b"r")
                i = 0
                while i < rows.shape[0]:
                    i = J.journal_append_rows(journal.ctl, journal.recs, journal.mask, rows, i, witness)
                time.sleep(30)
            except BaseException:
                code = 3
            os._exit(code)
        os.close(ready_w)
        readable, _, _ = select.select([ready_r], [], [], 10.0)
        if not readable:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        assert readable, "forked writer did not start within 10 s"
        assert os.read(ready_r, 1) == b"r"
        os.close(ready_r)
        time.sleep(rng.random() * 0.02)
        os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
        assert os.WIFSIGNALED(status)
        published = int(witness[0])
        recovered = J.recover(ring, seg)
        assert recovered.last_seq >= published
        assert recovered.gap == 0
        n = recovered.last_seq
        assert recovered.records[:, 0].tolist() == list(range(1, n + 1))
        assert np.array_equal(recovered.records[1:, 1:7], rows[: n - 1])
        checked += 1
    assert checked == 20


def test_constructor_rejects_invalid_capacity_and_policy(paths):
    with pytest.raises(ValueError):
        _open(paths, capacity=12)
    with pytest.raises(ValueError):
        _open(paths, capacity=8, mlock_policy="ignore")
    assert not os.path.exists(paths[0])


def test_read_ring_rejects_invalid_header(paths):
    journal = _ring_after_crash(paths, 2)
    journal.ctl[J.H_MAGIC] = 0
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.read_ring(paths[0])


def test_fold_state_tracks_cumulative_and_last_op_per_order():
    state = J.fold_state(_lifecycle_rows())
    by_id = {key[0]: value for key, value in state.items()}
    assert by_id[101][1:] == (3, 2, J.OP_TERMINAL)
    assert by_id[102][1:] == (2, 0, J.OP_REJECT_UNSENT)
    assert by_id[103][1:] == (1, 0, J.OP_MARK_SENT)


def test_read_ring_rejects_empty_slot_inside_the_run(paths):
    journal = _ring_after_crash(paths, 6)
    journal.recs[2 * J.REC_WORDS : 3 * J.REC_WORDS] = 0
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.read_ring(paths[0])


def test_read_ring_rejects_uncommitted_slot_away_from_next_sequence(paths):
    journal = _ring_after_crash(paths, 5)
    journal.recs[10 * J.REC_WORDS] = 11
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError):
        J.read_ring(paths[0])


@pytest.mark.parametrize("short", [True, False])
def test_segment_header_survives_partial_writes_or_refuses_no_progress(paths, monkeypatch, short):
    journal = _open(paths, capacity=8)
    write = os.write

    def first_write(fd, data):
        monkeypatch.setattr(os, "write", write)
        return write(fd, data[:3]) if short else 0

    try:
        journal.append(J.OP_ADMIT, 1, 0, 1, 10_000, 1)
        monkeypatch.setattr(os, "write", first_write)
        if short:
            assert journal._drain_once() == 1
            assert J.read_segments(journal.segment_dir, journal.epoch).records.shape[0] == 1
        else:
            with pytest.raises(OSError):
                journal._drain_once()
            assert journal.released_seq == 0
    finally:
        journal.close(drain=False)


def test_full_flag_clears_only_after_breaker_transition_is_published(paths, monkeypatch):
    metrics = _Metrics()
    monkeypatch.setattr(J, "get_metrics", lambda: metrics)
    journal = _open(paths, capacity=4)
    flag = np.zeros(1, dtype=np.int64)
    journal.attach_full_flag(flag, 0)
    observed = []
    breaker = metrics.breaker()
    publish = breaker.set

    def record(value):
        observed.append((value, journal.full, int(flag[0])))
        publish(value)

    monkeypatch.setattr(breaker, "set", record)
    try:
        for i in range(4):
            journal.append(J.OP_ADMIT, i + 1, 0, 1, 10_000, i)
        with pytest.raises(J.JournalFullError):
            journal.append(J.OP_ADMIT, 5, 0, 1, 10_000, 5)
        journal._drain_once()
        journal._update_full()
        assert observed == [(1, True, 1), (0, True, 1)]
        assert not journal.full and int(flag[0]) == 0
        assert journal.append(J.OP_ADMIT, 5, 0, 1, 10_000, 5) == 5
    finally:
        journal.close()
