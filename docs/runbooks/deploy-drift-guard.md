# Host Drift Guard — is THESHOW running what we approved?

`scripts/deploy_drift_guard.py host-check` answers one question from the development machine, read-only:
**does the production host match a given commit, and is every difference either approved or recorded?**
It is the continuous evidence for the roadmap rows "生產環境失控設定漂移 = 0" and "未授權生產部署 = 0"
([unit 10](../roadmap/p0/unit-10.md)). It does not deploy, restart, or write anything on the host.

## Run it

```bash
git fetch origin main
make deploy-host-drift-check COMMIT=origin/main
```

Same thing without make (add `--ssh-option=-oBatchMode=yes` when it runs from cron, so ssh fails instead of waiting
for a password):

```bash
uv run python scripts/deploy_drift_guard.py host-check --commit origin/main
```

The JSON report goes to stdout and, with the raw capture, to `outputs/deploy_guard/host_checks/` (owner-only files).
`--replay <capture.json>` re-evaluates a saved capture offline, for example against a newer manifest.

| Exit | `status` | Meaning |
|---|---|---|
| 0 | `pass` | Every difference is approved by an active manifest entry and every changed file has a ledger row. |
| 1 | `fail` | At least one uncontrolled difference or unauthorised deployment. |
| 2 | `unknown` | Something could not be read or trusted: ssh failed, a capture was truncated, the ledger had no usable row, the manifest is invalid, the commit does not resolve, the host clock is off by more than 300 s. **Never read exit 2 as a pass.** |

Nothing here is scheduled. A schedule belongs to the owner; the command is safe to put in a cron on the
development machine because it only reads.

## What it reads on the host

Three `ssh theshow` commands, built in `scripts/deploy_drift_host.py` (`files_command`, `docker_command`,
`LEDGER_COMMAND`). Each starts literally with `ssh theshow` unless `--ssh-option` is given.

1. File hashes (`sha1sum`), modification times and sizes of every regular file under `src`, `config`, `scripts`
   (no `__pycache__`, no `*.pyc`) and `docker-compose*.yml`, plus any symlink or special file in those trees.
2. Per container, through an explicit `docker inspect --format`: image id, image reference, restart policy,
   stop timeout, status, created and started times, compose service and compose file labels. The format never names
   the environment; `.env` is never opened and no container variable is read or printed.
3. `~/deploy_ledger.tsv`.

## What a difference is

| Kind | Meaning |
|---|---|
| `content_differs` / `host_only` / `absent_on_host` | File hash differs from the commit; file exists only on the host; file is in the commit but not on the host. Categories: `src`, `config`, `monitoring` (`config/monitoring/**`), `scripts`, `compose`. |
| `non_regular_entry` | A symlink or special file in a compared tree. |
| `unledgered_change` | A host file modified after the ledger started with no ledger row inside the window. This is the **unauthorised deployment** signal. |
| `image_id_unapproved` | The image id a container runs is not pinned by an active approval. |
| `image_reference_differs` / `image_stale` | The container's image reference differs from the commit's compose file; the tag now points at a different image than the container runs. |
| `restart_policy_differs` / `stop_timeout_differs` | Running settings differ from the commit's compose file (stop timeout compared as effective seconds; docker's default is 10 s). |
| `container_undeclared` / `container_missing` / `compose_source_differs` | A container with no compose service, a non-optional service with no running container (one that exited, was only created, is paused, restarting or dead counts as missing), a container started from another compose file. |

### The ledger rule

A file's modification time must be matched by a row of `~/deploy_ledger.tsv` written **no more than 60 minutes
after** it (`--ledger-window-minutes`; a minute of slack covers rows stamped to the minute). Rows whose class
column says `verify` do not account for changes. Files older than the first ledger row are counted
(`files_predating_ledger`) but not called unauthorised. Rows with a naive timestamp are skipped and listed.
Calibration against the real ledger on 2026-12-17: 60 and 120 minutes gave the same 32 unauthorised files, so every
row that really accounts for a copy was written within 60 minutes of it. A 240-minute window accepted 8 more files,
including the hand edit of `config/live/hotpath.yaml` on 2026-12-15, because unrelated rows happened to land later
that day. A wider window hides edits; do not widen it to make a run pass.

