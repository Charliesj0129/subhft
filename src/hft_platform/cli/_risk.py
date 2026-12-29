"""Risk management CLI commands."""

import getpass
import sys

from structlog import get_logger

from hft_platform.risk import halt_causes, kill_switch, manual_latches

logger = get_logger(__name__)

# The latch itself lives in hft_platform.risk.kill_switch so the engine's own
# startup gate and this operator surface cannot drift on path or record shape.
_DEFAULT_KILL_SWITCH_PATH = kill_switch.DEFAULT_PATH
_get_kill_switch_path = kill_switch.kill_switch_path


def cmd_risk_halt(args):
    path = kill_switch.activate(args.reason, actor="cli")
    print(f"Kill switch ACTIVATED at {path}")
    print(f"Reason: {args.reason}")


def _actor() -> str:
    return f"cli:{getpass.getuser()}"


def cmd_risk_resume(args):
    """Release the kill switch. Must quote the token ``hft risk status`` printed."""
    path = kill_switch.active_path() or _get_kill_switch_path()
    # No explicit path: a latch left at the legacy location is removed too.
    try:
        released = kill_switch.release(token=args.token, reason=args.reason, actor=_actor())
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if released:
        print(f"Kill switch DEACTIVATED (removed {path})")
        print("The engine applies it on its next supervise tick; HALT then de-escalates through its cooldown.")
    else:
        print(f"No kill switch file found at {path}")


def cmd_risk_status(args):
    path = kill_switch.active_path()
    if path is not None:
        try:
            data = kill_switch.read_payload(path)
            print("Status: ACTIVE")
            print(f"Path:   {path}")
            print(f"Reason: {data.get('reason', 'unknown')}")
            print(f"Actor:  {data.get('actor', 'unknown')}")
            print(f"Time:   {data.get('timestamp_ns', 0)}")
        except Exception:
            print("Status: ACTIVE (file corrupt)")
        print(f"Token:  {kill_switch.current_token()}  (hft risk resume --token ... --reason ...)")
    else:
        print("Status: INACTIVE")
    _print_latches()


def _print_latches() -> None:
    _print_manual_latches()
    causes = halt_causes.stored()
    if not causes:
        print("Halt causes: none")
        return
    print(f"Halt causes ({halt_causes.cause_dir()}):")
    for name, cause in sorted(causes.items()):
        policy = halt_causes.effective_policy(name, cause)
        print(f"  {name}: {cause.reason}  ends={policy}  token={cause.token or '?'}")


def _print_manual_latches() -> None:
    latches = manual_latches.active()
    if not latches:
        print("Manual latches: none")
        return
    tokens = manual_latches.tokens()
    print(f"Manual latches ({manual_latches.latch_dir()}):")
    for name, reason in sorted(latches.items()):
        print(f"  {name}: {reason}  token={tokens.get(name, '?')}")
        for row in manual_latches.reviewed_books(name):
            print(f"    {row.get('symbol')}: platform {row.get('local')}, broker {row.get('broker')}")


def cmd_risk_latches(args):
    _print_latches()


def _confirm_cause(args) -> None:
    """Confirm one halt cause; the running engine is what releases it."""
    try:
        confirmed = halt_causes.confirm(args.latch, token=args.token, reason=args.reason, actor=_actor())
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not confirmed:
        print(f"No latch or halt cause {args.latch} found (hft risk latches)", file=sys.stderr)
        raise SystemExit(1)
    print(f"Halt cause {args.latch} CONFIRMED (audit: {halt_causes.cause_dir() / halt_causes.AUDIT_FILE})")
    print("The engine releases it on its next supervise tick; any other open cause still holds HALT.")


def _confirm_mismatch(args) -> None:
    """A position mismatch ends on the operator's confirmation and on books that agree, never on one of them."""
    try:
        confirmed = manual_latches.confirm(
            args.latch, token=args.token, reason=args.reason, actor=_actor(), adopt_broker=args.adopt_broker
        )
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not confirmed:
        print(f"No manual latch {args.latch} found in {manual_latches.latch_dir()}")
        return
    print(f"Manual latch {args.latch} CONFIRMED (audit: {manual_latches.latch_dir() / manual_latches.AUDIT_FILE})")
    if args.adopt_broker:
        print("The engine cancels its working orders and replaces its positions with the broker's.")
    else:
        print("The platform's positions stay as they are.")
    print("HALT ends once consecutive reconciliations find the books equal; until then only cancels are sent.")


def _replace_damaged(args) -> bool:
    """Swap an unreadable latch record for a readable one that can then be reviewed."""
    try:
        replaced = manual_latches.replace_damaged(args.latch, reason=args.reason, actor=_actor())
    except (OSError, ValueError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if replaced:
        print(f"The damaged record of {args.latch} was replaced; the latch still holds HALT.")
        print("Run `hft risk latches` for its new token, then rearm it again.")
    return replaced


def cmd_risk_rearm(args):
    """Release or confirm one durable stop. The engine sees it on its next supervise tick."""
    cause = halt_causes.stored().get(args.latch)
    if args.latch not in manual_latches.LATCH_NAMES or (cause is not None and cause.token == args.token):
        _confirm_cause(args)
        return
    if manual_latches.tokens().get(args.latch) == args.token and _replace_damaged(args):
        return
    if args.latch == manual_latches.RECONCILIATION_MISMATCH:
        _confirm_mismatch(args)
        return
    try:
        released = manual_latches.release(args.latch, token=args.token, reason=args.reason, actor=_actor())
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if released:
        print(f"Manual latch {args.latch} RELEASED (audit: {manual_latches.latch_dir() / manual_latches.AUDIT_FILE})")
        print("The engine applies it on its next supervise tick; no restart is needed.")
    else:
        print(f"No manual latch {args.latch} found in {manual_latches.latch_dir()}")
