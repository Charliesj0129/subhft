# Baseline: cost per correct change (2026-12)

Part of the [agent harness](README.md). It extends the first measurement in [baseline.md](baseline.md) (task T01 in [stage 0](stages/stage-0.md)). The method follows "What counts as cost" in [kernel.md](design/kernel.md) (approved by the owner on 2026-12-26, T51).

**Status:** partial. Covers model tokens of the local run records only. Open: compute, Codex, the owner's time, incident losses, and the owner's spot check.

## Result

| Denominator | Definition | Changes | Cost per correct change (list price) |
|---|---|---|---|
| Changes touching `src/` (primary) | first-parent commits on `main` merged in 2026-12 that touch `src/`, minus the wrong ones from baseline.md (33 - 4) | 29 | **USD 48.14** |
| All changes on main | every first-parent commit on `main` merged in 2026-12, minus the same 4 wrong ones (63 - 4) | 59 | USD 23.66 |

Caveats for both figures:

- December is partial: records and merges run to 2026-12-26; the figures are from the run at 05:19 UTC and move as records are added. Its records begin on 2026-11-24, so November is partial too.
- The wrong count (4) comes from the src/-only error-rate method, so the all-changes figure is a rough upper bound on the error share.
- The cost covers only the models priced below, and only assistant messages of this project's run records.

## Method

- **Script:** `scripts/harness_cost.py`, read-only. Tests: `tests/unit/test_harness_cost.py`, synthetic records only. Both come with a later PR.
- **Records:** every `.jsonl` under the Claude Code project directories whose name starts with `-home-charlie-hft-`, subagent files included. Only the message id, model, timestamp and usage fields are read. Text, paths and session ids are never stored.
- **Counting:** each assistant message id is counted once. Failed attempts count. Duplicate copies of a message (resumed or subagent files) are skipped and reported; no duplicate carried a different usage object.
- **Data quality:** malformed lines, assistant records without id or usage, cache writes without a TTL breakdown, and unpriced models are counted and reported in the output, never skipped silently.
- **Cost:** tokens times list price per category (input, 5-minute and 1-hour cache writes, cache reads, output). Haiku 5.5 uses its long-prompt tier per request above 100,000 prompt tokens. US-only inference would add 1.1x; none occurred.
- **Prices:** Anthropic pricing page, `https://platform.claude.com/docs/en/about-claude/pricing`, read on 2026-12-26 (the model table in the claude-api skill is dated 2026-12-10 and agrees on the models used). Priced: claude-opus-5-6, claude-opus-5-5, claude-sonnet-5-6, claude-sonnet-5-5, claude-haiku-5-5. The records' `<synthetic>` placeholder model has no price and carries zero tokens.
- **Changes:** `git log main --first-parent --name-only`, grouped by committer date. The wrong counts per merge month are the src/ cohort values in [baseline.md](baseline.md).

## Not included

- These are list prices, not what a subscription is billed.
- Compute for checks, replay and the judge; Codex; the owner's time; losses from incidents.
- Rework of errors found later beyond the wrong-change counts above.
