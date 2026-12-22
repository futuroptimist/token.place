from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path

import yaml

WORKFLOW_DIR = Path(".github/workflows")
PR_REQUIRED_WORKFLOWS = {
    "ci.yml",
    "ci-image.yml",
    "desktop-operator-e2e.yml",
    "run-all-tests-pr.yml",
}
RUN_ALL_TESTS_PR_WORKFLOW = WORKFLOW_DIR / "run-all-tests-pr.yml"
CODECOV_CONFIG = Path("codecov.yml")


def _load_workflow(path: Path) -> dict:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(data, dict), f"{path} should parse as a YAML mapping"
    return data


def test_codecov_publishes_project_and_patch_commit_statuses() -> None:
    config = yaml.safe_load(CODECOV_CONFIG.read_text(encoding="utf-8"))

    assert config["github_checks"] is False
    statuses = config["coverage"]["status"]
    project = statuses["project"]["default"]
    assert project["target"] in (90, "90%")
    assert project["threshold"] in (0, "0%")
    assert project["base"] == "auto"
    assert project["informational"] is False
    patch = statuses["patch"]["default"]
    assert patch["target"] in (95, "95%")
    assert patch["threshold"] in (0, "0%")


def _workflow_on_block(data: dict, workflow_name: str) -> dict:
    on_block = data.get("on")
    if on_block is None:
        # YAML 1.1 loaders can parse the key `on` as boolean `True`.
        on_block = data.get(True)
    assert isinstance(
        on_block, dict
    ), f"{workflow_name} must define a mapping under top-level `on:`"
    return on_block


def _run_all_tests_workflow() -> dict:
    assert RUN_ALL_TESTS_PR_WORKFLOW.exists(), (
        "A dedicated PR workflow must expose run_all_tests.sh as a visible "
        "GitHub Actions check."
    )
    return _load_workflow(RUN_ALL_TESTS_PR_WORKFLOW)


def _run_all_tests_jobs() -> dict[str, dict]:
    workflow_data = _run_all_tests_workflow()
    jobs = workflow_data.get("jobs", {})
    assert isinstance(jobs, dict), "run-all-tests-pr.yml must define jobs"
    return {
        job_id: job
        for job_id, job in jobs.items()
        if isinstance(job, dict) and "run_all_tests.sh" in str(job.get("name", ""))
    }


def _workflow_files() -> list[Path]:
    return sorted(
        path
        for pattern in ("*.yml", "*.yaml")
        for path in WORKFLOW_DIR.glob(pattern)
    )


def _push_tag_patterns(on_block: dict) -> list[str]:
    push = on_block.get("push")
    if not isinstance(push, dict):
        return []
    tags = push.get("tags", [])
    if isinstance(tags, str):
        return [tags]
    if isinstance(tags, list):
        return [str(tag) for tag in tags]
    return []


def _run_working_directory(container: dict) -> str:
    defaults = container.get("defaults", {})
    if not isinstance(defaults, dict):
        return ""
    run_defaults = defaults.get("run", {})
    if not isinstance(run_defaults, dict):
        return ""
    return str(run_defaults.get("working-directory", ""))


def _is_desktop_working_directory(value: str) -> bool:
    normalized = value.strip().rstrip("/")
    return normalized == "desktop" or normalized.startswith("desktop/")


def _runs_legacy_electron_packaging_from_desktop(
    run: str, working_directory: str
) -> bool:
    package_pattern = re.compile(
        r"(?:^|\s)(?:npm|yarn|pnpm)\s+(?:run\s+)?"
        r"package:(?:mac|win|all)(?:\s|$)"
    )
    packaging_command = bool(package_pattern.search(run)) or "electron-builder" in run
    if not packaging_command:
        return False
    if _is_desktop_working_directory(working_directory):
        return True
    return bool(
        re.search(r"(?:^|[;&|()\n]\s*)cd\s+desktop(?:\s|$|[;&|()])", run)
    )


