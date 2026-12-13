# Ledger journal: order-path latency (P1 measurement)

Owner gate: the journal design is accepted only if the added order-path latency
is at most 15%. **Result: not met at either durability level, on either
filesystem, at P50, P99 or mean** (details below). Two write-only P99.9 cells fall under 15%, but that column is too noisy to count.
The original benchmark below exercised the ledger separately. The Python service
now uses `risk/admission_journal.py` only with pending admission enforced.
The default remains off. This path requires a durable send mark and remains
**outside the 15% budget**. The compiled ring measurement below covers a
different mechanism. It cannot be used to accept the Python path.

## Python admission smoke measurement on 2026-12-13

`uv run python -m scripts.roadmap.unit07_admission_probe --samples 1000`
measured risk evaluation through entry to a local broker double on a shared
host during CI. All 1,000 synthetic NEW orders reached the double once.
The journal contained 3,001 records in the expected sequence. Replay left
zero pending lots after synthetic zero-fill terminals. P50 was 3.904 ms,
P99 11.746 ms and P99.9 18.932 ms. This check includes adapter dispatch,
journal confirmation and per-call thread scheduling. It excludes queueing,
broker latency and terminal handling. There is no paired baseline in this
smoke run. The percentage comparison below remains the earlier measurement.

## Verdict per durability level

| Level | P50 added | P99 added | Mean added | <= 15%? |
|---|---:|---:|---:|---|
| fsync (default), worktree fs | +866.8% | +1523.2% | +872.0% | NOT MET |
| fsync (default), /tmp | +856.2% | +1392.0% | +842.6% | NOT MET |
| write-only, worktree fs | +83.3% | +60.4% | +79.8% | NOT MET |
| write-only, /tmp | +88.4% | +67.5% | +84.9% | NOT MET |

The P99.9 column is omitted from the verdict because the baseline P99.9 alone
ranged 0.94-4.24 ms across its three runs (see per-run table); the negative
or near-zero write-only P99.9 "increases" are noise, not a speed-up.

Where the time goes:

- fsync: one `fdatasync` on this WSL2 ext4 disk costs about 1.65 ms at P50 and
  7-8 ms at P99 (raw table below). That alone is 7x the whole baseline order
  path; no ring or batching design can bring a per-order fsync wait under 15%
  of a ~240 us path on this disk.
- write-only: the write itself is ~5 us at P50. The remaining ~150-200 us is
  the two cross-thread hand-offs (loop -> writer via `threading.Event`, writer ->
  loop via `call_soon_threadsafe` self-pipe wake-up) plus the extra event-loop
  iteration while the order awaits its sequence.
- The ledger alone (admit + mark_sent, no journal) already measured
  +20.0% at P50 and +17.5% on the mean in this harness. That is the ledger
  wiring cost, outside this packet, but it consumes the 15% budget by itself.

Relative to the ledger-only arm (journal cost alone, P50 | P99 | P99.9 | mean):

- journal_fsync, worktree fs: +705.9% | +1395.1% | +788.3% | +727.4%
- journal_fsync, /tmp: +697.1% | +1274.2% | +589.3% | +702.4%
- journal_write, worktree fs: +52.8% | +47.7% | -23.4% | +53.0%
- journal_write, /tmp: +57.1% | +54.3% | +51.2% | +57.4%

## What is measured

Script: `scripts/roadmap/ledger_journal_latency.py`. One sample is one NEW
order: the timer starts before `RiskEngine.evaluate` and stops when the stub
broker's `place_order` is entered (stamped with `time.perf_counter_ns()` inside
`place_order`, on the adapter's per-call worker thread). In between:
`RiskEngine.evaluate` -> `RiskEngine.create_command` -> `OrderAdapter.execute`
(not running, so it dispatches directly through `_dispatch_to_api` and
`_call_api`). Real `RiskEngine`, `OrderAdapter`, `ShioajiOrderCodec` and
`SymbolMetadata`; only the broker client is a stub. The order-wide and
per-symbol rate limits are raised so 11,000 orders per process are not refused;
nothing else is changed.

| Arm | Inserted before `OrderAdapter.execute` |
|---|---|
| baseline | nothing |
| ledger | `ledger.admit` + `ledger.mark_sent` (no IO) |
| journal_fsync | ledger, then `journal.append(admit)`, `journal.append(mark_sent)`, `await journal.wait_durable(seq)`; `fdatasync` per group commit |
| journal_write | same, write-only durability |

Outside the timed window each sample also journals and awaits
`ledger.terminal` (journal arms) and calls `OrderAdapter.on_terminal_state`,
so state stays bounded and the next order starts with an idle writer. Orders
are serial (one in flight), which is the worst case for group commit: the mean
batch was 1.5 records (admit + mark_sent together, terminal alone).

