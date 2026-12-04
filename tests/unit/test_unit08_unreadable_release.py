from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.risk import kill_switch, manual_latches


@pytest.mark.parametrize("kind", ["kill_switch", "manual_latch"])
def test_unreadable_latch_rejects_stale_unreadable_token(tmp_path: Path, kind: str) -> None:
    if kind == "kill_switch":
        path = tmp_path / "kill_switch"
        path.write_text("{old damaged record", encoding="utf-8")
        token = kill_switch.current_token(str(path))
        path.write_text("{new damaged record", encoding="utf-8")
        with pytest.raises(ValueError, match="unreadable"):
            kill_switch.release(token=token or "", reason="resume", actor="operator", path=str(path))
    else:
        name = manual_latches.DAILY_LOSS
        path = tmp_path / f"{name}.json"
        path.write_text("{old damaged record", encoding="utf-8")
        token = manual_latches.tokens(tmp_path)[name]
        path.write_text("{new damaged record", encoding="utf-8")
        with pytest.raises(ValueError, match="unreadable"):
            manual_latches.release(name, token=token, reason="resume", actor="operator", directory=tmp_path)
    assert path.read_text(encoding="utf-8") == "{new damaged record"


def test_kill_switch_rejects_release_when_any_candidate_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = tmp_path / "primary" / "kill_switch"
    legacy = tmp_path / "legacy" / "kill_switch"
    monkeypatch.delenv(kill_switch.PATH_ENV, raising=False)
    monkeypatch.setattr(kill_switch, "DEFAULT_PATH", str(primary))
    monkeypatch.setattr(kill_switch, "LEGACY_PATHS", (str(legacy),))
    kill_switch.activate("stop", actor="operator")
    legacy.parent.mkdir()
    legacy.write_text("{damaged", encoding="utf-8")
    token = kill_switch.current_token()

    with pytest.raises(ValueError, match="unreadable"):
        kill_switch.release(token=token or "", reason="resume", actor="operator")

    assert primary.exists() and legacy.exists()
    assert not (primary.parent / kill_switch.AUDIT_FILE).exists()


@pytest.mark.parametrize("contents", ["[]", "{}"])
@pytest.mark.parametrize("kind", ["kill_switch", "manual_latch"])
def test_damaged_json_latch_cannot_be_released(tmp_path: Path, kind: str, contents: str) -> None:
    if kind == "kill_switch":
        path = tmp_path / "kill_switch"
        path.write_text(contents, encoding="utf-8")
        token = kill_switch.current_token(str(path))
        with pytest.raises(ValueError, match="damaged"):
            kill_switch.release(token=token or "", reason="resume", actor="operator", path=str(path))
    else:
        name = manual_latches.DAILY_LOSS
        path = tmp_path / f"{name}.json"
        path.write_text(contents, encoding="utf-8")
        token = manual_latches.tokens(tmp_path)[name]
        with pytest.raises(ValueError, match="damaged"):
            manual_latches.release(name, token=token, reason="resume", actor="operator", directory=tmp_path)
    assert path.read_text(encoding="utf-8") == contents
