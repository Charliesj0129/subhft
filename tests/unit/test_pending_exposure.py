from __future__ import annotations

import json
import random
from dataclasses import astuple

import pytest

from hft_platform.risk.pending_exposure import MAX_QTY, ExposureError, ExposureLimitError, PendingExposureLedger


def order(name: str, side: str = "BUY", account: str = "a") -> tuple[str, str, str, str]:
    return (account, "s", "X", side)


def admit_key(book: PendingExposureLedger, scope: tuple, *args: object, **kwargs: object) -> tuple[tuple, dict]:
    record = book.admit(scope, *args, **kwargs)
    return (*scope, record["order_id"]), record


def ledger(position: int = 0, **capacities: int) -> PendingExposureLedger:
    result = PendingExposureLedger(**capacities)
    result.set_strategy_position("s", "X", position)
    result.set_position("a", "s", "X", position)
    return result


def test_admission_uses_separate_working_directions_and_own_revalidation() -> None:
    book = ledger()
    buy = order("buy")
    sell = order("sell", "SELL")
    buy, _ = admit_key(book, buy, 5, 5, 5)
    sell, _ = admit_key(book, sell, 5, 5, 5)
    assert book.sums("a", "s", "X", "BUY") == (5, 0)
    assert book.sums("a", "s", "X", "SELL") == (5, 0)
    book.revalidate(buy, 5, 5)
    with pytest.raises(ExposureLimitError):
        book.admit(order("extra"), 1, 5, 5)
    assert book.sums("a", "s", "X", "BUY") == (5, 0)


def test_strategy_limit_spans_accounts() -> None:
    book = ledger()
    book.set_position("b", "s", "X", 0)
    book.admit(order("first", account="a"), 3, 10, 5)
    with pytest.raises(ExposureLimitError):
        book.admit(order("second", account="b"), 3, 10, 5)
    assert book.sums("b", "s", "X", "BUY") == (0, 0)


@pytest.mark.parametrize("position,side", [(7, "SELL"), (-7, "BUY")])
def test_reduce_only_unwinds_over_limit_without_crossing_flat(position: int, side: str) -> None:
    book = ledger(position)
    book.admit(order("exit", side), 4, 3, 3, reduce_only=True)
    with pytest.raises(ExposureLimitError):
        book.admit(order("overshoot", side), 4, 3, 3, reduce_only=True)
    assert book.sums("a", "s", "X", side) == (4, 0)


def test_fill_partial_then_apply_moves_exposure_once() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 5, 10, 10)
    book.ack(key, alias="broker-1", trade_date="2026-12-04")
    book.observe_deal(key, "deal-1", 2)
    assert book.sums("a", "s", "X", "BUY") == (3, 2)
    assert book.position("a", "s", "X") == 0
    begin = book.begin_apply(key, "deal-1")
    assert begin is not None
    book.finish_apply(key, "deal-1", begin["seq"])
    assert book.sums("a", "s", "X", "BUY") == (3, 0)
    assert book.position("a", "s", "X") == 2
    book.observe_deal(key, "deal-1", 2)
    assert book.position("a", "s", "X") == 2
    assert book.sums("a", "s", "X", "BUY") == (3, 0)


def test_terminal_before_deal_counts_evidence_only_once() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 5, 10, 10)
    book.terminal(key, cumulative=2)
    assert book.sums("a", "s", "X", "BUY") == (0, 2)
    book.observe_deal(key, "deal", 2)
    assert book.sums("a", "s", "X", "BUY") == (0, 2)
    begin = book.begin_apply(key, "deal")
    assert begin is not None
    book.finish_apply(key, "deal", begin["seq"])
    assert book.sums("a", "s", "X", "BUY") == (0, 0)
    assert book.position("a", "s", "X") == 2


def test_terminal_without_cumulative_retains_exposure() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 5, 10, 10)
    book.terminal(key)
    assert book.sums("a", "s", "X", "BUY") == (5, 0)
    book.terminal(key, cumulative=0)
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


def test_reject_unsent_releases_only_its_reservation() -> None:
    book = ledger()
    first, second = order("first"), order("second")
    first, _ = admit_key(book, first, 2, 10, 10)
    second, _ = admit_key(book, second, 3, 10, 10)
    book.reject_unsent(second)
    book.reject_unsent(second)
    assert book.sums("a", "s", "X", "BUY") == (2, 0)


