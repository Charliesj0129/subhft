"""abort_uncalled: send_uncertain -> terminal when the consumer proves the broker call was never made.

Mirrors the reject_unsent tests in test_pending_exposure.py. mark_sent is journalled before the command is
published, so an aborted NEW is always send_uncertain; abort_uncalled releases its reservation exactly once and
refuses (freezing the scope) whenever any evidence of a send exists: an ack, an alias, a deal, a fill or an amend.
"""

from __future__ import annotations

import pytest

from hft_platform.risk.pending_exposure import ExposureError, PendingExposureLedger

SCOPE = ("a", "s", "X", "BUY")
SELL_SCOPE = ("a", "s", "X", "SELL")


def ledger(**capacities: int) -> PendingExposureLedger:
    book = PendingExposureLedger(**capacities)
    book.set_strategy_position("s", "X", 0)
    book.set_position("a", "s", "X", 0)
    return book


def sent_order(book: PendingExposureLedger, qty: int, scope: tuple[str, str, str, str] = SCOPE) -> tuple:
    record = book.admit(scope, qty, 10, 10)
    key = (*scope, record["order_id"])
    assert book.mark_sent(key) is not None
    return key


def test_abort_uncalled_releases_only_its_reservation() -> None:
    book = ledger()
    first = sent_order(book, 2)
    second = sent_order(book, 3)
    assert book.abort_uncalled(second) is not None
    assert book.abort_uncalled(second) is None
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.orders[first].state == "send_uncertain"
    assert book.orders[second].state == "terminal"


def test_abort_uncalled_journals_one_record_and_a_repeat_adds_none() -> None:
    book = ledger()
    key = sent_order(book, 2)
    before = book.seq
    record = book.abort_uncalled(key)
    assert record is not None
    assert record["op"] == "abort_uncalled"
    assert record["args"] == (key,)
    assert record["seq"] == before + 1
    assert book.abort_uncalled(key) is None
    assert book.seq == before + 1
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


