"""The journal append kernels run as plain Python and agree with the compiled ones; refusal, drain and recovery paths."""

from __future__ import annotations

import os
import random
from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.hotpath import journal as J
from hft_platform.hotpath import ledger
from hft_platform.risk.ledger_journal import JournalCorruptError, JournalError
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(60, func_only=True)

OPS = (J.OP_ADMIT, J.OP_MARK_SENT, J.OP_ACK, J.OP_TERMINAL, J.OP_REJECT_UNSENT, J.OP_CHECKPOINT, J.OP_EPOCH_START)


@pytest.fixture(scope="module")
def plain(compiled_kernels):
    return load_interpreted("journal").journal


def ring_state(capacity, every=0):
    ctl = np.zeros(J.HEADER_WORDS, dtype=np.int64)
    ctl[J.J_NEXT] = 1
    ctl[J.J_CKPT_EVERY] = every
    return ctl, np.zeros(capacity * J.REC_WORDS, dtype=np.int64), capacity - 1


def same(left, right):
    for ours, theirs in zip(left, right, strict=True):
        np.testing.assert_array_equal(ours, theirs)


def test_random_appends_checkpoints_and_row_batches_agree_with_the_compiled_journal(plain):
    lg = ledger.new_ledger(1, 1, 8, 8, 8, 8)
    refused = checkpoints = 0
    for seed in range(8):
        rng = random.Random(seed)
        capacity = rng.choice((4, 8, 16))
        interpreted = ring_state(capacity, rng.choice((0, 1, 2, 3)))
        compiled = ring_state(capacity, int(interpreted[0][J.J_CKPT_EVERY]))
        for step in range(300):
            roll = rng.random()
            args = (rng.choice(OPS), rng.randrange(1, 9), rng.randrange(0, 1 << 40), rng.randrange(-3, 9), 10_000, step)
            if roll < 0.45:
                got = plain.journal_append_state(*interpreted, lg, *args)
                want = J.journal_append_state(*compiled, lg, *args)
            elif roll < 0.65:
                got = plain.journal_append(*interpreted, *args)
                want = J.journal_append(*compiled, *args)
            elif roll < 0.75:
                got = plain.journal_checkpoint(*interpreted, lg, step)
                want = J.journal_checkpoint(*compiled, lg, step)
            elif roll < 0.85:
                rows = np.array([[args[0], 1, 2, 3, 4, step], [J.OP_ACK, 2, 0, 1, 2, step]], dtype=np.int64)
                witnesses = (np.zeros(1, dtype=np.int64), np.zeros(1, dtype=np.int64))
                got = plain.journal_append_rows(*interpreted, rows, 0, witnesses[0])
                want = J.journal_append_rows(*compiled, rows, 0, witnesses[1])
                np.testing.assert_array_equal(witnesses[0], witnesses[1])
            else:
                for ctl in (interpreted[0], compiled[0]):
                    ctl[J.J_RELEASED] = ctl[J.J_NEXT] - 1
                    ctl[J.J_FULL] = 0
                got = want = 0
            assert got == want
            same(interpreted, compiled)
        refused += int(interpreted[0][J.J_REFUSED])
        checkpoints += int((interpreted[1].reshape(-1, J.REC_WORDS)[:, 1] == J.OP_CHECKPOINT).sum())
        assert plain.journal_full(interpreted[0]) == J.journal_full(compiled[0])
        assert plain.journal_state_seq(interpreted[0]) == J.journal_state_seq(compiled[0])
    assert refused > 20
    assert checkpoints > 10


def test_a_full_ring_refuses_every_append_until_the_drainer_clears_the_flag(plain):
    for module in (plain, J):
        ctl, recs, mask = ring_state(4)
        for index in range(4):
            assert module.journal_append(ctl, recs, mask, J.OP_ADMIT, index + 1, 0, 1, 10_000, index) == index + 1
        assert module.journal_append(ctl, recs, mask, J.OP_ADMIT, 9, 0, 1, 10_000, 9) == 0
        assert ctl[J.J_FULL] == 1
        assert ctl[J.J_REFUSED] == 1
        ctl[J.J_RELEASED] = 4
        assert module.journal_append(ctl, recs, mask, J.OP_ADMIT, 9, 0, 1, 10_000, 9) == 0
        assert ctl[J.J_REFUSED] == 2
        assert module.journal_full(ctl) == 1
        ctl[J.J_FULL] = 0
        assert module.journal_append(ctl, recs, mask, J.OP_ADMIT, 9, 0, 1, 10_000, 9) == 5
        assert recs[(5 - 1) % 4 * 8 + 7] == 5 ^ J.COMMIT_XOR


