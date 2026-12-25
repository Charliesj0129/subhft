"""Single entry point: python -m research <command> [args]

Factory commands (read-only governance):
  audit             Audit pipeline contract (writes factory_audit.json)
  index             Build machine-readable alpha index

Pipeline commands (alpha lifecycle -- strict / promotable):
  run               Strict SOP: factory audit -> Gate A/B/C -> Gate D/E -> index
  triage            Debug mode (requires HFT_RESEARCH_ALLOW_TRIAGE=1; never promotable)

Evidence commands (ADR-005 section 6):
  status [--alpha ID] [--json]  Effective alpha status from the verdict ledger
  evidence init                 Create the evidence layout and git init it locally
  evidence import-kills         Archive pre-ledger kills into legacy/kills.jsonl
  evidence audit-stale          Mark runs a registered defect affects (ledger/stale.jsonl)
  evidence verify [RUN_ID ...]  Check sealed evidence against its manifests
  evidence compare A B          Compare two sealed runs: inputs first, then every result field
  evidence reproduce RUN_ID     Rerun a sealed run and record whether it reproduced

`hft alpha` research subcommands (forwarded by the platform CLI, ADR-005):
  alpha {scaffold|search|mine|screen|validate|validate-batch|pipeline|
         batch-correlation|promote-batch} ...

Scaffold command:
  scaffold <alpha_id> [--paper ref] [--complexity O1|ON]
                    Scaffold a new governed alpha package under research/alphas/

Bar-study commands (1-minute bars of TXF/MXF/TMF/TXO; exploration, no verdict in the evidence ledger):
  bars {build|study|open|status}  Judge a strategy file; `status` exits 0 only when research is finished

Paper commands:
  fetch-paper <arxiv_id>          Fetch and index a paper from arXiv
  search-papers <query> [--max N] Search arXiv by query
  paper-to-prototype <paper_ref>  Scaffold prototype and link paper->alpha

Paper-trade commands:
  record-paper --alpha-id <id> ...     Record one paper-trade session
  summarize-paper --alpha-id <id>      Summarize paper-trade sessions
  check-paper-governance --alpha-id <id> [--strict]

Data governance commands:
  stamp-data-meta <data.npy>           Create metadata sidecar
  validate-data-meta <data.npy>        Validate metadata sidecar

Maintenance commands:
  audit-note-citations                 Audit note citation completeness
  backfill-note-citations              Backfill normalized citation headers
  triage-pyspy                         Parse pyspy SVGs and rank hotspots
"""

from __future__ import annotations

import sys

_FACTORY_CMDS = frozenset({"audit", "index"})
_PIPELINE_CMDS = frozenset({"run", "triage"})
_SCAFFOLD_CMD = "scaffold"
_PAPER_CMDS = frozenset({"fetch-paper", "search-papers"})
_PAPER_PROTO_CMD = "paper-to-prototype"
_PAPER_TRADE_CMDS = frozenset({"record-paper", "summarize-paper", "check-paper-governance"})
_DATA_GOV_CMDS = frozenset({"stamp-data-meta", "validate-data-meta"})
_DATA_PIPELINE_CMD = "data-pipeline"
_MAINT_CMDS = frozenset({"audit-note-citations", "backfill-note-citations", "triage-pyspy"})
_BATCH_CMDS = frozenset({"batch-search"})
_HYPOTHESIS_CMD = "hypothesis-queue"
_AUTO_SCAFFOLD_CMD = "auto-scaffold"
_EVIDENCE_CMDS = frozenset({"status", "evidence"})
_ALPHA_CMD = "alpha"
_CAPABILITY_CMD = "capability"
_BARS_CMD = "bars"

