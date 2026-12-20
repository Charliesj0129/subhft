"""Coverage tests for hft_platform.ops.preflight_checker.PreflightChecker.add_check."""

from __future__ import annotations

import pytest

from hft_platform.ops.preflight_checker import CheckResult, PreflightCheck, PreflightChecker


def _check(name: str, result: CheckResult, *, required: bool) -> PreflightCheck:
    async def _fn() -> CheckResult:
        return result

    return PreflightCheck(name=name, check_fn=_fn, required=required, timeout_s=1.0)


@pytest.mark.asyncio
async def test_add_check_appends_to_empty_checker_and_runs_in_order() -> None:
    checker = PreflightChecker()
    checker.add_check(_check("first", CheckResult.PASS, required=True))
    checker.add_check(_check("second", CheckResult.WARN, required=False))

    report = await checker.run_all()

    assert [o.name for o in report.results] == ["first", "second"]
    assert report.passed is True
    assert report.warnings == ["second"]


@pytest.mark.asyncio
async def test_added_required_failing_check_fails_the_report() -> None:
    checker = PreflightChecker([_check("seed", CheckResult.PASS, required=True)])
    checker.add_check(_check("broker", CheckResult.FAIL, required=True))

    report = await checker.run_all()

    assert report.passed is False
    assert report.failed_required == ["broker"]


@pytest.mark.asyncio
async def test_added_optional_failing_check_does_not_fail_the_report() -> None:
    checker = PreflightChecker()
    checker.add_check(_check("optional", CheckResult.FAIL, required=False))

    report = await checker.run_all()

    assert report.passed is True
    assert report.failed_required == []
