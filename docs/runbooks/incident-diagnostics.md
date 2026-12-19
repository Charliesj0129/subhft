# Incident Diagnostics Runbook

## Decision Trace Sampling

Enable:
- `HFT_DIAG_TRACE_ENABLED=1`
- `HFT_DIAG_TRACE_SAMPLE_EVERY=100`

Output:
- `outputs/decision_traces/*.jsonl`

## Trace Stages Covered

Current runtime trace stream includes:
- market-data stages: `md_event`, `feature_update`, `md_normalize_error`, `feature_update_error`
- strategy/risk/order stages: dispatch/approve/reject/enqueue/dispatch_ok/dispatch_error
- gateway stages: reject / dispatch / dedup / policy paths

This allows one timeline to correlate market data, feature-plane, risk, and execution decisions.

## Is the Trace Complete?

- Critical records use their own queue. A short storage outage delays them and loses nothing.
- A `trace_gap` record in the file means critical records are missing. Its payload gives the reason and the count.
- `unclean_shutdown` means an earlier process died before its final write. The number of records it lost is unknown.
- Metrics: `trace_critical_records_lost_total`, `trace_write_retries_total`, `trace_unclean_shutdowns_total`.
- Records reach the operating system one by one but are not synced to disk, so a power failure can lose the last ones.

## Critical Fault Detection

`critical_fault_detected` in the log, and a `critical_fault` trace record, name the fault and its subject.
The detector only observes. It never changes StormGuard, orders or services.
`critical_fault_detection_bound_ms` is the longest time each detected fault can have gone unnoticed.

## Inspect Traces (CLI)

- `hft diag --trace-file outputs/decision_traces/<day>.jsonl --limit 20`
- `hft diag --trace-file outputs/decision_traces/<day>.jsonl --trace-id <id>`
- `hft diag --trace-file outputs/decision_traces/<day>.jsonl --trace-id <id> --timeline --timeline-format md --out outputs/incidents/timeline.md`

## Incident Ticket Artifact Export

Use the helper target to export ticket-ready timeline artifact:

```bash
# Markdown timeline
make incident-timeline TRACE_FILE=outputs/decision_traces/<day>.jsonl TRACE_ID=<topic:seq> FORMAT=md OUT=outputs/incidents/<incident_id>/timeline.md

# JSON timeline
make incident-timeline TRACE_FILE=outputs/decision_traces/<day>.jsonl TRACE_ID=<topic:seq> FORMAT=json OUT=outputs/incidents/<incident_id>/timeline.json
```

Direct script usage:

```bash
PYTHONPATH=src python3 scripts/render_incident_timeline.py outputs/decision_traces/<day>.jsonl --trace-id <topic:seq> --format md --out outputs/incidents/<incident_id>/timeline.md
```
