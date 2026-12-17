# ADR-011: Gate A asks for a real source and judges the data the lane reads

## Status
Decided by the owner on 2026-11-16: "研究來源必須真實、資料來源必須可重現；
既有架構不應阻止非論文來源的合法 Alpha。" (research sources must be real, data
sources must be reproducible, and the architecture must not block a legitimate
alpha whose source is not a paper). Implemented on branch
`feat/gate-a-real-sources`, not merged. No alpha manifest was edited.

## Context
Strict Gate A (`require_paper_refs`, `require_paper_index_link`,
`enforce_data_governance`, `require_data_meta`; set by `research/pipeline.py`
in strict mode) closed the governed lane to every registered alpha (ADR-009,
"Measured on real data": 0 of 12).

```
manifest.paper_refs --> _resolve_paper_ref --> key or arxiv_id of the
                                               paper index only
   "r47_maker_strategy", a desk analysis,      X anything else: unresolved,
   another alpha, a repo document                Gate A fails

manifest.data_fields --> columns of the --data files
   maker lane: MakerEngine reads ClickHouse    X the lane never opens the
   through the governed reader                   files; the check judged
                                                 data the run does not use
```

Two different faults: the first asked "is it a paper" where the requirement is
"is it real"; the second checked reproducibility and fields on the wrong data.

## Decision

### 1. A source is real when it resolves to something the repository holds
`manifest.paper_refs` keeps its name (the manifest contract is not edited) and
now holds typed references (`src/hft_platform/alpha/_gate_a_sources.py`):

| Reference | Resolves when |
|---|---|
| `paper:<x>` or a bare `<x>` | `<x>` is a key or `arxiv_id` of the paper index (unchanged rule) |
| `doc:<path>` | a non-empty document (`.md`, `.rst`, `.txt`, `.pdf`, `.ipynb`) under `docs/`, `research/` or `outputs/` that git tracks and that is not part of an alpha package; its sha256 is written into the Gate A report |
| `alpha:<alpha_id>` | another alpha package (a directory holding `impl.py` or `manifest.yaml`) under `research/alphas` or `research/archive/<batch>/`; not the alpha itself |

- Every reference must resolve. One unresolved reference fails Gate A, as
  before.
- At least one resolved reference must be a paper or a document. `alpha:` is
  lineage: it says what the alpha was derived from, not where the idea came
  from, so lineage alone fails (`no_primary_source`), under either flag.
- An alpha's own files are not its source, and code, configuration and data
  files are not documents: `doc:` refuses anything inside an alpha package
  (as the path is written and as it resolves), anything outside the trees
  where research material lives (`DOC_ROOTS`: `docs/`, `research/`,
  `outputs/`; agent rules, test notes and build files are not research
  sources), and anything whose suffix is not written material. Another alpha
  is cited as `alpha:`.
- A reference that names nothing (`paper:`) does not resolve.
- `require_paper_index_link` (the index row must list the alpha) applies to
  papers only; a document is cited by the manifest itself.
- Nothing reads the network. A URL is not a source the repository holds.

### 2. Gate A judges the data the lane reads
`GateCMakerRuntime.strategy_fields` declares what a strategy can read off the
events the maker lane hands it: `STRATEGY_EVENT_FIELDS` in
`research/backtest/maker_engine.py` (time, best bid and ask with their sizes,
scale, mid, spread). `MakerEngine` calls `on_tick` for quote events only;
trades go to the fill model and never reach the strategy, so the trade fields
are not in the declaration. For a maker alpha, Gate A checks
`manifest.data_fields` against it (existing aliases apply) and reports the
`--data` files as not read instead of judging their columns, roots and
metadata. The maker scorecard no longer takes `data_ul` and the data
fingerprint from the sidecar of a file the run did not read; they stay
unknown. The taker lane, which does read the files, is unchanged.

### 3. A maker run that must be reproducible must record what it read
In a governed run, or any run with `enforce_data_governance`, the maker lane
returns INVALID (`gate_c.data_reproducible`) unless every window the source
read is recorded with a hash of its rows (`data_reads.rows_hashed`). The
governed reader already records them; `evidence reproduce` already refused a
run without them. The requirement now holds at the time of the run.

