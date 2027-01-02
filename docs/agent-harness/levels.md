# Level table

Part of the agent harness; task T02 of stage 1. The owner released stage 1 on 2026-12-26 and decided that adding a test file does not need the owner. On 2026-12-29 at 14:28 the owner answered "照建議，繼續跑" (go on as advised) to a list that named the placements under Disputable; nothing shows that they read this page.

- Table: `config/harness/levels.toml`. The first rule that matches a path wins; a path no rule matches is an error.
- Program: `scripts/harness_level.py`; tests: `tests/unit/test_harness_level.py`.

```sh
uv run python scripts/harness_level.py PATH...                  # levels of files
uv run python scripts/harness_level.py --diff main              # level of the change in this checkout
uv run python scripts/harness_level.py --check                  # every file in src/, scripts/, tests/, config/ has a level
uv run python scripts/harness_level.py --history 2026-06-01     # counts below; add --list for one line per change
```

## How a level is computed

1. The level is money, data, operations or other. **Judge-class** is a second mark beside it; a judge-class change needs at least what a money-class change needs. A new `tests/**/test_*.py` is not judge-class; changing, renaming or removing one is, and so are a new `conftest.py` and a new fixture.
2. **Import rule:** a Python file that a money rule under `src/` imports, directly or through other imports, is money-class. It is read from the source with `ast`, function-local imports included, `TYPE_CHECKING` imports excluded. On the tree of 2026-12-26 the direct edges under `src/` equalled those of `grimp` (the graph behind import-linter).
3. A parent package of an imported module is money-class too, because its `__init__` runs; what that `__init__` re-exports is followed only when something imports it by name.
4. A change takes the highest level of its files. Each is judged at the base and at the head, so removing an import in the same change does not lower it; a deleted or renamed file is judged by its old path too.

The program reads the table from the working tree, also for old revisions.

## Past changes

First-parent changes on `main` (`bedcf5beb`) since 2026-06-01, computed with today's table.

| Level | Changes | By the table alone | Of which judge-class |
|---|---|---|---|
| money | 213 | 185 | 154 |
| data | 9 | 24 | 5 |
| operations | 161 | 169 | 104 |
| other | 137 | 142 | 116 |
| total | 520 | 520 | 379 |

- **Money-class only through the import rule: 28** (13% of the money-class changes).
- Money-class or judge-class, so the owner is needed: 438 of 520 (84%). With added test files judge-class it was 454. The level alone would be 213.

### The 28 changes

Table level, the first imported file that raised it (and how many more), and its importer.

| Change | Table level | File | Imported by |
|---|---|---|---|
| `8ff365010` | data | `monitor/_redis_publish.py` (+1) | `services/market_data.py` |
| `c66606b16` | other | `alpha/provenance.py` | `alpha/shadow_parity.py` |
| `01e2d3335` | other | `alpha/outcomes.py` | `alpha/shadow_parity.py` |
| `aad402693` | data | `recorder/_loader_batch.py` (+4) | `recorder/loader.py` |
| `3ccef2b69` | data | `recorder/_loader_dlq.py` | `recorder/loader.py` |
| `adf8feccf` | data | `recorder/_loader_dlq.py` | `recorder/loader.py` |
| `70c3d5a26` | operations | `monitor/__init__.py` | `services/market_data.py` |
| `4315ce74d` | data | `services/_md_reconnect.py` | `services/market_data.py` |
| `1e0f1629e` | data | `ipc/shm_snapshot.py` (+1) | `services/market_data.py` |
| `63bf911f7` | operations | `cli/__init__.py` | `cli/_run.py` |
| `4cb370914` | operations | `cli/__init__.py` | `cli/_run.py` |
| `73dbca94f` | other | `alpha/shadow_parity.py` | `replay/cli_runner.py` |
| `200a153c2` | operations | `backtest/_elapse_loop.py` (+2) | `backtest/adapter.py` |
| `5d7268ef7` | other | `alpha/shadow_parity.py` (+1) | `replay/cli_runner.py` |
| `dfd3652c2` | operations | `cli/__init__.py` | `cli/_run.py` |
| `ca038e846` | data | `services/market_data.py` | `services/registry.py` |
| `a63ee552b` | operations | `utils/logging.py` | `services/system.py` |
| `c87667ea8` | operations | `observability/metrics.py` | `strategy/runner.py` |
| `66e1e57a2` | data | `services/_md_reconnect.py` | `services/market_data.py` |
| `192c116fc` | operations | `utils/logging.py` | `services/system.py` |
| `fbfc9e054` | data | `services/_md_reconnect.py` (+1) | `services/market_data.py` |
| `327fcb427` | data | `recorder/batcher.py` | `recorder/worker.py` |
| `3d05693e9` | data | `recorder/loader.py` (+1) | `recorder/worker.py` |
| `d46f76b3f` | data | `recorder/mapper.py` | `services/system.py` |
| `5db73c2f1` | data | `services/_md_reconnect.py` | `services/market_data.py` |
| `634414204` | data | `services/_md_reconnect.py` (+1) | `services/market_data.py` |
| `8a7a4d48a` | other | `alpha/replay_parity.py` | `replay/cli_runner.py` |
| `b5a394ea9` | data | `recorder/schema.py` | `recorder/writer.py` |

