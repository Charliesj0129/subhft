"""Out-of-band egress watchdog (scripts/ops/egress_watchdog.py).

Regression class: on 2026-12-13 Docker's NAT rules were flushed and every container, including the
in-network alert path, lost egress for ~32 h with no page. The watchdog runs from host cron and must
page on loss, repeat while lost, page once on recovery, never page on an unverifiable check, and
never leak the bot token.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "ops" / "egress_watchdog.py"


def _load():
    spec = importlib.util.spec_from_file_location("egress_watchdog", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["egress_watchdog"] = module
    spec.loader.exec_module(module)
    return module


wd = _load()
hp = wd.hp


def _runner(host_ok: bool = True, container_ok: bool = True, running=("hft-engine", "hft-bot")):
    def run(argv, timeout_s):
        argv = list(argv)
        if argv[:2] == ["docker", "ps"]:
            return hp.RunResult(0, "\n".join(running))
        if argv[:2] == ["docker", "exec"]:
            return hp.RunResult(0, "EGRESS_OK" if container_ok else "EGRESS_FAIL timed out")
        return hp.RunResult(0, "EGRESS_OK" if host_ok else "EGRESS_FAIL unreachable")

    return run


class _Sender:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    def __call__(self, text: str) -> None:
        if self.fail:
            raise OSError("network down")
        self.sent.append(text)


def _tick(run, send, state, now):
    return wd.run_once(run, send, str(state), ["hft-engine", "hft-bot"], "1.1.1.1", 443, 5.0, 3600.0, now)


def test_lost_egress_pages_once_then_repeats_hourly_then_pages_recovery(tmp_path, capsys):
    state, send = tmp_path / "s.json", _Sender()
    assert _tick(_runner(container_ok=False), send, state, 1000.0) == 1
    assert len(send.sent) == 1 and "LOST" in send.sent[0] and "hft-engine" in send.sent[0]
    _tick(_runner(container_ok=False), send, state, 1300.0)
    assert len(send.sent) == 1
    _tick(_runner(container_ok=False), send, state, 1000.0 + 3600.0)
    assert len(send.sent) == 2
    assert _tick(_runner(), send, state, 5000.0) == 0
    assert send.sent[-1] == "[THESHOW] container egress RECOVERED."
    _tick(_runner(), send, state, 5300.0)
    assert len(send.sent) == 3


def test_healthy_from_the_start_never_pages(tmp_path):
    state, send = tmp_path / "s.json", _Sender()
    for now in (0.0, 300.0, 600.0):
        assert _tick(_runner(), send, state, now) == 0
    assert send.sent == []


@pytest.mark.parametrize(
    "run",
    [_runner(host_ok=False, container_ok=False), _runner(container_ok=False, running=())],
    ids=["host-offline", "containers-stopped"],
)
def test_an_unverifiable_check_does_not_page(tmp_path, run):
    state, send = tmp_path / "s.json", _Sender()
    assert _tick(run, send, state, 0.0) == 0
    assert send.sent == []


def test_a_failed_page_is_retried_on_the_next_run(tmp_path, capsys):
    state = tmp_path / "s.json"
    _tick(_runner(container_ok=False), _Sender(fail=True), state, 0.0)
    assert "page=error:OSError" in capsys.readouterr().out
    send = _Sender()
    _tick(_runner(container_ok=False), send, state, 300.0)
    assert len(send.sent) == 1


def test_read_credentials_takes_only_the_telegram_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OTHER_SECRET=x\nexport TELEGRAM_BOT_TOKEN='tok'\nTELEGRAM_CHAT_ID=\"42\"\n# c\n")
    assert wd.read_credentials(str(env)) == {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}


def test_send_error_output_never_contains_the_token(tmp_path, capsys, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=SECRET123\nTELEGRAM_CHAT_ID=1\n")

    def boom(*args, **kwargs):
        raise OSError("https://api.telegram.org/botSECRET123/sendMessage failed")

    monkeypatch.setattr(wd.http.client, "HTTPSConnection", boom)
    _tick(_runner(container_ok=False), wd.telegram_sender(str(env)), tmp_path / "s.json", 0.0)
    out = capsys.readouterr().out
    assert "SECRET123" not in out
    assert "page=error:OSError" in out


def test_read_credentials_reads_the_hft_prefixed_names_production_uses(tmp_path):
    env = tmp_path / ".env"
    env.write_text("HFT_TELEGRAM_BOT_TOKEN=tok\nHFT_TELEGRAM_CHAT_ID=42\n")
    assert wd.read_credentials(str(env)) == {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}


def test_the_hft_prefixed_name_wins_over_the_unprefixed_fallback(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=old\nHFT_TELEGRAM_BOT_TOKEN=new\nTELEGRAM_CHAT_ID=1\nHFT_TELEGRAM_CHAT_ID=\n")
    assert wd.read_credentials(str(env)) == {"TELEGRAM_BOT_TOKEN": "new", "TELEGRAM_CHAT_ID": "1"}


def test_hft_prefixed_credentials_reach_the_telegram_request(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("HFT_TELEGRAM_BOT_TOKEN=tok\nHFT_TELEGRAM_CHAT_ID=42\n")
    requests: list[tuple[str, str]] = []

    class _Conn:
        def __init__(self, host, timeout):
            assert host == "api.telegram.org"

        def request(self, method, path, body, headers):
            requests.append((path, body))

        def getresponse(self):
            return type("R", (), {"status": 200})()

        def close(self):
            return None

    monkeypatch.setattr(wd.http.client, "HTTPSConnection", _Conn)
    wd.telegram_sender(str(env))("hello")
    assert requests == [("/bottok/sendMessage", "chat_id=42&text=hello")]


def test_missing_credentials_name_both_accepted_keys_without_any_value(tmp_path):
    env = tmp_path / ".env"
    env.write_text("UNRELATED=x\n")
    with pytest.raises(RuntimeError) as err:
        wd.telegram_sender(str(env))("hello")
    assert "HFT_TELEGRAM_BOT_TOKEN/TELEGRAM_BOT_TOKEN" in str(err.value)
    assert "HFT_TELEGRAM_CHAT_ID/TELEGRAM_CHAT_ID" in str(err.value)
