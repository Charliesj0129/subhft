"""P5 wiring of the hot-path journal: /dev/shm ring, kernel CHECKPOINT, mirror bound, J_FULL refusal, boot seed."""

from __future__ import annotations

import os
import threading
import time
import uuid

import numpy as np
import pytest
from structlog.testing import capture_logs

from hft_platform.hotpath import journal as J
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import ledger as Lg
from hft_platform.hotpath import risk as R
from hft_platform.hotpath.journal_boot import audit_previous_epoch, seed_from_broker_snapshot
from hft_platform.hotpath.kernel import emit_intents
from hft_platform.hotpath.lob import new_books
from hft_platform.hotpath.r47 import CF_WIDTH, IB_KIND, IB_PRICE, IB_QTY, IB_SIDE, IBK_CANCEL, IBK_NEW, new_state
from hft_platform.hotpath.ring import HEAD, SpscRing
from hft_platform.risk import ledger_mirror as M
from hft_platform.risk.ledger_checksum import state_checksum
from hft_platform.risk.ledger_journal import JournalError
from hft_platform.risk.ledger_mirror import REASON_DIVERGENCE, LedgerMirror, MirrorConfig, RingJournalSource

pytestmark = pytest.mark.timeout(60, func_only=True)

WALL = 1_800_000_000_000_000_000
MONO = 1_000_000_000_000
PRICE = 200_000_000
BIG = 10**12
SYMBOLS = ("TMFA", "TMFB")
LIMIT = 10**6


@pytest.fixture(scope="module", autouse=True)
def warm_wiring_kernels(compiled_kernels):
    """Compile the journal and ledger kernels used here once, outside the per-test timeout."""
    ctl = np.zeros(J.HEADER_WORDS, dtype=np.int64)
    recs = np.zeros(4 * J.REC_WORDS, dtype=np.int64)
    ctl[J.J_NEXT] = 1
    lg = Lg.new_ledger(1, 1, 4, 4, 4, 4)
    J.journal_append_state(ctl, recs, 3, lg, J.OP_SEED_POSITION, 0, 0, 0, 0, 0)
    J.journal_checkpoint(ctl, recs, 3, lg, 0)
    assert Lg.ledger_checksum(lg) == state_checksum({}, {})


def _open(tmp_path, **kwargs) -> J.HotpathJournal:
    kwargs.setdefault("mlock_policy", J.MLOCK_WARN)
    kwargs.setdefault("fsync", False)
    tmp_path.mkdir(parents=True, exist_ok=True)
    return J.HotpathJournal(str(tmp_path / "j.ring"), str(tmp_path / "seg"), **kwargs)