def _workflow_step_by_name(job: dict, name: str) -> dict:
    matches = [step for step in _job_steps(job) if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _macos_metal_detector_regex() -> re.Pattern[str]:
    workflow_data = _run_all_tests_workflow()
    detector = workflow_data["jobs"].get("macos-metal-change-detector")
    assert isinstance(detector, dict), "run-all-tests-pr.yml must define a detector job"
    run_script = str(
        _workflow_step_by_name(
            detector, "Detect desktop runtime or packaging changes"
        ).get("run", "")
    )
    match = re.search(r"grep -Eq '([^']+)'", run_script)
    assert match, "detector must keep an explicit grep -E path-selection contract"
    return re.compile(match.group(1))


def _macos_metal_requested_for(paths: list[str]) -> bool:
    pattern = _macos_metal_detector_regex()
    return any(pattern.search(path) for path in paths)


def _job_steps(job: dict) -> list[dict]:
    steps = job.get("steps", [])
    assert isinstance(steps, list), "workflow job steps must be a list"
    return [step for step in steps if isinstance(step, dict)]


def _step_runs(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in _job_steps(job))



def test_tiny_gguf_provisioning_accepts_macos_bsd_sha256sum(
    tmp_path: Path,
) -> None:
    model_bytes = b"tiny gguf sentinel fixture"
    model_sha = hashlib.sha256(model_bytes).hexdigest()
    model_path = tmp_path / "stories15M-q4_0.gguf"
    model_path.write_bytes(model_bytes)

    script_text = Path("scripts/provision-ci-tiny-gguf.sh").read_text(encoding="utf-8")
    script_text = script_text.replace(
        'MODEL_SHA256="6151b1929d7f5aa3385d9ddef3393e55587c0a55de661562322bc51dfda93a04"',
        f'MODEL_SHA256="{model_sha}"',
    )
    script_path = tmp_path / "provision-ci-tiny-gguf.sh"
    script_path.write_text(script_text, encoding="utf-8")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_sha256sum = fake_bin / "sha256sum"
    fake_sha256sum.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'usage: sha256sum [-bctwz] [files ...]' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_sha256sum.chmod(fake_sha256sum.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    completed = subprocess.run(
        ["bash", str(script_path), str(model_path)],
        check=True,
        env=env,
        text=True,
        capture_output=True,
    )

    assert "Provisioned tiny GGUF model" in completed.stdout


def test_required_workflows_trigger_on_pull_requests() -> None:
    missing = []
    for workflow_name in sorted(PR_REQUIRED_WORKFLOWS):
        workflow_data = _load_workflow(WORKFLOW_DIR / workflow_name)
        on_block = _workflow_on_block(workflow_data, workflow_name)
        if "pull_request" not in on_block:
            missing.append(workflow_name)

    assert not missing, (
        "Critical workflows must trigger on pull_request so CI checks always run. "
        f"Missing pull_request trigger in: {', '.join(missing)}"
    )


def test_desktop_release_workflow_is_tag_or_manual_only() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "desktop-release.yml")
    on_block = _workflow_on_block(workflow_data, "desktop-release.yml")

    assert "pull_request" not in on_block, (
        "desktop-release.yml must not run the full release packaging matrix on ordinary PRs"
    )
    assert on_block["push"]["tags"] == ["desktop-v*"]
    assert "workflow_dispatch" in on_block
    assert "tag_name" in on_block["workflow_dispatch"]["inputs"]
    assert "dry_run" in on_block["workflow_dispatch"]["inputs"]


def test_desktop_release_workflow_has_per_tag_concurrency() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "desktop-release.yml")
    concurrency = workflow_data.get("concurrency", {})

    group = concurrency.get("group")
    assert group == (
        "desktop-release-${{ inputs.dry_run && 'dry-run' || 'release' }}-"
        "${{ inputs.tag_name || github.ref_name }}"
    )
    assert "github.event_name" not in group
    assert concurrency.get("cancel-in-progress") == "true"


def test_desktop_release_temporary_artifacts_expire_after_seven_days() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "desktop-release.yml")
    build_steps = _job_steps(workflow_data["jobs"]["build"])
    build_text = yaml.dump(workflow_data["jobs"]["build"], sort_keys=True)
    assert (
        "PYTHONDONTWRITEBYTECODE=1 "
        "src-tauri/python-runtime/bin/python3 -B -m pip check"
    ) in build_text
    upload_steps = [
        step
        for step in build_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]

    assert upload_steps, "desktop-release.yml must upload temporary workflow artifacts"
    for step in upload_steps:
        assert step.get("with", {}).get("retention-days") == "7", (
            "Temporary desktop release workflow artifacts should expire after seven days; "
            "published GitHub Release assets are managed by the release upload step."
        )


def test_image_workflow_keeps_pull_request_validate_only() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-image.yml")
    on_block = _workflow_on_block(workflow_data, "ci-image.yml")

    assert (
        "pull_request" in on_block
    ), "ci-image.yml must validate relay image changes on PRs"
    assert (
        "workflow_dispatch" in on_block
    ), "ci-image.yml should support manual validate-only builds"

    publish_job = workflow_data["jobs"]["publish"]
    assert (
        "github.event_name == 'push'" in publish_job["if"]
    ), "ci-image.yml publish job must stay push-only so PR and workflow_dispatch runs validate only"


