"""Exercise suite dispatch without provisioning external tools or models."""

import os
from pathlib import Path
import shlex
import subprocess
import sys

RUNNER = Path(__file__).resolve().parents[2] / "run_all_tests.sh"


def _fixture(root):
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name in ("python", "node", "npm", "coverage"):
        script = bin_dir / name
        script.write_text(
            """#!/bin/bash
case "${0##*/}:$*" in
  "python:-m playwright --version") exit 1 ;;
  "python:-I -") cat >/dev/null; exit "${NATIVE_RESULT:-0}" ;;
esac
echo "${0##*/}:$*" >> "$RECEIPT"
[ -z "${FAIL_PATTERN:-}" ] || [[ "$*" != *"$FAIL_PATTERN"* ]]
""",
            encoding="utf-8",
        )
        script.chmod(0o755)
    for name in ("tests/integration", "integration_tests"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ("tests/test_cgroup.sh", "integration_tests/run_integration_test.sh"):
        script = root / name
        script.write_text('#!/bin/bash\nprintf "%s\\n" "${0##*/}" >> "$RECEIPT"\n', encoding="utf-8")
        script.chmod(0o755)
    (root / "test.gguf").touch()
    return bin_dir


def _run(root, bin_dir, suite, **overrides):
    receipt = root / f"{suite}.receipt"
    receipt.unlink(missing_ok=True)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
        "RECEIPT": str(receipt),
        "TOKENPLACE_REAL_E2E_MODEL_PATH": str(root / "test.gguf"),
        "TEST_COVERAGE": "1",
        "TOKENPLACE_TEST_SUITE": suite,
        **overrides,
    }
    proc = subprocess.run(
        ["bash", str(RUNNER)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return proc, receipt.read_text().splitlines() if receipt.exists() else []


def test_shards_replay_all_commands_in_order(tmp_path):
    bins = _fixture(tmp_path)
    for flags in ({}, {"RUN_E2E": "1", "RUN_STRESS_TESTS": "1"}):
        full, full_cmds = _run(tmp_path, bins, "all", **flags)
        unit, unit_cmds = _run(tmp_path, bins, "unit", **flags)
        remaining, rest_cmds = _run(tmp_path, bins, "remaining", **flags)
        assert all(p.returncode == 0 for p in (full, unit, remaining))
        full_tests = [line for line in full_cmds if line != "node:-v"]
        shard_tests = [line for line in unit_cmds + rest_cmds if line != "node:-v"]
        assert full_tests[-1] == "coverage:xml"
        assert full_tests[:-1] == shard_tests
        assert any("landing_chat_real_inference_with_desktop_bridge_api_v1" in line for line in rest_cmds)


def test_required_pytest_plugin_only_targets_the_real_guardrail(tmp_path):
    bins = _fixture(tmp_path)
    result, calls = _run(tmp_path, bins, "remaining", TOKENPLACE_REQUIRE_REAL_E2E="1")
    assert result.returncode == 0
    (required_call,) = [call for call in calls if "ci_require_one_pytest_pass" in call]
    assert "tests/e2e/test_ui.py::test_landing_chat_real_inference_with_desktop_bridge_api_v1" in required_call
    optional, calls = _run(tmp_path, bins, "remaining")
    assert optional.returncode == 0
    assert all("ci_require_one_pytest_pass" not in call for call in calls)


def test_shards_fail_closed(tmp_path):
    bins = _fixture(tmp_path)
    typo, calls = _run(tmp_path, bins, "remainng")
    assert typo.returncode == 2 and not calls
    unit, _ = _run(tmp_path, bins, "unit", FAIL_PATTERN="tests/unit/")
    remaining, _ = _run(tmp_path, bins, "remaining", FAIL_PATTERN="tests/test_api.py")
    missing, calls = _run(
        tmp_path, bins, "remaining", TOKENPLACE_REQUIRE_REAL_E2E="1", NATIVE_RESULT="1"
    )
    assert unit.returncode == remaining.returncode == missing.returncode == 1
    assert "native runtime is not importable" in missing.stderr
    model_missing, _ = _run(
        tmp_path, bins, "remaining", TOKENPLACE_REQUIRE_REAL_E2E="1",
        TOKENPLACE_REAL_E2E_MODEL_PATH=str(tmp_path / "absent.gguf"),
    )
    assert model_missing.returncode == 1
    assert "GGUF model is missing" in model_missing.stderr
    assert not any("landing_chat_real_inference_with_desktop_bridge_api_v1" in line for line in calls)


def test_native_probe_ignores_checkout_and_pythonpath_shims(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "llama_cpp.py").write_text(
        "raise RuntimeError('repository shim was imported')", encoding="utf-8"
    )
    injected = tmp_path / "injected"
    injected.mkdir()
    (injected / "llama_cpp.py").write_text(
        "raise RuntimeError('PYTHONPATH shim was imported')", encoding="utf-8"
    )
    # -S suppresses site packages so this is the absent-runtime test even
    # when the parent test suite uses a correctly provisioned CI venv.
    launcher = tmp_path / "python-without-site"
    launcher.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n', encoding="utf-8"
    )
    launcher.chmod(0o755)
    function = RUNNER.read_text().split("llama_cpp_runtime_available() {", 1)[1].split(
        "\n}\n", 1
    )[0]
    result = subprocess.run(
        ["bash", "-c", 'PYTHON_CMD="$1"; probe() {' + function + '\n}; probe', "probe",
         str(launcher)],
        cwd=checkout,
        env={**os.environ, "PYTHONPATH": str(injected)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert "ModuleNotFoundError" in result.stderr
    assert "shim was imported" not in result.stderr