What it cannot see: the check reads modification times, not copies. A copy that keeps the source's time
(`rsync -t`, `scp -p`, `cp -p`) looks old and is not flagged as unledgered; it still shows as `content_differs` or
`host_only` when its content differs from the commit. Deploys use plain `scp` (see D4/D10 in
[deployment.md](deployment.md)) and a ledger row written right after the copy.

## Approving a difference

Approvals live in `ops/deploy_drift/approved_drift.yaml`. **Merging a change to that file is the approval**; the
reviewer is the approver. Each entry needs:

- `kinds`, `subject` (exact path or container name), `pin`, `reason`, `approved_by`, `approved_on`, `expires`.
- `pin`: the observed value that is approved (host sha1 of the file, image id, restart/stop text). A later edit or a new
  image no longer matches, so it is uncontrolled again. `pin: any` is only for files the host regenerates by design.
- `expires`: at most 180 days after `approved_on`. An expired entry approves nothing; the finding says which entry
  expired. `approvals_expiring` lists entries ending within 14 days; `approvals_unused` lists entries that matched
  nothing and can be deleted.
- A wildcard `subject` is allowed only for `absent_on_host` and `host_only`, only with `pin: any`, and must name at
  least two leading path parts. An unknown key, kind or date format makes the whole manifest invalid (exit 2).

Every uncontrolled finding in the report carries an `approval_template` (kinds, subject, pin) to paste into a proposal.
The shipped manifest approves only what the repository already documents as host-regenerated
(`config/symbols.yaml`, `config/contracts.json`, see [SymbolsYamlRegeneration.md](SymbolsYamlRegeneration.md)).
It holds no approval for the known gaps below; those need an owner decision, not a manifest edit by the tool.

## Pitfalls that already cost a deploy

- **`sha1sum` is not `git hash-object`.** A git blob id hashes `blob <len>\0` plus the content, so comparing it with
  `sha1sum` output makes every file look changed. The commit side is hashed as plain sha1 of the blob content.
- **Sort order differs on the host (zh_TW).** The host command exports `LC_ALL=C` and the parser matches by path, never
  by line position, so locale sort order cannot change a verdict.
- `xargs` without `-r` hands `sha1sum` no files and reads stdin; every `xargs` here has `-r`.
- A file listed by the hash pass but missing from the stat pass means it changed mid-read; that is exit 2.

## Baseline measured 2026-12-17 (origin/main 7c986dc3c, host at that moment)

212 uncontrolled, 3 approved, exit 1. By kind: 117 `absent_on_host` (mostly `scripts/roadmap/**`, never deployed),
29 `content_differs` (3 compose files, 20 scripts, 3 monitoring files, `config/live/hotpath.yaml`,
`config/loops/r47_tmf_v1.yaml`, `config/research/cost_profiles.yaml`), 21 `host_only` (backup copies, old
modules, one production risk config file), 32 `unledgered_change` (files copied between 2026-07-29 and 2026-12-15 whose
ledger row came days later or never), 11 `image_id_unapproved` (no image baseline is approved yet), `hft-engine`
stop timeout 10 s against 100 s in main, `promtail` image 3.0.0 against 3.6.8 in main. No `src` file that main tracks
differs from main. The host clock was 0.4 s ahead of this machine.

## Roadmap rows this covers, and what is still missing

- "生產環境失控設定漂移 = 0": this gives the mechanism and a first measurement. It needs an owner-approved baseline (the 212
  above resolved by approval or by fixing the host) and a run on a schedule before it counts as continuous evidence.