def test_helm_workflow_publish_decision_is_idempotent() -> None:
    workflow_text = (WORKFLOW_DIR / "ci-helm.yml").read_text(encoding="utf-8")
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-helm.yml")
    on_block = _workflow_on_block(workflow_data, "ci-helm.yml")

    publish_input = on_block["workflow_dispatch"]["inputs"]["publish"]
    assert publish_input["type"] == "boolean"
    assert publish_input["default"] == "false"

    publish_job = workflow_data["jobs"]["publish"]
    publish_runs = _step_runs(publish_job)

    assert "github.event_name != 'pull_request'" in publish_job["if"]
    assert "chart_source_paths=(" in publish_runs
    assert '"charts/tokenplace/**"' in publish_runs
    assert "chart_related_paths=(" in publish_runs
    assert '".github/workflows/ci-helm.yml"' in publish_runs
    assert "helm show chart \"${CHART_REF}\" --version \"${CHART_VERSION}\"" in publish_runs
    assert "chart_lookup_status=not_found" in publish_runs
    assert "is_confirmed_missing_chart" in publish_runs
    assert "grep -Eiq '(not found|404|manifest unknown|name unknown)'" not in publish_runs
    assert "chart_lookup_status=error" in publish_runs
    assert "action=fail" in publish_runs
    assert (
        "Publish failed: chart files changed but chart version ${CHART_VERSION} already exists; "
        "bump charts/tokenplace/Chart.yaml version."
    ) in workflow_text
    assert (
        "Publish failed: could not determine whether chart version ${CHART_VERSION} exists"
        in workflow_text
    )
    assert (
        "Publish skipped: chart version ${CHART_VERSION} already exists and no chart files changed."
    ) in workflow_text
    assert "steps.publish_decision.outputs.action == 'publish'" in workflow_text
    assert "helm push \"${package_file}\" \"${chart_registry}\"" in publish_runs
    assert "first-parent fallback" not in publish_runs
    assert (
        "unable to compare full pushed range; treating chart paths as changed"
        in publish_runs
    )
    assert (
        "Publish failed: manual publish requested but chart version ${CHART_VERSION} already exists; "
        "refusing to overwrite immutable OCI artifact."
    ) in workflow_text


def test_helm_chart_lookup_only_confirms_canonical_missing_errors() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-helm.yml")
    publish_runs = _step_runs(workflow_data["jobs"]["publish"])

    assert "is_confirmed_missing_chart()" in publish_runs
    assert (
        'elif is_confirmed_missing_chart "${chart_lookup_log}" "${CHART_VERSION}"; then'
        in publish_runs
    )
    assert "grep -Eiq '(not found|404|manifest unknown|name unknown)'" not in publish_runs
    assert "404" not in publish_runs, (
        "A bare HTTP 404 must not be sufficient to classify chart lookup output "
        "as a confirmed missing chart"
    )
    assert 'grep -Fq ":${chart_version}: not found"' in publish_runs
    assert 'grep -Fq "/manifests/${chart_version} not found:"' in publish_runs
    assert "version[[:space:]]+[^[:space:]]+[[:space:]]+not found" in publish_runs
    assert "chart version[[:space:]]+[^[:space:]]+[[:space:]]+not found" in publish_runs
    assert "manifest unknown" in publish_runs
    assert "name unknown" in publish_runs
    assert "unauthorized" in publish_runs
    assert "forbidden" in publish_runs
    assert "rate limit" in publish_runs
    assert "service unavailable" in publish_runs


def test_helm_chart_lookup_errors_fail_closed_before_push() -> None:
    workflow_text = (WORKFLOW_DIR / "ci-helm.yml").read_text(encoding="utf-8")
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-helm.yml")
    publish_runs = _step_runs(workflow_data["jobs"]["publish"])

    assert 'if [[ "${chart_lookup_status}" == "error" ]]; then' in publish_runs
    assert (
        "registry lookup must succeed or return a confirmed not-found response before publishing"
        in workflow_text
    )
    error_branch = publish_runs.split('if [[ "${chart_lookup_status}" == "error" ]]; then', 1)[1].split(
        'elif [[ "${EVENT_NAME}" == "push" ]]; then', 1
    )[0]
    assert "action=fail" in error_branch
    assert "action=publish" not in error_branch


