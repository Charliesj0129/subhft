---
name: validation-gate
description: "Interpret alpha Gates A-F, diagnose promotion blockers, and judge whether evidence suffices, given the loop_v1 L11 registry freeze. Use when reading validation or promotion output or deciding if an alpha may advance. Not for authoring alphas or backtest setup."
---

# Alpha validation gates

Thresholds come from the active profile, `config/research/profiles/vm_ul6_strict_v2.yaml`
(same thresholds and blocking list as the frozen `vm_ul6_strict.yaml`); the handbook
`docs/runbooks/alpha-development-workflow.md` copies them (sections 6-7, kept equal by
`tests/unit/alpha/test_research_handbook.py`) and defines the verdict vocabulary (section 2).
Code: `src/hft_platform/alpha/_gate_c.py`, `promotion.py`, `outcomes.py`.

## Freeze

The live registry is locked to `r47_tmf_v1` (loop_v1 L11, `docs/loop_v1_stabilization_charter.md`,
`.github/workflows/freeze-guard.yml`). A new alpha can complete its gates, canary,
and shadow evaluation but cannot replace the active loop. Never edit
`config/loops/<id>.yaml` or the live registry to "advance" an alpha.

## Gate map

| Gate | Question | Evidence |
|---|---|---|
| A | Is the manifest, dataset, and governance valid? | manifest, sidecar metadata, allowed roots, complexity |
| B | Is it correct and testable? | alpha tests discovered from the repo root, coverage |
| C | Does it hold under realistic assumptions? | scorecard, latency profile, stress, walk-forward; separate warn-only from true blockers |
| D | Is it eligible for promotion? | configured thresholds plus feature-set parity with live; strict profile has blocking sub-gates and needs a replay-parity report |
| E | Is paper-trade execution quality adequate? | recorded shadow sessions, reject rates, governance report |
| F | not applicable; the profile declares `not_applicable_gates: gate_f: rust_paused` (Rust was removed 2026-11-23) | none |
| Canary | Controlled exposure | canary config and `hft alpha canary evaluate` |

## Run and read

```bash
uv run hft alpha validate --alpha-id <alpha_id> --data <file.npy ...>   # Gates A-C; both flags are required
uv run hft alpha cheap-screen ...                    # pre-Gate-A IC / turnover / cost triage
uv run hft alpha promote --alpha-id <id> --owner <you>   # Gates D-E, writes the canary config
uv run hft alpha canary status
uv run hft alpha canary evaluate ...
```

Artifacts: governed runs under `HFT_RESEARCH_EVIDENCE_ROOT` (`runs/`, `validations/`,
`promotions/`, `ledger/verdicts.jsonl`); `research/experiments/**` is frozen legacy evidence.
`python -m research status` shows the ledger-derived status.

## Common blockers

| Symptom | Likely cause | Action |
|---|---|---|
| Gate A rejects metadata | missing or stale sidecar | restamp and validate |
| Gate B fails | launched from `research/`, not the repo root | rerun from the root |
| Gate C Sharpe collapses to zero | latency wrapper keeps deferring fills | inspect position-latency logic (`hft-backtest`) |
| Gate C inflated | missing `local_ts` or wrong step cadence | rebuild data with timestamps |
| Gate D: feature-set version | manifest and live registry diverged | align the version |
| Gate D: no latency profile | scorecard lacks one | declare a measured profile |
| Gate D: synthetic equity | `require_real_equity` is true | use real data |
| Gate E | too few sessions or incomplete reject evidence | record more sessions |

## Judgment

Treat a pass as evidence, not as a verdict on the idea: statistical gates use
Benjamini-Hochberg or effective test counts rather than p-values alone, and a
gate threshold is never relaxed after seeing the result. PASS / KILL / NEEDS-MORE-DAYS /
INCONCLUSIVE / INVALID are reported as `derive_verdict` wrote them; a KILL needs a powered
FAIL, and an INVALID run has no verdict. Canary is config-driven and
reversible at every stage (states `hold`, `escalate`, `rollback`, `graduate`).

## Done when

Each gate is reported PASS, FAIL (with the failing check and output), or NOT RUN,
and the next action respects the freeze.