def test_state_sequence_skips_checkpoints_and_epoch_starts_and_a_checkpoint_follows_every_nth_transition(plain):
    lg = ledger.new_ledger(1, 1, 8, 8, 8, 8)
    for module in (plain, J):
        ctl, recs, mask = ring_state(16, every=2)
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_EPOCH_START, 0, 1, 0, 0, 1) == 1
        assert module.journal_state_seq(ctl) == 0
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_ADMIT, 1, 0, 2, 100, 2) == 2
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_MARK_SENT, 1, 0, 0, 0, 3) == 3
        assert module.journal_state_seq(ctl) == 2
        assert ctl[J.J_NEXT] == 5
        rows = recs.reshape(-1, J.REC_WORDS)
        assert rows[3, 1] == J.OP_CHECKPOINT
        assert rows[3, 4] == 2
        assert rows[3, 3] == ledger.ledger_checksum(lg)
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_CHECKPOINT, 0, 0, 0, 0, 4) == 5
        assert module.journal_state_seq(ctl) == 2
        assert module.pack_scope(1, 2, 3) == (1 << 32) | (2 << 16) | 1


def test_a_refused_checkpoint_is_skipped_and_the_transition_is_still_reported_appended(plain):
    lg = ledger.new_ledger(1, 1, 8, 8, 8, 8)
    for module in (plain, J):
        ctl, recs, mask = ring_state(4, every=1)
        for index in range(3):
            assert module.journal_append(ctl, recs, mask, J.OP_ADMIT, index + 1, 0, 1, 1, index) == index + 1
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_ADMIT, 9, 0, 1, 1, 9) == 4
        assert ctl[J.J_FULL] == 1
        assert ctl[J.J_NEXT] == 5
        assert module.journal_state_seq(ctl) == 4
        assert module.journal_checkpoint(ctl, recs, mask, lg, 10) == 0
        assert module.journal_append_state(ctl, recs, mask, lg, J.OP_ADMIT, 10, 0, 1, 1, 10) == 0


def test_the_append_benchmark_counts_the_records_it_managed_to_append_before_a_refusal(plain):
    for module in (plain, J):
        ctl, recs, mask = ring_state(4)
        ticks = np.full(6, -1, dtype=np.int64)
        assert module.journal_bench(ctl, recs, mask, 3, ticks) == 3
        assert (ticks[:3] > 0).all()
        assert ticks[3] == -1
        assert module.journal_bench(ctl, recs, mask, 6, ticks) == 1
        assert ctl[J.J_FULL] == 1


def test_a_row_batch_stops_at_the_first_refusal_and_reports_where(plain):
    for module in (plain, J):
        ctl, recs, mask = ring_state(4)
        rows = np.array([[J.OP_ADMIT, i, 0, 1, 1, i] for i in range(1, 7)], dtype=np.int64)
        witness = np.zeros(1, dtype=np.int64)
        assert module.journal_append_rows(ctl, recs, mask, rows, 1, witness) == 5
        assert witness[0] == 4
        assert module.journal_append_rows(ctl, recs, mask, rows, 6, witness) == 6


def test_locking_an_unmapped_page_reports_the_errno():
    assert J._libc_mlock(4096, 4096) != 0


def open_journal(tmp_path, **kwargs):
    kwargs.setdefault("mlock_policy", J.MLOCK_WARN)
    return J.HotpathJournal(str(tmp_path / "j.ring"), str(tmp_path / "seg"), **kwargs)


def test_a_journal_needs_a_positive_epoch_segment_size_and_batch(tmp_path):
    with pytest.raises(ValueError, match="epoch must be positive"):
        J.shm_paths("hotpath", tmp_path, epoch=0)
    for kwargs in ({"epoch": 0}, {"segment_records": 0}, {"batch_max": 0}):
        with pytest.raises(ValueError, match="must be positive"):
            open_journal(tmp_path, **kwargs)
    assert not (tmp_path / "j.ring").exists()


def test_a_ring_that_cannot_be_sized_is_removed_and_the_error_propagates(tmp_path, monkeypatch):
    def refuse(fd, size):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "ftruncate", refuse)
    with pytest.raises(OSError, match="No space"):
        open_journal(tmp_path)
    assert not (tmp_path / "j.ring").exists()


def test_a_ledger_transition_or_checkpoint_into_a_full_ring_is_refused_and_published_as_full(tmp_path):
    journal = open_journal(tmp_path, capacity=4, checkpoint_every=0)
    lg = ledger.new_ledger(1, 1, 8, 8, 8, 8)
    flag = np.zeros(2, dtype=np.int64)
    journal.attach_full_flag(flag, 1)
    assert flag[1] == 0
    for index in range(4):
        journal.append_state(lg, J.OP_ADMIT, index + 1, 0, 1, 100, index)
    assert journal.state_seq == 4
    with pytest.raises(J.JournalFullError):
        journal.append_state(lg, J.OP_ADMIT, 9, 0, 1, 100, 9)
    assert flag[1] == 1
    flag[1] = 0
    with pytest.raises(J.JournalFullError):
        journal.checkpoint(lg, 10)
    assert flag[1] == 1
    assert journal.full
    assert journal.refused == 2
    assert journal.last_seq == 4
    journal.close(drain=False)