def test_helm_manual_publish_existing_chart_fails_instead_of_skipping() -> None:
    workflow_text = (WORKFLOW_DIR / "ci-helm.yml").read_text(encoding="utf-8")
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-helm.yml")
    publish_runs = _step_runs(workflow_data["jobs"]["publish"])

    assert (
        'elif [[ "${MANUAL_PUBLISH}" == "true" && "${chart_exists}" == "true" ]]; then'
        in publish_runs
    )
    assert (
        "action=fail\n"
        '    reason="Publish failed: manual publish requested but chart version '
        '${CHART_VERSION} already exists; refusing to overwrite immutable OCI artifact."'
        in publish_runs
    ), (
        "Manual publish must fail closed instead of skipping when the immutable chart "
        "already exists"
    )
    assert (
        "Publish skipped: manual dispatch validate/package only; chart version ${CHART_VERSION} already exists."
        in workflow_text
    ), "Manual validate/package-only dispatches must still succeed without publishing"


def test_helm_workflow_checkout_has_history_for_push_diff() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci-helm.yml")

    for job_name in ("validate-and-package", "publish"):
        steps = _job_steps(workflow_data["jobs"][job_name])
        checkout_steps = [step for step in steps if step.get("uses") == "actions/checkout@v4"]
        assert checkout_steps, f"{job_name} must check out the repository"
        checkout_with = checkout_steps[0].get("with", {})
        assert checkout_with.get("fetch-depth") == "0", (
            f"{job_name} must fetch enough history for chart publish diff decisions"
        )
        assert checkout_with.get("ref") == (
            "${{ github.event_name == 'workflow_dispatch' && inputs.ref || github.sha }}"
        ), f"{job_name} must pin push checkouts to the triggering commit"


def test_canonical_chart_sets_release_metadata_env_defaults() -> None:
    chart = yaml.safe_load(
        Path("charts/tokenplace/Chart.yaml").read_text(encoding="utf-8")
    )
    values = yaml.safe_load(
        Path("charts/tokenplace/values.yaml").read_text(encoding="utf-8")
    )
    deployment = Path("charts/tokenplace/templates/deployment.yaml").read_text(encoding="utf-8")

    assert chart["appVersion"] == "0.2.0"
    assert "deployEnv" in values
    assert '"TOKENPLACE_RELEASE_VERSION" (dict "name" "TOKENPLACE_RELEASE_VERSION" "value" .Chart.AppVersion)' in deployment
    assert '"TOKENPLACE_CHART_VERSION" (dict "name" "TOKENPLACE_CHART_VERSION" "value" .Chart.Version)' in deployment
    assert '"TOKENPLACE_DEPLOY_ENV" (dict "name" "TOKENPLACE_DEPLOY_ENV" "value" $deployEnv)' in deployment
    assert '"TOKENPLACE_IMAGE_TAG" (dict "name" "TOKENPLACE_IMAGE_TAG" "value" $imageRef)' in deployment
    assert "$imageRef := .Values.image.tag" in deployment
    assert "$imageRef = .Values.image.digest" in deployment
    assert 'and (not $deployEnv) .Values.ingress.host' in deployment
    assert 'and (not $deployEnv) .Values.ingress.enabled .Values.ingress.host' not in deployment
    assert 'eq .Values.ingress.host "token.place"' in deployment
    assert 'eq .Values.ingress.host "staging.token.place"' in deployment


def test_canonical_relay_image_copies_release_metadata_module() -> None:
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

    assert "release_metadata.py /app/" in dockerfile


def test_canonical_chart_version_is_bumped_for_explicit_routing_defaults() -> None:
    chart = yaml.safe_load(
        Path("charts/tokenplace/Chart.yaml").read_text(encoding="utf-8")
    )
    values = yaml.safe_load(
        Path("charts/tokenplace/values.yaml").read_text(encoding="utf-8")
    )

    assert chart["version"] == "0.1.9"
    assert values["image"]["tag"] == "main-latest"
    assert values["image"]["pullPolicy"] == "Always"


def test_ci_installs_playwright_chromium_with_system_dependencies() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci.yml")
    steps = workflow_data["jobs"]["test"]["steps"]
    install_steps = [
        step
        for step in steps
        if isinstance(step, dict)
        and str(step.get("name", "")).startswith("Install Playwright browsers")
    ]

    assert (
        install_steps
    ), "ci.yml must install Playwright before browser-based guardrails run"
    assert any(
        "playwright install --with-deps chromium" in str(step.get("run", ""))
        for step in install_steps
    ), (
        "The CI browser install must include Playwright system dependencies so the "
        "relay landing-page real desktop-bridge guardrail does not fail when the "
        "runner image lacks Chromium shared libraries."
    )


def test_run_all_tests_invokes_playwright_with_selected_python() -> None:
    runner = Path("run_all_tests.sh").read_text(encoding="utf-8")

    assert '"$PYTHON_CMD" -m playwright --version' in runner
    assert '"$PYTHON_CMD" -m playwright install --with-deps chromium' in runner
    assert '"$PYTHON_CMD" -m playwright install chromium' in runner
    assert "command -v playwright" not in runner