Each arm runs in its own process: 1,000 warm-up orders discarded, then
10,000 measured. Three rounds; the arm order alternates (forward, reverse,
forward). Pooled statistics are over 30,000 samples per arm; percentiles are
numpy linear interpolation. Timer overhead is included in every arm.

Environment: 2026-12-06, CPython 3.12.12, Linux 6.6.87.2-microsoft-standard-WSL2,
20 vCPUs, no CPU pinning or isolation, shared workstation. The worktree and
`/tmp` are the same ext4 block device (`/dev/sdd`, `df -T`), so the two
filesystem columns are the same disk and differ only in directory; `/tmp` is
not tmpfs here.

## Command

```sh
cd /home/charlie/hft_worktrees/p0-ledger-journal
mkdir -p /tmp/ledger-journal-bench
uv run python scripts/roadmap/ledger_journal_latency.py --rounds 3 --samples 10000 \
  --dir worktree=/home/charlie/hft_worktrees/p0-ledger-journal/.bench-journal \
  --dir tmp=/tmp/ledger-journal-bench --json report.json
```

Exit 0, wall time about 8 minutes. Journal files are deleted after each run.

## Pooled results (30,000 samples per arm, microseconds)

| Arm | P50 | P99 | P99.9 | Mean | P50 added | P99 added | P99.9 added | Mean added |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline | 236.4 | 539.2 | 3699.0 | 266.2 | - | - | - | - |
| ledger (admit+mark_sent, no journal) | 283.6 | 585.4 | 2483.9 | 312.7 | +20.0% | +8.6% | -32.8% | +17.5% |
| journal_fsync, worktree fs | 2285.6 | 8752.6 | 22063.8 | 2587.3 | +866.8% | +1523.2% | +496.5% | +872.0% |
| journal_write, worktree fs | 433.3 | 864.9 | 1901.9 | 478.5 | +83.3% | +60.4% | -48.6% | +79.8% |
| journal_fsync, /tmp | 2260.6 | 8045.1 | 17122.4 | 2509.0 | +856.2% | +1392.0% | +362.9% | +842.6% |
| journal_write, /tmp | 445.5 | 903.1 | 3754.5 | 492.3 | +88.4% | +67.5% | +1.5% | +84.9% |

## Per-run results (10,000 samples each, microseconds)

| Arm | Run | P50 | P99 | P99.9 | Mean |
|---|---:|---:|---:|---:|---:|
| baseline | 1 | 218.8 | 444.3 | 1373.1 | 231.2 |
| baseline | 2 | 216.5 | 576.7 | 4235.9 | 254.4 |
| baseline | 3 | 293.2 | 568.5 | 944.2 | 313.0 |
| ledger (admit+mark_sent, no journal) | 1 | 261.6 | 499.3 | 3891.6 | 285.5 |
| ledger (admit+mark_sent, no journal) | 2 | 268.8 | 474.4 | 1524.9 | 283.2 |
| ledger (admit+mark_sent, no journal) | 3 | 351.7 | 640.8 | 1044.6 | 369.4 |
| journal_fsync, worktree fs | 1 | 2191.1 | 7788.7 | 20322.5 | 2421.1 |
| journal_fsync, worktree fs | 2 | 2189.3 | 7697.5 | 17347.6 | 2400.0 |
| journal_fsync, worktree fs | 3 | 2519.0 | 9830.7 | 25214.8 | 2940.7 |
| journal_write, worktree fs | 1 | 402.8 | 775.3 | 1912.1 | 425.8 |
| journal_write, worktree fs | 2 | 467.1 | 879.7 | 1763.0 | 505.6 |
| journal_write, worktree fs | 3 | 469.3 | 883.6 | 2741.3 | 504.1 |
| journal_fsync, /tmp | 1 | 2211.4 | 7358.5 | 17122.8 | 2427.0 |
| journal_fsync, /tmp | 2 | 2213.0 | 7588.0 | 20795.6 | 2453.1 |
| journal_fsync, /tmp | 3 | 2359.1 | 9140.0 | 15286.8 | 2646.8 |
| journal_write, /tmp | 1 | 498.4 | 882.1 | 1702.9 | 525.4 |
| journal_write, /tmp | 2 | 404.1 | 921.1 | 5341.8 | 457.9 |
| journal_write, /tmp | 3 | 456.8 | 914.9 | 2404.3 | 493.5 |

## Raw group-commit IO latency (writer thread, microseconds)

Time from the start of `os.write` to the return of `fdatasync` (fsync arms) or
`os.write` (write arms), one value per batch, all three runs pooled.

| Arm | P50 | P99 | P99.9 | Mean | Batches | Mean records/batch |
|---|---:|---:|---:|---:|---:|---:|
| journal_fsync, worktree fs | 1666.4 | 7973.6 | 19563.3 | 1969.2 | 66003 | 1.50 |
| journal_fsync, /tmp | 1651.8 | 7265.9 | 15530.0 | 1892.6 | 66003 | 1.50 |
| journal_write, worktree fs | 5.1 | 103.3 | 170.8 | 9.2 | 66003 | 1.50 |
| journal_write, /tmp | 5.2 | 106.7 | 192.7 | 10.0 | 66003 | 1.50 |

