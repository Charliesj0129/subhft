"""Branch tests for order/explanation.py: unknown keys, sweep races, sink-less emit."""

from __future__ import annotations

import time

from hft_platform.order.explanation import OrderExplanation, OrderExplanationAssembler


def _assembler(sink=None, **kwargs) -> OrderExplanationAssembler:
    return OrderExplanationAssembler(
        loop_id="loop_v1",
        strategy_version="v1",
        config_hash="cfg",
        git_sha="sha",
        data_session_id="sess",
        sink=sink,
        **kwargs,
    )


def _register(asm: OrderExplanationAssembler, key: str) -> None:
    asm.on_intent(client_order_id=key, trace_id=f"trace-{key}", strategy_id="r47", symbol="TMFL6")


def test_signals_for_unknown_order_are_dropped_without_creating_entry():
    emitted: list[OrderExplanation] = []
    asm = _assembler(sink=emitted.append)

    asm.on_command(client_order_id="ghost", command_payload={"qty": 1})
    asm.on_risk_decision(client_order_id="ghost", decision_payload={"approved": True})
    asm.on_fill(client_order_id="ghost", fill_payload={"qty": 1})
    asm.on_cancel(client_order_id="ghost", cancel_payload={"why": "x"})
    asm.on_pnl_after(client_order_id="ghost", pnl_payload={"pnl": 5})

    assert asm.in_flight == 0
    assert asm.on_terminal(client_order_id="ghost", lifecycle_status="filled", ts_emit_ns=1) is None
    assert emitted == []


def test_signals_for_known_order_land_in_emitted_explanation():
    emitted: list[OrderExplanation] = []
    asm = _assembler(sink=emitted.append)
    _register(asm, "r47:1")

    asm.on_risk_decision(client_order_id="r47:1", decision_payload={"approved": True})
    asm.on_cancel(client_order_id="r47:1", cancel_payload={"why": "stale"})
    asm.on_pnl_after(client_order_id="r47:1", pnl_payload={"pnl_scaled": 50_000})
    result = asm.on_terminal(client_order_id="r47:1", lifecycle_status="canceled", ts_emit_ns=99)

    assert result is not None
    assert result.risk_decision == {"approved": True}
    assert result.cancels == [{"why": "stale"}]
    assert result.pnl_after == {"pnl_scaled": 50_000}
    assert result.lifecycle_status == "canceled"
    assert result.ts_emit == 99
    assert emitted == [result]


def test_on_terminal_without_sink_still_returns_explanation():
    asm = _assembler(sink=None)
    _register(asm, "r47:2")

    result = asm.on_terminal(client_order_id="r47:2", lifecycle_status="rejected", ts_emit_ns=5)

    assert result is not None
    assert result.client_order_id == "r47:2"
    assert result.trace_id == "trace-r47:2"
    assert result.lifecycle_status == "rejected"
    assert asm.in_flight == 0


def test_sweep_stale_with_only_fresh_entries_emits_nothing_and_keeps_them():
    emitted: list[OrderExplanation] = []
    asm = _assembler(sink=emitted.append, ttl_s=300.0)
    _register(asm, "r47:3")

    swept = asm.sweep_stale(now_monotonic_ts=time.monotonic() + 100.0, now_ns=10)

    assert swept == 0
    assert asm.in_flight == 1
    assert emitted == []


def test_sweep_stale_skips_entry_a_sink_already_terminated_mid_sweep():
    emitted: list[OrderExplanation] = []
    asm = _assembler(ttl_s=300.0)

    def _sink(explanation: OrderExplanation) -> None:
        emitted.append(explanation)
        if explanation.client_order_id == "r47:old_a":
            asm.on_terminal(client_order_id="r47:old_b", lifecycle_status="filled", ts_emit_ns=77)

    asm._sink = _sink
    _register(asm, "r47:old_a")
    _register(asm, "r47:old_b")

    asm.sweep_stale(now_monotonic_ts=time.monotonic() + 1_000.0, now_ns=10)

    by_key = {e.client_order_id: e for e in emitted}
    assert sorted(by_key) == ["r47:old_a", "r47:old_b"]
    assert len(emitted) == 2
    assert by_key["r47:old_a"].lifecycle_status == "incomplete"
    assert by_key["r47:old_b"].lifecycle_status == "filled"
    assert asm.in_flight == 0


def test_eviction_skips_entry_that_vanished_between_scan_and_pop():
    emitted: list[OrderExplanation] = []

    class _VanishingDict(dict):
        def pop(self, key, *default):
            super().pop(key, None)
            return None

    asm = _assembler(sink=emitted.append, max_in_flight=1)
    asm._pending = _VanishingDict()
    _register(asm, "r47:first")

    _register(asm, "r47:second")

    assert emitted == []
    assert list(asm._pending) == ["r47:second"]


def test_eviction_promotes_oldest_to_incomplete_when_at_capacity():
    emitted: list[OrderExplanation] = []
    asm = _assembler(sink=emitted.append, max_in_flight=1)
    _register(asm, "r47:first")

    _register(asm, "r47:second")

    assert [e.client_order_id for e in emitted] == ["r47:first"]
    assert emitted[0].lifecycle_status == "incomplete"
    assert asm.in_flight == 1
