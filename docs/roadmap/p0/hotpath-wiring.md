# P0 hot-path wiring: the `hotpath.mode` switch (packets P1-P2)

Source: `src/hft_platform/hotpath/assembly.py`. Config: `config/live/hotpath.yaml`.
Tests: `tests/unit/hotpath/test_hotpath_assembly.py`.

## Switch

| key | meaning | default |
|---|---|---|
| `mode` | `off`, `shadow` or `enforce` (quoted string) | `"off"` |
| `drive` | `inline` or `thread` | `inline` |
| `shadow_drive` | `loop` or `tap`; only read in `shadow` | `loop` |
| `kernel_cpu` | CPU the kernel thread pins itself to, or `null` | `null` |
| `consumer_cpu` | CPU the command consumer thread pins itself to, or `null` | `null` |
| `journal_ring_dir` | tmpfs directory for the journal ring (`ring-<epoch>.jnl`) | `/dev/shm/hft_hotpath` |
| `journal_segment_dir` | disk directory for the journal segments | `.state/hotpath_journal` |

- A missing file means `off`. A non-empty `HFT_HOTPATH_MODE` overrides `mode`.
- An unknown mode, an unknown key, an unquoted `off` (YAML reads it as a boolean) or a negative CPU
  raises `HotpathConfigError` at boot.
- The hot-path runs with any `HFT_MD_WORKERS`. With `HFT_MD_WORKERS>=1` the broker thread offers each tapped quote
  to its MD worker together with its tap sequence (`ShardedMDPipeline.offer(raw, tap_seq)`), and the worker stamps it
  on the events it normalizes, so the R47 `LOBStatsEvent` carries the same sequence as on the single-loop path. Boot
  logs `hotpath_with_sharded_md`. A tapped quote dropped at a full worker inbox is counted in `tapped_dropped` of
  `ShardedMDPipeline.stats()`; its kernel decision gets no Python counterpart, as with a raw-queue drop at N=0.
- `off` builds nothing: `SystemBootstrapper._wire_hotpath` returns `None` before importing the compiled
  modules, adds no resolver hook and starts no thread.
- `shadow` builds the stack described below. Its consumer's dispatcher (`ShadowDispatcher`, delegating to
  `ShadowStampDispatcher`) stamps the would-send boundary and immediately raises
  `DispatchNotSent`. It holds no broker object. The consumer records the row in a
  `WindowRecorder` and sends rejection feedback, releasing R47 pending counts. An R47 configuration the kernel does not implement
  (`UnsupportedConfigError` from `engine.r47_config`) falls back to `off`: logged as
  `hotpath_shadow_fallback_off` and counted on `startup_warnings_total{component="hotpath"}`.
- `enforce` refuses boot (`HotpathBootRefused`) unless `HFT_PENDING_LEDGER=enforce`,
  `HFT_ORDER_MODE=live`, `loop_id: r47_tmf_v1` and the registered strategies are exactly
  `[R47_MAKER_TMF]`; an unsupported R47 configuration also refuses boot.
  With an adapter bound, the consumer schedules NEW on the engine loop.
  Without an adapter, `RefusingDispatcher` rejects NEW.
  The direct consumer-thread dispatcher remains a mock-only path.

## Lifecycle

```
SystemBootstrapper.build()
  strategy_runner.set_family_resolver(family_resolver)   runner hook first
  _wire_hotpath() -> build_hotpath_assembly()            off: returns None
    enforce guards, r47_config(params of R47_MAKER_TMF)
    HotpathAssembly.attach() -> family_resolver.add_hook(on_family_rebind)

HFTSystem.run() -> _start_hotpath() -> thread "hotpath-assembly"

broker login -> family_resolver.swap_snapshot()          TMFR1 -> TMFL6
  on_family_rebind: record symbols, wake thread          never builds inline
  "hotpath-assembly": reconcile()
     price scales (must be x10000) -> HotPathEngine -> CommandConsumer.from_engine
     -> HotpathJournal (once per process) .start
     -> thread drive: engine.start(kernel_cpu)
     -> consumer.start (consumer_cpu; inline: spin_ns=0, idle_sleep_ns=1000000)
  every 10 ms: engine.reanchor_clock()

roll (TMFL6 -> TMFA7): disarm, consumer.stop, engine.stop,
  consumer.abort_remaining, then build for TMFA7; the journal stays

HFTSystem.stop_async() -> _stop_hotpath()                before drain_and_cancel,
  assembly thread join, consumer.stop, engine.stop,      broker pool close and
  consumer.abort_remaining, journal.close                broker logout
```