def test_a_journal_starts_once_and_a_drainer_that_will_not_stop_is_reported(tmp_path):
    journal = open_journal(tmp_path, capacity=8, fsync=False)
    journal.kill_drainer()
    journal._stop.clear()
    journal.start()
    with pytest.raises(JournalError, match="already started"):
        journal.start()
    real_thread = journal._thread
    journal._thread = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: True)
    assert journal.close(0.01) is False
    journal._thread = real_thread
    assert journal.close() is True
    assert journal.close(drain=False) is True


def test_sync_statistics_are_empty_until_a_batch_is_drained_and_then_describe_it(tmp_path):
    journal = open_journal(tmp_path, capacity=8)
    assert journal.sync_stats() == {"batches": 0}
    journal.append(J.OP_ADMIT, 1, 0, 1, 1, 1)
    assert journal._drain_once() == 1
    stats = journal.sync_stats()
    assert stats["batches"] == 1.0
    assert stats["mean_records_per_batch"] == 1.0
    assert stats["max_us"] >= stats["p50_us"] >= 0
    journal.close(drain=False)


def test_a_journal_without_fsync_never_syncs_and_a_batch_is_capped_at_its_limit(tmp_path, monkeypatch):
    def forbidden(fd):
        raise AssertionError("fdatasync called on a no-fsync journal")

    monkeypatch.setattr(J, "_fdatasync", forbidden)
    journal = open_journal(tmp_path, capacity=8, fsync=False, batch_max=2)
    for index in range(5):
        journal.append(J.OP_ADMIT, index + 1, 0, 1, 1, index)
    assert [journal._drain_once() for _ in range(4)] == [2, 2, 1, 0]
    assert journal.released_seq == 5
    journal.close(drain=False)
    scan = J.read_segments(tmp_path / "seg", 1)
    assert scan.records[:, 0].tolist() == [1, 2, 3, 4, 5]


def test_a_drain_that_crosses_the_end_of_the_ring_writes_one_contiguous_run(tmp_path):
    journal = open_journal(tmp_path, capacity=4, fsync=False)
    for index in range(3):
        journal.append(J.OP_ADMIT, index + 1, 0, 1, 1, index)
    assert journal._drain_once() == 3
    for index in range(3, 6):
        journal.append(J.OP_ADMIT, index + 1, 0, 1, 1, index)
    assert journal._drain_once() == 3
    journal.close(drain=False)
    scan = J.read_segments(tmp_path / "seg", 1)
    assert scan.records[:, 0].tolist() == [1, 2, 3, 4, 5, 6]
    assert scan.records[:, 2].tolist() == [1, 2, 3, 4, 5, 6]


def poke(path, word, value):
    with open(path, "r+b") as handle:
        handle.seek(word * 8)
        handle.write(np.array([value], dtype="<i8").tobytes())


def test_a_ring_header_with_a_bad_capacity_or_an_empty_ring_is_classified(tmp_path):
    journal = open_journal(tmp_path, capacity=4)
    journal.close(drain=False)
    ring = str(tmp_path / "j.ring")
    empty = J.read_ring(ring)
    assert empty.records.shape == (0, J.REC_WORDS)
    assert not empty.torn_slot
    poke(ring, J.H_CAPACITY, 3)
    with pytest.raises(JournalCorruptError, match="capacity invalid"):
        J.read_ring(ring)
    poke(ring, J.H_CAPACITY, 4)
    poke(ring, J.HEADER_WORDS + 0, 1)
    torn = J.read_ring(ring)
    assert torn.records.shape[0] == 0
    assert torn.torn_slot
    poke(ring, J.HEADER_WORDS, 0)
    poke(ring, J.HEADER_WORDS + 2 * J.REC_WORDS, 3)
    with pytest.raises(JournalCorruptError, match="no committed record"):
        J.read_ring(ring)
    poke(ring, J.HEADER_WORDS, 1)
    with pytest.raises(JournalCorruptError, match="no committed record"):
        J.read_ring(ring)


def segment_bytes(epoch, first_seq, count=0, extra=b""):
    rows = np.zeros((count, J.REC_WORDS), dtype="<i8")
    for index in range(count):
        seq = first_seq + index
        rows[index] = [seq, J.OP_ADMIT, seq, 0, 1, 1, 0, seq ^ J.COMMIT_XOR]
    return J._segment_header(epoch, first_seq) + rows.tobytes() + extra


