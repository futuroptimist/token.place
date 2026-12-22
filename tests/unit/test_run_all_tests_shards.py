"""Exercise suite dispatch without provisioning external tools or models."""

import os
from pathlib import Path
import subprocess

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
  "python:-") cat >/dev/null; exit "${NATIVE_RESULT:-0}" ;;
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
    assert "guardrail prerequisites are missing" in missing.stderr
    assert not any("landing_chat_real_inference_with_desktop_bridge_api_v1" in line for line in calls)