- The stack is built on the assembly thread, so engine construction, numba warm-up and the 0.2 s clock
  calibration never run on the event loop or on a broker callback thread.
- The symbol set is the resolver's binding of R47's declared `contract_families`; the engine is not
  built while it is empty. R47 parameters come from the live registry entry `R47_MAKER_TMF` in
  `config/live/strategies.yaml`; price scales come from `SymbolMetadataPriceScaleProvider.price_scale`.
- A build failure leaves no stack (nothing is sent from the compiled path), is logged
  `hotpath_build_failed` and counted on the same metric.
- The synchronous `HFTSystem.stop()` fallback also stops the hot path before the broker pool closes.
- A stop that leaves a thread alive raises `HotpathShutdownError`; the system logs `hotpath_stop_failed`.

## P2 quote ingress and drive

```
SDK broker thread
  TickDispatcher.enqueue_tick: read_tsc() -> T_CB
    HotpathAssembly.ingest_callback (foreign symbols skipped)
      _ingress_lock -> QuotePacker -> events.producer_lock -> ring_commit
      inline: engine.drain(256, 256), nogil; thread: existing hot_loop
    unchanged legacy enqueue -> worker -> MarketDataService._on_shioaji_event

hotpath-assembly: wait(0.001) -> try _ingress_lock
      engine.drain(256, 256): quotes and feedback; skip active producer
```

- Bootstrap attaches the ingress hook before subscription. A `QuoteConnectionPool` keeps the hook
  across facade recreation. Its legacy worker callback carries no second ingress hook. Fubon facade
  delegates the tap to `FubonQuoteRuntime`; `_on_ws_message` stamps before parsing and passes that
  stamp to every canonical fill/book event. Direct callback
  clients without the dispatcher setter use `_on_shioaji_event` before the legacy loop handoff.
- `off` installs no hook and imports no compiled module or TSC clock through the callback. Cached
  `None` checks remain, so this is not a claim of zero added CPU instructions. Legacy payload args,
  kwargs and the existing queue path remain unchanged. Packer and timestamp exceptions are counted /
  logged and never prevent legacy delivery.
- `drive: inline` is the default. The callback drains at most 256 quotes and 256 feedback records.
  A quote waits behind earlier feedback. The sleeping `hotpath-assembly` thread runs the same bounded
  drain every 1 ms while idle, so the final queued quote progresses without a later callback. The
  consumer uses `spin_ns=0` and sleeps 1 ms when empty. No kernel thread is started. `drive: thread`
  retains `engine.start(kernel_cpu)` and the existing consumer policy. No kernel work runs on the
  event loop; clock reanchor remains every 10 ms.
- `shadow_drive: loop` (the default, `shadow` only) builds no packer and starts no kernel thread. Books and
  ticks reach the kernel ring through `OrderedIngress` on the event loop, interleaved with the Python feedback
  that follows them, and the loop drains the kernel when the matching `LOBStatsEvent` reaches R47, with the
  kernel in manual clock mode set to `timebase.now_ns()` / `monotonic_ns()` at that moment. The lockstep then
  keys by `normalizer_seq`. Python and kernel see the same book, the same feedback and the same time, so a
  shadow mismatch is a logic difference, not a race with the SDK thread or the quote cooldown. Shadow no longer
  measures tap-to-decision latency; `shadow_drive: tap` restores the tap drive above. `enforce` always uses
  the tap drive and ignores this key.
- Callback / inline drain, reanchor and stack publication / detachment share `_ingress_lock`. A callback
  checks the captured stack again after taking the lock. Roll and stop detach the stack under that
  lock before teardown. The idle drain uses a nonblocking acquisition and stops after stop is set.
