# Compiled hot path

The implementation is in `src/hft_platform/hotpath/`; parity and state-machine
tests live in `tests/unit/hotpath/`. The engine is a compiled alternative to
the Python tick-to-command path, with explicit limits on supported inputs and
configuration.

## Ownership and ordering

`SpscRing` has one logical producer and one logical consumer. Python callers
sharing either side use the ring-owned lock; the kernel owns its side. A
producer writes a slot before publishing `HEAD` with a release store, and the
consumer acquires `HEAD` before reading it. The consumer releases `TAIL` and
the producer acquires it before reusing a slot. A full ring refuses a claim,
so a producer cannot lap an idle consumer. Acquire loads also prevent LLVM
from hoisting cursor reads out of polling loops while the GIL is released.

`clock_reanchor` publishes an odd sequence, uses a release fence before
writing the clock anchor, then publishes the next even sequence. `clock_now`
acquires the sequence, reads the anchor, executes an acquire fence, and
accepts it only if the sequence is unchanged. The fences preserve the intended
ordering of the snapshot around the sequence checks. Rings require x86 and
an invariant TSC; `require_x86` rejects other machine architectures.
When command-ring space falls below the kernel's reserve, R47 pauses for the
update; after space returns, the next update can send the cancels still owed.

## Input and risk boundaries

`QuotePacker` scales each positive price using the symbol scale and
`int(round(float(price) * scale))`, matching the normalizer; TAIFEX futures
use x10000. It compacts non-positive levels and refuses the entire update if
either side has more than five positive levels, whereas the Python normalizer
keeps the longer book. Timestamp parity tests patch `_TS_MAX_LAG_NS` in both
modules because `ingest` imports its value; the future clamp reads the
normalizer's setting.

`RiskPublisher` sends net positions through the feedback ring so the kernel
is the sole writer of `RK_NET`. A failed position push is retried on a later
publish. The daily-loss open flag is cleared before a closing update and set
after its boundary and validity fields; the heartbeat is published last.
Stale control state and reduce-only bypasses go to the Python risk path.

## Order-path safety controls

- HALT: `unit08_halt.raise_halt` raises `ctl[K_SG_STATE]` to `SG_HALT` with an
  atomic signed max (`_intrinsics.atomic_max`), so it never lowers the word.
  `RiskPublisher` installs `StormGuard.set_state_sink`; every
  `StormGuard._transition` (including `trigger_halt`) stores the new state into
  the word under StormGuard's lock before returning, and the per-cycle mirror
  store is taken under the same lock. A `raise_halt` that StormGuard does not
  also hold is lowered by the next StormGuard transition or publish cycle.
- rk rows: `risk.rk_write_row` is a seqlock writer on `RK_VER` (odd while
  writing, release stores); `risk_check_new` snapshots the row between two
  acquire loads, tries `RK_READ_ATTEMPTS` (3) times and then rejects with
  `R_TORN_ROW`. `RK_NET` stays outside the seqlock (kernel-owned).
  `RK_WIDTH` is 16.
- Quantity: the intent buffer carries `IB_QTY` (`push_ib(ib, g, n, kind, side,
  price, qty)`); `emit_intents` prices risk with it and writes it to
  `CMD_QTY` of NEW, SLOW and REJECT rows. R47 still quotes `R47_QTY` = 1 lot.
- Sticky fault: a command row that cannot be written in `emit_intents`
  (cancel, slow intent, reject), a command-space shortfall for the batch, or a
  `push_ib` past the buffer increments `g[G_FAULT]`. While
  `g[G_FAULT] != ctl[K_FAULT_ACK]` every NEW is rejected with `R_FAULTED`;
  cancels still flow. Only `control.reset_fault` (after reconciling live
  orders) acknowledges it. A cancel that `push_ib` could not store leaves the
  side tracked; a NEW that it could not store takes no pending slot.
- Arming: `control.arm_trading(ctl, reconciled=, ledger_enforce=,
  fresh_publish=)` sets `K_TRADING_ENABLED` only when all three are the literal
  `True`; otherwise it stores 0 and returns False. Nothing in `src/` calls it.

Regression tests: `tests/unit/hotpath/test_hotpath_money_safety.py`.

## Parity checks

The order state-machine tests check limits using the pre-step position and
pending counts. They also check that an update carrying `GAP` or `STATE_RESET`
does not change R47's PE or QI widening state. A phantom TTL feedback must not
register a release key: otherwise the later terminal would skip a decrement
for a slot never released. After a real TTL release, a late terminal must not
free a newer order's pending slot; the release key is consumed once, so a
duplicate terminal follows the existing R47 behavior.
`mark_gap_all` affects only symbols with existing feature state.

The lockstep test uses a 600 ms delivery lag to cross the 500 ms staleness
guard. Its zero cooldown and low MFG threshold exercise decision branches;
coverage counters ensure that a matching run actually reaches them. The
state-machine test disables shrinking because replaying many examples can hit
the 30 second timeout before reporting a divergence. The shared fixture warms
compiled kernels outside individual test timeouts and delays heavy imports
until fixture execution. The lockstep rig caches YAML parsing because each
Hypothesis example constructs a rig that otherwise parses symbols repeatedly.

## Order gate (`order_gate.py`)

An unwired, single-owner admission gate for NEW orders. It replaces the
`dispatch_new` prototype, which wrote symbol 0 / BUY into every command, priced
notional without the contract multiplier and kept every reserved key forever.
Nothing in the order path calls it yet; it is not a substitute for
`GatewayService`, broker dispatch, recovery or the production risk validators.

