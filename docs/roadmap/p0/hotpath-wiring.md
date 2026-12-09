# P0 hot-path wiring: the `hotpath.mode` switch (packet P1)

Source: `src/hft_platform/hotpath/assembly.py`. Config: `config/live/hotpath.yaml`.
Tests: `tests/unit/hotpath/test_hotpath_assembly.py`.

## Switch

| key | meaning | default |
|---|---|---|
| `mode` | `off`, `shadow` or `enforce` (quoted string) | `"off"` |
| `kernel_cpu` | CPU the kernel thread pins itself to, or `null` | `null` |
| `consumer_cpu` | CPU the command consumer thread pins itself to, or `null` | `null` |
| `journal_ring_dir` | tmpfs directory for the journal ring (`ring-<epoch>.jnl`) | `/dev/shm/hft_hotpath` |
| `journal_segment_dir` | disk directory for the journal segments | `.state/hotpath_journal` |

- A missing file means `off`. A non-empty `HFT_HOTPATH_MODE` overrides `mode`.
- An unknown mode, an unknown key, an unquoted `off` (YAML reads it as a boolean) or a negative CPU
  raises `HotpathConfigError` at boot.
- `off` builds nothing: `SystemBootstrapper._wire_hotpath` returns `None` before importing the compiled
  modules, adds no resolver hook and starts no thread.
- `shadow` builds the stack described below. Its consumer's dispatcher (`ShadowDispatcher`) counts and
  drops every command and holds no broker object. An R47 configuration the kernel does not implement
  (`UnsupportedConfigError` from `engine.r47_config`) falls back to `off`: logged as
  `hotpath_shadow_fallback_off` and counted on `startup_warnings_total{component="hotpath"}`.
- `enforce` refuses boot (`HotpathBootRefused`) unless `HFT_PENDING_LEDGER=enforce`,
  `HFT_ORDER_MODE=live`, `loop_id: r47_tmf_v1` and the registered strategies are exactly
  `[R47_MAKER_TMF]`; an unsupported R47 configuration also refuses boot. In this packet the
  enforce dispatcher (`RefusingDispatcher`) refuses every NEW with `DispatchNotSent`; broker
  dispatch, `RiskPublisher` and `arm_trading` are later packets, and nothing here arms the kernel.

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
     -> HotpathJournal (once per process) .start -> engine.start(kernel_cpu)
     -> consumer.start (consumer_cpu)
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

## Not in this packet

- Quotes are not fed into the kernel's event ring yet (`hotpath/ingest.py` `QuotePacker` is not wired
  to the market-data path), so a shadow kernel sees no market data until a later packet wires it.
- `RiskPublisher` is not constructed. `StormGuard.set_state_sink`, `set_halt_exempt_sink` and
  `RiskEngine.set_config_state_sink` each replace a single sink, and
  `RiskPublisher.apply_kernel_requests` writes daily-loss state into the production validator, so it
  waits for its own packet. Without it the kernel is never armed and its control state is stale, so
  the kernel risk check rejects every NEW.
- Journal recovery of an earlier epoch's ring, the lockstep comparison with `strategies/r47_maker.py`,
  and SDK dispatch from the consumer thread.
