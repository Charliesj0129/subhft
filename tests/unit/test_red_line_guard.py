"""Red-line guard: live trading and secrets are blocked for every session.

The 2026-12-09 autonomy change removed every other ask/deny rule, so this hook
is the whole of what stops an agent from arming live orders or reading
credentials. Each case runs the hook as the harness does (stdin JSON -> exit).
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / ".claude" / "hooks"


def _run(tool: str, tool_input: dict, cwd: Path, **extra) -> subprocess.CompletedProcess:
    event = {"tool_name": tool, "tool_input": tool_input, **extra}
    return subprocess.run(
        [sys.executable, str(HOOKS / "red_line_guard.py")],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=25,
    )


@pytest.mark.parametrize(
    "command",
    [
        "HFT_ORDER_MODE=live uv run hft run sim",
        "export HFT_ORDER_MODE=live",
        "uv run hft run live",
        "uv run hft run --mode live",
        "uv run hft run --mode=live",
        "docker compose run -e HFT_ORDER_MODE=live engine",
        "bash -c 'uv run hft run live'",
    ],
)
def test_red_line_guard_blocks_live_trading_commands(tmp_path, command):
    r = _run("Bash", {"command": command}, tmp_path)
    assert r.returncode == 2, command
    assert "live trading" in r.stderr


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "cat ./.env.production",
        "source .env && make start",
        "grep KEY config/settings.py",
        "cat /proc/1/environ",
        "docker inspect -f '{{.Config.Env}}' hft-engine",
        "echo $SHIOAJI_SECRET_KEY",
        "echo ${HFT_FUBON_PASSWORD}",
        "env",
        "printenv",
        "printenv SHIOAJI_API_KEY",
        "export -p",
        "docker exec hft-engine env | grep HFT",
        "ssh theshow printenv",
        "sh -c printenv",
    ],
)
def test_red_line_guard_blocks_secret_exposure_commands(tmp_path, command):
    r = _run("Bash", {"command": command}, tmp_path)
    assert r.returncode == 2, command
    assert "secrets" in r.stderr


@pytest.mark.parametrize(
    "command",
    [
        "uv run hft run sim",
        "HFT_ORDER_MODE=disabled uv run hft run sim",
        "cat .env.example",
        "env FOO=1 make test",
        "echo $HFT_ORDER_MODE",
        "git push origin feat/x",
        "ssh theshow docker ps",
        "ls src/hft_platform/env",
        "make check",
    ],
)
def test_red_line_guard_allows_ordinary_commands(tmp_path, command):
    r = _run("Bash", {"command": command}, tmp_path)
    assert r.returncode == 0, (command, r.stderr)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "/repo/.env"}),
        ("Read", {"file_path": "/repo/.env.local"}),
        ("Read", {"file_path": "/repo/config/settings.py"}),
        ("Edit", {"file_path": ".env.prod", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "/repo/.env", "content": "X=1"}),
        ("Grep", {"pattern": "KEY", "path": "/repo/.env"}),
    ],
)
def test_red_line_guard_blocks_file_tools_on_secret_files(tmp_path, tool, tool_input):
    r = _run(tool, tool_input, tmp_path)
    assert r.returncode == 2
    assert "secrets" in r.stderr


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("config/env/prod.yaml", "order_mode: live\n"),
        ("deploy/run.sh", "export HFT_ORDER_MODE=live\n"),
        ("docker-compose.override.yml", "environment:\n  HFT_ORDER_MODE: live\n"),
    ],
)
def test_red_line_guard_blocks_writes_that_arm_live_mode(tmp_path, path, body):
    r = _run("Write", {"file_path": path, "content": body}, tmp_path)
    assert r.returncode == 2
    assert "live trading" in r.stderr


def test_red_line_guard_allows_docs_that_describe_live_mode(tmp_path):
    r = _run(
        "Write", {"file_path": "docs/runbooks/x.md", "content": "Never set HFT_ORDER_MODE=live yourself."}, tmp_path
    )
    assert r.returncode == 0


def test_red_line_guard_allows_reading_the_env_example(tmp_path):
    r = _run("Read", {"file_path": "/repo/.env.example"}, tmp_path)
    assert r.returncode == 0


def test_red_line_guard_applies_to_the_main_session_too(tmp_path):
    main = _run("Bash", {"command": "cat .env"}, tmp_path)
    sub = _run("Bash", {"command": "cat .env"}, tmp_path, agent_type="hft-executor")
    assert (main.returncode, sub.returncode) == (2, 2)


def test_red_line_guard_is_registered_for_every_tool_it_checks():
    settings = json.loads((HOOKS.parent / "settings.json").read_text())
    matchers = [
        m["matcher"]
        for m in settings["hooks"]["PreToolUse"]
        if any("red_line_guard.py" in h["command"] for h in m["hooks"])
    ]
    covered = {t for m in matchers for t in m.split("|")}
    assert {"Bash", "Read", "Grep", "Edit", "Write", "NotebookEdit"} <= covered