def test_segment_scans_name_a_missing_directory_a_headerless_a_forged_and_a_ragged_segment(tmp_path):
    missing = J.read_segments(tmp_path / "nowhere", 1)
    assert missing.records.shape == (0, J.REC_WORDS)
    assert missing.segments == 0
    seg = tmp_path / "seg"
    seg.mkdir()
    first = seg / J._segment_name(1, 1)
    second = seg / J._segment_name(1, 3)
    first.write_bytes(b"\0" * 8)
    second.write_bytes(segment_bytes(1, 3, 1))
    with pytest.raises(JournalCorruptError, match="has no header"):
        J.read_segments(seg, 1)
    second.unlink()
    assert J.read_segments(seg, 1).torn_tail
    first.write_bytes(b"\0" * J.REC_BYTES)
    with pytest.raises(JournalCorruptError, match="header invalid"):
        J.read_segments(seg, 1)
    first.write_bytes(segment_bytes(1, 1, 2, extra=b"x" * 10))
    second.write_bytes(segment_bytes(1, 3, 1))
    with pytest.raises(JournalCorruptError, match="partial record before the last segment"):
        J.read_segments(seg, 1)
    second.unlink()
    last = J.read_segments(seg, 1)
    assert last.torn_tail
    assert last.records[:, 0].tolist() == [1, 2]


def test_recovery_refuses_a_ring_of_another_epoch_or_no_epoch_at_all_and_keeps_a_torn_empty_ring(tmp_path):
    journal = open_journal(tmp_path, capacity=4, epoch=3)
    ring = str(tmp_path / "j.ring")
    journal.close(drain=False)
    with pytest.raises(JournalCorruptError, match="ring epoch 3 differs from 4"):
        J.recover(ring, tmp_path / "seg", epoch=4)
    with pytest.raises(JournalError, match="epoch is required"):
        J.recover(None, tmp_path / "seg")
    clean = J.recover(ring, tmp_path / "seg")
    assert (clean.last_seq, clean.torn_tail, clean.gap, clean.source) == (0, False, 0, "disk")
    poke(ring, J.HEADER_WORDS, 1)
    torn = J.recover(ring, tmp_path / "seg")
    assert torn.torn_tail
    assert torn.last_seq == 0


def test_recovery_reports_the_gap_when_the_ring_starts_beyond_what_reached_the_disk(tmp_path):
    journal = open_journal(tmp_path, capacity=4)
    for index in range(4):
        journal.append(J.OP_ADMIT, index + 1, 0, 1, 1, index)
    journal.ctl[J.J_RELEASED] = 4
    for index in range(4, 8):
        journal.append(J.OP_ADMIT, index + 1, 0, 1, 1, index)
    journal.close(drain=False)
    recovery = J.recover(str(tmp_path / "j.ring"), tmp_path / "seg")
    assert recovery.last_seq == 0
    assert recovery.ring_first_seq == 5
    assert recovery.ring_last_seq == 8
    assert recovery.gap == 8
    assert recovery.source == "disk"
    assert J.recover(str(tmp_path / "j.ring"), tmp_path / "seg", expected_last_seq=12).gap == 12


def commit(seq, op, oid, packed=0, qty=1, price=0):
    return [seq, op, oid, packed, qty, price, 0, seq ^ J.COMMIT_XOR]


def replay(rows, strategies=("S",), symbols=("TMFL6",)):
    seed = commit(1, J.OP_SEED_POSITION, 0, J.pack_scope(0, 0, 0), 0)
    renumbered = [seed] + [[row[0] + 1, *row[1:7], (row[0] + 1) ^ J.COMMIT_XOR] for row in rows]
    return J.ledger_records(np.array(renumbered, dtype=np.int64), account="A", strategies=strategies, symbols=symbols)


def test_replay_refuses_an_unknown_scope_a_repeated_admit_and_a_record_the_ledger_rejects():
    with pytest.raises(J.JournalReplayError, match="unknown strategy or symbol index"):
        replay([commit(1, J.OP_ADMIT, 1, J.pack_scope(5, 0, 0), 1)])
    with pytest.raises(J.JournalReplayError, match="unknown strategy or symbol index"):
        replay([commit(1, J.OP_ADMIT, 1, J.pack_scope(0, 5, 0), 1)])
    twice = [commit(1, J.OP_ADMIT, 1, J.pack_scope(0, 0, 0), 1), commit(2, J.OP_ADMIT, 1, J.pack_scope(0, 0, 0), 1)]
    with pytest.raises(J.JournalReplayError, match="admitted twice"):
        replay(twice)
    over = [commit(1, J.OP_ADMIT, 1, J.pack_scope(0, 0, 0), 1), commit(2, J.OP_TERMINAL, 1, 0, 9)]
    with pytest.raises(J.JournalReplayError, match="rejected by the ledger at seq 3"):
        replay(over)
    records = replay(twice[:1])
    assert [record["op"] for record in records] == ["set_strategy_position", "set_position", "admit"]