def test_amend_increase_reserves_and_rejection_rolls_back() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    amend = book.amend_reserve(key, 5, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (5, 0)
    book.amend_reject(key, amend["seq"])
    assert book.sums("a", "s", "X", "BUY") == (3, 0)


def test_amend_decrease_waits_for_confirmation() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 5, 10, 10)
    amend = book.amend_reserve(key, 2, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (5, 0)
    book.amend_confirm(key, 2, amend["seq"])
    assert book.sums("a", "s", "X", "BUY") == (2, 0)


def test_uncertain_incidents_require_exact_tokens() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    book.observe_deal(key, "d1", 1)
    first = book.begin_apply(key, "d1")
    assert first is not None
    book.mark_unknown(key, "d1", first["seq"])
    with pytest.raises(ExposureError):
        book.admit(order("blocked"), 1, 10, 10)
    book.resolve(key, "d1", first["seq"], applied=False)
    second = book.begin_apply(key, "d1")
    assert second is not None
    book.mark_unknown(key, "d1", second["seq"])
    try:
        book.resolve(key, "d1", first["seq"], applied=False)
    except ExposureError:
        pass
    with pytest.raises(ExposureError):
        book.admit(order("still-blocked"), 1, 10, 10)
    book.resolve(key, "d1", second["seq"], applied=True)
    assert book.position("a", "s", "X") == 1


def test_orphan_with_unknown_account_freezes_all_scopes() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    incident = book.orphan(None, "X", "d", 1)
    assert incident is not None
    with pytest.raises(ExposureError):
        book.admit(order("blocked"), 1, 10, 10)
    book.observe_deal(key, "d", 1)
    book.resolve_orphan(incident["seq"], "d")
    book.admit(order("allowed"), 1, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (2, 1)


def test_order_capacity_fails_closed_when_reservations_are_live() -> None:
    book = ledger(order_capacity=1)
    book.admit(order("first"), 1, 10, 10)
    with pytest.raises(ExposureLimitError):
        book.admit(order("second"), 1, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (1, 0)


def test_duplicate_deal_identity_with_different_quantity_freezes_scope() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    book.observe_deal(key, "d1", 1)
    with pytest.raises(ExposureError):
        book.observe_deal(key, "d1", 2)
    with pytest.raises(ExposureError):
        book.admit(order("blocked"), 1, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (2, 1)


def test_seeded_random_deals_match_independent_reference() -> None:
    rng = random.Random(184305)
    book = ledger()
    key = order("seeded")
    key, _ = admit_key(book, key, 200, 1000, 1000)
    remaining = 200
    unbooked = 0
    position = 0
    unapplied: dict[str, int] = {}
    deal_number = 0
    for _ in range(150):
        if remaining and (not unapplied or rng.randrange(2) == 0):
            amount = rng.randint(1, min(remaining, 5))
            deal = f"deal-{deal_number}"
            deal_number += 1
            book.observe_deal(key, deal, amount)
            remaining -= amount
            unbooked += amount
            unapplied[deal] = amount
            if rng.randrange(3) == 0:
                book.observe_deal(key, deal, amount)
        elif unapplied:
            deal = rng.choice(tuple(unapplied))
            amount = unapplied.pop(deal)
            begin = book.begin_apply(key, deal)
            assert begin is not None
            book.finish_apply(key, deal, begin["seq"])
            unbooked -= amount
            position += amount
        assert book.sums("a", "s", "X", "BUY") == (remaining, unbooked)
        assert book.position("a", "s", "X") == position


def test_ack_cumulative_after_working_is_durable_and_replayable() -> None:
    book = PendingExposureLedger()
    key = order("one")
    records = [
        book.set_strategy_position("s", "X", 0),
        book.set_position("a", "s", "X", 0),
    ]
    key, admission = admit_key(book, key, 5, 10, 10)
    records.extend([admission, book.ack(key)])
    cumulative = book.ack(key, cumulative=2)
    assert cumulative is not None
    records.append(cumulative)
    rebuilt = PendingExposureLedger.replay(records)
    assert rebuilt.sums("a", "s", "X", "BUY") == (3, 2)
    assert rebuilt.sums("a", "s", "X", "BUY") == book.sums("a", "s", "X", "BUY")


def test_replay_every_crash_prefix_preserves_exposure_and_pending_incident() -> None:
    book = PendingExposureLedger()
    key = order("one")
    records = []
    snapshots = []

    def save(record: dict[str, object] | None, unfinished: bool = False) -> None:
        assert record is not None
        records.append(record)
        snapshots.append((book.sums("a", "s", "X", "BUY"), book.position("a", "s", "X"), unfinished))

    records.append(book.set_strategy_position("s", "X", 0))
    records.append(book.set_position("a", "s", "X", 0))
    key, admission = admit_key(book, key, 5, 10, 10)
    save(admission)
    save(book.ack(key))
    save(book.observe_deal(key, "d", 2))
    begin = book.begin_apply(key, "d")
    assert begin is not None
    save(begin, unfinished=True)
    save(book.finish_apply(key, "d", begin["seq"]))
    save(book.terminal(key, cumulative=2))
    for length, (sums, position, unfinished) in enumerate(snapshots, start=3):
        rebuilt = PendingExposureLedger.replay(records[:length])
        assert rebuilt.sums("a", "s", "X", "BUY") == sums
        assert rebuilt.position("a", "s", "X") == position
        if unfinished:
            assert rebuilt.frozen("a", "X")
            with pytest.raises(ExposureError):
                rebuilt.admit(order("blocked"), 1, 10, 10)


def test_replay_prefixes_cover_amend_orphan_retry_resolution_and_fault() -> None:
    book = PendingExposureLedger()
    key = order("prefix")
    records = []
    snapshots = []

    def snapshot() -> tuple[object, ...]:
        deals = {}
        for identity, deal in book.deals.items():
            state = "unknown" if deal.state == "begun" else deal.state
            deals[identity] = (deal.key, deal.qty, state, deal.incident)
        return (
            {identity: astuple(value) for identity, value in book.orders.items()},
            deals,
            book.sums("a", "s", "X", "BUY"),
            book._positions.copy(),
            book._strategy_positions.copy(),
            book._incidents.copy(),
        )

    def save(record: dict[str, object] | None) -> None:
        assert record is not None
        records.append(record)
        snapshots.append(snapshot())

    save(book.set_strategy_position("s", "X", 0))
    save(book.set_position("a", "s", "X", 0))
    key, admission = admit_key(book, key, 5, 10, 10)
    save(admission)
    amend = book.amend_reserve(key, 6, 10, 10)
    save(amend)
    save(book.amend_confirm(key, 6, amend["seq"]))
    save(book.mark_sent(key))
    save(book.ack(key))
    orphan = book.orphan("a", "X", "d", 2)
    assert orphan is not None
    save(orphan)
    save(book.observe_deal(key, "d", 2))
    save(book.resolve_orphan(orphan["seq"], "d"))
    attempt = book.begin_apply(key, "d")
    assert attempt is not None
    save(attempt)
    save(book.fail_apply(key, "d", attempt["seq"]))
    attempt = book.begin_apply(key, "d")
    assert attempt is not None
    save(attempt)
    save(book.mark_unknown(key, "d", attempt["seq"]))
    save(book.resolve(key, "d", attempt["seq"], False))
    attempt = book.begin_apply(key, "d")
    assert attempt is not None
    save(attempt)
    save(book.finish_apply(key, "d", attempt["seq"]))
    save(book.terminal(key, 2))
    with pytest.raises(ExposureError) as fault:
        book.terminal(key, 3)
    assert fault.value.record is not None
    save(fault.value.record)
    save(book.resolve_fault(fault.value.record["seq"]))

    for length, expected in enumerate(snapshots, start=1):
        rebuilt = PendingExposureLedger.replay(records[:length])
        actual_deals = {
            identity: (deal.key, deal.qty, deal.state, deal.incident) for identity, deal in rebuilt.deals.items()
        }
        actual = (
            {identity: astuple(value) for identity, value in rebuilt.orders.items()},
            actual_deals,
            rebuilt.sums("a", "s", "X", "BUY"),
            rebuilt._positions.copy(),
            rebuilt._strategy_positions.copy(),
            rebuilt._incidents.copy(),
        )
        assert actual == expected
        assert rebuilt.frozen("a", "X")


def test_replay_tolerates_torn_last_record() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    records.append(book.admit(order("one"), 3, 10, 10))
    rebuilt = PendingExposureLedger.replay([*records, {"v": 1, "seq": 4}])
    assert rebuilt.sums("a", "s", "X", "BUY") == (3, 0)


def test_replay_unknown_incident_requires_exact_resolution() -> None:
    book = PendingExposureLedger()
    key = order("one")
    records = [
        book.set_strategy_position("s", "X", 0),
        book.set_position("a", "s", "X", 0),
    ]
    key, admission = admit_key(book, key, 2, 10, 10)
    records.extend([admission, book.observe_deal(key, "d", 1)])
    begin = book.begin_apply(key, "d")
    assert begin is not None
    records.append(begin)
    rebuilt = PendingExposureLedger.replay(records)
    assert rebuilt.frozen("a", "X")
    with pytest.raises(ExposureError):
        rebuilt.finish_apply(key, "d", begin["seq"])
    rebuilt.resolve(key, "d", begin["seq"], applied=True)
    assert rebuilt.position("a", "s", "X") == 1
    assert rebuilt.frozen("a", "X")
    rebuilt.complete_recovery()
    assert not rebuilt.frozen("a", "X")


def test_account_incident_does_not_release_another_incident() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    first = book.orphan("a", "X", "d1", 1)
    second = book.orphan("a", "X", "d2", 1)
    assert first is not None and second is not None
    book.observe_deal(key, "d1", 1)
    book.resolve_orphan(first["seq"], "d1")
    assert book.frozen("a", "X")
    with pytest.raises(ExposureError):
        book.admit(order("blocked"), 1, 10, 10)
    book.observe_deal(key, "d2", 1)
    book.resolve_orphan(second["seq"], "d2")
    book.admit(order("allowed"), 1, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (2, 2)


def test_incident_capacity_overflow_freezes_globally_and_replays() -> None:
    book = PendingExposureLedger(incident_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    records.append(book.orphan("a", "X", "d1", 1))
    with pytest.raises(ExposureLimitError) as failure:
        book.orphan("b", "X", "d2", 1)
    assert failure.value.record is not None
    records.append(failure.value.record)
    rebuilt = PendingExposureLedger.replay(records, incident_capacity=1)
    assert rebuilt.frozen("a", "X")
    assert rebuilt.frozen("b", "Y")


def test_consecutive_restarts_replay_resolution_after_unfinished_begin() -> None:
    book = PendingExposureLedger()
    key = order("one")
    records = [
        book.set_strategy_position("s", "X", 0),
        book.set_position("a", "s", "X", 0),
    ]
    key, admission = admit_key(book, key, 2, 10, 10)
    records.extend([admission, book.observe_deal(key, "d", 1)])
    begin = book.begin_apply(key, "d")
    assert begin is not None
    records.append(begin)
    restarted = PendingExposureLedger.replay(records)
    resolved = restarted.resolve(key, "d", begin["seq"], applied=True)
    records.append(resolved)
    restarted_again = PendingExposureLedger.replay(records)
    assert restarted_again.position("a", "s", "X") == 1
    assert restarted_again.sums("a", "s", "X", "BUY") == (1, 0)


def test_stale_amend_rejection_cannot_release_later_reservation() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    first = book.amend_reserve(key, 4, 10, 10)
    book.amend_reject(key, first["seq"])
    second = book.amend_reserve(key, 5, 10, 10)
    with pytest.raises(ExposureError):
        book.amend_reject(key, first["seq"])
    assert book.sums("a", "s", "X", "BUY") == (5, 0)
    assert second["seq"] != first["seq"]


def test_known_not_applied_can_retry_without_double_booking() -> None:
    book = ledger()
    key = order("one", "SELL")
    key, _ = admit_key(book, key, 3, 10, 10)
    book.observe_deal(key, "d", 2)
    first = book.begin_apply(key, "d")
    assert first is not None
    book.fail_apply(key, "d", first["seq"])
    assert book.sums("a", "s", "X", "SELL") == (1, 2)
    assert book.position("a", "s", "X") == 0
    second = book.begin_apply(key, "d")
    assert second is not None and first["seq"] != second["seq"]
    book.finish_apply(key, "d", second["seq"])
    assert book.position("a", "s", "X") == -2
    assert book.strategy_position("s", "X") == -2
    assert book.begin_apply(key, "d") is None


def test_sent_uncertainty_forbids_unsent_rejection() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    assert book.mark_sent(key) is not None
    assert book.mark_sent(key) is None
    with pytest.raises(ExposureError):
        book.reject_unsent(key)
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.frozen("a", "X")


def test_deal_capacity_does_not_evict_active_identity() -> None:
    book = ledger(deal_capacity=1)
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    book.observe_deal(key, "d1", 1)
    with pytest.raises(ExposureLimitError):
        book.observe_deal(key, "d2", 1)
    assert book.observe_deal(key, "d1", 1) is None
    assert book.sums("a", "s", "X", "BUY") == (2, 1)
    assert book.frozen("a", "X")


def test_alias_capacity_preserves_original_alias_and_exposure() -> None:
    book = ledger(alias_capacity=1)
    first, second = order("first"), order("second")
    first, _ = admit_key(book, first, 2, 10, 10)
    second, _ = admit_key(book, second, 2, 10, 10)
    book.ack(first, alias="alias1", trade_date="2026-12-04")
    with pytest.raises(ExposureLimitError):
        book.ack(second, alias="alias2", trade_date="2026-12-04")
    assert book.aliases[("2026-12-04", "alias1")] == first
    assert book.sums("a", "s", "X", "BUY") == (4, 0)


def test_bucket_capacity_rejects_opposite_side_when_no_slot() -> None:
    book = ledger(bucket_capacity=1)
    book.admit(order("one"), 1, 10, 10)
    with pytest.raises(ExposureLimitError):
        book.admit(order("two", "SELL"), 1, 10, 10)
    assert book.sums("a", "s", "X", "BUY") == (1, 0)
    assert book.sums("a", "s", "X", "SELL") == (0, 0)


def test_recovery_gate_rearms_on_every_restart() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    rebuilt = PendingExposureLedger.replay(records)
    assert rebuilt.frozen("a", "X")
    with pytest.raises(ExposureLimitError):
        rebuilt.admit(order("blocked"), 1, 10, 10)
    records.append(rebuilt.complete_recovery())
    assert not rebuilt.frozen("a", "X")
    records.append(rebuilt.admit(order("allowed"), 1, 10, 10))
    restarted = PendingExposureLedger.replay(records)
    assert restarted.frozen("a", "X")
    assert restarted.sums("a", "s", "X", "BUY") == (1, 0)


def test_fault_record_can_be_replayed_and_resolved_by_identity() -> None:
    book = PendingExposureLedger()
    key = order("one")
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    key, admission = admit_key(book, key, 3, 10, 10)
    records.append(admission)
    with pytest.raises(ExposureError) as error:
        book.ack(key, cumulative=4)
    fault = error.value.record
    assert fault is not None
    records.append(fault)
    rebuilt = PendingExposureLedger.replay(records)
    with pytest.raises(ExposureError):
        rebuilt.complete_recovery()
    records.append(rebuilt.resolve_fault(fault["seq"]))
    records.append(rebuilt.complete_recovery())
    assert not rebuilt.frozen("a", "X")
    again = PendingExposureLedger.replay(records)
    assert again.frozen("a", "X")
    assert again.sums("a", "s", "X", "BUY") == (3, 0)


def test_orphan_requires_matching_deal_and_rejects_duplicates() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    incident = book.orphan("a", "X", "d", 1)
    assert incident is not None
    assert book.orphan("a", "X", "d", 1) is None
    with pytest.raises(ExposureError):
        book.resolve_orphan(incident["seq"], "d")
    assert book.frozen("a", "X")
    with pytest.raises(ExposureError):
        book.observe_deal(key, "d", 2)
    assert book.sums("a", "s", "X", "BUY") == (3, 0)


def test_resolved_orphan_releases_metadata_but_preserves_deal_deduplication() -> None:
    book = ledger(deal_capacity=1)
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    orphan = book.orphan("a", "X", "d", 1)
    assert orphan is not None
    book.observe_deal(key, "d", 1)
    book.resolve_orphan(orphan["seq"], "d")
    assert "d" not in book._orphans
    assert book.orphan("a", "X", "d", 1) is None
    assert book.observe_deal(key, "d", 1) is None
    assert book.sums("a", "s", "X", "BUY") == (1, 1)
    assert not book.frozen("a", "X")


def test_journal_sequence_corruption_and_nonfinal_torn_records_rejected() -> None:
    book = PendingExposureLedger()
    first = book.set_strategy_position("s", "X", 0)
    second = book.set_position("a", "s", "X", 0)
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay([first, None, second])
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay([second])
    assert first["seq"] == 1 and second["seq"] == 2


@pytest.mark.parametrize("qty", [-1, 2**63, True])
def test_invalid_quantity_freezes_scope(qty: int) -> None:
    book = ledger()
    with pytest.raises(ExposureError):
        book.admit(order("bad"), qty, 10, 10)
    assert book.frozen("a", "X")


@pytest.mark.parametrize("mode", ["terminal", "unsent", "full_fill", "sent", "amend"])
def test_revalidation_rejects_orders_without_proven_unsent_reservation(mode: str) -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    if mode == "terminal":
        book.terminal(key, cumulative=0)
    elif mode == "unsent":
        book.reject_unsent(key)
    elif mode == "full_fill":
        book.observe_deal(key, "d", 2)
    elif mode == "sent":
        book.mark_sent(key)
    else:
        book.amend_reserve(key, 3, 10, 10)
    with pytest.raises(ExposureError):
        book.revalidate(key, 10, 10)
    if mode in ("terminal", "unsent"):
        assert book.sums("a", "s", "X", "BUY") == (0, 0)
    elif mode == "full_fill":
        assert book.sums("a", "s", "X", "BUY") == (0, 2)
    elif mode == "sent":
        assert book.sums("a", "s", "X", "BUY") == (2, 0)
    else:
        assert book.sums("a", "s", "X", "BUY") == (3, 0)


@pytest.mark.parametrize("mode", ["cumulative", "unknown_order", "deal_capacity", "alias_capacity"])
def test_contradiction_freezes_cross_account_symbol_but_not_other_symbol(mode: str) -> None:
    book = ledger(deal_capacity=1, alias_capacity=1)
    book.set_position("b", "s", "X", 0)
    book.set_strategy_position("s", "Y", 0)
    book.set_position("b", "s", "Y", 0)
    key = order("one")
    key, _ = admit_key(book, key, 3, 10, 10)
    with pytest.raises(ExposureError):
        if mode == "cumulative":
            book.ack(key, cumulative=4)
        elif mode == "unknown_order":
            book.observe_deal((*order("unknown"), 999999), "d", 1)
        elif mode == "deal_capacity":
            book.observe_deal(key, "d1", 1)
            book.observe_deal(key, "d2", 1)
        else:
            book.ack(key, alias="alias1", trade_date="2026-12-04")
            book.ack(key, alias="alias2", trade_date="2026-12-04")
    with pytest.raises(ExposureError):
        book.admit(order("blocked", account="b"), 1, 10, 10)
    other_symbol = ("b", "s", "Y", "BUY")
    other_symbol, _ = admit_key(book, other_symbol, 1, 10, 10)
    assert book.sums("b", "s", "Y", "BUY") == (1, 0)


def test_terminal_and_order_duplicates_preserve_original_exposure() -> None:
    book = ledger()
    key = order("one")
    key, _ = admit_key(book, key, 2, 10, 10)
    other, _ = admit_key(book, key[:4], 2, 10, 10)
    assert other[4] > key[4]
    book.reject_unsent(other)
    book.terminal(key)
    assert book.terminal(key) is None
    book.terminal(key, cumulative=0)
    assert book.terminal(key, cumulative=0) is None
    assert book.sums("a", "s", "X", "BUY") == (0, 0)
    with pytest.raises(ExposureError):
        book.terminal(key, cumulative=1)
    assert book.frozen("a", "X")


def test_reclamation_handles_fifty_thousand_sequential_orders() -> None:
    book = ledger(order_capacity=10000)
    for number in range(50000):
        key = order(str(number))
        key, _ = admit_key(book, key, 1, 10, 10)
        book.terminal(key, 0)
    assert len(book.orders) == 10000
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


def test_reclamation_chooses_oldest_order_not_first_finished() -> None:
    book = ledger(order_capacity=2)
    first, second = order("first"), order("second")
    first, _ = admit_key(book, first, 1, 10, 10)
    second, _ = admit_key(book, second, 1, 10, 10)
    book.terminal(second, 0)
    book.terminal(first, 0)
    book.admit(order("third"), 1, 10, 10)
    assert first not in book.orders
    assert second in book.orders


def test_duplicate_deal_after_eviction_does_not_apply_again() -> None:
    book = ledger(order_capacity=1)
    first = order("first")
    first, _ = admit_key(book, first, 1, 10, 10)
    book.observe_deal(first, "deal", 1)
    begin = book.begin_apply(first, "deal")
    assert begin is not None
    book.finish_apply(first, "deal", begin["seq"])
    book.terminal(first, 1)
    assert book.observe_deal(first, "deal", 1) is None
    book.admit(order("second"), 1, 10, 10)
    assert book.observe_deal(first, "deal", 1) is None
    assert book.position("a", "s", "X") == 1
    assert book.sums("a", "s", "X", "BUY") == (1, 0)


def test_unknown_order_deal_cannot_clear_freeze_as_generic_fault() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    with pytest.raises(ExposureError) as failure:
        book.observe_deal((*order("unknown"), 999999), "unknown-deal", 1)
    assert failure.value.record is not None
    records.append(failure.value.record)
    assert book.frozen("a", "X")
    with pytest.raises(ExposureError):
        book.resolve_fault(failure.value.record["seq"])
    assert book.frozen("a", "X")
    restored = PendingExposureLedger.replay(records)
    with pytest.raises(ExposureError):
        restored.resolve_fault(failure.value.record["seq"])
    with pytest.raises(ExposureError):
        restored.complete_recovery()


def test_checkpoint_tail_matches_complete_replay() -> None:
    book = PendingExposureLedger(order_capacity=2)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    checkpoints = []
    rng = random.Random(933)
    for index in range(12):
        key = order(str(index))
        key, admission = admit_key(book, key, 1, 10, 10)
        records.append(admission)
        records.append(book.terminal(key, 0))
        if rng.randrange(2):
            checkpoints.append((len(records), book.snapshot()))
    full = PendingExposureLedger.replay(records, order_capacity=2)
    for offset, checkpoint in checkpoints:
        restored = PendingExposureLedger.replay(records[offset:], snapshot=checkpoint)
        assert restored.snapshot() == full.snapshot()


def test_checkpoint_with_inflight_apply_replays_tail_and_is_detached() -> None:
    book = PendingExposureLedger()
    key = order("checkpoint")
    records = [
        book.set_strategy_position("s", "X", 0),
        book.set_position("a", "s", "X", 0),
    ]
    key, admission = admit_key(book, key, 2, 10, 10)
    records.extend([admission, book.observe_deal(key, "d", 1)])
    begin = book.begin_apply(key, "d")
    assert begin is not None
    records.append(begin)
    checkpoint = book.snapshot()
    records.append(book.finish_apply(key, "d", begin["seq"]))
    records.append(book.terminal(key, 1))
    full = PendingExposureLedger.replay(records)
    restored = PendingExposureLedger.replay(records[5:], snapshot=checkpoint)
    assert full.snapshot() == restored.snapshot()
    assert restored.position("a", "s", "X") == 1
    assert checkpoint["state"]["orders"][0][1]["u"] == 1
    assert checkpoint["state"]["deals"][0][1]["state"] == "begun"


def test_checkpoint_corruption_and_capacity_mismatch_are_rejected() -> None:
    book = ledger(order_capacity=2)
    checkpoint = book.snapshot()
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay([], snapshot=checkpoint, order_capacity=3)
    checkpoint["state"]["seq"] += 1
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay([], snapshot=checkpoint)


def test_checkpoint_tail_matches_full_replay_at_seeded_points() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    snapshots = []
    rng = random.Random(7934)
    for index in range(30):
        key = order(str(index))
        key, admission = admit_key(book, key, 1, 100, 100)
        records.append(admission)
        if rng.randrange(2):
            snapshots.append((len(records), book.snapshot()))
        records.append(book.terminal(key, 0))
        if rng.randrange(2):
            snapshots.append((len(records), book.snapshot()))
    full = PendingExposureLedger.replay(records)
    assert snapshots
    for offset, snapshot in snapshots:
        restored = PendingExposureLedger.replay(records[offset:], snapshot=snapshot)
        assert restored.snapshot() == full.snapshot()


def test_issued_ids_increase_across_checkpoint_replay_and_restarts() -> None:
    book = PendingExposureLedger(order_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    records.append(admission)
    records.append(book.terminal(first, 0))
    checkpoint = book.snapshot()
    second, admission = admit_key(book, order("second"), 1, 10, 10)
    records.append(admission)
    records.append(book.terminal(second, 0))
    assert second[4] == first[4] + 1
    full = PendingExposureLedger.replay(records, order_capacity=1)
    tail = PendingExposureLedger.replay(records[4:], snapshot=checkpoint)
    assert tail.snapshot() == full.snapshot()
    full.complete_recovery()
    tail.complete_recovery()
    third_full, _ = admit_key(full, order("third"), 1, 10, 10)
    third_tail, _ = admit_key(tail, order("third"), 1, 10, 10)
    assert third_full == third_tail
    assert third_full[4] == second[4] + 1


def test_oldest_eligible_reclamation_skips_live_orders_and_reconsiders_them() -> None:
    book = ledger(order_capacity=3)
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    third, _ = admit_key(book, order("third"), 1, 10, 10)
    book.terminal(third, 0)
    book.terminal(second, 0)
    fourth, _ = admit_key(book, order("fourth"), 1, 10, 10)
    assert first in book.orders
    assert second not in book.orders
    assert third in book.orders
    book.terminal(first, 0)
    fifth, _ = admit_key(book, order("fifth"), 1, 10, 10)
    assert first not in book.orders
    assert third in book.orders
    assert fourth in book.orders
    assert fifth in book.orders
    assert book.sums("a", "s", "X", "BUY") == (2, 0)


def test_reclaimed_reports_and_deals_do_not_change_exposure() -> None:
    book = ledger(order_capacity=1)
    first, _ = admit_key(book, order("first"), 2, 10, 10)
    book.observe_deal(first, "d", 1)
    begin = book.begin_apply(first, "d")
    assert begin is not None
    book.finish_apply(first, "d", begin["seq"])
    book.terminal(first, 1)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    assert first not in book.orders
    assert book.terminal(first, 999) is None
    assert book.ack(first, cumulative=999) is None
    assert book.observe_deal(first, "late-or-duplicate", 999) is None
    assert book.duplicate_count == 3
    assert book.position("a", "s", "X") == 1
    assert book.sums("a", "s", "X", "BUY") == (1, 0)
    assert second in book.orders
    assert not book.frozen("a", "X")


def test_resolved_orphan_and_deal_slots_are_reclaimed_after_terminal() -> None:
    book = ledger(order_capacity=1, deal_capacity=1, incident_capacity=1)
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    orphan = book.orphan("a", "X", "old-deal", 1)
    assert orphan is not None
    book.observe_deal(first, "old-deal", 1)
    book.resolve_orphan(orphan["seq"], "old-deal")
    begin = book.begin_apply(first, "old-deal")
    assert begin is not None
    book.finish_apply(first, "old-deal", begin["seq"])
    book.terminal(first, 1)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    book.observe_deal(second, "new-deal", 1)
    assert book.sums("a", "s", "X", "BUY") == (0, 1)
    assert book.position("a", "s", "X") == 1
    assert not book.frozen("a", "X")


def test_reclaimed_alias_window_is_dated_bounded_and_replayed() -> None:
    book = PendingExposureLedger(order_capacity=1, reclaimed_alias_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    records.append(admission)
    records.append(book.ack(first, alias="broker-id", trade_date="2026-12-03"))
    records.append(book.terminal(first, 0))
    second, admission = admit_key(book, order("second"), 1, 10, 10)
    records.append(admission)
    assert book.observe_alias_deal("2026-12-03", "broker-id", "a", "X", "late", 1) is None
    assert not book.frozen("a", "X")
    records.append(book.ack(second, alias="broker-id", trade_date="2026-12-04"))
    checkpoint = book.snapshot()
    records.append(book.terminal(second, 0))
    third, admission = admit_key(book, order("third"), 1, 10, 10)
    records.append(admission)
    assert book.observe_alias_deal("2026-12-04", "broker-id", "a", "X", "late", 1) is None
    assert book.duplicate_count == 2
    assert not book.frozen("a", "X")
    full = PendingExposureLedger.replay(records, order_capacity=1, reclaimed_alias_capacity=1)
    tail = PendingExposureLedger.replay(records[7:], snapshot=checkpoint)
    assert tail.snapshot() == full.snapshot()
    full.complete_recovery()
    orphan = full.observe_alias_deal("2026-12-03", "broker-id", "a", "X", "expired", 1)
    assert orphan is not None
    assert full.frozen("a", "X")
    assert third in full.orders
    assert full.sums("a", "s", "X", "BUY") == (1, 0)


def test_expired_alias_report_freezes_until_exact_explicit_resolution() -> None:
    book = ledger(order_capacity=1, reclaimed_alias_capacity=1)
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    book.ack(first, alias="old", trade_date="2026-12-04")
    book.terminal(first, 0)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    assert book.alias_report("2026-12-04", "old", "a", "X", 0) is None
    book.ack(second, alias="new", trade_date="2026-12-04")
    book.terminal(second, 0)
    admit_key(book, order("third"), 1, 10, 10)
    incident = book.alias_report("2026-12-04", "old", "a", "X", 0)
    assert incident is not None
    assert book.frozen("a", "X")
    with pytest.raises(ExposureError):
        book.resolve_fault(incident["seq"])
    with pytest.raises(ExposureError):
        book.resolve_alias_report(incident["seq"], "2026-12-04", "wrong")
    assert book.frozen("a", "X")
    book.resolve_alias_report(incident["seq"], "2026-12-04", "old")
    assert not book.frozen("a", "X")
    assert book.sums("a", "s", "X", "BUY") == (1, 0)


@pytest.fixture
def reclaimed_alias_orphan() -> tuple:
    book = PendingExposureLedger(order_capacity=1, reclaimed_alias_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, record = admit_key(book, order("first"), 1, 10, 10)
    records.extend((record, book.ack(first, "old", trade_date="2026-12-04")))
    records.append(book.observe_deal(first, "d1", 1))
    begin = book.begin_apply(first, "d1")
    assert begin is not None
    records.extend((begin, book.finish_apply(first, "d1", begin["seq"]), book.terminal(first, 1)))
    second, record = admit_key(book, order("second"), 1, 10, 10)
    records.extend((record, book.ack(second, "recent", trade_date="2026-12-04"), book.terminal(second, 0)))
    current, record = admit_key(book, order("third"), 1, 10, 10)
    records.append(record)
    orphan = book.observe_alias_deal("2026-12-04", "old", "a", "X", "d1", 1)
    assert orphan is not None
    records.append(orphan)
    assert first not in book.orders
    assert book.frozen("a", "X") and book.frozen("b", "X")
    assert book.observe_deal(first, "d1", 1) is None
    return book, records, first, current, orphan["seq"]


def test_reclaimed_orphan_exact_attribution_survives_restarts_without_double_booking(
    reclaimed_alias_orphan: tuple,
) -> None:
    book, records, first, current, incident = reclaimed_alias_orphan
    for restart in range(3):
        book = PendingExposureLedger.replay(
            json.loads(json.dumps(records)), order_capacity=1, reclaimed_alias_capacity=1
        )
        with pytest.raises(ExposureError, match="unresolved recovery incidents"):
            book.complete_recovery()
        before = book.snapshot()
        resolution = book.resolve_reclaimed_orphan(incident, "d1", first, 1)
        records.append(resolution)
        full = PendingExposureLedger.replay(records, order_capacity=1, reclaimed_alias_capacity=1)
        tail = PendingExposureLedger.replay([resolution], snapshot=before)
        assert full.snapshot() == tail.snapshot() == book.snapshot()
        records.append(book.complete_recovery())
        assert not book.frozen("a", "X") and not book.frozen("b", "X")
        assert book.position("a", "s", "X") == book.strategy_position("s", "X") == 1
        assert book.sums("a", "s", "X", "BUY") == book.total_sums("s", "X", "BUY") == (1, 0)
        assert not book.deals and not book._orphans and book._deal_slots == 0
        assert book.next_order_id == 4
        assert book.begin_apply(first, "d1") is None
        with pytest.raises(ExposureError):
            book.resolve_reclaimed_orphan(incident, "d1", first, 1)
        if restart < 2:
            orphan = book.observe_alias_deal("2026-12-04", "old", "a", "X", "d1", 1)
            assert orphan is not None and orphan["seq"] > incident
            records.append(orphan)
            incident = orphan["seq"]
    records.append(book.terminal(current, 0))
    newest, record = admit_key(book, order("fourth"), 1, 10, 10)
    records.append(record)
    assert newest[4] == 4 and book.next_order_id == 5
    assert (
        PendingExposureLedger.replay(records, order_capacity=1, reclaimed_alias_capacity=1).snapshot()
        == book.snapshot()
    )


@pytest.mark.parametrize("mismatch", ["incident", "deal", "qty", "bool_qty", "account", "symbol", "active", "future"])
def test_reclaimed_orphan_rejects_inexact_attribution_without_releasing_freeze(
    reclaimed_alias_orphan: tuple, mismatch: str
) -> None:
    book, _, first, current, incident = reclaimed_alias_orphan
    key = first
    deal_id = "d1"
    qty = 1
    token = incident
    if mismatch == "incident":
        token -= 1
    elif mismatch == "deal":
        deal_id = "wrong"
    elif mismatch == "qty":
        qty = 2
    elif mismatch == "bool_qty":
        qty = True
    elif mismatch == "account":
        key = ("other", *first[1:])
    elif mismatch == "symbol":
        key = (*first[:2], "Y", *first[3:])
    elif mismatch == "active":
        key = current
    else:
        key = (*first[:4], book.next_order_id)
    before = book.snapshot()
    with pytest.raises(ExposureError):
        book.resolve_reclaimed_orphan(token, deal_id, key, qty)
    assert book.snapshot() == before
    assert book.frozen("a", "X") and book.frozen("b", "X")


def test_reclaimed_orphan_resolution_preserves_other_incident_and_attributed_deal(
    reclaimed_alias_orphan: tuple,
) -> None:
    book, _, first, current, incident = reclaimed_alias_orphan
    second = book.orphan("a", "X", "other", 1)
    assert second is not None
    book.resolve_reclaimed_orphan(incident, "d1", first, 1)
    assert book.frozen("a", "X") and book._deal_slots == 1
    book.observe_deal(current, "other", 1)
    before = book.snapshot()
    with pytest.raises(ExposureError):
        book.resolve_reclaimed_orphan(second["seq"], "other", first, 1)
    assert book.snapshot() == before
    assert book.orders[current].unresolved_orphans == 1
    book.resolve_orphan(second["seq"], "other")
    assert not book.frozen("a", "X")
    assert book._deal_slots == 1 and book.sums("a", "s", "X", "BUY") == (0, 1)


@pytest.mark.parametrize("mode", ["missing_terminal_cumulative", "unapplied_fill"])
def test_reclamation_preserves_orders_with_unresolved_exposure(mode: str) -> None:
    book = ledger(order_capacity=1)
    first, _ = admit_key(book, order("first"), 2, 10, 10)
    if mode == "missing_terminal_cumulative":
        book.terminal(first)
        expected = (2, 0)
    else:
        book.observe_deal(first, "d", 1)
        book.terminal(first, 1)
        expected = (0, 1)
    with pytest.raises(ExposureLimitError):
        book.admit(order("second"), 1, 10, 10)
    assert first in book.orders
    assert book.sums("a", "s", "X", "BUY") == expected
    assert book.frozen("a", "X")


def test_live_order_id_with_wrong_scope_cannot_be_mistaken_for_reclaimed() -> None:
    book = ledger(order_capacity=2)
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    forged = ("other-account", *first[1:])
    with pytest.raises(ExposureError):
        book.observe_deal(forged, "d", 1)
    assert book.frozen("a", "X")
    assert book.position("a", "s", "X") == 0
    assert book.sums("a", "s", "X", "BUY") == (1, 0)


def test_recently_reclaimed_alias_cannot_be_reassigned_on_same_trade_date() -> None:
    book = ledger(order_capacity=1, reclaimed_alias_capacity=2)
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    book.ack(first, alias="shared", trade_date="2026-12-04")
    book.terminal(first, 0)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    with pytest.raises(ExposureError):
        book.ack(second, alias="shared", trade_date="2026-12-04")
    assert book.sums("a", "s", "X", "BUY") == (1, 0)
    assert book.frozen("a", "X")


def test_sent_order_id_is_never_reissued_after_crash_replay() -> None:
    book = PendingExposureLedger(order_capacity=2)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    records.append(admission)
    records.append(book.mark_sent(first))
    restarted = PendingExposureLedger.replay(records, order_capacity=2)
    restarted.complete_recovery()
    second, _ = admit_key(restarted, order("second"), 1, 10, 10)
    assert second[4] > first[4]
    assert first in restarted.orders
    assert restarted.sums("a", "s", "X", "BUY") == (2, 0)


def test_replay_rejects_tampered_issued_order_id() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    _, admission = admit_key(book, order("first"), 1, 10, 10)
    admission["order_id"] += 1
    records.append(admission)
    with pytest.raises(ExposureError):
        PendingExposureLedger.replay(records)


def test_seeded_reclamation_matches_oldest_eligible_reference() -> None:
    rng = random.Random(49701)
    book = ledger(order_capacity=20)
    active = set()
    eligible = set()
    for index in range(20):
        key, _ = admit_key(book, order(str(index)), 1, 100, 100)
        active.add(key)
    for index in range(500):
        for _ in range(rng.randint(1, 3)):
            if active:
                key = rng.choice(sorted(active, key=lambda candidate: candidate[4]))
                active.remove(key)
                book.terminal(key, 0)
                eligible.add(key)
        expected = min(eligible, key=lambda candidate: candidate[4])
        new, _ = admit_key(book, order(str(index + 20)), 1, 100, 100)
        eligible.remove(expected)
        active.add(new)
        assert expected not in book.orders
        assert set(book.orders) == active | eligible
        assert book.sums("a", "s", "X", "BUY") == (len(active), 0)


def test_checkpoint_restore_does_not_share_aggregate_lists() -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    checkpoint = book.snapshot()
    restored = PendingExposureLedger.replay([], snapshot=checkpoint)
    restored.terminal(key, 1)
    assert checkpoint == book.snapshot()
    again = PendingExposureLedger.replay([], snapshot=checkpoint)
    assert again.sums("a", "s", "X", "BUY") == (2, 0)


def test_checkpoint_restore_does_not_share_order_deal_lists() -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    checkpoint = book.snapshot()
    restored = PendingExposureLedger.replay([], snapshot=checkpoint)
    restored.observe_deal(key, "new", 1)
    assert checkpoint == book.snapshot()
    assert restored.orders[key].deals == ["new"]


@pytest.mark.parametrize("cumulative", [False, 0.0, -1, 2**63])
def test_terminal_duplicate_validates_integer_cumulative(cumulative: int) -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 1, 10, 10)
    book.terminal(key, 0)
    with pytest.raises(ExposureError):
        book.terminal(key, cumulative)
    assert book.frozen("a", "X")
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


@pytest.mark.parametrize("new_qty", [True, 1.0])
def test_amend_confirmation_requires_integer_quantity(new_qty: int) -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    amend = book.amend_reserve(key, 1, 10, 10)
    with pytest.raises(ExposureError):
        book.amend_confirm(key, new_qty, amend["seq"])
    assert book.orders[key].q == 2
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.frozen("a", "X")


@pytest.mark.parametrize("method", ["observe_deal", "orphan", "observe_alias_deal"])
@pytest.mark.parametrize("deal_id", [1, ["bad"], {"bad": "id"}])
def test_deal_identity_requires_string_and_freezes_scope(method: str, deal_id: str) -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    with pytest.raises(ExposureError):
        if method == "observe_deal":
            book.observe_deal(key, deal_id, 1)
        elif method == "observe_alias_deal":
            book.observe_alias_deal("2026-12-04", "unknown", "a", "X", deal_id, 1)
        else:
            book.orphan("a", "X", deal_id, 1)
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.frozen("a", "X")


@pytest.mark.parametrize("capacity", ["order_capacity", "bucket_capacity", "alias_capacity", "deal_capacity"])
def test_capacity_reclaims_owned_metadata_and_replays_every_checkpoint(capacity: str) -> None:
    capacities = {capacity: 1}
    book = PendingExposureLedger(**capacities)
    records = []
    checkpoints = []

    def save(record: dict | None) -> None:
        assert record is not None
        records.append(record)
        checkpoints.append(book.snapshot())

    save(book.set_strategy_position("s", "X", 0))
    save(book.set_position("a", "s", "X", 0))
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    save(admission)
    save(book.ack(first, "old", trade_date="2026-12-04"))
    save(book.observe_deal(first, "old-deal", 1))
    begin = book.begin_apply(first, "old-deal")
    save(begin)
    assert begin is not None
    save(book.finish_apply(first, "old-deal", begin["seq"]))
    save(book.terminal(first, 1))
    second, admission = admit_key(book, order("second", "SELL"), 1, 10, 10)
    save(admission)
    save(book.ack(second, "new", trade_date="2026-12-04"))
    save(book.observe_deal(second, "new-deal", 1))
    assert first not in book.orders
    assert "old-deal" not in book.deals
    assert ("2026-12-04", "old") not in book.aliases
    assert book._bucket_owners == {second[:4]: 1}
    assert book._total_owners == {("s", "X", "SELL"): 1}
    assert book.position("a", "s", "X") == 1
    assert book.sums("a", "s", "X", "SELL") == (0, 1)
    full = PendingExposureLedger.replay(records, **capacities)
    assert full.snapshot() == book.snapshot()
    for offset, checkpoint in enumerate(checkpoints, start=1):
        tail = PendingExposureLedger.replay(records[offset:], snapshot=checkpoint)
        assert tail.snapshot() == full.snapshot()


@pytest.mark.parametrize("capacity", ["bucket_capacity", "alias_capacity", "deal_capacity"])
def test_capacity_fault_replays_evictions_before_rejection(capacity: str) -> None:
    capacities = {capacity: 2 if capacity == "bucket_capacity" else 1}
    book = PendingExposureLedger(**capacities)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    records.append(book.set_position("b", "s", "X", 0))
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    records.extend([admission, book.terminal(first, 0)])
    live, admission = admit_key(book, order("live"), 2, 10, 10)
    records.append(admission)
    second, admission = admit_key(book, order("second", account="b"), 1, 10, 10)
    records.append(admission)
    if capacity == "alias_capacity":
        records.append(book.ack(live, "live", trade_date="2026-12-04"))
    elif capacity == "deal_capacity":
        records.append(book.observe_deal(live, "live-deal", 1))
    checkpoint = book.snapshot()
    with pytest.raises(ExposureLimitError) as failure:
        if capacity == "bucket_capacity":
            book.admit(order("sell", "SELL"), 1, 10, 10)
        elif capacity == "alias_capacity":
            book.ack(second, "new", trade_date="2026-12-04")
        else:
            book.observe_deal(second, "new-deal", 1)
    assert failure.value.record is not None
    fault = failure.value.record
    assert fault["args"][-1] == (first[4],)
    records.append(fault)
    assert first not in book.orders
    assert live in book.orders and second in book.orders
    assert book.frozen("a", "X")
    full = PendingExposureLedger.replay(records, **capacities)
    tail = PendingExposureLedger.replay([fault], snapshot=checkpoint)
    assert full.snapshot() == tail.snapshot() == book.snapshot()


def test_bound_alias_orphan_prevents_reclamation_until_exact_resolution() -> None:
    book = PendingExposureLedger(alias_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, admission = admit_key(book, order("first"), 1, 10, 10)
    records.append(admission)
    second, admission = admit_key(book, order("second"), 1, 10, 10)
    records.append(admission)
    orphan = book.alias_report("2026-12-04", "old", "a", "X", 1)
    assert orphan is not None
    records.append(orphan)
    records.append(book.ack(first, "old", trade_date="2026-12-04"))
    assert book.ack(first, "old", trade_date="2026-12-04") is None
    assert book.orders[first].unresolved_orphans == 1
    records.append(book.terminal(first, 0))
    checkpoint = book.snapshot()
    with pytest.raises(ExposureLimitError) as failure:
        book.ack(second, "new", trade_date="2026-12-04")
    assert failure.value.record is not None
    records.append(failure.value.record)
    assert first in book.orders
    assert book.aliases[("2026-12-04", "old")] == first
    records.append(book.resolve_fault(failure.value.record["seq"]))
    records.append(book.resolve_alias_report(orphan["seq"], "2026-12-04", "old"))
    records.append(book.ack(second, "new", trade_date="2026-12-04"))
    assert first not in book.orders
    assert not book.frozen("a", "X")
    full = PendingExposureLedger.replay(records, alias_capacity=1)
    tail = PendingExposureLedger.replay(records[7:], snapshot=checkpoint)
    assert tail.snapshot() == full.snapshot() == book.snapshot()


@pytest.mark.parametrize("account,symbol", [("b", "X"), ("a", "Y")])
def test_alias_binding_rejects_conflicting_orphan_attribution(account: str, symbol: str) -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 1, 10, 10)
    incident = book.alias_report("2026-12-04", "broker", account, symbol, 0)
    assert incident is not None
    with pytest.raises(ExposureError):
        book.ack(key, "broker", trade_date="2026-12-04")
    assert ("2026-12-04", "broker") not in book.aliases
    assert book.orders[key].unresolved_orphans == 0
    assert book.frozen("a", "X")


def test_order_id_exhaustion_freezes_without_reusing_last_identity() -> None:
    book = ledger(order_capacity=1)
    book.next_order_id = MAX_QTY
    last, _ = admit_key(book, order("last"), 1, 10, 10)
    book.terminal(last, 0)
    checkpoint = book.snapshot()
    with pytest.raises(ExposureLimitError) as failure:
        book.admit(order("overflow"), 1, 10, 10)
    assert last[4] == MAX_QTY
    assert book.next_order_id == MAX_QTY + 1
    assert list(book.orders) == [last]
    assert book.frozen("a", "X")
    assert failure.value.record is not None
    restored = PendingExposureLedger.replay([failure.value.record], snapshot=checkpoint)
    assert restored.snapshot() == book.snapshot()


@pytest.mark.parametrize("first_id", [255, 65535, 2**32 - 1, 2**56 - 1, MAX_QTY - 1])
def test_reclamation_selects_oldest_across_radix_boundaries(first_id: int) -> None:
    book = ledger(order_capacity=2)
    book.next_order_id = first_id
    first, _ = admit_key(book, order("first"), 1, 10, 10)
    second, _ = admit_key(book, order("second"), 1, 10, 10)
    book.terminal(second, 0)
    book.terminal(first, 0)
    restored = PendingExposureLedger.replay([], snapshot=book.snapshot())
    assert restored._evict_one() == first[4]
    assert restored._evict_one() == second[4]
    assert restored._evict_one() is None
    assert not restored._eligible.nodes


def test_known_alias_reports_route_cumulative_and_deals_durably() -> None:
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    key, admission = admit_key(book, order("first"), 2, 10, 10)
    records.extend([admission, book.ack(key, "broker", trade_date="2026-12-04")])
    records.append(book.alias_report("2026-12-04", "broker", "a", "X", 1))
    assert book.sums("a", "s", "X", "BUY") == (1, 1)
    records.append(book.observe_alias_deal("2026-12-04", "broker", "a", "X", "d", 1))
    assert book.sums("a", "s", "X", "BUY") == (1, 1)
    records.append(book.terminal(key, 1))
    assert book.alias_report("2026-12-04", "broker", "a", "X", 1) is None
    begin = book.begin_apply(key, "d")
    assert begin is not None
    records.extend([begin, book.finish_apply(key, "d", begin["seq"])])
    restored = PendingExposureLedger.replay(records)
    assert restored.snapshot() == book.snapshot()
    assert book.position("a", "s", "X") == 1
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


@pytest.mark.parametrize("method", ["alias_report", "observe_alias_deal"])
def test_known_alias_report_rejects_wrong_account(method: str) -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    book.ack(key, "broker", trade_date="2026-12-04")
    with pytest.raises(ExposureError):
        if method == "alias_report":
            book.alias_report("2026-12-04", "broker", "b", "X", 1)
        else:
            book.observe_alias_deal("2026-12-04", "broker", "b", "X", "d", 1)
    assert book.sums("a", "s", "X", "BUY") == (2, 0)
    assert book.frozen("a", "X")


def test_unknown_alias_keeps_known_deal_deduplicated_and_freezes() -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    book.observe_deal(key, "d", 1)
    incident = book.observe_alias_deal("2026-12-04", "unknown", "a", "X", "d", 1)
    assert incident is not None
    assert book.alias_report("2026-12-04", "unknown", "a", "X") is None
    assert book.sums("a", "s", "X", "BUY") == (1, 1)
    assert book.frozen("a", "X")
    with pytest.raises(ExposureError):
        book.alias_report("2026-12-04", "unknown", "a", "X", 1)
    assert book.sums("a", "s", "X", "BUY") == (1, 1)


@pytest.mark.parametrize("capacity", ["order_capacity", "reclaimed_alias_capacity"])
@pytest.mark.parametrize("value", [0, -1, True])
def test_capacity_configuration_requires_positive_integers(capacity: str, value: int) -> None:
    with pytest.raises(ValueError):
        PendingExposureLedger(**{capacity: value})


@pytest.mark.parametrize("scope", [(), ("a", "s", "X", "INVALID"), ("", "s", "X", "BUY")])
def test_malformed_admission_scope_freezes_without_issuing_id(scope: tuple) -> None:
    book = ledger()
    with pytest.raises(ExposureError):
        book.admit(scope, 1, 10, 10)
    assert book.next_order_id == 1
    assert not book.orders
    assert book.frozen("a", "X")


def test_uninitialized_position_and_zero_quantity_do_not_issue_order_ids() -> None:
    book = PendingExposureLedger()
    with pytest.raises(ExposureLimitError, match="position not initialized"):
        book.admit(order("unknown"), 1, 10, 10)
    with pytest.raises(ExposureLimitError, match="quantity must be positive"):
        book.admit(order("zero"), 0, 10, 10)
    assert not book.orders
    assert book.next_order_id == 1


def test_uncertain_apply_forbids_cross_account_reduce_only_until_resolved() -> None:
    book = PendingExposureLedger()
    book.set_strategy_position("s", "X", 10)
    book.set_position("a", "s", "X", 5)
    book.set_position("b", "s", "X", 5)
    key, _ = admit_key(book, order("exit", "SELL"), 1, 10, 10)
    book.observe_deal(key, "d", 1)
    begin = book.begin_apply(key, "d")
    assert begin is not None
    with pytest.raises(ExposureLimitError):
        book.admit(order("other-exit", "SELL", "b"), 1, 10, 10, reduce_only=True)
    assert book.sums("b", "s", "X", "SELL") == (0, 0)
    book.fail_apply(key, "d", begin["seq"])
    book.admit(order("other-exit", "SELL", "b"), 1, 10, 10, reduce_only=True)
    assert book.sums("b", "s", "X", "SELL") == (1, 0)


@pytest.mark.parametrize("position,qty", [(MAX_QTY, 1), (0, MAX_QTY)])
def test_admission_overflow_preserves_exposure_and_freezes(position: int, qty: int) -> None:
    book = ledger(position)
    if not position:
        book.admit(order("full"), qty, MAX_QTY, MAX_QTY)
    before = book.sums("a", "s", "X", "BUY")
    with pytest.raises(ExposureError, match="arithmetic overflow"):
        book.admit(order("overflow"), 1, MAX_QTY, MAX_QTY)
    assert book.sums("a", "s", "X", "BUY") == before
    assert book.frozen("a", "X")


def test_parallel_apply_incidents_stay_frozen_until_both_outcomes_known() -> None:
    book = ledger()
    key, _ = admit_key(book, order("first"), 2, 10, 10)
    book.observe_deal(key, "d1", 1)
    book.observe_deal(key, "d2", 1)
    first = book.begin_apply(key, "d1")
    second = book.begin_apply(key, "d2")
    assert first is not None and second is not None
    book.finish_apply(key, "d1", first["seq"])
    assert book.frozen("a", "X")
    book.mark_unknown(key, "d2", second["seq"])
    assert book.mark_unknown(key, "d2", second["seq"]) is None
    with pytest.raises(ExposureError):
        book.fail_apply(key, "d2", second["seq"])
    with pytest.raises(ExposureError):
        book.resolve(key, "d2", second["seq"], applied=1)
    book.resolve(key, "d2", second["seq"], applied=True)
    assert not book.frozen("a", "X")
    assert book.position("a", "s", "X") == 2
    assert book.sums("a", "s", "X", "BUY") == (0, 0)


def test_fifo_drains_full_chunk_and_open_tail():
    from hft_platform.risk import pending_exposure as pe

    rows = [("date", str(i)) for i in range(pe.FIFO_CHUNK + 1)]
    fifo = pe._ChunkedFifo(rows)
    assert [fifo.popleft() for _ in rows] == rows
    assert not fifo
    with pytest.raises(ExposureError, match="handoff"):
        pe._restore_values(iter([object()]))


@pytest.mark.parametrize("field,value", [("v", 1), ("capacities", []), ("seq", -1)])
def test_checksum_valid_but_invalid_checkpoint(field, value):
    from hashlib import sha256

    snapshot = ledger().snapshot()
    if field == "v":
        snapshot[field] = value
    else:
        snapshot["state"][field] = value
        snapshot["sha256"] = sha256(
            json.dumps(snapshot["state"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    with pytest.raises(ExposureError, match="checkpoint"):
        PendingExposureLedger.replay([], snapshot=snapshot)


@pytest.mark.parametrize(
    "operation,reason",
    [
        (lambda b, k: b.settle_external((), 1), "identity"),
        (lambda b, k: b.observe_position("", "s", "X", 0), "observed position"),
        (lambda b, k: b.settle_external(k, 6), "contradictory"),
        (lambda b, k: b._change(k, -6, 0), "underflow"),
        (lambda b, k: b.revalidate_marked(k, 10, 10, False), "reservation changed"),
        (lambda b, k: b.amend_reserve(k, 0, 10, 10), "invalid amend"),
        (lambda b, k: b.amend_confirm(k, 4, 1), "confirmation"),
        (lambda b, k: b.ack(k, "alias"), "dated broker alias"),
        (lambda b, k: b.complete_recovery(), "not active"),
    ],
)
def test_contradictory_exposure_inputs(operation, reason):
    book = ledger()
    key, _ = admit_key(book, order("one"), 5, 10, 10)
    with pytest.raises(ExposureError, match=reason):
        operation(book, key)


@pytest.mark.parametrize("observe", [False, True])
def test_account_position_capacity(observe):
    book = ledger(bucket_capacity=1)
    with pytest.raises(ExposureError, match="position capacity"):
        (book.observe_position if observe else book.set_position)("b", "s", "X", 1)


@pytest.mark.parametrize("mode", ["observe", "settle", "apply"])
def test_incomplete_apply_cannot_mix_sources(mode):
    book = ledger()
    key, _ = admit_key(book, order("one"), 5, 10, 10)
    book.observe_deal(key, "d", 2)
    begin = book.begin_apply(key, "d")
    with pytest.raises(ExposureError, match="unfinished apply|mixed with ledger|exceeds unbooked"):
        if mode == "observe":
            book.observe_position("a", "s", "X", 2)
        elif mode == "settle":
            book.settle_external(key, 2)
        else:
            book.orders[key].u = 1
            book.finish_apply(key, "d", begin["seq"])


@pytest.mark.parametrize("confirm", [True, False])
def test_amend_release_cannot_exceed_remaining_working(confirm):
    book = ledger()
    key, _ = admit_key(book, order("one"), 5, 10, 10)
    qty = 3 if confirm else 7
    amend = book.amend_reserve(key, qty, 10, 10)
    book.orders[key].w = 1
    with pytest.raises(ExposureError, match="amend exceeds working"):
        if confirm:
            book.amend_confirm(key, qty, amend["seq"])
        else:
            book.amend_reject(key, amend["seq"])


def test_repeat_alias_with_new_cumulative_and_reclaimed_settlement():
    book = ledger(order_capacity=1)
    key, _ = admit_key(book, order("one"), 5, 10, 10)
    book.ack(key, "alias", 0, "day")
    book.ack(key, "alias", 1, "day")
    assert book.orders[key].aliases == [("day", "alias")]
    book.observe_deal(key, "d", 1)
    begin = book.begin_apply(key, "d")
    book.finish_apply(key, "d", begin["seq"])
    book.terminal(key, 1)
    book.admit(order("next"), 1, 10, 10)
    assert book.settle_external(key, 1) is None


def test_existing_deal_orphan_resolution_and_alias_capacity():
    book = ledger(incident_capacity=1)
    key, _ = admit_key(book, order("one"), 5, 10, 10)
    book.observe_deal(key, "d", 2)
    assert book.orphan("a", "X", "d", 2) is None
    incident = book.orphan("a", "X", "other", 1)
    book.observe_deal(key, "other", 1)
    assert book.resolve_orphan(incident["seq"], "other")
    book.alias_report("day", "one", "a", "X")
    with pytest.raises(ExposureError, match="incident capacity"):
        book.alias_report("day", "two", "a", "X")


def test_orphan_resolution_rechecks_attribution_after_observation():
    book = ledger()
    key, _ = admit_key(book, order("pending"), 5, 10, 10)
    incident = book.orphan("a", "X", "deal", 2)["seq"]
    book.observe_deal(key, "deal", 2)
    # Simulate inconsistent restored state after the initial attribution check.
    book.deals["deal"].qty = 3
    with pytest.raises(ExposureError, match="orphan attribution mismatch"):
        book.resolve_orphan(incident, "deal")
    assert book.orders[key].unresolved_orphans == 1
    assert book.sums("a", "s", "X", "BUY") == (3, 2)
