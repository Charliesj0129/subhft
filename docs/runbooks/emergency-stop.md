# Emergency stop

In an emergency the only action is to stop order flow. Nothing is patched into a running system. That includes editing
files under `src/` on the host: the engine mounts them. A fix goes through the normal loop.

Commands are for the owner, on the engine host, in the deploy directory. **Nothing here was rehearsed on a host.** On
2027-01-02 the steps were drilled on a workstation with the real supervisor, order adapter and `hft risk` commands and
a fake broker; Compose was not part of that.
What the platform does was read in the code and is tested in `tests/integration/test_emergency_stop_holds.py`, with a
fake broker. Names in brackets are functions under `src/hft_platform/`.

## The switch

`HFT_ORDER_MODE=disabled` is the switch that stops order flow. The engine then builds no order client, does not start
the strategy runner, risk engine or order adapter, and the order adapter refuses everything but a cancel
(`order/adapter.py`, "order_mode_disabled"). `sim` does not stop dispatch.

Two limits:

- The mode is read at start, so the engine must be recreated.
- A disabled engine cannot cancel: its order client is a stand-in (`services/bootstrap.py`, `_RoleGuardedNoopClient`).
  So **orders resting at the broker stay there**. Cancel them first (step 1) or by hand at the broker.

## Step 1: latch the kill switch

It acts within one supervisor tick, without a restart, and writes `.state/kill_switch`:

```bash
docker compose exec hft-engine hft risk halt --reason "<why>"
```

or `/stop <why>` in Telegram, from the owner's chat only. That needs the bot container to be up.

The latch is a StormGuard HALT, not silence. These can still go to the broker:

| What | Limit |
|---|---|
| cancels | none |
| `FORCE_FLAT`, and a new order that only closes | no more than what the strategy and the account hold, less closes already sent |
| closing orders that the engine starts itself | only when a person set the switch and a recent reconciliation found the positions equal to the broker's |

While platform and broker disagree about positions only cancels go out. No strategy is exempt:
`HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES` is retired, ignored and logged.

The engine also cancels resting orders while the latch holds, unless `loss_exit.enabled` is false in the risk config.
If it holds positions that it may not close, `kill_switch_flatten_blocked` is 1: see
[Halt and re-arm](README.md#halt-and-re-arm).

If one of those orders is itself the problem, do not wait: go to step 2 and handle the book at the broker.

## Step 2: disable the order path

Set `HFT_ORDER_MODE=disabled` where Compose reads it on every run: the project's environment file, edited by the owner.
A variable typed in one shell is lost at the next `docker compose up`, which then falls back to `sim`.

Then recreate the engine with the Compose files it runs with now. Read them first. An extra file, such as
`docker-compose.production.yml` when the engine was started without it, also changes the network and recreates
ClickHouse and Redis:

```bash
docker inspect hft-engine --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}'
```

With only `docker-compose.yml` listed (otherwise add one `-f <file>` for each):

```bash
docker logs hft-engine > ~/hft-engine-before-stop.log 2>&1
docker compose stop hft-engine
sleep 60
docker compose up -d --no-deps hft-engine
```

The wait lets the broker release the sessions; the recreate deletes the container's log
([deployment.md](deployment.md), D6 and D6a).

The restart policy and the mount of `.state` keep the latch and the mode across later restarts. Leave the latch in place.

## Confirm that it holds

`hft risk status` reads only the files. It does not show what the engine is doing.

| Check | Expected |
|---|---|
| the metrics below, after step 1 | `stormguard_mode` 3, `kill_switch_active` 1 |
| same, after step 2 | also `order_path_enabled` 0 |
| engine log after step 2 | `order_path_disabled_quote_only`, `quote_only_service_plane_active` |
| engine log after a restart with the latch | `Kill switch active at startup - booting into HALT` |
| the broker's own order list | nothing working, nothing new |

```bash
curl -s 127.0.0.1:9090/metrics | grep -E "stormguard_mode|kill_switch_active|order_path_enabled"
```

The metric names take the `HFT_METRICS_PREFIX` prefix when it is set. Check again after any restart or deploy.

## What does not hold the stop

These open trading without a release:

- Removing or losing `.state/kill_switch`. The next boot trades, a running engine releases its hold, and no audit line
  exists.
- `HFT_ORDER_MODE` missing when the engine is recreated: it falls back to `sim`, which dispatches. An engine started
  without Compose is worse off: with `HFT_ORDER_SIMULATION` set to a false value it falls back to **live**
  (`services/bootstrap.py`, `resolve_order_mode`).
- Starting the engine from another working directory, or with another `HFT_KILL_SWITCH_PATH`: the default path is
  relative.

A latch that is present but unreadable keeps trading closed and cannot be released by command. Only the owner may remove
it by hand, and records why.

## Release

The owner decides; nothing in the code checks who runs the command. No agent releases a stop.

1. The cause is understood and fixed through the normal loop. Positions and working orders agree with the broker.
2. If step 2 was used, the owner restores the order mode and recreates the engine. The latch still holds HALT.
3. Read the token, then release with it:

```bash
docker compose exec hft-engine hft risk status
docker compose exec hft-engine hft risk resume --token <token> --reason "<owner: why it is safe>"
```

A wrong token or an empty reason is refused. Other causes may still hold HALT: check `hft risk latches`.

**The release starts trading again by itself.** No second confirmation follows: in the drill HALT ended and new orders
went out about 60 seconds after the command, while `hft risk status` said `INACTIVE` at once. To change your mind in
that minute, run `hft risk halt` again. Trading is back when `stormguard_mode` is 0.

## Record

Only the release is recorded by the platform, in `.state/kill_switch_audit.jsonl`. Setting the latch leaves no audit
line, and a later stop overwrites the earlier reason. So write down each stop and each release: time, host, steps used,
token, checks seen, why. Never put credentials or account numbers in a reason.
