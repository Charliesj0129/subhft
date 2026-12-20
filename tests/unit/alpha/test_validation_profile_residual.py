"""Residual coverage for alpha._validation_profile: pipeline override and baseline shape checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.alpha._validation_profile import ProfileValidationError, load_profile


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "profile.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_profile_with_mapping_overrides_and_baselines_keeps_both(tmp_path: Path) -> None:
    profile = load_profile(
        _write(
            tmp_path,
            "name: p\npipeline_overrides:\n  min_trades: 50\npipeline_baseline_defaults:\n  seed: 7\n",
        )
    )
    assert profile.pipeline_overrides == {"min_trades": 50}
    assert profile.pipeline_baseline_defaults == {"seed": 7}


@pytest.mark.parametrize(
    ("field", "value", "type_name"),
    [
        ("pipeline_overrides", "[1, 2]", "list"),
        ("pipeline_overrides", "just text", "str"),
        ("pipeline_baseline_defaults", "[a]", "list"),
        ("pipeline_baseline_defaults", "5", "int"),
    ],
)
def test_profile_pipeline_sections_that_are_not_mappings_are_refused(
    tmp_path: Path, field: str, value: str, type_name: str
) -> None:
    path = _write(tmp_path, f"name: broken\n{field}: {value}\n")
    with pytest.raises(ProfileValidationError) as raised:
        load_profile(path)
    assert str(raised.value) == f"profile 'broken': {field} must be a mapping, got {type_name}"
