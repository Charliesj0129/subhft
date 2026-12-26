# Deployment: bitter lessons

The production host is changed by hand, one authorised batch at a time. This file is not a procedure; it holds what
earlier deploys cost us. The old step-by-step runbook is in git history. The D-numbers are kept because the ledger and
`scripts/ops/host_preflight.py` cite them.

- **D0 Silence first.** Every engine stop pages Telegram (2026-11-10, 2026-11-11). Set a 30-minute Alertmanager silence
  for the feed, login and engine-down alerts only. Never `.*`: it would hide backup, disk and risk alerts.
- **D0a Not during the backup.** The backup runs inside `hft-engine` (weekdays 14:30 Taipei). Stopping the engine killed
  it on 2026-11-10 and `BackupFailed` stayed latched for 24 h. Check `pgrep -f '[c]lickhouse_backup.sh'`; without the
  bracket the ssh command matches itself.
- **D1 Authorised per batch.** Approval for one batch does not carry to the next. `HFT_ORDER_MODE=live` is a separate
  decision.
- **D2 Git on the host destroys live edits.** For months the host tree held edits that existed nowhere else, and the old
  runbook's `git reset --hard` would have reverted four of them. The tree was reconciled with `main` on 2026-12-25;
  prove that it still matches (`make deploy-host-drift-check`) before trusting that.
- **D3 Diff against what was last deployed, not against your copy.** Twice a wholesale copy of `rules.yaml` would have
  undone a deliberate host edit. `config/symbols.yaml` and `config/contracts.json` are written by the host; keep its copy.
- **D4 Back up before overwriting**, with checksums. An unverified rollback is a second untested change.
- **D6 `up -d` recreates the container.** Its writable layer and stdout log are gone, and Loki did not have the log: the
  2026-10-03 recreate destroyed the evidence of the 2026-09-29 HALT. Copy out `docker logs` and anything not
  bind-mounted first. An env or compose change needs a recreate; `restart` silently ignores it (2026-07-25).
- **D6a Never `docker compose restart hft-engine`.** The broker needs about 60 s to release the five sessions. Restarting
  sooner gives `451 Too Many Connections` and logged-out quote facades while `FeedState` still says `CONNECTED`
  (2026-06-21, 2026-06-22). What works: `make host-preflight` exits 0, `docker compose stop hft-engine`, wait 60 s,
  `docker compose start hft-engine`, `make host-preflight` again.
- **D7 Validate inside the container that will run it.** A syntax error is a crash loop, not a failed deploy.
- **D8 One incident, one restart.** Each restart is a re-login of every facade and a hole in the feed. A re-arm needs no
  restart (2026-10-22).
- **D9 "Healthy" proves nothing.** Name the metrics before the stop and read them after: subscribed count and login flag
  per facade, zero 451, no error log, `manual_rearm_required` 0, `build_info{code_sha}` changed. A Prometheus reload
  can return 200 with a broken rule; read `/api/v1/rules`. `grep -c 451` also matches timestamps.
- **D10 Write the ledger row within the hour** (`~/deploy_ledger.tsv`). Without it the next deploy has nothing to diff
  against. Commit hashes changed on 2026-12-24; the map is `~/deploy_ledger.commit-map-20261224.txt` on the host.
- **D11 Egress can die while everything is green.** On 2026-12-13 another project enabled `nftables.service`; its
  `flush ruleset` wiped Docker's NAT rules. Health checks stayed healthy, Telegram was cut off too, and nobody knew for
  32 h. `make host-preflight` detects it: exit 1 or 2 means do not deploy. Never `systemctl stop nftables.service`; its
  stop command flushes as well. [Incident](../incidents/2026-12-13-docker-egress-lost-nftables-flush.md).

## Learned on 2026-12-25

- **New hot-path code compiles on its first boot.** With `src` bind-mounted, changed files invalidate the Numba cache. The
  first boot stalled for about 3 minutes, memory went from 436 MB to 4.2 GB, and the platform entered reduce-only. The
  next boots used about 330 MB. Do the first boot in a closed market, then stop, wait 60 s, start.
- **`umask 077` breaks bind-mounted config.** Files checked out as 600 could not be read by Alertmanager (user
  `nobody`), which crash-looped. Check the modes of tracked files after writing them.
- **A single-file bind mount keeps the old inode.** After replacing `prometheus.yml`, a reload still reads the old file;
  restart that container.

## Also paid for

- Reload the alert rules before touching the engine: the reload is reversible in seconds, the stop is not.
- Never edit an applied ClickHouse migration; append a new one. If one fails halfway, read `system.query_log` before
  rerunning.
- Compare host files with `sha1sum`, not `git hash-object`: a blob id hashes a header too, so every file looks changed.
  Drift check exit 2 means "could not tell", never a pass. A copy that keeps its mtime (`scp -p`, `rsync -t`) hides
  from the ledger check.
- A stop-to-start cycle takes at least 60 s (median 73.5 s over 26 samples), so a 10 s rollback is not possible while one
  process holds both the broker sessions and the strategy. Only separating the two would allow it.
- Core dumps share the disk with the WAL. Cap them at 4 GiB, set the host `core_pattern` to `/var/cores/core.%e.%p.%t`,
  delete files older than a day by cron, and stop the engine if it is crash-looping.
- Only one process may hold the broker account. Two containers cannot see each other's login slot.