## What does not change
- Every other Gate A check: complexity, latency profile, the taker lane's
  field, root and metadata checks, an alpha with no source at all.
- A bare reference is still a paper reference and still fails when the index
  does not hold it. Nothing that failed for being unresolvable now passes.
- Without the governance flags, references are not resolved (as before).

One thing is stricter than before and was not asked for by name: with
`require_paper_refs` alone (no index link), references are now resolved, so an
unresolved bare name that used to pass fails. "Must be real" is the reason.

## Measured on the registered alphas (2026-11-16, manifests as they stand)
0 of 12 pass strict Gate A, for reasons that are now each true of the alpha:

- Sources: all 12 cite only bare names. 2 of r52's 3 resolve as papers; every
  other reference resolves to nothing (`r47_maker_strategy`,
  `memory/backtest_method_reliability`, author-year paper names the index
  does not key by). 4 distinct references name another alpha and 1 names a
  tracked document, but none is written as `alpha:` or `doc:`. Whether to
  restate them is the owner's call; a manifest is not edited to pass a gate.
- Fields: all 11 maker alphas declare a field the lane does not hand a
  strategy: `trade_volume` in 8, `trade_price` in 7, `trade_direction` in 6;
  per-instrument fields of a two-leg strategy in 2; `tob_changed`,
  `session_date`, depth and external series in others. The two strategies
  read for this ADR (c60, c17) return `Hold` on a trade event, so their
  manifests declare more than the code uses.
- Complexity: c17 (`O(1) per tick`), c1, c30 and c74 fail the exact-match
  complexity check. Not part of this decision; reported, not changed.

So the lane is no longer closed by the architecture, and it is not yet open
for any alpha: c17 needs a real source, a field list that matches what its
strategy is handed, and a complexity string the check accepts.

## Known limits
- Gate A checks that a document exists, is tracked, is written material and
  is not empty. It cannot check that the document is about the alpha or that
  what it says is true: any tracked note under `docs/` passes the mechanical
  check, and so would a `.txt` there that is really a configuration file.
  That judgement stays with the reviewer, who now has the path and the hash.
  A source kept in another tree needs `DOC_ROOTS` extended, a visible change.
- The run stamp still hashes the `--data` files a maker run was given
  although the lane does not read them, so a rerun needs the same files.
- A broken research import now raises while Gate A asks the lane for its
  fields, before the feasibility report is written; it used to raise in
  Gate C.
- `gate_c.data_reproducible` is checked after the engine has run (the reads
  exist only then); a source that records nothing wastes one run. It sits
  after both the plain and the rolled branch; only the plain one has a test.
- "Tracked" fixes the content only together with a clean tree, which a
  governed run already requires. In an exploratory strict run a tracked file
  may carry uncommitted edits; the hash in the report is of the file as read.
- Field names are matched with the existing one-way aliases (`bid_px` finds
  `bid_price`; `best_bid` does not). `trade_direction` is not handed to a
  strategy by the maker lane; a strategy that infers it from prices declares a
  field the lane cannot provide.
- The lane declaration is the event type's fields. It does not prove that the
  ClickHouse rows behind an event are complete on a given day (the 7 schedule
  days without the scheduled contract are found by the run, not by Gate A).

## Evidence
- `tests/unit/alpha/test_gate_a_real_sources.py`: each reference kind and
  each way it fails to resolve, source governance through `run_gate_a` under
  each flag, the lane field check, which lane declares fields.
- `tests/unit/backtest/test_maker_strategy_event_fields.py`: the real engine
  hands a recording strategy quote events only.
- Independent review (2026-11-16) asked for changes: the lane had declared
  the trade fields; `doc:` accepted the alpha's own `impl.py` and any tracked
  file; lineage alone passed under the index-link flag alone; `paper:` with
  no value resolved to the first index row without an arxiv id; `alpha:*`
  resolved; a git pattern could stand in for a tracked file. Each is fixed
  with a test that an in-memory mutation of the fix fails.
- `tests/integration/test_evidence_reproduce_e2e.py` section 11: a governed
  maker run without hashed reads is INVALID; an exploratory run without data
  governance is unaffected.
