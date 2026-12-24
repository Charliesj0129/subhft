# 2026-12-13 — Docker container egress lost on THESHOW (nftables flush); no page for ~32 h

Status: detection guard added (`make host-preflight`, deploy law D11). The host-side fix
(disable `nftables.service`, controlled docker restart) is a separate authorised action and is
not recorded here. Facts below come from the 2026-12-14 read-only diagnosis.

## What happened

- 2026-12-13 06:49Z: a separate project's installer ran `systemctl enable --now nftables.service`
  on THESHOW.
- Ubuntu's `/etc/nftables.conf` starts with `flush ruleset`. That wiped Docker's iptables-nft
  NAT/FORWARD rules.
- Every container on `subhft_default` (`hft-engine`, `hft-bot`, ...) then timed out on outbound
  TCP. The host itself kept working.
- Docker healthchecks stayed `healthy`: they probe the container locally, not its egress.
- Prometheus fired `ShioajiLoginFailuresDetected` and `PlatformReduceOnlyActive`. Alertmanager ->
  hft-bot -> Telegram returned 503, because hft-bot had no egress either. The alert path needed
  the very thing that was broken, so nobody was told for ~32 h.

## Why the deploy flow did not catch it

`docs/runbooks/deployment.md` D9 reads engine state, container health and metrics. None of them
exercises container egress, and none looks at host firewall services.

## Guard added

- `scripts/ops/host_preflight.py` (stdlib only, no sudo, runs on the host; `make host-preflight`
  streams it over `ssh theshow`). Exit 0 ok / 1 fail / 2 could not check; `--json` available.
  - (a) TCP connect to `1.1.1.1:443` from the host and from inside `hft-engine` and `hft-bot`:
    host OK + container FAIL is `container egress lost (docker NAT rules missing?)`.
  - (b) `nftables.service` enabled or active, docker active, and an uncommented `flush ruleset`
    in `/etc/nftables.conf` is a FAIL with remediation (disable the unit; restart docker in a
    stop -> 60 s -> start window; never stop nftables, its `ExecStop` flushes too).
- Deploy law D11: the preflight is required before the stop and after the start, and is part of
  the D9 baseline set.
- `tests/unit/ops/test_host_preflight.py` replays this incident and each FAIL / could-not-check
  path, and pins the make target and the runbook wiring.

## Open items

- The host fix above is not part of this change.
- The alert path still depends on the egress it reports on; an out-of-band page for "hft-bot
  cannot reach Telegram" is not built.
- A `flush ruleset` inside an `include`d nftables file is not seen by check (b).

## Out-of-band page (added 2026-12-15)

`scripts/ops/egress_watchdog.py` runs from host cron every 5 min, outside Docker, and pages Telegram over the
host network when a container loses egress (once on loss, hourly while lost, once on recovery). It reuses the
preflight's egress probe and reads only `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from the env file at send time.