- Event-ring overflow increments `IngestCounters.ring_full`; malformed known quotes and callback
  stamp/packing/drain exceptions also fail closed. They release-store a producer-owned sticky
  `K_INGRESS_FAULT`. `is_faulted` acquire-reads it before NEW admission and again before publishing NEW.
  The producer never writes kernel-owned `G_FAULT`; `acknowledge_fault` cannot clear an ingress gap.
  A new stack is required to clear this flag. Cancels keep their existing route.
- `engine_name` defaults to `r47_tmf_v1` and accepts 1-64 ASCII letters, digits, underscores or
  hyphens, starting with a letter or digit. Creation uses
  `hft-hotpath-journal-<engine_name>-e<epoch:06d>.ring` in `journal_ring_dir` (default
  `/dev/shm/hft_hotpath`), with segments isolated under `journal_segment_dir/<engine_name>`.
- Boot and successful journal close remove only strictly older rings for that engine in that
  configured directory. Filename, regular-file status, UID, single hard link, journal magic/version,
  epoch, power-of-two capacity and exact file size must all agree. Symlinks, directories, corrupt or
  unrelated files, other engines, and current/future epochs are preserved. The directory itself is
  opened without following symlinks; entry identity is rechecked before unlink. This assumes the
  engine directory is not concurrently renamed/replaced by another writer. Cleanup does not recover
  prior ring data; no existing `/dev/shm` files were scanned or removed during development.
- Fubon shadow receives quotes. Enforce refuses before facade SDK construction, in the quote runtime,
  at bootstrap, and in `build_hotpath_assembly` when its settings/env select Fubon. The direct builder
  normalizes/validates the broker ID; caller-supplied opaque clients are not used to infer a broker.
- `QuotePacker._scale_side` uses two fixed-size, zero-padded local lists per side. It avoids converting
  those lists to tuples and concatenating padding. Lists are private to each call; no producer shares
  a mutable scaling buffer. Strict price/quantity length matching, finite/range checks, quantity
  validation, compaction of non-positive levels and the five-positive-level limit are unchanged.
  Validation continues through overflowing sides, so a malformed later level remains an invalid input.
  This reduces conversion/padding work; it does not eliminate per-quote allocation.
- No `LedgerMirror` is constructed by this assembly, so no ledger mirror drain runs here.

## Local callback to COMMIT probe

`scripts/roadmap/quote_ingress_latency.py` measures `EV_INGEST_TSC - EV_CB_TSC` through the real
`TickDispatcher.enqueue_tick -> HotpathAssembly.ingest_callback -> QuotePacker -> ring_commit`
path. It warms the compiled functions, uses synthetic Decimal prices with depth 0, 1 and 5, and never
connects to a broker. It does not measure SDK/router work before `enqueue_tick`, legacy dispatch,
engine processing or order dispatch. TSC is non-serializing and host scheduling affects the tail.

```
.venv/bin/python scripts/roadmap/quote_ingress_latency.py \
  --samples 50000 --warmup 5000 \
  --json .agent/runtime/p2-evidence/redispatch-latency-after.json
```

Observed 2026-12-11 locally on x86_64, Python 3.12.12, 50,000 measured quotes per case,
5,000 warmups. Each cell is P50 / P99 in microseconds. The first after run remains the primary
after result; the repeat was prompted by a slowdown in the unchanged Tick path.

| payload | before | after, first | after, repeat | target P50 <= 3.5 us |
|---|---:|---:|---:|---|
| Tick | 2.985 / 8.740 | 4.373 / 18.339 | 3.187 / 12.676 | first missed; repeat met |
| BidAsk depth 0 | 3.476 / 9.759 | 4.225 / 18.878 | 3.776 / 20.979 | missed both after runs |
| BidAsk depth 1 | 4.581 / 12.217 | 5.266 / 23.231 | 4.653 / 12.492 | missed both after runs |
| BidAsk depth 5 | 7.537 / 21.314 | 9.268 / 38.025 | 7.784 / 22.704 | missed both after runs |

