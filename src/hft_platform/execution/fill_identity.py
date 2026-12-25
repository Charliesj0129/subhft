"""The identity of one deal, shared by the router's dedup window, the position store and the checkpoint."""

import hashlib
from typing import Any, NamedTuple

FILL_DEDUP_KEY_PREFIX = "v4|"
APPLIED_FILLS_MAX = 4096


class AppliedFills(NamedTuple):
    """Which deals a position book contains.

    ``fills`` maps the digest of each applied deal to its exchange time. ``cut_ns`` is
    the moment the book was last shown equal to the broker's: what traded before it is in
    the book whether listed or not, what traded after it is in the book only if listed.
    """

    cut_ns: int
    fills: dict[str, int]


def fill_dedup_key(fill: Any) -> str:
    """Identity of one deal, for fill dedup (router window and R47's own set).

    ``FillEvent.fill_id`` is the deal's ``seqno``, which is scoped to the ORDER,
    not to the deal: the paper server reissues, at the day-session open, seqnos
    the previous night session already used. A key of the bare ``seqno`` dropped
    five real fills that way (night 06FE0D for R47_MAKER_TMF:33978, then a day
    deal 06FE0D for another order). Keying on the deal's own fields keeps the
    defence the window exists for -- a byte-identical redelivery has the same
    key and is skipped -- while a reissued seqno on another order or at another
    ``match_ts_ns`` is a different key.

    The account is length-prefixed to avoid ambiguous delimiters. Previously
    v3 keys may contain float-rounded nanosecond timestamps, and v2 keys also
    lack account identity; both remain conservative replay guards until evicted.

    Known limit: no exchange_seq on FillEvent; same-price, same-ts partials of a
    multi-lot order collide (R47: 1 lot).
    """
    return (
        f"{FILL_DEDUP_KEY_PREFIX}{len(fill.account_id)}:{fill.account_id}|{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}"
        f"|{fill.match_ts_ns}|{fill.fill_id}"
    )


def key_digest(dedup_key: str) -> str:
    """The dedup key without the account number in it, for files."""
    return hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:32]


def fill_digest(fill: Any) -> str:
    """``key_digest`` of the fill's dedup key."""
    return key_digest(fill_dedup_key(fill))