_USAGE = """\
Usage: python -m research <command> [options]

Factory:  audit | index
Pipeline: run  | triage
Evidence: status | evidence {init|import-kills|audit-stale|verify|compare|reproduce}
Alpha:    alpha {scaffold|search|mine|screen|validate|validate-batch|pipeline|
          batch-correlation|promote-batch} (as `hft alpha`)
Capability: capability judge-oc --spec <yaml> --out <dir> [--workers N] [--scale F]
Capability v2: capability judge-oc-v2-truth --spec <yaml> | judge-oc-v2 --spec <yaml> --out <dir>
Bars:     bars {build|study|open|status}
Scaffold: scaffold <alpha_id>
Paper:    fetch-paper <arxiv_id> | search-papers <query>
Paper-prototype: paper-to-prototype <paper_ref>
Paper-trade: record-paper --alpha-id <id> | summarize-paper --alpha-id <id> |
             check-paper-governance --alpha-id <id>
Batch:    batch-search <queries> | hypothesis-queue {ingest|list|top} | auto-scaffold
Data-governance: stamp-data-meta <data> | validate-data-meta <data>
Data-pipeline: data-pipeline {export-l2-ticks|validate|quality}
Maintenance: audit-note-citations | backfill-note-citations | triage-pyspy

Run 'python -m research <command> --help' for per-command help.
"""


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in {"-h", "--help"}:
        print(_USAGE)
        return 0

    cmd = sys.argv[1]

    if cmd in _FACTORY_CMDS:
        from research.factory import main as _factory_main

        return int(_factory_main())

    if cmd in _PIPELINE_CMDS:
        from research.pipeline import main as _pipeline_main

        return int(_pipeline_main())

    if cmd in _EVIDENCE_CMDS:
        from research.registry.status_cli import main as _status_main

        return int(_status_main(sys.argv[1:]))

    if cmd == _ALPHA_CMD:
        from research.registry.alpha_cli import main as _alpha_main

        return int(_alpha_main(sys.argv[2:]))

    if cmd == _CAPABILITY_CMD:
        from research.registry.capability_judge_oc import main as _capability_main

        return int(_capability_main(sys.argv[2:]))

    if cmd == _BARS_CMD:
        from research.bar_study.cli import main as _bars_main

        return int(_bars_main(sys.argv[2:]))

    if cmd == _SCAFFOLD_CMD:
        # Remove "scaffold" so alpha_scaffold's positional arg is alpha_id at [1].
        sys.argv.pop(1)
        from research.tools.alpha_scaffold import main as _scaffold_main

        return int(_scaffold_main())

    if cmd in _PAPER_CMDS:
        from research.tools.fetch_paper import main as _fetch_main

        return int(_fetch_main())

    if cmd == _PAPER_PROTO_CMD:
        from research.tools.paper_prototype import main as _paper_proto_main

        return int(_paper_proto_main())

    if cmd in _PAPER_TRADE_CMDS:
        from research.tools.paper_trade import main as _paper_trade_main

        return int(_paper_trade_main())

    if cmd in _DATA_GOV_CMDS:
        from research.tools.data_governance import main as _data_gov_main

        return int(_data_gov_main())

    if cmd == _DATA_PIPELINE_CMD:
        sys.argv.pop(1)
        from research.data_pipeline import main as _data_pipeline_main

        return int(_data_pipeline_main())

    if cmd in _MAINT_CMDS:
        from research.tools.maintenance import main as _maint_main

        return int(_maint_main())

    if cmd in _BATCH_CMDS:
        # batch_search parses argv[1:] as queries; without the pop the command
        # name itself became the first query.
        sys.argv.pop(1)
        from research.tools.batch_search import main as _batch_main

        return int(_batch_main())

    if cmd == _HYPOTHESIS_CMD:
        sys.argv.pop(1)
        from research.tools.hypothesis_queue import main as _hypothesis_main

        return int(_hypothesis_main())

    if cmd == _AUTO_SCAFFOLD_CMD:
        sys.argv.pop(1)
        from research.tools.auto_scaffold import main as _auto_scaffold_main

        return int(_auto_scaffold_main())

    print(f"Unknown command: {cmd!r}\n\n{_USAGE}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
