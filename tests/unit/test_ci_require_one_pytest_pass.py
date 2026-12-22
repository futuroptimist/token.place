"""Exercise the required guardrail using pytest's real reporting lifecycle."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
SKIPPING_RELAY = """
import pytest

@pytest.fixture
def relay():
    pytest.skip("Relay server failed to start")

def test_guardrail(relay):
    raise AssertionError("This body should not run")
"""


def run_case(tmp_path, code, *nodes, required=True):
    target = tmp_path / "test_guardrail.py"
    target.write_text(code, encoding="utf-8")
    plugin = ["-p", "scripts.ci_require_one_pytest_pass"] if required else []
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *plugin, *[
            f"{target}::{node}" for node in nodes
        ]],
        cwd=ROOT,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "",
             "PYTEST_PLUGINS": ""},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_relay_fixture_skip_is_green_only_without_required_opt_in(tmp_path):
    optional = run_case(tmp_path, SKIPPING_RELAY, "test_guardrail", required=False)
    required = run_case(tmp_path, SKIPPING_RELAY, "test_guardrail")
    assert optional.returncode == pytest.ExitCode.OK
    assert required.returncode == pytest.ExitCode.TESTS_FAILED
    assert "Required guardrail did not record exactly one unskipped passing test" in required.stdout


@pytest.mark.parametrize(
    ("code", "nodes", "exit_code"),
    [
        ("def test_guardrail(): pass", ["test_guardrail"], pytest.ExitCode.OK),
        ("def test_guardrail(): assert False", ["test_guardrail"], pytest.ExitCode.TESTS_FAILED),
        ("def test_guardrail(): pass", ["test_not_found"], pytest.ExitCode.USAGE_ERROR),
        (
            "def test_guardrail(): pass\ndef test_extra(): pass",
            ["test_guardrail", "test_extra"],
            pytest.ExitCode.TESTS_FAILED,
        ),
        (
            "import pytest\n@pytest.mark.xfail\ndef test_guardrail(): pass",
            ["test_guardrail"],
            pytest.ExitCode.TESTS_FAILED,
        ),
        (
            "import pytest\ndef test_guardrail(): pytest.skip('body skip')",
            ["test_guardrail"],
            pytest.ExitCode.TESTS_FAILED,
        ),
        (
            "import pytest\n@pytest.fixture\ndef resource():\n"
            "    yield\n    pytest.skip('teardown skip')\n"
            "def test_guardrail(resource): pass",
            ["test_guardrail"],
            pytest.ExitCode.TESTS_FAILED,
        ),
    ],
)
def test_require_exactly_one_complete_ordinary_pass(tmp_path, code, nodes, exit_code):
    result = run_case(tmp_path, code, *nodes)
    assert result.returncode == exit_code, result.stdout + result.stderr
