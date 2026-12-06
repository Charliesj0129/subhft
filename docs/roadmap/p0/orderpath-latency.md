# Compiled order path: admission-window latency (P1 measurement)

Status: measurement only. No decision logic changed; nothing here is wired to a
broker, a service or a production host. The packet adds three raw TSC stamps to
the kernel's command record and a harness that reads them, so later packets can
be gated on two windows:

- **W1**: intent start -> command published (`CMD_DONE_TSC - CMD_T0_TSC`).
- **W2**: intent start -> the consumer takes the slot (`CMD_TAKE_TSC - CMD_T0_TSC`).

A third window, **ING** (`CMD_DONE_TSC - CMD_INGEST_TSC`), is event committed to
the event ring -> command published.

## Where the stamps sit

```
 ingest         t0           t1           take
   |             |            |             |
   |<---------- ING --------->|             |
   |             |<--- W1 --->|             |
   |             |<---------- W2 ---------->|
```

| Stamp | Where it is read | Thread |
|---|---|---|
| ingest (`EV_INGEST_TSC`, copied to `CMD_INGEST_TSC`) | `ring_commit` of the event | producer / broker |
| t0 (`CMD_T0_TSC`) | top of the `for k in range(n)` loop in `emit_intents`, before `risk_check_new` | kernel |
| t1 (`CMD_DONE_TSC`) | `write_cmd_stamped`, just before `store_release(HEAD)` | kernel |
| take (`CMD_TAKE_TSC`, in the consumer's `out_row`) | `take_cmd`, right after `load_acquire(HEAD)` sees the row | consumer |

## What changed

| File | Change |
|---|---|
| `src/hft_platform/hotpath/layout.py` | `CMD_WIDTH` 16 -> 32 (a slot is 256 bytes, four cache lines; a 2^14-slot command ring grows from 2 MiB to 4 MiB). New `CMD_T0_TSC = 16`, `CMD_TAKE_TSC = 17`, `CMD_VIEW_WIDTH = 18`. `CMD_DONE_TSC` stays 15 and is t1. Words 18..31 are reserved and stay zero. |
| `src/hft_platform/hotpath/kernel.py` | `emit_intents` reads `t0 = rdtsc()` first in each loop iteration, before risk, and passes it to the new `write_cmd_stamped`. `write_cmd` keeps its 19-argument signature (still called by `order_gate.dispatch_new` and `scripts/roadmap/unit03_kernel_latency.py`) and leaves `CMD_T0_TSC` at 0, meaning "not stamped". New njit helper `take_cmd(cmd_slots, cursors, mask, out_row)`. |
| `src/hft_platform/hotpath/engine.py` | `CommandView` gains `t0_tsc` and `take_tsc`; `take_commands` builds views from the first 18 words and stamps one shared `take_tsc` per call (read after the head is observed). |
| `tests/unit/hotpath/test_hotpath_order_path_stamps.py` | New: width 32, t0 <= t1 <= take for every command kind, `take_cmd` contract and a two-thread torn-row check. |
| `tests/unit/hotpath/test_hotpath_interpreted_parity.py` | The compiled-vs-interpreted row comparison also zeroes `CMD_T0_TSC` (a raw timestamp, like `CMD_DONE_TSC`). No assertion removed. |
| `tests/unit/hotpath/test_hotpath_ingest_parity.py` | `test_packer_refuses_a_ring_whose_row_width_is_not_an_event_row` used `CMD_WIDTH` as its "wrong width"; that is now 32, equal to `EVENT_WIDTH`. It now uses `FB_WIDTH` and `EVENT_WIDTH - 1`; same `pytest.raises` and match. |
| `scripts/roadmap/orderpath_latency.py` | New harness. |

`take_cmd` returns the ring sequence number it took, `-1` when nothing is
published, or `-2` when the slot or `out_row` cannot hold a stamped row (the
slot stays published). It loads the head with acquire, reads `take = rdtsc()`,
copies the row, writes `CMD_TAKE_TSC` into `out_row` only, then releases the
slot with one release store. The consumer never writes the producer's slot, so
the producer's cache lines stay producer-owned and the ring keeps
`CMD_TAKE_TSC` at zero.

The added work on the intent path is one `rdtsc` and one int64 store per
intent. Its cost is inside W1 and was not isolated.

## What the harness measures

`scripts/roadmap/orderpath_latency.py` builds the real `HotPathEngine` (real
kernel, real clock calibration, `reanchor_clock` every ~5 ms from the main
thread) and runs three nogil threads, each pinned to its own logical CPU (sysfs reports the hyperthread sibling
pairs (2,3), (4,5), (6,7); the WSL2 topology is virtual, so this is not verified
to be distinct physical cores):

- kernel: `HotPathEngine.start(cpu=...)`, the production `hot_loop`.
- producer: njit loop that commits a synthetic five-level book every 100 us
  (`ring_claim` / `ring_commit`, which stamps `EV_INGEST_TSC`). Two books
  alternate, 2 points apart, with equal level quantities, so every book moves
  both R47 quotes and yields one BUY and one SELL `OP_NEW`.
- consumer: njit loop spinning on `take_cmd`, recording kind, ingest, t0, t1
  and take per command.

Harness-only setup: `K_TRADING_ENABLED = 1` and a valid `rk` row (as in
`tests/unit/hotpath/_r47_lockstep.py::open_risk`), R47 `quote_cooldown_ms = 0`
and `max_pos = 10**9` so every book quotes, `HFT_ORDER_MODE=disabled` forced for
the process. Each run asserts: every event pushed, exactly warm-up + measured
commands taken, all `OP_NEW`, and zero slow / reject / ring-full diversions;
otherwise it raises. The main thread is kept off the pinned CPUs and their
hyperthread siblings. TSC deltas are converted with the engine's final
`ns_per_tick` (0.341 ns per tick, 2.93 GHz; initial and final calibration agree
to 1e-7 in every run). Percentiles are numpy `method="higher"`.

Environment of the runs below (2026-12-06): 12th Gen Intel(R) Core(TM) i7-12700H, 20 logical CPUs,
Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.39, CPython 3.12.12, numba 0.66.0, numpy 2.2.6; WSL2 guest,
no isolcpus, no frequency or governor control, shared workstation; pinning
kernel=2 producer=4 consumer=6; `constant_tsc` and `nonstop_tsc` present; timer
`llvm.readcyclecounter` (rdtsc, **non-serializing**).

## Commands

```sh
cd /home/charlie/hft_worktrees/p0-orderpath
uv sync --dev --frozen
uv run --frozen python scripts/roadmap/orderpath_latency.py --runs 3 --warmup 100000 \
    --measured 1000000 --gap-us 100 --consumer-spin pause --json orderpath_pause.json
uv run --frozen python scripts/roadmap/orderpath_latency.py --runs 3 --warmup 100000 \
    --measured 1000000 --gap-us 100 --consumer-spin busy --json orderpath_busy.json
```

Both exit 0; each run takes about 56 s (550,000 books, 1,100,000 NEW commands:
100,000 warm-up then 1,000,000 measured; the JSON paths of the actual runs were
under the session scratchpad). The JSON holds per-run counters,
calibration and order-violation counts. Tests:

```sh
uv run --frozen pytest -p no:cacheprovider --no-cov -q tests/unit/hotpath/test_hotpath_order_path_stamps.py
uv run --frozen pytest -p no:cacheprovider --no-cov -n 4 -q $(rg -l hotpath tests)
```

## Results

Arm `pause`: the consumer issues PAUSE between empty polls, as the kernel's
idle loop does (microseconds).

| Run | Window | n | P50 us | P99 us | P99.9 us | P99.99 us | max us |
|---|---|---:|---:|---:|---:|---:|---:|
| 1 | W1 | 1000000 | 0.115 | 0.257 | 0.582 | 15.014 | 3728.183 |
| 1 | W2 | 1000000 | 0.274 | 61.398 | 4882.885 | 9520.453 | 11736.491 |
| 1 | ING | 1000000 | 1.101 | 134.422 | 15942.650 | 24755.753 | 27456.683 |
| 2 | W1 | 1000000 | 0.117 | 0.380 | 0.584 | 25.613 | 1082.186 |
| 2 | W2 | 1000000 | 0.272 | 64.628 | 6323.540 | 10284.078 | 15958.575 |
| 2 | ING | 1000000 | 1.171 | 106.308 | 5443.848 | 9709.759 | 16004.073 |
| 3 | W1 | 1000000 | 0.119 | 0.417 | 0.705 | 25.661 | 241.153 |
| 3 | W2 | 1000000 | 0.268 | 22.679 | 948.535 | 6412.395 | 9111.837 |
| 3 | ING | 1000000 | 1.173 | 54.352 | 1267.650 | 5785.314 | 7809.690 |
| pooled | W1 | 3000000 | 0.117 | 0.384 | 0.634 | 23.752 | 3728.183 |
| pooled | W2 | 3000000 | 0.271 | 43.026 | 3988.777 | 9505.928 | 15958.575 |
| pooled | ING | 3000000 | 1.152 | 87.990 | 7398.745 | 22097.147 | 27456.683 |

Arm `busy`: the consumer polls in a pure busy loop (diagnostic).

| Run | Window | n | P50 us | P99 us | P99.9 us | P99.99 us | max us |
|---|---|---:|---:|---:|---:|---:|---:|
| 1 | W1 | 1000000 | 0.119 | 0.393 | 0.596 | 25.843 | 615.601 |
| 1 | W2 | 1000000 | 0.248 | 1360.318 | 11985.812 | 23942.032 | 23984.652 |
| 1 | ING | 1000000 | 1.175 | 1714.331 | 8596.899 | 15900.122 | 23207.046 |
| 2 | W1 | 1000000 | 0.119 | 0.392 | 0.573 | 27.711 | 565.150 |
| 2 | W2 | 1000000 | 0.233 | 10.922 | 148.134 | 827.846 | 2892.842 |
| 2 | ING | 1000000 | 1.169 | 43.851 | 228.138 | 1219.271 | 2288.107 |
| 3 | W1 | 1000000 | 0.121 | 0.398 | 0.581 | 25.167 | 441.065 |
| 3 | W2 | 1000000 | 0.242 | 8.306 | 138.926 | 511.451 | 1324.423 |
| 3 | ING | 1000000 | 1.179 | 37.511 | 235.830 | 1171.622 | 2086.789 |
| pooled | W1 | 3000000 | 0.119 | 0.394 | 0.583 | 26.553 | 615.601 |
| pooled | W2 | 3000000 | 0.241 | 30.843 | 5725.722 | 19979.148 | 23984.652 |
| pooled | ING | 3000000 | 1.174 | 79.427 | 5124.712 | 12824.537 | 23207.046 |

An earlier invocation (`--runs 3 --warmup 100000 --measured 1000000 --gap-us 100`,
run before the `--consumer-spin` flag existed, so the `pause` loop; JSON not kept
in the repo) gave, pooled:

| Run | Window | n | P50 us | P99 us | P99.9 us | P99.99 us | max us |
|---|---|---:|---:|---:|---:|---:|---:|
| pooled | W1 | 3000000 | 0.117 | 0.364 | 0.520 | 22.887 | 456.195 |
| pooled | W2 | 3000000 | 0.271 | 26.364 | 1459.590 | 7479.119 | 28025.006 |
| pooled | ING | 3000000 | 1.162 | 60.734 | 2530.138 | 9074.676 | 16484.866 |

Order violations over the measured commands (counted, not removed): `t0`
unstamped 0 and `t1 < t0` 0 in all six runs; `take < t1` 0-5 commands per
million in the six runs (a cross-core TSC offset or non-serializing reordering;
the size of the inversion was not recorded).

## Reading the numbers

- **W1 is small and stable.** P50 is 0.115-0.121 us and P99 0.24-0.42 us in
  every run of both arms; P99.9 is below 0.75 us. The intent loop (risk check
  plus the command write) is a ~100 ns affair here. P99.99 (14-28 us) and the
  max (0.2-3.7 ms) are rare events that land inside a ~120 ns window; they are
  consistent with host or scheduler interruptions of the kernel thread rather
  than path cost, but that was not isolated.
- **W2 P50 is 0.23-0.28 us** (publish plus cross-core cache-line hand-off to a
  spinning consumer). **W2 P99 is not stable**: 8-65 us, and 1.4 ms in one busy
  run, with P99.9 up to 12 ms. Same code, same harness, back-to-back
  invocations differ by a factor of 2-3 at P99 (pause arm 61 / 65 / 23 us here,
  20 / 23 / 42 us in the earlier invocation).
- **ING P50 is 1.10-1.18 us.** ING minus W1 (about 1.0 us) is everything between
  `ring_commit` and the top of the intent loop: the kernel loop picking the event
  off the ring, the clock read, the LOB update and R47 on_stats. It is not broken
  down further here. ING shares W2's tail.
- Against the stated target (P50 < 1 us, P99 < 30 us): W1 meets both with a wide
  margin and W2's P50 meets it; W2's P99 meets it in some runs and not in
  others on this host, and ING's P50 is above 1 us because it starts at event
  ingest, not at intent start. This packet defines no gate, so these are
  observations, not a pass or fail.
- **Where the W2 tail comes from (diagnostic, one 500,000-command run per
  variant, script not committed, direction only):** with the `pause` loop 2.7%
  of commands had W2 > 2 us (3,140 clusters of consecutive slow commands); with
  the busy loop 2.1% (2,759 clusters). Of the commands above 20 us, the 1,226
  (pause) and 1,098 (busy) clusters had a median of 2 commands each, the BUY and
  SELL of one book. In the same runs W1 stayed below 0.85 us at P99.9. That
  pattern points to time-localized stalls on the consumer's side (vCPU
  descheduling, interrupts, or PAUSE-loop exits under virtualization are all
  candidates), not to a per-command cost. The busy loop looked better in runs 2 and 3 (P99 8-11 us)
  and worse in run 1 (1.4 ms), so the data do not show that dropping PAUSE
  helps. The cause was not isolated.

## Limits

- WSL2 guest on a shared workstation: no CPU isolation, no frequency pinning, no
  host tuning. P99 and above are dominated by host noise and must be re-measured
  on an isolated core (isolcpus / nohz_full or the production host, read-only
  rules permitting) before any gate relies on them.
- rdtsc is non-serializing; stamps can shift by tens of cycles relative to
  neighbouring instructions. TSC is assumed invariant and synchronized across
  the pinned cores.
- The consumer spins, so W2 has no thread wake-up or queueing cost. It is a
  floor for a spinning consumer, not a forecast for a blocking broker worker.
- NEW only, one symbol, a fixed 100 us gap, R47 cooldown 0 and `max_pos = 10**9`.
  Cancel, reject and slow-path commands are stamped (covered by unit tests) but
  not part of these distributions. Python `take_commands` is not measured.
- Event and command rows now share one width (32 words), so the width check in
  `QuotePacker` can no longer tell a command ring from an event ring. Nothing
  passes a command ring to a packer today (`HotPathEngine` builds both rings);
  this is noted as a wiring hazard for later packets.
- No tuning was applied to make any number look better; all six runs are
  reported.
