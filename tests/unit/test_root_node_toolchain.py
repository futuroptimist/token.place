"""Keep the root test tooling on its supported Node LTS contract."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_root_ci_and_lockfile_agree_with_node_pin():
    """Root CI must use the same Node release selected by developer setup."""
    pin = (ROOT / ".nvmrc").read_text().strip()
    package = json.loads((ROOT / "package.json").read_text())
    lock_root = json.loads((ROOT / "package-lock.json").read_text())["packages"][""]
    assert package["engines"]["node"] == f"^{pin}"
    assert lock_root["engines"] == package["engines"]
    for workflow in ("ci.yml", "run-all-tests-pr.yml"):
        config = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
        node_steps = [
            step
            for job in config["jobs"].values()
            for step in job.get("steps", [])
            if step.get("uses", "").startswith("actions/setup-node@")
        ]
        assert node_steps, f"{workflow} must provision Node"
        for step in node_steps:
            assert step["with"]["node-version-file"] == ".nvmrc"
            assert "node-version" not in step["with"]


def test_containerized_test_runner_uses_root_node_pin():
    """Container tests must not rely on the distro's old Node package."""
    pin = (ROOT / ".nvmrc").read_text().strip()
    dockerfile = (ROOT / "docker/test-runner.Dockerfile").read_text()
    assert f"FROM node:{pin}-bookworm-slim AS node-runtime" in dockerfile
    assert "COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node" in dockerfile
    assert f'test "$(node --version)" = v{pin}' in dockerfile
