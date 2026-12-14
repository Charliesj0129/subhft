# ADR-009: a governed run can be run again, and the rerun is not new evidence

## Status
Proposed (2026-11-15). Builds on ADR-005 sections 5 and 6. Changes no gate threshold, floor,
profile, verdict rule or status rule. No governed run has been made or reproduced with it yet;
two exploratory runs of the Gate C maker lane on real data compared equal (see "Measured on
real data" and "Not done").

## Context
ADR-005 gave every run a RunStamp and sealed governed runs under an evidence root. The stamp
identified a run; it could not be used to run it again, and nothing compared two runs:

- the maker lane reads ClickHouse. The stamp hashed the `--data` files, which that lane never
  reads, and recorded neither which windows were read nor what the rows were;
- the maker lane's config hash was the empty string;
- no run kept its resolved `ValidationConfig`;
- a maker run reads "every day the source holds" at the moment it starts, so the same command
  a day later is a different run;
- `EvidenceWriter.verify` existed but no command called it, and there was no rerun or compare
  command;
- a strict pipeline run that reached PASS always went on to promotion, so there was no way to
  make a governed measurement without that step.

"Reproducible" was therefore a property nobody could check.

## Decision

### 1. The stamp records what a rerun needs
`run_stamp.v1` gains three optional parts. `None` means "not recorded", as everywhere in the
stamp.

- `invocation`: the resolved `ValidationConfig` (`config_record`; the profile by name and a
  sha256 of its loaded content), the command line with the checkout and home directory
  replaced, and the engine settings actually used.
- `data_reads`: the governed reader's provenance of every database window read, each with
  `rows_sha256` (a hash of the rows handed to the engine), and two digests:
  `content_sha256` over `(symbol, start_ns, end_ns, rows_sha256)` is the data identity;
  `sha256` over the whole provenance also covers dedup statistics of the context days and can
  differ between two runs that were given the same rows.
- `lock_sha256`: the checkout's `uv.lock` (what the lockfile asks for, not what is installed).

The maker lane hashes the settings it hands to `MakerEngine` (instrument, fill and cost model
with their numbers, latency profile by name and value, roll protocol, the trading days run)
into the run's config hash. The strategy's parameters and engine defaults are code and are
covered by the module hashes.

### 2. A maker run fixes its trading days before it runs
The lane lists the days first, records them in the engine settings and passes them to the
engine. `ValidationConfig.maker_days` pins them; a pinned day the source no longer holds makes
the run INVALID. A rerun pins the days of the run it repeats.

### 3. A rerun is the same look, not a new one
`ValidationConfig.reproduces` names the sealed run a rerun repeats. Such a run:

- is refused unless it is the same evaluation again. The named run must be a sealed run of the
  same alpha, not itself a rerun, on the commit the checkout is on, and it must have recorded
  a config equal to this one in every field except the four a rerun may differ in
  (`RERUN_FREE_CONFIG_KEYS`: the link, the checkout path, the evidence root path, and
  `maker_days`, which is compared with the days the original ran instead). The profile is
  compared by content hash; a run that recorded only the profile's name is refused. A maker
  rerun must be pinned to exactly the original's trading days. Anything else is a new
  evaluation and goes through the pipeline. Review finding: without the config check, a
  changed evaluation could be sealed under a rerun's exemptions (no verdict event, no
  holdout look);
- is sealed, and its manifests carry the link;
- appends **no verdict event**. Alpha status derives from the latest verdict event, so a
  rerun's events would move a status (GATE_D back to GATE_C) or kill it for good without new
  evidence. Review finding, reproduced with `derive_status`;
- has its holdout read recorded with the link. It is counted under `prior_reruns`, not as a
  new look, only when the named run itself has a recorded read of that holdout key. A read
  of a holdout the original never read is recorded with `new_look` and counted like any
  other read;
- is not the alpha's latest run. `ExperimentTracker.list_runs` leaves reruns out unless asked
  (`include_reruns`), so promotion, the correlation pool and paper-trade selection resolve
  "latest" to a run that is not a rerun. The index and `research status` do the same and
  count reruns separately (`rerun_count`). `promote_alpha` refuses a scorecard whose sealed
  directory carries the link in its manifest or in its run stamp: the stamp's copy is covered
  by the manifest's hashes, the manifest's own copy by nothing. Review finding: a newer rerun
  would otherwise have been promoted, or killed, under a run id with no `gate_c` event.

What the rerun found goes to `ledger/reproductions.jsonl`, one event per comparison:

| outcome | meaning |
|---|---|
| `REPRODUCED` | same recorded inputs, every compared result field equal |
| `NOT_REPRODUCED` | same recorded inputs, a result field differs: the run depends on something the stamp does not record |
| `INPUTS_CHANGED` | code, config, data, libraries or rules differ; the comparison says nothing about reproducibility |

The event lists the input groups that differ and those a stamp did not record (never counted as
"the same"), both stored Gate C verdicts, and the differing fields. No status rule reads it.

### 4. Commands
- `python -m research evidence verify [RUN_ID ...]`: every sealed directory against its manifest.
- `python -m research evidence compare RUN_A RUN_B`: inputs, then every result field. Writes
  nothing.
- `python -m research evidence reproduce RUN_ID`: verify the seal, rebuild the config from the
  stamp, rerun governed on the same commit and clean tree, compare, append the event.
