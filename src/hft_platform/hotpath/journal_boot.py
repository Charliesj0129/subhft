"""Boot seeding of a fresh journal epoch from the broker position snapshot.

At boot the broker position snapshot is the truth. seed_from_broker_snapshot
applies it to a fresh kernel ledger arena (ledger_set_strategy_position, then
ledger_set_position, for every symbol of the kernel's symbol table, zero when
the snapshot holds no position) and journals one SEED_POSITION per symbol, then
a CHECKPOINT, so the ledger mirror verifies the seed before any admission.

The previous epoch's journal is only audited (audit_previous_epoch): recover()
runs on it and a gap, a torn tail or a corrupt journal is logged and returned.
Nothing from it is replayed into the new ledger and none of it refuses boot:
the snapshot already carries every fill a lost record could describe.
Working orders of the previous epoch are not in a position snapshot; closing
them is broker open-order reconciliation, not this module.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from numbers import Integral

import numpy as np
import structlog

from hft_platform.hotpath.journal import OP_SEED_POSITION, SIDE_BUY, HotpathJournal, pack_scope, recover
from hft_platform.hotpath.ledger import (
    FAULT_TEXT,
    H_NS,
    H_NY,
    INT64_MIN,
    L_OK,
    ledger_set_position,
    ledger_set_strategy_position,
)
from hft_platform.risk.ledger_journal import JournalError

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class JournalAudit:
    """What recover() found in the previous epoch; error is set when it could not be read."""

    epoch: int | None
    last_seq: int
    gap: int | None
    torn_tail: bool
    source: str
    error: str | None = None

    @property
    def clean(self) -> bool:
        return self.error is None and self.gap == 0 and not self.torn_tail


@dataclass(frozen=True, slots=True)
class SeedReport:
    """seeded: (strategy_idx, symbol_idx, qty) in journal order; untracked: snapshot symbols outside the table."""

    seeded: tuple[tuple[int, int, int], ...]
    untracked: tuple[str, ...]
    checkpoint_seq: int
    audit: JournalAudit | None


def audit_previous_epoch(
    ring_path: str | os.PathLike[str] | None,
    segment_dir: str | os.PathLike[str],
    *,
    epoch: int | None = None,
    expected_last_seq: int | None = None,
) -> JournalAudit:
    """Run recover() on the previous epoch and log what is missing; never raises a journal error."""
    try:
        found = recover(ring_path, segment_dir, epoch=epoch, expected_last_seq=expected_last_seq)
    except JournalError as exc:
        audit = JournalAudit(epoch, 0, None, False, "none", f"{type(exc).__name__}: {exc}")
        logger.error("hotpath_journal_audit_unreadable", epoch=epoch, error=audit.error)
        return audit
    audit = JournalAudit(epoch, found.last_seq, found.gap, found.torn_tail, found.source)
    if audit.clean:
        logger.info("hotpath_journal_audit_clean", epoch=epoch, last_seq=found.last_seq, source=found.source)
    else:
        logger.warning(
            "hotpath_journal_gap_audited",
            epoch=epoch,
            last_seq=found.last_seq,
            gap=found.gap,
            torn_tail=found.torn_tail,
            source=found.source,
            action="not replayed; the broker snapshot seeds the new epoch",
        )
    return audit


def _quantity(symbol: str, qty: object) -> int:
    if isinstance(qty, bool) or not isinstance(qty, Integral):
        raise ValueError(f"snapshot quantity for {symbol} must be an integer, got {qty!r}")
    value = int(qty)
    if not INT64_MIN < value <= np.iinfo(np.int64).max:
        raise ValueError(f"snapshot quantity for {symbol} is outside int64")
    return value


def seed_from_broker_snapshot(
    journal: HotpathJournal,
    lg: np.ndarray,
    snapshot: Mapping[str, object],
    symbols: Sequence[str],
    *,
    ts_ns: int,
    strategy_idx: int = 0,
    audit: JournalAudit | None = None,
) -> SeedReport:
    """Seed a fresh arena and journal epoch from snapshot (symbol -> signed lots) for one strategy.

    Raises ValueError for a bad snapshot or symbol table and JournalError when
    the journal already holds a transition or the kernel ledger refuses a seed
    (for example a pair seeded twice); JournalFullError propagates. Nothing is
    applied for a snapshot that fails validation; after any later error the
    arena and the epoch are partly seeded and must be discarded, not reused.
    """
    if len(symbols) != int(lg[H_NY]) or len(set(symbols)) != len(symbols):
        raise ValueError("symbols must be the kernel symbol table: one unique name per ledger symbol index")
    if not 0 <= strategy_idx < int(lg[H_NS]):
        raise ValueError(f"strategy index {strategy_idx} is outside the ledger")
    if journal.state_seq != 0:
        raise JournalError(f"journal already holds {journal.state_seq} transitions; seed only a fresh epoch")
    index = {name: i for i, name in enumerate(symbols)}
    quantities = [0] * len(symbols)
    untracked = []
    for symbol, qty in snapshot.items():
        value = _quantity(symbol, qty)
        if symbol in index:
            quantities[index[symbol]] = value
        else:
            untracked.append(symbol)
    if untracked:
        logger.warning("hotpath_boot_untracked_positions", symbols=sorted(untracked))
    seeded = []
    for symbol_idx, qty in enumerate(quantities):
        for apply in (ledger_set_strategy_position, ledger_set_position):
            code = int(apply(lg, strategy_idx, symbol_idx, qty))
            if code != L_OK:
                reason = FAULT_TEXT.get(code, str(code))
                raise JournalError(f"kernel ledger refused the seed of symbol index {symbol_idx}: {reason}")
        packed = int(pack_scope(strategy_idx, symbol_idx, SIDE_BUY))
        journal.append_state(lg, OP_SEED_POSITION, 0, packed, qty, 0, ts_ns)
        seeded.append((strategy_idx, symbol_idx, qty))
    checkpoint_seq = journal.checkpoint(lg, ts_ns)
    logger.info(
        "hotpath_boot_seeded",
        symbols=len(seeded),
        nonzero=sum(1 for _, _, qty in seeded if qty),
        checkpoint_seq=checkpoint_seq,
        audit_clean=None if audit is None else audit.clean,
    )
    return SeedReport(tuple(seeded), tuple(sorted(untracked)), checkpoint_seq, audit)