- "未授權生產部署 = 0": covers file changes on the bind mounts and image or container identity. It does not see a deploy
  that leaves no file or image change (an `.env` edit plus recreate), nor who ran an `scp`. GitHub-side authorisation of the
  deploy workflow is a separate item.

## Rollback in at most 10 s — PROPOSAL, not implemented, not measured

Status: **proposal**. Everything below marked "measured" comes from existing records; nothing was run on the host.

### What a rollback costs today

| Step | Cost | Source |
|---|---|---|
| Restore backed-up files, `py_compile` in the container (D4, D7) | not recorded per step | no ledger timestamps |
| `docker stop` of `hft-engine` | 8 s when it exits 0 (2026-10-05); 6 ledger rows record exit 137, one with the exit exactly 10 s after the stop began, which is docker's default timeout and what the host container still has | ledger, this check |
| Wait for the broker to release the 5 sessions (D6a) | 60 s mandatory. Logout does not free a slot at once: a fifth login got `451` about two minutes into four login/logout cycles (2026-10-23) | D6a, ledger |
| Stop to start, whole step | **26 of 26 samples at least 60 s; median 73.5 s, maximum 102 s** | ledger rows 2026-09-01 to 2026-12-17 |
| Start to first stack built | 18 s (2026-12-13: start 05:26:29, stack built 05:26:47) | ledger |
| Four staggered logins plus 74 symbols each | about 20 s; one `451` on the fourth facade is normal | D9 |
| Compile cache | cold numba compile 180 s, warm 1.1 s | ledger 2026-12-13 |
| Container `healthy` | up to 30 s (healthcheck interval, no start period) | `docker-compose.yml` |
| Observed feed gap of a stop/start | about 190 s (2026-12-17 07:13:41Z to 07:16:52Z) | ledger |

So the existing procedure costs about 95 s to a subscribed feed and cannot reach 10 s: the broker session wait alone
is six times the target, and it is imposed by the broker's five-session cap, not by our code.

### Design that could meet 10 s

The only way under 10 s is to **not release and re-acquire broker sessions during a rollback**.

1. **Keep the session holder still.** Split the engine into a small session holder (broker logins, quote facades, order
   client) that changes rarely, and a logic process (strategy, risk, hot path) that changes with every deploy. They would
   meet on the shared-memory interface that already exists (`src/hft_platform/ipc/shm_snapshot.py`, the hot-path
   shadow stack). A logic rollback never touches a broker session.
2. **Run the previous version warm.** Before a deploy, the old logic process keeps running in shadow (the hot path
   already has `shadow` mode) with its compile cache primed, from an immutable release directory
   (`releases/<sha>`) that the new process does not share. Rollback becomes an authority switch, not a start.
3. **Switch authority, fail closed.** Rollback = HALT new orders (cancels stay allowed), flip the single authority flag to
   the old process, verify its heartbeat and position agreement, release HALT. Budget, to be measured: flag flip
   below 1 s, handoff and verification below 5 s, margin 4 s.
4. **Config-only rollbacks skip even that.** A change that is only configuration (hot-path mode, strategy weight) is
   reverted by a reload with no restart, which `strategy-rollback.md` already does for strategy weight.
5. **Everything in the session holder stays on the slow path** (stop, 60 s, start). It is changed rarely and only in
   a closed market; it is outside the 10 s target and must say so.

### What would prove it

- A rollback drill in a closed market, with a timestamp for each step written to the ledger (stop begin and end, start,
  subscribed, flag flip, first order accepted), repeated enough times to give a P99. This is a production action and needs
  the owner's authorisation; it was not done.
- Fix the host stop timeout first (compose stop grace period 100 s, currently 10 s) so a stop is not a SIGKILL.
- Show that no order is accepted between HALT and release, and that the old process's position equals the new one's.

Until a drill measures the switch, "standard rollback ≤ 10 s" stays `NEEDS_PROD`.