def test_abort_uncalled_frees_the_limit_for_a_later_admission() -> None:
    book = ledger()
    key = sent_order(book, 10)
    with pytest.raises(ExposureError):
        book.admit(SCOPE, 1, 10, 10)
    book.abort_uncalled(key)
    book.admit(SCOPE, 10, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (10, 0)


def test_abort_uncalled_does_not_touch_the_other_side_or_the_position() -> None:
    book = ledger()
    buy = sent_order(book, 2)
    sell = sent_order(book, 4, SELL_SCOPE)
    book.abort_uncalled(buy)
    assert book.sums("a", "s", "X", "BUY") == (0, 0)
    assert book.sums("a", "s", "X", "SELL") == (4, 0)
    assert book.position("a", "s", "X") == 0
    assert book.orders[sell].state == "send_uncertain"


def test_abort_uncalled_of_a_never_sent_reservation_is_refused() -> None:
    book = ledger()
    record = book.admit(SCOPE, 2, 10, 10)
    key = (*SCOPE, record["order_id"])
    with pytest.raises(ExposureError):
        book.abort_uncalled(key)
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.frozen("a", "X")


@pytest.mark.parametrize("evidence", ["ack", "ack_alias", "deal", "cumulative", "terminal_unresolved", "amend"])
def test_abort_uncalled_is_refused_when_any_send_evidence_exists(evidence: str) -> None:
    book = ledger()
    key = sent_order(book, 4)
    if evidence == "ack":
        book.ack(key)
    elif evidence == "ack_alias":
        book.ack(key, alias="broker-1", trade_date="2026-12-04")
    elif evidence == "deal":
        book.observe_deal(key, "d1", 1)
    elif evidence == "cumulative":
        book.ack(key, cumulative=1)
    elif evidence == "terminal_unresolved":
        book.terminal(key)
    else:
        book.amend_reserve(key, 6, 10, 10)
    held = book.sums("a", "s", "X", "BUY")
    state = book.orders[key].state
    with pytest.raises(ExposureError):
        book.abort_uncalled(key)
    assert book.sums("a", "s", "X", "BUY") == held
    assert book.orders[key].state == state
    assert book.frozen("a", "X")


def test_abort_uncalled_refusal_carries_the_record_that_must_be_persisted() -> None:
    book = ledger()
    key = sent_order(book, 2)
    book.ack(key, alias="broker-1", trade_date="2026-12-04")
    with pytest.raises(ExposureError) as raised:
        book.abort_uncalled(key)
    assert raised.value.record is not None
    assert raised.value.record["op"] == "_replay_fault"


def test_abort_uncalled_after_an_acknowledged_order_went_terminal_freezes_instead_of_hiding_the_send() -> None:
    book = ledger()
    key = sent_order(book, 2)
    book.ack(key, alias="broker-1", trade_date="2026-12-04")
    book.terminal(key, cumulative=0)
    with pytest.raises(ExposureError):
        book.abort_uncalled(key)
    assert book.sums("a", "s", "X", "BUY") == (0, 0)
    assert book.frozen("a", "X")


def test_abort_uncalled_of_an_unknown_order_freezes_the_scope() -> None:
    book = ledger()
    with pytest.raises(ExposureError):
        book.abort_uncalled((*SCOPE, 99))
    assert book.frozen("a", "X")


def test_abort_uncalled_of_a_reclaimed_order_is_a_noop() -> None:
    book = ledger(order_capacity=1)
    first = sent_order(book, 2)
    book.abort_uncalled(first)
    second = sent_order(book, 3)
    assert first[4] not in book._order_ids
    seq = book.seq
    assert book.abort_uncalled(first) is None
    assert book.seq == seq
    assert book.duplicate_count == 1
    assert book.sums("a", "s", "X", "BUY") == (3, 0)
    assert book.orders[second].state == "send_uncertain"


def test_abort_uncalled_makes_the_order_eligible_for_reclamation() -> None:
    book = ledger(order_capacity=1)
    key = sent_order(book, 2)
    book.abort_uncalled(key)
    record = book.admit(SCOPE, 1, 10, 10)
    assert record["order_id"] == key[4] + 1
    assert key not in book.orders


def test_abort_uncalled_replays_from_every_crash_prefix() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    admission = book.admit(SCOPE, 5, 10, 10)
    key = (*SCOPE, admission["order_id"])
    marked = book.mark_sent(key)
    aborted = book.abort_uncalled(key)
    assert marked is not None and aborted is not None
    records.extend([admission, marked, aborted])
    expected = [(0, 0), (5, 0), (5, 0), (0, 0)]
    for length, sums in zip(range(2, 6), expected, strict=True):
        rebuilt = PendingExposureLedger.replay(records[:length])
        assert rebuilt.sums("a", "s", "X", "BUY") == sums
    rebuilt = PendingExposureLedger.replay(records)
    assert rebuilt.orders[key].state == "terminal"
    assert rebuilt.snapshot() == book.snapshot()


def test_abort_uncalled_replay_rejects_a_record_that_does_not_match_the_ledger_state() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    admission = book.admit(SCOPE, 5, 10, 10)
    key = (*SCOPE, admission["order_id"])
    records.append(admission)
    forged = {"v": 1, "seq": book.seq + 1, "op": "abort_uncalled", "args": (key,)}
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay([*records, forged])


def test_abort_uncalled_checkpoint_tail_matches_complete_replay() -> None:
    book = PendingExposureLedger(order_capacity=2)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    checkpoints = []
    for _ in range(6):
        admission = book.admit(SCOPE, 1, 10, 10)
        key = (*SCOPE, admission["order_id"])
        marked = book.mark_sent(key)
        aborted = book.abort_uncalled(key)
        assert marked is not None and aborted is not None
        records.extend([admission, marked, aborted])
        checkpoints.append((len(records), book.snapshot()))
    full = PendingExposureLedger.replay(records, order_capacity=2)
    for offset, checkpoint in checkpoints:
        restored = PendingExposureLedger.replay(records[offset:], snapshot=checkpoint)
        assert restored.snapshot() == full.snapshot()