- `python -m research run ... --validate-only` (strict only): Gates A-C governed and sealed;
  this run's promotion step never runs and its report says `promotable=False`. The sealed
  PASS stays in the evidence root, where a later `hft alpha promote` can act on it: the flag
  skips a step, it does not mark the result. A KILL is still recorded. Exit 0 needs a PASS
  and a successful index step.

### 5. What may differ between two runs of the same inputs
`MASKED_PATHS` in `research/registry/reproduce.py` lists every result field the comparison
skips, each with its reason: the run id and the two paths that contain it, the holdout access
counts, and `scorecard.correlation_pool_max` (depends on the other runs in the evidence root).
Results are compared exactly, floats included. A field that turns out to be volatile is added
there with a reason in a reviewed change; it is not tolerated silently.

## Consequences
- A sealed result can be checked by rerunning it, and "it did not reproduce" becomes a recorded
  finding with the fields that differ.
- Cost: hashing rows adds about 0.7 s per 500,000 rows (about 100 s on a 150-day maker run);
  `meta.json` grows by roughly 0.5-1 KB per window read.
- A run made before this change records no invocation and cannot be rerun mechanically; the
  command says so and writes nothing. The same holds for a stamp with engine settings but no
  trading days (written only by the first commit of this work; no such run was made).
- The comparison's "rules" group is unrecorded, never "the same", for a run that did not hash
  its profile.

## Known limits
- Exact comparison will flag last-digit float differences across machines or library builds as
  `NOT_REPRODUCED` or `INPUTS_CHANGED`. That is intended for now: no tolerance has been
  justified by a measurement.
- `rows_sha256` hashes values as JSON; a database client that returns another type for a
  column changes the hash although the values did not.
- The recorded config keeps the paths the run was given (a rerun needs them); they are
  absolute. This matters if the evidence root is ever published.
- Not covered by any identity: environment variables (the ClickHouse endpoint) and untracked
  or ignored files a strategy might read. The content hashes say what the endpoint returned.
- A maker run started during a session reads a partial trading day. The pinned days and the
  content hash make a later rerun report `INPUTS_CHANGED`; nothing stops the first run.
- The taker lane records its invocation and file hashes; its engine settings are not recorded
  separately (its config hash already existed).

## Measured on real data (2026-11-16)
Not governed runs. `run_gate_c` was called directly for `c17_tmf_frontmonth_native_maker`
(maker lane, local ClickHouse, profile `vm_ul6_strict_v2`, exploratory mode, trading days
pinned), twice per day set, each time in a process of its own, and the two sealed run
directories were compared with `evidence compare`. Gates A and B were not run, no verdict
event was written, and the verdicts below say nothing formal about the alpha. Runs and the
driver are under `~/hft_research_evidence_trial/` (outside the repo and the evidence root).

| Days | Commit | Rows read | Reads | Fields compared | Differences | Inputs changed | Verdict (both) |
|---|---|---|---|---|---|---|---|
| 5 (2026-10-22..29, one contract) | `a359808d1` | 3,388,809 | 5 | 906 | 0 | none | NEEDS-MORE-DAYS |
| 87 (2026-06-22..11-09, five contracts, four rolls) | `948da6e91` | 73,358,223 | 90 | 2,012 | 0 | none | KILL |

What this shows: on this machine the maker lane is deterministic, `rows_sha256`,
`modules_sha256` and `lock_sha256` repeat across processes, and the only fields that differ
are two of the five masked ones (`run_id`, `scorecard_path`). What it does not show:
`evidence reproduce` end to end on a governed run, the taker lane, another machine, or a
rerun after the archive has been reloaded.

Three facts found on the way, none of them about this ADR's code:
- The governed lane is closed for every registered alpha. All 12 (11 maker, 1 taker) fail the
  strict Gate A paper check: their `paper_refs` name internal notes, not paper-index keys. A
  strict pipeline run of c17 also fails Gate A's field check, which reads the `--data` file,
  a file the maker lane never reads.
- The full `TMF_frontmonth` schedule (173 days) is INVALID: 7 scheduled days around the
  February, March, April and June rolls hold no event of the scheduled contract. The engine
  refuses the run, as ADR-004 says it must.
- `gate_c.max_drawdown` takes `MakerEngine`'s drawdown, which divides each drawdown by the
  running peak of cumulative PnL at that moment, floored at 1e-9, with equity starting at 0.
  A run that loses before it has ever been ahead reports a drawdown of the loss times 1e9
  (1.5e12 and 1.8e14 in the two runs above) against a threshold of 0.15. Simulated with that
  formula, an honest maker with an annual Sharpe of 6 gets through the check 2.6% of the
  time and one with 10 gets through 17%, whatever the number of days; the sub-gate
  `max_drawdown`, which divides by the final peak, lets them through 99% and 100% of the
  time at 250 days (`~/hft_research_evidence_trial/drawdown_formula_check.py`). The core
  check is blocking, so a maker PASS is close to unreachable through the real engine. The
  capability benchmark and both sealed sets leave the Gate C core checks out, so none of
  their PASS rates measured this. Not fixed here: which formula the 15% was registered for
  is a decision about a gate.

## Not done
- No governed run has been made with this code and none reproduced, for the first reason
  above. Until one is, `evidence reproduce` itself is exercised only by the end-to-end test
  with a fake source and engine, and the mask list rests on the two comparisons above.
- `evidence reproduce` is not part of CI and no schedule reruns sealed runs.
- ADR-005 section 5 still describes the stamp without the three parts; this ADR is the record.
