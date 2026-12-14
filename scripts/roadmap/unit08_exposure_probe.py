"""Aggregate reduce-only exposure probe: HALT, position +1, two sells against it.

HFT_PENDING_LEDGER=enforce (the probe default) routes every sell through the same
SharedAdmission both order paths use, so only one of the two is approved and the
position never crosses flat. HFT_PENDING_LEDGER=off runs StormGuard alone, which
approves both and exits 1: the exposure the ledger exists to close.
"""

from __future__ import annotations

import os
import sys

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.risk.admission import MODE_ENFORCE, SharedAdmission, pending_ledger_mode
from hft_platform.risk.storm_guard import StormGuard

POSITION = 1
ACCOUNT = "unit08-probe"


def _command(intent: OrderIntent) -> OrderCommand:
    return OrderCommand(cmd_id=intent.intent_id, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.HALT)


def main() -> None:
    mode = pending_ledger_mode(os.getenv("HFT_PENDING_LEDGER") or MODE_ENFORCE)
    guard = StormGuard(position_provider=lambda _symbol, _strategy: POSITION)
    guard.trigger_halt("unit08 aggregate exposure probe")
    shared: SharedAdmission | None = None
    if mode == MODE_ENFORCE:
        shared = SharedAdmission(
            account_provider=lambda: ACCOUNT,
            position_provider=lambda _symbol, _strategy: POSITION,
            limit_provider=lambda _strategy: POSITION,
            reduce_only_provider=lambda _strategy: guard.state == StormGuardState.HALT,
        )
    approvals = 0
    commands: list[OrderCommand] = []
    for intent_id in (1, 2):
        intent = OrderIntent(intent_id, "s", "X", IntentType.NEW, Side.SELL, 10000, 1)
        command = _command(intent)
        approved = guard.validate(intent)[0]
        if approved and shared is not None:
            approved = shared.admit(command)[0]
        if approved:
            commands.append(command)
        approvals += int(approved)

    position_after_all_fills = POSITION - approvals
    sys.stdout.write(
        f"mode={mode} orders=2 approved={approvals} "
        f"initial_position={POSITION} position_after_all_fills={position_after_all_fills}\n"
    )
    if shared is not None:
        # Rejecting both orders or skipping the reservation would also leave
        # zero pending after fills. Verify the intermediate state explicitly.
        if [cmd.cmd_id for cmd in commands] != [1] or shared.pending_quantities("X", "s") != (0, POSITION):
            raise SystemExit(1)
        for command in commands:
            if shared.mark_sent(command.cmd_id) is not True:
                raise SystemExit(1)
            shared.fill_applied(command.cmd_id, command.intent.qty)
        pending = shared.pending_quantities("X", "s")
        sys.stdout.write(f"pending_after_fills={pending} reserved={len(shared)}\n")
        if pending != (0, 0) or len(shared) != 0:
            raise SystemExit(1)
    if position_after_all_fills != 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