def test_run_all_tests_detects_macos_arm64_playwright_chromium_cache() -> None:
    runner = Path("run_all_tests.sh").read_text(encoding="utf-8")

    assert '"*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"' in runner
    assert '"*/chrome-mac*/headless_shell"' in runner


def test_run_all_tests_uses_absolute_default_real_e2e_model_path() -> None:
    runner = Path("run_all_tests.sh").read_text(encoding="utf-8")

    assert (
        'TOKENPLACE_REAL_E2E_MODEL_PATH="$PWD/.ci-models/stories15M-q4_0.gguf"'
        in runner
    ), (
        "The default real desktop-bridge guardrail model path must be absolute so "
        "subprocess runtime warm-load checks can resolve it after changing working directories."
    )


def test_run_all_tests_real_guardrail_requires_importable_llama_cpp_runtime() -> None:
    runner = Path("run_all_tests.sh").read_text(encoding="utf-8")

    assert "llama_cpp_runtime_available()" in runner
    assert 'importlib.util.find_spec("llama_cpp")' in runner
    assert 'Path.cwd() / "llama_cpp.py"' in runner
    assert "origin != repo_shim" in runner
    assert "&& llama_cpp_runtime_available" in runner
    assert "real llama_cpp runtime is not importable" in runner


def test_ci_reboot_or_cgroup_prep_branch_fails_instead_of_green_skip() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "ci.yml")
    steps = workflow_data["jobs"]["test"]["steps"]

    stop_steps = [
        step
        for step in steps
        if isinstance(step, dict) and step.get("name") == "Stop for reboot"
    ]

    assert stop_steps, "ci.yml must make cgroup reboot-needed handling explicit"
    assert "steps.prep.outputs.rc == '2'" in str(stop_steps[0].get("if", ""))
    assert "GITHUB_STEP_SUMMARY" in str(stop_steps[0].get("run", ""))
    assert "exit 1" in str(stop_steps[0].get("run", "")), (
        "A cgroup/reboot preflight branch must fail visibly instead of allowing "
        "the run_all_tests.sh step to be skipped while the PR check stays green."
    )


def test_run_all_tests_pr_workflow_exists_and_triggers_on_prs() -> None:
    workflow_data = _run_all_tests_workflow()
    on_block = _workflow_on_block(workflow_data, "run-all-tests-pr.yml")

    assert "pull_request" in on_block, (
        "run-all-tests-pr.yml must run on pull_request so each PR shows a "
        "visible full-suite check."
    )
    assert (
        "workflow_dispatch" in on_block
    ), "run-all-tests-pr.yml should support manual reruns when diagnosing PR CI."


def test_run_all_tests_pr_preserves_required_linux_gate() -> None:
    jobs = _run_all_tests_jobs()
    assert set(jobs) == {"linux-run-all-tests", "linux-test-shards"}
    gate = jobs["linux-run-all-tests"]
    assert gate["name"] == "Linux run_all_tests.sh"
    assert gate["runs-on"] == "ubuntu-latest"
    assert gate["needs"] == "linux-test-shards"
    assert gate["if"] == "${{ always() }}"
    check = _workflow_step_by_name(gate, "Require both Linux shards to succeed")
    assert check["env"]["SHARD_RESULT"] == "${{ needs.linux-test-shards.result }}"
    assert check["run"] == 'test "$SHARD_RESULT" = success'


def test_linux_run_all_tests_pr_shards_and_combined_coverage() -> None:
    jobs = _run_all_tests_jobs()
    shards = jobs["linux-test-shards"]
    assert shards["strategy"] == {"fail-fast": "false", "matrix": {"suite": ["unit", "remaining"]}}
    assert shards["env"]["TOKENPLACE_TEST_SUITE"] == "${{ matrix.suite }}"
    assert shards["env"]["TOKENPLACE_REQUIRE_REAL_E2E"] == "1"
    assert "./run_all_tests.sh" in _step_runs(shards)
    assert "PIPESTATUS[0]" in _step_runs(shards)
    upload = _workflow_step_by_name(shards, "Upload exact-head shard coverage")
    assert upload["with"]["name"] == "linux-test-coverage-${{ matrix.suite }}-${{ github.run_attempt }}"
    assert upload["with"]["if-no-files-found"] == "error"
    gate = jobs["linux-run-all-tests"]
    for suite in ("unit", "remaining"):
        download = _workflow_step_by_name(gate, f"Download {suite} shard coverage")
        assert download["with"] == {
            "name": f"linux-test-coverage-{suite}-${{{{ github.run_attempt }}}}",
            "path": f"shard-coverage/{suite}",
        }
    combine = _workflow_step_by_name(gate, "Verify and combine both shard reports")["run"]
    assert 'test "$sha" = "$GITHUB_SHA"' in combine
    assert 'test "$(cat "$dir/source")" = "$sha"' in combine
    assert 'test -s "$dir/data"' in combine
    assert "coverage combine .coverage.unit .coverage.remaining" in combine
    assert "coverage xml -o coverage.xml" in combine
    assert "GITHUB_STEP_SUMMARY" in combine


