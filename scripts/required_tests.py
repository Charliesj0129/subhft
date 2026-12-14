"""Opt-in pytest plugin for mandatory, non-quarantined harness selections."""

import pytest


class _RequiredTests:
    def __init__(self) -> None:
        self.incomplete: set[str] = set()
        self.passed = 0

    def pytest_deselected(self, items):
        self.incomplete.update(item.nodeid for item in items)

    def pytest_collectreport(self, report):
        if report.skipped:
            self.incomplete.add(report.nodeid)

    def pytest_runtest_logreport(self, report):
        if report.skipped or hasattr(report, "wasxfail"):
            self.incomplete.add(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed += 1

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus != pytest.ExitCode.OK:
            return
        if self.incomplete or self.passed != session.testscollected:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter:
                reporter.write_line("Required tests did not run normally")
                for nodeid in sorted(self.incomplete):
                    reporter.write_line(nodeid)


def pytest_configure(config):
    config.pluginmanager.register(_RequiredTests())
