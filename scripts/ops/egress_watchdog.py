"""Out-of-band container egress watchdog: runs from host cron and pages Telegram over the HOST network.

Why it exists: on 2026-12-13 an nftables "flush ruleset" wiped Docker's NAT rules. Every container lost
egress, including the in-network alert path (Alertmanager -> hft-bot -> Telegram), so nobody was paged
for ~32 h. This script runs outside Docker, so it can still reach Telegram when containers cannot.

Pages once when egress is lost, again every --repeat-s while it stays lost, and once when it recovers.
Only a proven loss (host connects, container does not) pages; a check that could not run does not.

Credentials: HFT_TELEGRAM_BOT_TOKEN and HFT_TELEGRAM_CHAT_ID (fallback: the unprefixed names) are read from
--env-file at send time and are
never printed or logged: a send error reports only its exception type, because the request path holds the token.

Cron (host, every 5 min):
  */5 * * * * python3 ~/subhft/scripts/ops/egress_watchdog.py >> ~/egress_watchdog.log 2>&1
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import http.client
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence


def _load_host_preflight():
    """Load the sibling scripts/ops/host_preflight.py (scripts/ is not a package)."""
    path = Path(__file__).resolve().parent / "host_preflight.py"
    spec = importlib.util.spec_from_file_location("host_preflight", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["host_preflight"] = module
    spec.loader.exec_module(module)
    return module


hp = _load_host_preflight()

Sender = Callable[[str], None]

DEFAULT_ENV_FILE = "~/subhft/.env"
DEFAULT_STATE_FILE = "~/.egress_watchdog_state.json"
DEFAULT_REPEAT_S = 3600.0
TELEGRAM_HOST = "api.telegram.org"
CRED_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
CRED_ENV_NAMES: Dict[str, Sequence[str]] = {
    "TELEGRAM_BOT_TOKEN": ("HFT_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"),
    "TELEGRAM_CHAT_ID": ("HFT_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID"),
}


def read_credentials(env_file: str) -> Dict[str, str]:
    """Return the bot token and chat id from a KEY=VALUE env file, keyed TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.

    The production env file names them HFT_TELEGRAM_BOT_TOKEN / HFT_TELEGRAM_CHAT_ID (the names hft-bot reads);
    the unprefixed names are a fallback. The HFT_ name wins when both are set. Every other line is ignored.
    """
    found: Dict[str, str] = {}
    wanted = {name for names in CRED_ENV_NAMES.values() for name in names}
    for raw in Path(os.path.expanduser(env_file)).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, sep, value = line.partition("=")
        if sep and key.strip() in wanted:
            found[key.strip()] = value.strip().strip("'\"")
    creds: Dict[str, str] = {}
    for canonical, names in CRED_ENV_NAMES.items():
        for name in names:
            if found.get(name):
                creds[canonical] = found[name]
                break
    return creds


def telegram_sender(env_file: str, timeout_s: float = 10.0) -> Sender:
    def send(text: str) -> None:
        creds = read_credentials(env_file)
        missing = ["/".join(CRED_ENV_NAMES[k]) for k in CRED_KEYS if not creds.get(k)]
        if missing:
            raise RuntimeError("missing %s in env file" % ", ".join(missing))
        path = "/bot%s/sendMessage" % creds["TELEGRAM_BOT_TOKEN"]
        body = urllib.parse.urlencode({"chat_id": creds["TELEGRAM_CHAT_ID"], "text": text})
        conn = http.client.HTTPSConnection(TELEGRAM_HOST, timeout=timeout_s)
        try:
            conn.request("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded"})
            status = conn.getresponse().status
        finally:
            conn.close()
        if status != 200:
            raise RuntimeError("telegram status %d" % status)

    return send


def load_state(path: str) -> Dict[str, object]:
    try:
        data = json.loads(Path(os.path.expanduser(path)).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: Dict[str, object]) -> None:
    target = Path(os.path.expanduser(path))
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(target)


def decide(prev: Dict[str, object], failing: List[str], now: float, repeat_s: float) -> Optional[str]:
    """Return the message to send, or None. Pure: no I/O."""
    was_failing = prev.get("state") == "fail"
    last_sent = float(prev.get("last_sent", 0.0) or 0.0)
    if failing:
        if not was_failing or now - last_sent >= repeat_s:
            return (
                "[THESHOW] container egress LOST: %s cannot reach the internet while the host can. "
                "Feed and Telegram alerts are down. Likely Docker NAT rules wiped (nftables flush). "
                "See docs/incidents/2026-12-13-docker-egress-lost-nftables-flush.md" % ", ".join(failing)
            )
        return None
    if was_failing:
        return "[THESHOW] container egress RECOVERED."
    return None


def run_once(
    run: Callable[[Sequence[str], float], object],
    send: Sender,
    state_file: str,
    containers: Sequence[str],
    host: str,
    port: int,
    timeout_s: float,
    repeat_s: float,
    now: float,
) -> int:
    checks = hp.check_egress(run, containers, host, port, timeout_s)
    failing = [c.name.split(":", 1)[-1] for c in checks if c.status == hp.STATUS_FAIL]
    statuses = ",".join("%s=%s" % (c.name, c.status) for c in checks)
    prev = load_state(state_file)
    message = decide(prev, failing, now, repeat_s)
    state: Dict[str, object] = {"state": "fail" if failing else "ok", "last_sent": prev.get("last_sent", 0.0)}
    sent = "none"
    if message is not None:
        try:
            send(message)
            state["last_sent"] = now
            sent = "ok"
        except Exception as exc:
            sent = "error:%s" % type(exc).__name__
            if failing:
                unsent_loss_keeps_previous_state_so_next_run_retries = prev.get("state", "ok")
                state["state"] = unsent_loss_keeps_previous_state_so_next_run_retries
    save_state(state_file, state)
    print("%s egress_watchdog %s page=%s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), statuses, sent))
    return 1 if failing else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--containers", default=",".join(hp.DEFAULT_CONTAINERS))
    p.add_argument("--target", default=hp.DEFAULT_TARGET)
    p.add_argument("--timeout", type=float, default=hp.DEFAULT_TIMEOUT_S)
    p.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    p.add_argument("--repeat-s", type=float, default=DEFAULT_REPEAT_S)
    p.add_argument("--test-page", action="store_true", help="send one test message and exit")
    args = p.parse_args(argv)
    send = telegram_sender(args.env_file)
    if args.test_page:
        try:
            send("[THESHOW] egress watchdog test page (host network).")
        except Exception as exc:
            print("test page failed: %s" % type(exc).__name__)
            return 1
        print("test page sent")
        return 0
    host, port = hp.parse_target(args.target)
    return run_once(
        hp.subprocess_runner, send, args.state_file, hp.parse_containers(args.containers),
        host, port, args.timeout, args.repeat_s, time.time(),
    )


if __name__ == "__main__":
    sys.exit(main())
