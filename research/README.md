# research/

Governed alpha research: generators, the Gate C backtest runtime, the governed
pipeline and its tools. Nothing here enables live trading.

The handbook is
[`docs/runbooks/alpha-development-workflow.md`](../docs/runbooks/alpha-development-workflow.md):
lifecycle, verdict vocabulary, Gates A-F and their thresholds, the evidence root,
factory audit and index, layout and artifact rules. Rules for people and agents:
[`AGENTS.md`](../AGENTS.md).

## Quick start

```bash
make research ALPHA=<alpha_id> OWNER=<owner> DATA='<path.npy>'   # governed strict run (vm_ul6_strict_v2)
python -m research status [--alpha ID]                          # status derived from the ledger
uv run python -m research.factory audit                         # read-only layout and data audit
make research-check                                             # research tests and lint
```

### Strategies on historical 1-minute bars

`python -m research bars` judges strategies on the TXF, MXF, TMF and TXO bars in `hft.hist_kbars`:

```bash
python -m research bars build                             # once, and after new bars were collected
python -m research bars study FILE --mechanism ID         # discovery days (2017-06 to 2022); every study is a trial
python -m research bars open STUDY                        # held-out days (2023 to 2026-12-24), once, PASS or FAIL
python -m research bars status                            # what is left; exit 0 only when research is finished
```

A strategy file defines `trades(m)`; `research/bar_study/engine.py` shows the format. The judge decides fills, costs,
rolls and option settlement, and reruns the strategy on cut data to catch look-ahead. What was refuted and what is open is
in `config/research/bar_study/program.yaml`. The numbers in `config/research/bar_study/rules.yaml` are locked: held-out days stay shut
while the judge differs from `origin/main`. This stops accidents and shortcuts, not an account that sets out to read the
files. As a goal for an agent, use "`python -m research bars status` exits 0", not a Sharpe ratio: a target the data cannot meet
never ends, and invites opening the held-out days too early. A PASS is a candidate for forward testing, not a Gate A-F verdict.
A held-out FAIL names its kind and no number: `too_weak` (below the Sharpe floor or within what luck gives, which does not
prove it is worthless; only new data can decide), `cost` (does not survive doubled costs) or `too_few_days` (too few to judge).

A governed run needs `HFT_RESEARCH_EVIDENCE_ROOT` (absolute, outside this
repository) and a clean tree; see handbook section 5.

## Other references

| Topic | Source |
|---|---|
| Decision record | `docs/adr/005_research_v2.md` |
| Research data, scales, book depth (0-5) | `.agent/rules/70-research-data.md` |
| Backtest engines and their bias | `docs/runbooks/backtest-engine-selection.md` |
| Replay-parity gate | `docs/runbooks/README.md#research-gates` |