def test_run_all_tests_pr_has_path_gated_macos_metal_bootstrap() -> None:
    workflow_data = _run_all_tests_workflow()
    jobs = workflow_data["jobs"]
    detector = jobs.get("macos-metal-change-detector")
    job = jobs.get("macos-metal-runtime-bootstrap")

    assert detector, "A cheap Linux detector must decide whether macOS Metal is needed."
    assert detector["runs-on"] == "ubuntu-latest"
    assert detector["timeout-minutes"] == "5"
    assert detector["permissions"] == {"contents": "read"}
    assert detector["outputs"]["run_macos_metal"] == (
        "${{ steps.changes.outputs.run_macos_metal }}"
    )

    detector_text = yaml.dump(detector, sort_keys=True)
    assert "desktop-tauri/src-tauri/python/" in detector_text
    assert "desktop-tauri/scripts/prepare_.*python_runtime" in detector_text
    assert _macos_metal_requested_for(["requirements.txt"])
    assert _macos_metal_requested_for([".github/workflows/run-all-tests-pr.yml"])
    assert "workflow_dispatch" in detector_text
    assert "run_macos_metal=true" in detector_text

    assert job, (
        "Desktop Python runtime or packaging changes need a focused macOS Metal "
        "bootstrap guardrail now that the duplicate macOS full-suite job is removed."
    )
    assert job["name"] == "macOS Metal desktop runtime bootstrap"
    assert job["needs"] == "macos-metal-change-detector"
    assert job["if"] == (
        "needs.macos-metal-change-detector.outputs.run_macos_metal == 'true'"
    )
    assert job["runs-on"] == "macos-26"
    job_text = yaml.dump(job, sort_keys=True)
    assert "CMAKE_ARGS" in job_text
    assert "-DGGML_METAL=on" in job_text
    assert "FORCE_CMAKE" in job_text
    assert 'test "$(uname -m)" = "arm64"' in job_text
    assert "scripts/prepare_embedded_python_runtime.py" in job_text
    assert "test -x src-tauri/python-runtime/bin/python3" in job_text
    assert (
        "PYTHONDONTWRITEBYTECODE=1 "
        "src-tauri/python-runtime/bin/python3 -B -m pip check"
    ) in job_text
    assert "steps.changes.outputs.run" not in job_text
    assert "Summarize skipped Metal bootstrap" not in job_text

    checkout_steps = [
        step
        for step in _job_steps(job)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1
    assert checkout_steps[0]["uses"] == "actions/checkout@v5"


def test_run_all_tests_pr_linux_job_is_independent_of_macos_gate() -> None:
    workflow_data = _run_all_tests_workflow()
    linux_job = workflow_data["jobs"]["linux-run-all-tests"]

    assert linux_job["needs"] == "linux-test-shards"
    assert "needs" not in workflow_data["jobs"]["linux-test-shards"]


def test_run_all_tests_pr_macos_metal_detector_path_contract() -> None:
    assert not _macos_metal_requested_for(["docs/README.md", "relay.py"])

    relevant_paths = [
        "desktop-tauri/src-tauri/python/requirements.txt",
        "desktop-tauri/src-tauri/python/runtime_bootstrap.py",
        "desktop-tauri/scripts/prepare_embedded_python_runtime.py",
        "desktop-tauri/scripts/prepare_macos_python_runtime.sh",
        "requirements.txt",
        ".github/workflows/run-all-tests-pr.yml",
    ]
    for path in relevant_paths:
        assert _macos_metal_requested_for([path]), f"{path} must request macOS Metal"


def test_run_all_tests_pr_macos_metal_manual_dispatch_requests_macos() -> None:
    workflow_data = _run_all_tests_workflow()
    detector = workflow_data["jobs"]["macos-metal-change-detector"]
    run_script = str(
        _workflow_step_by_name(
            detector, "Detect desktop runtime or packaging changes"
        ).get("run", "")
    )

    manual_branch = run_script.split(
        'if [ "${{ github.event_name }}" = "workflow_dispatch" ]; then', 1
    )[1].split("fi", 1)[0]
    assert "run_macos_metal=true" in manual_branch
    assert "exit 0" in manual_branch


def test_run_all_tests_pr_removed_macos_side_skip_detection() -> None:
    workflow_data = _run_all_tests_workflow()
    macos_job = workflow_data["jobs"]["macos-metal-runtime-bootstrap"]
    macos_step_names = {str(step.get("name", "")) for step in _job_steps(macos_job)}

    assert "Detect desktop runtime or packaging changes" not in macos_step_names
    assert "Summarize skipped Metal bootstrap" not in macos_step_names


def test_run_all_tests_pr_jobs_do_not_continue_on_error() -> None:
    for job_name, job in _run_all_tests_jobs().items():
        assert "continue-on-error" not in job, (
            f"{job_name} must not define continue-on-error at job level; "
            "run_all_tests failures must make the visible PR check red."
        )
        for step in _job_steps(job):
            assert "continue-on-error" not in step, (
                f"{job_name} step {step.get('name', '<unnamed>')} must not define "
                "continue-on-error."
            )


def test_run_all_tests_pr_jobs_have_no_green_reboot_or_cgroup_skip_path() -> None:
    forbidden_green_skip_fragments = (
        "steps.prep.outputs.rc != '2'",
        "steps.prep.outputs.rc == '2'",
        "exit 0",
        "continue-on-error",
        "Skipping run_all_tests",
    )

    for job_name, job in _run_all_tests_jobs().items():
        job_text = yaml.dump(job, sort_keys=True)
        for fragment in forbidden_green_skip_fragments:
            assert fragment not in job_text, (
                f"{job_name} must fail setup/prep problems instead of letting a "
                f"green check skip run_all_tests.sh via {fragment!r}."
            )


def test_run_all_tests_pr_tiny_gguf_path_is_absolute_workspace_path() -> None:
    for job_name, job in _run_all_tests_jobs().items():
        if job_name == "linux-run-all-tests":
            continue  # Aggregate coverage only; real GGUF is required in the worker.
        env = job.get("env", {})
        assert (
            env.get("TOKENPLACE_REAL_E2E_MODEL_PATH")
            == "${{ github.workspace }}/.ci-models/stories15M-q4_0.gguf"
        ), (
            f"{job_name} must pass an absolute github.workspace-derived GGUF path "
            "so the real desktop-bridge guardrail cannot be skipped due to cwd changes."
        )
        assert "scripts/provision-ci-tiny-gguf.sh" in _step_runs(
            job
        ), f"{job_name} must provision the tiny real GGUF before run_all_tests.sh."


def test_desktop_operator_pr_validation_has_no_macos_jobs_and_linux_python39_inspect() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "desktop-operator-e2e.yml")
    jobs = workflow_data["jobs"]

    assert workflow_data.get("concurrency", {}).get("cancel-in-progress") == "true"
    assert "pull_request.number" in workflow_data["concurrency"]["group"]
    assert not [
        job_id
        for job_id, job in jobs.items()
        if isinstance(job, dict) and "macos" in str(job.get("runs-on", "")).lower()
    ], "ordinary desktop-operator PR validation must not start macOS jobs"
    assert "desktop-operator-packaged-inspect-python39-linux" in jobs
    python39_job = jobs["desktop-operator-packaged-inspect-python39-linux"]
    # Keep the runner that supplies Python 3.9 and the desktop WebKit driver.
    assert python39_job["runs-on"] == "ubuntu-24.04"
    assert jobs["desktop-operator-e2e"]["runs-on"] == "ubuntu-24.04"
    assert "3.9" == python39_job["steps"][1]["with"]["python-version"]
    assert "TOKEN_PLACE_INSPECT_ONLY" in yaml.dump(python39_job, sort_keys=True)

    linux_runs = _step_runs(jobs["desktop-operator-e2e"])
    assert linux_runs.count("test_packaged_operator_e2e.py") == 1
    assert "run_desktop_parity_checks.py --skip-packaged" in linux_runs
    assert "test_desktop_no_relay_autostart_e2e.py" not in linux_runs