## Limits of this measurement

- WSL2 virtual disk; a bare-metal NVMe with power-loss protection typically
  has much lower `fdatasync` latency. THESHOW's disk was not measured
  (production host, read-only by default). The fsync verdict could change on
  different hardware; the write-only verdict is dominated by thread hand-off,
  not the disk.
- Serial single-order flow. Under bursts group commit amortises one sync over
  many records, which improves throughput but not the latency of each order,
  which still waits for at least one sync.
- The baseline includes the adapter's per-call thread spawn for `place_order`,
  which makes the baseline larger (~240 us) than a pure in-loop path; a faster
  baseline would make the relative increase larger, not smaller.
- No tuning was applied to make either arm pass.


## P4: in-window hot-path journal (`hotpath/journal.py`), 2026-12-06

Design change from P1: the order path no longer waits for any IO. The kernel
commits a 64-byte record into a mlocked MAP_SHARED ring on tmpfs (`/dev/shm`)
with a release store; process-crash durability comes from tmpfs surviving the
process, and an off-path drainer thread makes records OS-crash durable with
batched `fdatasync` to ext4 segment files. The assembly now connects the
full flag to the active engine. The compiled append benchmark still excludes
the live admission and dispatch path.

Command (WSL2 host, load average ~17 from other agents during the runs; one
journal per run, capacity 65,536, drainer running, 64 chunks of 4,096 appends
with 2 ms gaps, TSC per append including two `rdtsc` reads):

    uv run python scripts/roadmap/journal_crash_probe.py bench --disk-dir <dir> --out <file>

| Run | Segment dir | Append P50 ns | P99 ns | P99.9 ns | Max ns | fdatasync P50 us | P99 us | Max us | Records/batch |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | /tmp (ext4) | 81.1 | 104.3 | 433.4 | 100016.6 | 3249.2 | 14652.6 | 27646.8 | 1016.1 |
| 2 | /tmp (ext4) | 64.0 | 79.8 | 274.8 | 81669.1 | 3087.9 | 11451.6 | 19094.1 | 1016.1 |
| 3 | /dev/shm (control) | 64.0 | 78.3 | 312.4 | 55998.9 | 90.8 | 278.8 | 1100.1 | 1016.1 |

- Target < 0.1 us P50 for the compiled append: met in all three runs
  (64-81 ns, including the TSC read overhead). The TSC-to-ns scale is
  calibrated per run against `perf_counter_ns` over 200 ms; run 1 measured
  0.483 ns/tick against 0.377 in runs 2-3, so run 1's ns values are likely
  inflated by the loaded host during calibration.
- The 56-100 us maxima are single preemptions of the benchmark thread on a
  shared WSL2 host (no CPU isolation); P99.9 stays under 0.45 us.
- fdatasync cost is paid by the drainer only. It bounds drain throughput
  (~1,000 records per 3 ms batch here), and so how fast a burst can refill
  the ring, not the append latency. The ring holds `capacity` records not yet
  fsynced; a burst larger than that is refused (R_JOURNAL_FULL), never dropped.
- Not measured: THESHOW hardware, an isolated core, and the cost inside the
  real kernel admission window (journal not wired).

### Crash acceptance (10,000 SIGKILLs)

    uv run python scripts/roadmap/journal_crash_probe.py crash --trials 10000 --disk-dir <dir> --out <file>

Each trial forks a writer (capacity 256, segments of 200 records, fdatasync on)
that appends a deterministic order-lifecycle stream in compiled bursts and
release-stores each committed sequence into a witness word; the parent kills
it with SIGKILL after a random 0-2 ms or 0-40 ms delay. Every tenth trial also
simulates an OS crash: the ring is deleted and the last segment is truncated
at a random byte at or after the last fsynced record.

| Result | Value |
|---|---:|
| Trials / SIGKILLed | 10,000 / 10,000 |
| Failures (published record lost, prefix mismatch, fold mismatch, ledger replay mismatch, wrong gap) | 0 |
| Recoveries that needed ring records beyond the disk | 8,194 |
| Torn tails accepted (ring slot or segment end) | 556 |
| Ledger replay checks (`PendingExposureLedger.replay` vs a ledger driven directly) | 400 |
| OS-crash trials; gap reported max / mean records | 1,000; 256 / 155.3 |
| Appends refused while the ring was full (retried, none dropped) | 796,182 |
| Wall time | 320.3 s |

"Replay equals the writer's state" is checked against the deterministic
stream: the writer's state at the last recovered record is the stream prefix
of that length, so the parent recomputes it rather than reading it from the
killed process.