All 220,000 quotes committed in each run; no ring-full, ingress error or negative delta. These are
synthetic local measurements, not a production latency claim. The latency target remains unmet and
these callback measurements do not establish a performance improvement from the scaling refactor.
The old scaling reference passes the same 22 equivalence/isolation cases before and after the change;
disabling strict zip in a scoped fault injection makes three malformed-length cases fail.

## Shutdown test investigation

The unchanged `test_stop_async_stops_hotpath_before_order_drain_and_broker_logout` reproduces a
30-second timeout in the restricted local environment. The same target loaded from `2124e4355`
also times out; `system.py` and the shared shutdown fake are unchanged from that revision.
The fake's missing stop/dedup methods produce caught warnings and do not explain the wait.

```
stop_async -> _settle_and_close_order_broker_pool -> asyncio.to_thread
  executor worker: completed, idle
  loop: waits in selector; awaiting Future already finished
  _write_to_self -> csock.send(b'\0') -> PermissionError (EPERM) X
  task resumption (never reached without another loop wakeup)
```

A diagnostic loop timer exposes the coroutine chain and lets the test body progress; it is not a
passing run of the original test. A separate minimal `asyncio.to_thread(lambda: 1)` control records
the same self-pipe permission error. This is evidence of an environment wakeup failure, not a proven
production stop-path defect. No shutdown source or original test was changed, and that test remains
blocked here. Full-suite and release verification remain separate from this focused investigation.

## Runtime bindings and remaining limits

`RiskPublisher` mirrors risk state. The lockstep comparator can disarm an
engine on a mismatch. See [pipeline chains](../../architecture/pipeline-chains.md)
for the recovery sequence. On initial build and every roll the journal binds
its full flag to the current engine. Journal exhaustion and ingress faults
block arming, kernel NEW emission and queued NEW admission on the event loop.
These checks do not revoke an order already accepted by the adapter.

A CANCELLED status is trusted only when it carries `order_quantity` equal to the submitted quantity and a
positive `cancel_quantity`. Without them the fill count is unknown: shadow releases the R47 pending slot as
Python R47 does, enforce keeps it. The first occurrence of each quantity pair is logged as
`hotpath_terminal_unconfirmed`. Clean shadow lockstep while that event appears does not show that enforce
would keep quoting.

`_dispatch_on_loop` checks the arm generation before calling
`SharedAdmission.admit` and handing the command to the Python order adapter.
The adapter waits for the separate Python admission journal before its first
attempt. Recovery of a previous kernel ring and a kernel-owned reservation
ledger are still outstanding.

## P6 direct dispatch remains separate

`order/kernel_dispatch.py` provides `PreparedKernelSend` and
`DirectDispatcher` for mock-only integration checks. The runtime path above
uses the event loop.

```text
loop: prepare_kernel_send -> execute_with_outcome(prepare_only=True)
      -> NEW: rate credits + token + early fill/ack sentinel -> ticket
      -> CANCEL: resolve live target -> ticket
consumer: take_checked -> mirrored gates + epoch/expiry -> DirectDispatcher
          -> loop register_kernel_send (synchronously confirmed)
          -> mirror + owner recheck -> NEW mark_sent -> final gate check
          -> client.place_order / client.cancel_order on consumer thread
loop: complete_kernel_send -> broker IDs / cancel watch -> terminals
```