def test_desktop_operator_builds_webview_binary_after_rust_tests() -> None:
    workflow = _load_workflow(WORKFLOW_DIR / "desktop-operator-e2e.yml")
    steps = workflow["jobs"]["desktop-operator-e2e"]["steps"]
    commands = [step.get("run", "") for step in steps]
    rust_tests = [i for i, command in enumerate(commands) if "cargo test" in command]
    tauri_build = commands.index("npm run tauri build -- --debug --no-bundle")
    ui_test = commands.index("xvfb-run -a python desktop-tauri/scripts/test_desktop_operator_ui_e2e.py")

    assert rust_tests and max(rust_tests) < tauri_build < ui_test, (
        "Cargo integration tests can replace the Tauri binary with a development "
        "build. Build the binary with embedded frontend assets after Rust tests."
    )


def test_retired_legacy_electron_desktop_packaging_workflow_stays_removed() -> None:
    legacy_workflow = WORKFLOW_DIR / "desktop.yml"
    assert not legacy_workflow.exists(), (
        "The retired Electron desktop packaging workflow must not be restored; "
        "ordinary v* tags must not trigger legacy macOS/Windows packaging."
    )

    release_workflow = _load_workflow(WORKFLOW_DIR / "desktop-release.yml")
    release_on = _workflow_on_block(release_workflow, "desktop-release.yml")
    assert release_on["push"]["tags"] == ["desktop-v*"]

    offenders: list[str] = []
    for workflow_path in _workflow_files():
        workflow_data = _load_workflow(workflow_path)
        on_block = _workflow_on_block(workflow_data, workflow_path.name)
        if "v*" not in _push_tag_patterns(on_block):
            continue

        jobs = workflow_data.get("jobs", {})
        assert isinstance(jobs, dict), f"{workflow_path} must define jobs as a mapping"
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            job_working_directory = _run_working_directory(job)
            for step in _job_steps(job):
                step_working_directory = str(
                    step.get("working-directory", job_working_directory)
                )
                if _runs_legacy_electron_packaging_from_desktop(
                    str(step.get("run", "")), step_working_directory
                ):
                    offenders.append(
                        f"{workflow_path.name}:{job_name}:"
                        f"{step.get('name', '<unnamed step>')}"
                    )

    assert not offenders, (
        "Ordinary v* tag workflows must not recreate retired Electron packaging "
        "from desktop/ via package:mac, package:win, package:all, or electron-builder: "
        + ", ".join(offenders)
    )

