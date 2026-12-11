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

## Integration safety rationale

The integer order gate uses division before multiplication when checking notional limits to avoid signed overflow. The risk publisher treats stale unrealized values conservatively while maintaining the reviewed publication expiry boundary.