Preparation shares the existing adapter gate implementation: mode/session,
HALT, dedup, capacity, per-symbol rate, strategy/global circuit breakers,
global rate, platform degradation, shadow interception and client validation.
It also checks broker pressure, deadline, codec, CA, token availability and
limit order type before pre-registering fill correlation. Tokens and tickets
are single use; rate credits are spent before handoff. A prepared ticket alone
is insufficient authority to send. `DirectDispatcher` requires an explicit
fresh authoritative gate callback, a valid seqlocked epoch/expiry permit and a
synchronous ledger `mark_sent` confirmation; a missing callback refuses.
`hotpath/dispatch_control.py::DISPATCH_GATE_WORDS` declares one int64 word per
mode/session, HALT, dedup, capacity, symbol/global rate, strategy/global CB,
degradation, shadow/client, backpressure/deadline, codec/CA/token/price type,
exchange/tracking/correlation, API/broker lane capacity and admission/journal
readiness. The `target` word applies to cancellation. Exactly 1 means ready;
zero and unknown values refuse. `DG_NEW` and `DG_CANCEL` are the only accepted
masks. CANCEL bypasses mode/session, HALT, rate/CB, exposure/degradation and CA
checks as the normal adapter does; client/shadow, target/correlation and API
capacity still apply. Client/facade readiness covers any client-owned session
quarantine; this packet invents no separate adapter quarantine flag.

A control permit and all gate words default to denied. The future owner must
scope each epoch to its admitted command and publish/invalidate every affected
word. No live gate publisher is implemented here. `take_checked` optionally
checks the NEW mask and epoch nogil before building a Python object. Legacy consumers without this optional
control retain their existing HALT/deadline checks.

`CMD_SDK_TSC` is written inside the stamped dispatcher immediately before the
would-send/send boundary, after ticket validation and mark confirmation.
`DispatchNotSent` means SDK entry was provably not reached. Exceptions raised
by `place_order` retain the prepared tracking and are posted back as unknown
for phantom reconciliation. `register_kernel_send` confirms NEW early ack/fill identity or marks the CANCEL
target inflight on the loop before the SDK can run. The consumer waits at most
one second for that confirmation and refuses a timeout; this handoff is outside
any no-allocation or latency guarantee. `complete_kernel_send` returns broker
ID/terminal handling and cancel watches to the loop and never revives terminal
orders. Unknown CANCEL outcomes retain the target and inflight/watch state.
`LoopCancelSide` expands only matching live strategy/symbol/side orders on the
loop, then uses normal adapter cancellation. The optional consumer `busy` idle
policy requires a pinned CPU; shadow keeps the default sleeping policy.

### Missing prerequisites and limits

The current `HotPathEngine` never constructs or reserves the standalone
`hotpath/ledger.py` ledger. `kernel.apply_feedback` has no ledger owner or
`FBK_MARK_SENT` consumer. The journal is not an admission bridge. Adding a
feedback constant without a reservation and confirmed application would give a
false send-safety guarantee. Therefore P6 cannot safely wire direct consumer dispatch
on this baseline. It also lacks a runtime owner that invalidates consumer
permits atomically with every gate mutation. Expiry alone does not close that
race; the direct seam requires authoritative validation and is not enabled by
assembly.

Per-order ticket/kwargs construction currently happens during loop preparation,
not inside the measured consumer window. There is no reusable broker-native
contract/order template implementation here. Mock boundary measurements exclude
that work, GIL reacquisition, real SDK/network time, and the missing owner
handoff. They cannot establish the requested end-to-end P50 <= 2 us target.
P4 must supply the actual `ratelimit -> ledger_admit -> journal ADMIT` owner,
the kernel-ledger bridge, confirmed mark-sent feedback and live mirror
publication/invalidation. P6 does not implement those P4 jobs. Template
construction and admission/dispatch atomicity also need validation before
selecting the direct dispatcher or claiming complete P6 delivery. Local ledger
and journal arrays alone are insufficient admission authority.

Focused regressions: `tests/unit/order/test_kernel_dispatch.py` covers shadow
release/stamping, refusal parity of shared preflight gates, epoch freshness,
pre-entry versus unknown ledger exposure, early fill identity, terminal races,
consumer-thread NEW/CANCEL SDK calls, side cancellation and busy idle behavior.
Table tests compare actual adapter gate outcomes against mirrored-word verdicts;
a conservative AST inventory makes changed preflight conditions require review.
This validates the mirror schema and mock seam, while live publication and
atomic mutation ownership remain unimplemented.

Measurement evidence is pending the final orchestrator run of
`scripts/roadmap/p6_dispatch_latency.py`. Its shadow output includes verdict-to-SDK
P50 and P99, and keeps the production target marked `NOT VERIFIED`.