def _wait(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def _records(journal: J.HotpathJournal) -> np.ndarray:
    return journal._rows[: journal.last_seq].copy()


def _arena() -> np.ndarray:
    return Lg.new_ledger(1, len(SYMBOLS), 64, 64, 64, 64)


def _config() -> MirrorConfig:
    return MirrorConfig("acct", ("r47",), SYMBOLS, LIMIT, LIMIT)


def _mirror(journal: J.HotpathJournal, halts: list) -> LedgerMirror:
    return LedgerMirror(RingJournalSource(journal.recs), _config(), halts.append, metrics=lambda: None)


def _lifecycle(journal: J.HotpathJournal, lg: np.ndarray, orders: int) -> None:
    for i in range(orders):
        sy, side = i & 1, (i >> 1) & 1
        packed = int(J.pack_scope(0, sy, side))
        assert Lg.ledger_admit(lg, 0, sy, side, 1, LIMIT, LIMIT, 0) == Lg.L_OK
        oid = int(lg[Lg.H_LAST_ID])
        journal.append_state(lg, J.OP_ADMIT, oid, packed, 1, PRICE, 2)
        assert Lg.ledger_mark_sent(lg, 0, sy, side, oid) == Lg.L_OK
        journal.append_state(lg, J.OP_MARK_SENT, oid, packed, 0, 0, 3)
        if i % 3 == 0:
            continue
        assert Lg.ledger_terminal(lg, 0, sy, side, oid, 1, 0) in (Lg.L_OK, Lg.L_NOOP)
        journal.append_state(lg, J.OP_TERMINAL, oid, packed, 0, 0, 4)


class _Rig:
    """emit_intents over real arrays, one symbol, permissive risk control."""

    def __init__(self) -> None:
        self.ctl, self.rk = R.new_control(1)
        self.ctl[R.K_TRADING_ENABLED] = 1
        self.ctl[R.K_MAX_LOTS] = 10**9
        self.ctl[R.K_DL_OPEN_OK] = 1
        self.ctl[R.K_DL_VALID_UNTIL] = 2**62
        self.ctl[R.K_DL_BOUNDARY] = 2**62
        self.ctl[R.K_PUBLISH_MONO] = MONO
        self.ctl[R.K_PUBLISH_MAX_AGE] = 2**62
        R.rk_write_row(self.rk, 0, BIG, BIG, BIG, 1, 2**62, 2**62)
        self.books, _ = new_books(1)
        state = new_state(1)
        self.st, self.g, self.ib = state["st"], state["g"], state["ib"]
        self.cf = np.zeros(CF_WIDTH, dtype=np.int64)
        self.cmds = SpscRing(16, L.CMD_WIDTH)

    def emit(self, kind: int, side: int = L.SIDE_BUY, price: int = 1_000, qty: int = 1) -> np.ndarray:
        self.ib[0, IB_KIND], self.ib[0, IB_SIDE], self.ib[0, IB_PRICE], self.ib[0, IB_QTY] = kind, side, price, qty
        before = int(self.cmds.cursors[HEAD])
        emit_intents(
            1,
            self.ib,
            self.books,
            self.st,
            self.g,
            self.cf,
            self.ctl,
            self.rk,
            self.cmds.slots,
            self.cmds.cursors,
            self.cmds.mask,
            0,
            WALL,
            MONO,
            0,
        )
        assert int(self.cmds.cursors[HEAD]) == before + 1
        self.cmds.cursors[1] = self.cmds.cursors[HEAD]
        return self.cmds.slots[before & self.cmds.mask].copy()


def test_ring_space_check_refuses_missing_directory_with_clear_error(tmp_path):
    missing = tmp_path / "no-shm"
    with pytest.raises(J.JournalRingSpaceError, match="is missing; mount a tmpfs"):
        J.HotpathJournal(str(missing / "j.ring"), str(tmp_path / "seg"), mlock_policy=J.MLOCK_WARN)
    assert not missing.exists()


def test_ring_space_check_refuses_too_small_directory_before_creating_ring(tmp_path, monkeypatch):
    real = os.statvfs(str(tmp_path))

    class _Small:
        f_bavail = 1
        f_frsize = real.f_frsize

    monkeypatch.setattr(J.os, "statvfs", lambda path: _Small())
    with pytest.raises(J.JournalRingSpaceError, match=r"bytes free and the ring needs \d+"):
        _open(tmp_path, capacity=1024)
    assert not (tmp_path / "j.ring").exists()


def test_shm_paths_put_ring_on_shm_and_segments_under_wal(tmp_path):
    ring, segments = J.shm_paths("r47", tmp_path / "wal", epoch=3)
    assert ring == os.path.join(J.DEFAULT_SHM_DIR, "hft-hotpath-journal-r47-e000003.ring")
    assert segments == os.path.join(str(tmp_path / "wal"), J.SEGMENT_SUBDIR, "r47")
    with pytest.raises(ValueError, match="plain file name"):
        J.shm_paths("../x", tmp_path, epoch=1)


@pytest.mark.skipif(not os.path.isdir(J.DEFAULT_SHM_DIR), reason="no /dev/shm on this host")
def test_in_shm_journal_group_commits_to_wal_segments_with_fdatasync(tmp_path, monkeypatch):
    synced: list[int] = []
    monkeypatch.setattr(J, "_fdatasync", lambda fd: synced.append(fd))
    name = f"test-{uuid.uuid4().hex[:12]}"
    journal = J.HotpathJournal.in_shm(name, tmp_path / "wal", capacity=64, mlock_policy=J.MLOCK_WARN)
    closed = False
    try:
        assert journal.ring_path.startswith(J.DEFAULT_SHM_DIR + os.sep)
        journal.start()
        for i in range(20):
            journal.append(J.OP_ADMIT, i + 1, 0, 1, PRICE, i)
        assert _wait(lambda: journal.released_seq == 21)
        closed = journal.close()
        assert closed
        scan = J.read_segments(journal.segment_dir, 1)
        assert scan.records.shape[0] == 21
        assert synced, "the drainer never called fdatasync"
        assert journal.sync_stats()["mean_records_per_batch"] >= 1
    finally:
        if not closed:
            journal.close()
        if os.path.exists(journal.ring_path):
            os.unlink(journal.ring_path)


def test_append_state_emits_checkpoint_every_n_transitions(tmp_path):
    journal = _open(tmp_path, checkpoint_every=2)
    lg = _arena()
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    for sy in range(2):
        assert Lg.ledger_set_strategy_position(lg, 0, sy, 2 - 3 * sy) == Lg.L_OK
        assert Lg.ledger_set_position(lg, 0, sy, 2 - 3 * sy) == Lg.L_OK
        journal.append_state(lg, J.OP_SEED_POSITION, 0, int(J.pack_scope(0, sy, 0)), 2 - 3 * sy, 0, 1)
    _lifecycle(journal, lg, 1)
    rows = _records(journal)
    checkpoints = rows[rows[:, 1] == J.OP_CHECKPOINT]
    assert checkpoints[:, 4].tolist() == [2, 4]
    assert rows[:, 1].tolist().index(J.OP_CHECKPOINT) == 3
    assert int(checkpoints[-1, 3]) == int(Lg.ledger_checksum(lg))
    assert int(checkpoints[0, 3]) != int(checkpoints[-1, 3])
    assert journal.state_seq == 4
    journal.close(drain=False)


def test_checkpoint_every_zero_emits_no_checkpoint(tmp_path):
    journal = _open(tmp_path, checkpoint_every=0)
    lg = _arena()
    for _ in range(5):
        journal.append_state(lg, J.OP_FREEZE, 0, 0, 0, 0, 0)
    assert J.OP_CHECKPOINT not in _records(journal)[:, 1].tolist()
    with pytest.raises(ValueError, match="checkpoint_every"):
        _open(tmp_path / "x", checkpoint_every=-1)
    journal.close(drain=False)


def test_ledger_checksum_matches_python_state_checksum_for_signed_positions():
    lg = _arena()
    for sy, qty in enumerate((-7, 3)):
        Lg.ledger_set_strategy_position(lg, 0, sy, qty)
        Lg.ledger_set_position(lg, 0, sy, qty)
    assert Lg.ledger_admit(lg, 0, 1, Lg.SIDE_SELL, 4, LIMIT, LIMIT, 0) == Lg.L_OK
    state = Lg.export_state(lg)
    assert int(Lg.ledger_checksum(lg)) == state_checksum(state["positions"], state["buckets"])
    lg[int(Lg._pos(lg, 0, 0)) + Lg.P_ACC] += 1
    assert int(Lg.ledger_checksum(lg)) != state_checksum(state["positions"], state["buckets"])


def test_mirror_verifies_kernel_checkpoints_over_order_lifecycle(tmp_path):
    journal = _open(tmp_path, checkpoint_every=5, capacity=1024)
    lg = _arena()
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    seed_from_broker_snapshot(journal, lg, {"TMFA": 1}, SYMBOLS, ts_ns=1)
    _lifecycle(journal, lg, 40)
    halts: list = []
    mirror = _mirror(journal, halts)
    while mirror.drain(64):
        pass
    assert halts == [] and not mirror.halted
    assert mirror.applied_seq == journal.last_seq
    assert mirror.checkpoints_verified == int(journal.state_seq // 5) + 1
    journal.close(drain=False)


def test_kernel_checkpoint_divergence_calls_supplied_callback_once(tmp_path):
    journal = _open(tmp_path, checkpoint_every=4, capacity=1024)
    lg = _arena()
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    seed_from_broker_snapshot(journal, lg, {}, SYMBOLS, ts_ns=1)
    lg[int(Lg._pos(lg, 0, 1)) + Lg.P_ACC] = 9
    _lifecycle(journal, lg, 3)
    halts: list = []
    mirror = _mirror(journal, halts)
    for _ in range(10):
        mirror.drain(64)
    assert [h.reason for h in halts] == [REASON_DIVERGENCE]
    assert "checksum writer=" in halts[0].detail
    assert mirror.checkpoints_verified == 1
    journal.close(drain=False)


def test_drain_budget_stops_after_budget_elapsed(tmp_path, monkeypatch):
    journal = _open(tmp_path, checkpoint_every=0, capacity=256)
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    for _ in range(50):
        journal.append(J.OP_FREEZE, 0, 0, 0, 0, 0)
    ticks = iter(range(0, 10**12, 400_000))
    monkeypatch.setattr(M.time, "perf_counter_ns", lambda: next(ticks))
    mirror = _mirror(journal, [])
    assert mirror.drain(1000, budget_ns=1_000_000) == 3
    assert mirror.applied_seq == 3
    with pytest.raises(ValueError, match="budget_ns"):
        mirror.drain(10, budget_ns=0)
    journal.close(drain=False)


def test_drain_tick_applies_at_most_the_timer_bound(tmp_path):
    journal = _open(tmp_path, checkpoint_every=0, capacity=256)
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    for _ in range(100):
        journal.append(J.OP_FREEZE, 0, 0, 0, 0, 0)
    mirror = _mirror(journal, [])
    applied = mirror.drain_tick()
    assert 1 <= applied <= M.TIMER_MAX_RECORDS
    assert mirror.applied_seq == applied
    journal.close(drain=False)


def test_kernel_rejects_new_with_journal_full_while_flag_is_set():
    rig = _Rig()
    rig.ctl[R.K_JOURNAL_FULL] = 1
    row = rig.emit(IBK_NEW)
    assert (int(row[L.CMD_KIND]), int(row[L.CMD_REASON])) == (L.OP_REJECT, R.R_JOURNAL_FULL)
    assert R.REASON_TEXT[R.R_JOURNAL_FULL] == "HOTPATH_JOURNAL_FULL"
    assert int(rig.emit(IBK_CANCEL)[L.CMD_KIND]) == L.OP_CANCEL_SIDE
    rig.ctl[R.K_JOURNAL_FULL] = 0
    assert int(rig.emit(IBK_NEW)[L.CMD_KIND]) == L.OP_NEW


def test_drainer_stall_reports_full_and_kernel_refuses_new_until_drained(tmp_path, monkeypatch):
    gate = threading.Event()

    def stalled_sync(fd: int) -> None:
        gate.wait(20)

    monkeypatch.setattr(J, "_fdatasync", stalled_sync)
    journal = _open(tmp_path, capacity=8, fsync=True)
    rig = _Rig()
    journal.attach_full_flag(rig.ctl, R.K_JOURNAL_FULL)
    assert rig.ctl[R.K_JOURNAL_FULL] == 0
    journal.start()
    try:
        with pytest.raises(J.JournalFullError):
            for i in range(64):
                journal.append(J.OP_ADMIT, i + 1, 0, 1, PRICE, i)
        assert journal.full
        assert rig.ctl[R.K_JOURNAL_FULL] == 1
        row = rig.emit(IBK_NEW)
        assert (int(row[L.CMD_KIND]), int(row[L.CMD_REASON])) == (L.OP_REJECT, R.R_JOURNAL_FULL)
        gate.set()
        assert _wait(lambda: rig.ctl[R.K_JOURNAL_FULL] == 0)
        assert not journal.full
        assert int(rig.emit(IBK_NEW)[L.CMD_KIND]) == L.OP_NEW
    finally:
        gate.set()
        journal.close()


def test_drainer_failure_publishes_full_flag(tmp_path, monkeypatch):
    def failing_sync(fd: int) -> None:
        raise OSError(5, "EIO")

    monkeypatch.setattr(J, "_fdatasync", failing_sync)
    journal = _open(tmp_path, fsync=True)
    flag = np.zeros(4, dtype=np.int64)
    journal.attach_full_flag(flag, 2)
    journal.start()
    try:
        assert _wait(lambda: journal.drainer_error is not None)
        assert flag.tolist() == [0, 0, 1, 0]
    finally:
        journal.close()


def test_attach_full_flag_rejects_wrong_array(tmp_path):
    journal = _open(tmp_path)
    with pytest.raises(ValueError, match="full flag"):
        journal.attach_full_flag(np.zeros(4, dtype=np.int32), 0)
    with pytest.raises(ValueError, match="full flag"):
        journal.attach_full_flag(np.zeros(4, dtype=np.int64), 4)
    journal.close(drain=False)


def test_seed_from_broker_snapshot_seeds_every_symbol_then_checkpoints(tmp_path):
    journal = _open(tmp_path, checkpoint_every=0)
    lg = _arena()
    journal.append(J.OP_EPOCH_START, 0, 1, 0, 0, 0)
    with capture_logs() as logs:
        report = seed_from_broker_snapshot(journal, lg, {"TMFA": np.int64(-2), "TXF": 1}, SYMBOLS, ts_ns=7)
    assert report.seeded == ((0, 0, -2), (0, 1, 0))
    assert report.untracked == ("TXF",)
    state = Lg.export_state(lg)
    assert state["positions"] == {(0, 0): -2, (0, 1): 0}
    assert state["strategy_positions"] == {(0, 0): -2, (0, 1): 0}
    rows = _records(journal)
    assert rows[1:, 1].tolist() == [J.OP_SEED_POSITION, J.OP_SEED_POSITION, J.OP_CHECKPOINT]
    assert report.checkpoint_seq == 4 and int(rows[3, 4]) == 2
    assert any(e["event"] == "hotpath_boot_untracked_positions" for e in logs)
    halts: list = []
    mirror = _mirror(journal, halts)
    mirror.drain(16)
    assert halts == [] and mirror.checkpoints_verified == 1
    journal.close(drain=False)


@pytest.mark.parametrize(
    ("snapshot", "symbols", "error", "match"),
    [
        ({"TMFA": True}, SYMBOLS, ValueError, "must be an integer"),
        ({"TMFA": 1.0}, SYMBOLS, ValueError, "must be an integer"),
        ({"TMFA": 1}, ("TMFA",), ValueError, "kernel symbol table"),
        ({"TMFA": 1}, ("TMFA", "TMFA"), ValueError, "kernel symbol table"),
    ],
)
def test_seed_from_broker_snapshot_rejects_bad_input_before_seeding(tmp_path, snapshot, symbols, error, match):
    journal = _open(tmp_path)
    lg = _arena()
    with pytest.raises(error, match=match):
        seed_from_broker_snapshot(journal, lg, snapshot, symbols, ts_ns=1)
    assert journal.state_seq == 0
    assert Lg.export_state(lg)["positions"] == {}
    journal.close(drain=False)


def test_seed_from_broker_snapshot_refuses_journal_with_transitions(tmp_path):
    journal = _open(tmp_path)
    lg = _arena()
    journal.append(J.OP_FREEZE, 0, 0, 0, 0, 0)
    with pytest.raises(JournalError, match="seed only a fresh epoch"):
        seed_from_broker_snapshot(journal, lg, {}, SYMBOLS, ts_ns=1)
    journal.close(drain=False)


def test_seed_from_broker_snapshot_refuses_already_seeded_arena(tmp_path):
    lg = _arena()
    Lg.ledger_set_strategy_position(lg, 0, 0, 1)
    journal = _open(tmp_path)
    with pytest.raises(JournalError, match="refused the seed of symbol index 0"):
        seed_from_broker_snapshot(journal, lg, {}, SYMBOLS, ts_ns=1)
    journal.close(drain=False)


def test_audit_previous_epoch_reports_gap_and_seed_still_proceeds(tmp_path):
    old = _open(tmp_path / "old", fsync=True)
    old.start()
    for i in range(5):
        old.append(J.OP_ADMIT, i + 1, 0, 1, PRICE, i)
    assert _wait(lambda: old.released_seq == 6)
    old.close()
    os.unlink(old.ring_path)
    with capture_logs() as logs:
        audit = audit_previous_epoch(None, old.segment_dir, epoch=1, expected_last_seq=9)
    assert (audit.last_seq, audit.gap, audit.clean, audit.error) == (6, 3, False, None)
    assert any(e["event"] == "hotpath_journal_gap_audited" for e in logs)
    journal = _open(tmp_path / "new")
    report = seed_from_broker_snapshot(journal, _arena(), {"TMFB": 1}, SYMBOLS, ts_ns=1, audit=audit)
    assert report.audit is audit and report.seeded[1] == (0, 1, 1)
    journal.close(drain=False)


def test_audit_previous_epoch_returns_error_for_corrupt_journal_without_raising(tmp_path):
    ring = tmp_path / "bad.ring"
    ring.write_bytes(b"\x00" * (J.HEADER_WORDS * 8))
    with capture_logs() as logs:
        audit = audit_previous_epoch(str(ring), str(tmp_path / "seg"))
    assert audit.error is not None and "ring header invalid" in audit.error
    assert not audit.clean
    assert any(e["event"] == "hotpath_journal_audit_unreadable" for e in logs)


def test_audit_previous_epoch_is_clean_for_complete_journal(tmp_path):
    old = _open(tmp_path, fsync=True)
    old.start()
    old.append(J.OP_ADMIT, 1, 0, 1, PRICE, 0)
    assert _wait(lambda: old.released_seq == 2)
    old.close()
    audit = audit_previous_epoch(old.ring_path, old.segment_dir)
    assert audit.clean and audit.last_seq == 2 and audit.source == "ring+disk"