Identity is `(src, intent_id)`: `src` indexes one watermark in `wm`, and each
source issues strictly increasing positive ids below 2**62. Two structures
answer "was this seen":

```text
admit_new(wm, tab, st, src, intent_id, halted, risk_approved, sym, side,
          price, qty, multiplier, limit, created_ns, cmds, cursors, globals_)

 args sane? --no--> REFUSED_INVALID      (nothing touched)
 halted?    --yes-> REFUSED_HALT
 risk ok?   --no--> REFUSED_RISK
 id <= wm[src]? --> REFUSED_DUPLICATE    (before AND after the terminal)
 notional > limit? > REFUSED_LIMIT       (qty > (limit-exposure)//(price*mult))
 open_insert(tab) : both buckets full -> REFUSED_CAPACITY
 write_cmd(...)   : ring full -> undo insert, exposure, wm -> REFUSED_RING_FULL
 else  wm[src]=id, st[ST_EXPOSURE]+=notional  -> ADMITTED

release_terminal(tab, st, src, intent_id)
 open?  yes -> clear slot, st[ST_EXPOSURE]-=notional   RELEASED (once)
        no  -> st[ST_STRAY]+=1                         NOT_OPEN
```

The watermark is what makes dedup permanent: an id admitted once is refused
forever, so the open table can forget a closed order without reopening the
door to a replay. The open table is what makes release exact: it stores the
notional reserved per order and returns it once. Only an admitted order moves
the watermark, enters the table or adds exposure. The command carries `sym`,
`side`, `price`, `qty`, `intent_id` (also as the command id), `created_ns` and
`src` in `CMD_AUX0`.

Notional is `price * qty * multiplier` with price scaled int x10000 and
`multiplier` the currency per point (TMF 10, MTX 50, TX 200); the limit check
divides before it multiplies, so no step overflows int64. `st[ST_EXPOSURE]`
can be seeded with an existing baseline: releases return only what admissions
added.

The open table is two-choice bucketed hashing, `tab` of shape `(3, capacity)`
(id, src, notional rows), buckets of 8 slots. A key is found by scanning at most
16 slots, inserted into the first free slot and cleared in place, so there are
no tombstones and no unbounded probe. A key whose two buckets are both full is
refused as `REFUSED_CAPACITY` even when other slots are free; nothing is evicted.
`check_or_reserve` (reserve-only, never releases) remains for the offline shadow
scripts and is not used by the gate.

Restart: watermarks must be seeded from the durable issuance watermark before a
restarted process admits anything, otherwise an old id would be admitted again.

## Rate limits (`ratelimit.py`)

Fixed-size sliding-window limiters that mirror `core/rate_limiter.py` decision
for decision: the global `RateLimiter` (one ring of send timestamps, soft/hard
thresholds) and `PerSymbolRateLimiter` (a ring per symbol slot, a symbol-id to
slot table and an LRU list that reproduce the cardinality bound, the
expired-oldest eviction on check, the refused record at the bound and the idle
eviction on every 100th record). `admit_order` composes them in the adapter's
order: symbol check, global check, then both records. Timestamps and windows
are int64 ticks (ns or converted TSC); no float appears.

Deliberate differences, all fail-closed: a ring cannot grow, so a record that
finds it full of live entries is refused without overwriting (`admit` cannot
reach this, it records only after a check left the count below hard) and a hard
threshold above the ring size is clamped to it; time never runs backward (a
`now` below the last one is clamped, a no-op on a monotonic clock); a symbol id
outside the table is HARD; a ring whose size is not a power of two is HARD.
The Python classes compare float seconds, the kernels integer ticks: they agree
everywhere except an exact window tie on a timestamp whose seconds value is not
exactly representable.

Checks: `tests/unit/hotpath/test_hotpath_ratelimit_parity.py` runs 100,000
random timelines per limiter family (bursts, ties on the window edge, idle gaps,
up to 10 symbols against a bound of 0 to 6) against the real Python classes on
a patched clock, comparing every operation's decision, refusal, tracked symbol
count, LRU order and window count, and replays a subset with
`numba.config.DISABLE_JIT` for a bit-for-bit match. `test_order_gate_dedup.py`
compares the gate with a Python model (duplicates never admitted, exposure ==
baseline + open notional, release once, capacity and ring refusals).

In-kernel timing (`uv run python tests/unit/hotpath/test_hotpath_ratelimit_bench.py
--samples 1000000`, 2026-12-06, shared 20-CPU WSL2 host at load average 16 to 18,
unpinned, unserialized rdtsc, about 10 ns of the figures is the timer itself;
two runs, range shown):

| Path | P50 ns | P99 ns |
|---|---:|---:|
| `global_admit` | 14 - 15 | 28 |
| `symbol_admit` | 288 - 304 | 369 - 381 |
| `admit_order` | 313 - 326 | 406 - 409 |
| `admit_new` | 148 - 151 | 200 |
| `release_terminal` | 58 - 59 | 77 - 78 |

The per-symbol path is slower than its work: with the NRT reference counting
removed in a scratch copy (`_nrt=False`) `symbol_admit` measured P50 40 ns, P99
64 ns, so most of the cost is atomic refcounts on its four array arguments;
packing the per-symbol state into one array is the lever if it ever matters.
These are call costs on warm state, not an end-to-end order latency.

## Integration safety rationale

The integer order gate uses division before multiplication when checking notional limits to avoid signed overflow. The risk publisher treats stale unrealized values conservatively while maintaining the reviewed publication expiry boundary.
