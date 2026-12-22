"""Fail an opted-in single-node pytest invocation unless its test really passed."""

from collections import Counter

import pytest


def pytest_configure(config):
    # Store reports on the session's own plugin instance, not in module globals.
    config.pluginmanager.register(_RequireOnePass(), "tokenplace-require-one-pass")


class _RequireOnePass:
    def __init__(self):
        self.reports = Counter()

    def pytest_runtest_logreport(self, report):
        self.reports[
            report.nodeid, report.when, report.outcome, hasattr(report, "wasxfail")
        ] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        # Preserve pytest's own failure, collection and interruption statuses.
        if exitstatus != pytest.ExitCode.OK:
            return
        if len(session.items) == 1:
            expected = Counter(
                (session.items[0].nodeid, phase, "passed", False)
                for phase in ("setup", "call", "teardown")
            )
            if self.reports == expected:
                return
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            terminal.write_line("Required guardrail did not record exactly one unskipped passing test.")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