def test_desktop_macos_smoke_is_targeted_and_not_release_or_full_suite() -> None:
    workflow_data = _load_workflow(WORKFLOW_DIR / "desktop-macos-smoke.yml")
    on_block = _workflow_on_block(workflow_data, "desktop-macos-smoke.yml")

    assert "pull_request" not in on_block
    assert sorted(on_block) == ["push", "schedule", "workflow_dispatch"]
    assert on_block["push"]["branches"] == ["main"]
    push_paths = set(on_block["push"].get("paths", []))
    assert push_paths, "macOS smoke push trigger must stay narrowly path-filtered"
    required_push_paths = {
        ".github/workflows/desktop-macos-smoke.yml",
        "desktop-tauri/package.json",
        "desktop-tauri/package-lock.json",
        "desktop-tauri/src/**",
        "desktop-tauri/src-tauri/Cargo.toml",
        "desktop-tauri/src-tauri/Cargo.lock",
        "desktop-tauri/src-tauri/build.rs",
        "desktop-tauri/src-tauri/capabilities/**",
        "desktop-tauri/src-tauri/src/**",
        "desktop-tauri/src-tauri/python/**",
        "desktop-tauri/src-tauri/tauri.conf.json",
        "desktop-tauri/index.html",
        "desktop-tauri/vite.config.ts",
        "desktop-tauri/tsconfig.json",
        "desktop-tauri/scripts/test_desktop_no_relay_autostart_e2e.py",
    }
    assert required_push_paths <= push_paths
    assert len(on_block["schedule"]) == 1
    assert on_block["schedule"][0]["cron"] == "37 9 * * 1"
    assert workflow_data.get("concurrency", {}).get("cancel-in-progress") == "true"

    job = workflow_data["jobs"]["native-macos-no-relay-smoke"]
    assert job["runs-on"] == "macos-26"
    checkout_steps = [
        step
        for step in _job_steps(job)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1
    assert checkout_steps[0]["uses"] == "actions/checkout@v5"
    assert int(job["timeout-minutes"]) == 10
    runs = _step_runs(job)
    assert "npm run tauri build -- --debug --no-bundle" in runs
    assert "test_desktop_no_relay_autostart_e2e.py" in runs
    upload_logs = _workflow_step_by_name(job, "Upload desktop smoke logs on failure")
    assert upload_logs["if"] == "failure()"
    assert upload_logs["with"]["name"] == "desktop-macos-smoke-logs"
    assert upload_logs["with"]["retention-days"] == "7"
    forbidden = (
        "run_all_tests.sh",
        "run_desktop_parity_checks.py",
        "tauri build",
        "--bundles",
        "prepare_embedded_python_runtime.py",
    )
    for fragment in forbidden:
        if fragment == "tauri build":
            assert "npm run tauri build -- --debug --no-bundle" in runs
            continue
        assert fragment not in runs