## Disputable placements

They stand by the answer quoted at the top. Alternatives were computed on the same 520 changes.

| Placement | Now | Why it could be otherwise |
|---|---|---|
| Import rule follows the whole chain | 28 changes raised | Following direct imports only raises 11; money changes fall by 17, but a helper of a helper then escapes. |
| `recorder/**` and `services/market_data.py` become money by import | money | The trading process wires the recorder in; most of the data level disappears (24 changes to 9). |
| `cli/_ops.py` is money | money | It holds flatten and re-arm commands, but also backtest commands, which pull `backtest/**` into money; moving it to operations changes one past change. |
| `cli/_run.py` is money | money | It starts trading, but its replay command pulls `replay/**` and parts of `alpha/**` into money. |
| All of `feed_adapter/**` is money | money | Quote-only code could be data; risk and strategies price from it. |
| `docker-compose*` is money | money | It sets the default order mode, but most edits concern images and monitoring; as operations, 6 fewer changes need the owner. |
| All of `config/env/**` is money | money | Some keys there only configure logging or storage. |
| Symbol lists (`config/symbols.*`, `watchlist*`) are money | money | They look like data, but multipliers and the traded contracts come from them. |
| `services/bootstrap.py` and `services/system.py` are money | money | Much of their code is wiring of reports and monitoring. |
| `ops/**` is split by file name | money or operations | A new file in `ops/` silently gets operations unless a money module imports it. |
| `utils/**`, `core/**`, `engine/**` have a low base level | by import | An explicit money level would not depend on the graph. |
| `scripts/daily_reconcile.py` is data | data | It compares positions and PnL, so it could be money. |
| `pyproject.toml` and `Makefile` are judge-class | operations, judge | Every dependency bump then needs the owner. |
| Research gates in `alpha/_gate_*` and `alpha/_sub_gates/**` are judge-class | judge | They are research checks, not checks of product code. |
| Product guards (`risk/**`, storm guard) are money, not judge-class | money | "Guards" in correctness is read as guards on the work of agents. |
| `scripts/roadmap/**` is judge-class | other, judge | Several are one-off probes; others back P0 evidence checks. |
| `rust_core/**`, `rust/**`, `Cargo.*` are money | money | Not every module there is on the order path; the import rule does not read Rust. |

## Disagreements with the owner

None recorded. The table stands by the owner's answer quoted at the top. They have not gone through the computed levels one by one.

## Limits

- Imports by string (`importlib.import_module`, for example strategies loaded from configuration) are not followed; `strategies/**` is money by rule.
- Code that money modules reach through data, files, shared memory or a subprocess is not an import and is not raised.
- Changes are judged by file: a comment in a money file is money-class.
- The level of a past change is what today's table says, not what anyone decided then.
