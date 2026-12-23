"""Contracts for the shipped, early cross-format installer refusal."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "desktop-tauri/src-tauri/installers"
MESSAGE = "TOKEN_PLACE_COMPETING_INSTALLER: token.place desktop. Uninstall the existing version first"


def load_guard():
    spec = importlib.util.spec_from_file_location("installer_refusal_guard", ROOT / "desktop-tauri/scripts/test_windows_installer_identity.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_nsis_ui_notifications_wait_for_maintenance_and_owned_uninstaller():
    spec = importlib.util.spec_from_file_location("coexistence_guard", ROOT / "desktop-tauri/scripts/windows_installer_ui.py")
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)

    def control(identifier, text, kind="Button", **extra):
        return {"id": identifier, "hwnd": identifier, "text": text, "class": kind, "visible": True, "enabled": True, **extra}

    sent = set()
    options = dict(uninstaller=False, fresh=False, directory_selected=False, owner_observed=False, selected_uninstall=False, sent=sent)
    next_button = control(1, "&Next >")
    welcome = [control(1201, "Welcome to token.place desktop Setup", "Static"), next_button]
    action = ui.nsis_ui_action(welcome, **options)
    assert action[0] == "welcome:Next >"
    sent.add(action[0])
    assert ui.nsis_ui_action(welcome, **options) is None
    maintenance = [control(1201, "nested control with colliding ID"), control(1037, "Already Installed", "Static"), next_button]
    assert ui.nsis_ui_action(maintenance, **options) is None
    radios = [control(10, "Reinstall", style=9, checked=1), control(11, "Uninstall", style=9, checked=0)]
    maintenance += radios
    action = ui.nsis_ui_action(maintenance, **options)
    assert action[0] == "select-uninstall" and action[1] is radios[1]
    sent.add(action[0])
    assert ui.nsis_ui_action(maintenance, **options) is None
    radios[0]["checked"], radios[1]["checked"] = 0, 1
    action = ui.nsis_ui_action(maintenance, **options)
    assert action[0] == "maintenance:Next >"
    sent.add(action[0])
    assert ui.nsis_ui_action(maintenance, **options) is None
    finish = [control(1201, "Completing Setup", "Static"), control(1, "&Finish")]
    assert ui.nsis_ui_action(finish, **options) is None
    options["selected_uninstall"] = True
    assert ui.nsis_ui_action(finish, **options) is None
    options["owner_observed"] = True
    action = ui.nsis_ui_action(finish, **options)
    assert action[0] == "Completing Setup:Finish"
    sent.add(action[0])
    assert ui.nsis_ui_action(finish, **options) is None
    options.update(fresh=True, owner_observed=False, selected_uninstall=False, sent=set())
    assert ui.nsis_ui_action(finish, **options) is None
    options["directory_selected"] = True
    assert ui.nsis_ui_action(finish, **options)[0] == "Completing Setup:Finish"
    finish[1]["enabled"] = False
    assert ui.nsis_ui_action(finish, **options) is None
    options.update(uninstaller=True, sent=set())
    uninstall = control(1, "&Uninstall")
    assert ui.nsis_ui_action([uninstall], **options)[0] == "uninstaller:Uninstall"
    options["sent"].add("uninstaller:Uninstall")
    assert ui.nsis_ui_action([uninstall], **options) is None
    assert ui.nsis_ui_action([control(1, "Close")], **options)[0] == "uninstaller:Close"


def test_nsis_directory_edit_confirms_delayed_same_control_readback():
    spec = importlib.util.spec_from_file_location("coexistence_directory_policy", ROOT / "desktop-tauri/scripts/windows_installer_ui.py")
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)
    old, new = r"C:\durable stale\app", r"C:\durable fresh\app"
    control = {"hwnd": 123, "id": 1019, "class": "Edit", "visible": True, "enabled": True, "text": old}
    attempted = set()
    options = dict(uninstaller=False, attempted=attempted, original=old, destination=new)
    assert ui.nsis_directory_edit_action(control, **options) == "write"

    # A timed-out WM_SETTEXT may still take effect. An unavailable read or
    # another control cannot acknowledge this driver's attempt.
    assert ui.nsis_directory_edit_action(dict(control, text=new), **options) is None
    attempted.add(control["hwnd"])
    assert ui.nsis_directory_edit_action(dict(control, text="<text unavailable: 1460>"), **options) is None
    assert ui.nsis_directory_edit_action(dict(control, text=new, hwnd=456), **options) is None
    assert ui.nsis_directory_edit_action(dict(control, text=new, id=999), **options) is None
    assert ui.nsis_directory_edit_action(dict(control, text=new, visible=False), **options) is None
    assert ui.nsis_directory_edit_action(dict(control, text=new), **dict(options, uninstaller=True)) is None
    assert ui.nsis_directory_edit_action(dict(control, text=new), **options) == "confirm"
    controls = [dict(control, text=new), {"hwnd": 456, "id": 1, "class": "Button", "text": "&Next >", "visible": True, "enabled": True}]
    ready = dict(uninstaller=False, fresh=True, owner_observed=False, selected_uninstall=False, sent=set())
    assert ui.nsis_ui_action(controls, directory_selected=False, **ready) is None
    assert ui.nsis_ui_action(controls, directory_selected=True, **ready)[1]["id"] == 1


def test_static_extraction_waits_for_real_nsis_uninstaller(monkeypatch, tmp_path):
    from scripts import validate_windows_desktop_release_artifacts as validator
    root = tmp_path / "extraction with spaces"
    root.mkdir()
    uninstaller = root / "uninstall.exe"
    uninstaller.touch()
    calls = []

    def run(command, **kwargs):
        assert root.is_dir()
        assert command == subprocess.list2cmdline([str(uninstaller.resolve()), '/S']) + f' _?={root.resolve()}'
        assert not kwargs.get('shell', False)
        assert kwargs['check'] is True
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, '')

    monkeypatch.setattr(validator.subprocess, 'run', run)
    validator._cleanup_nsis_install(root)
    assert len(calls) == 1
    # Caller owns the temporary tree and removes it only after synchronous exit.
    assert root.is_dir()

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(7, command, output='cleanup failed')

    monkeypatch.setattr(validator.subprocess, 'run', fail)
    with pytest.raises(validator.ValidationError, match='failed to clean NSIS install'):
        validator._cleanup_nsis_install(root)
    assert root.is_dir()


def test_custom_templates_preserve_pinned_upstream_outside_refusal_blocks():
    metadata = json.loads((TEMPLATES / "upstream.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "desktop-tauri/package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"]["node_modules/@tauri-apps/cli"]["version"] == metadata["tauriCliVersion"], "Rebase the custom installer templates when upgrading Tauri CLI"
    for name, digest in metadata["templates"].items():
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        # Reverse the reviewed patch in memory and verify the pinned upstream
        # digest. Every local template change must have a corresponding hunk.
        patch = (TEMPLATES / "template-changes.patch").read_text(encoding="utf-8")
        section = patch.split(f"+++ b/{name}\n", 1)[1].split("--- a/", 1)[0]
        lines = text.splitlines(keepends=True)
        original, cursor = [], 0
        for hunk in re.split(r"(?m)^@@ ", section)[1:]:
            header, body = hunk.split("\n", 1)
            match = re.match(r"-\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", header)
            start = int(match.group(1)) - (0 if match.group(2) == "0" else 1)
            original.extend(lines[cursor:start])
            cursor = start
            for line in body.splitlines(keepends=True):
                if line.startswith((" ", "+")):
                    assert lines[cursor] == line[1:], (name, cursor)
                    cursor += 1
                if line.startswith((" ", "-")):
                    original.append(line[1:])
        original.extend(lines[cursor:])
        text = "".join(original)
        assert hashlib.sha256(text.encode()).hexdigest() == digest, name
    config = json.loads((ROOT / "desktop-tauri/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert config["version"] == "0.1.25"  # Explicitly approved unreleased release train.
    assert config["bundle"]["windows"]["nsis"]["template"] == "installers/windows.nsi"
    assert config["bundle"]["windows"]["wix"]["template"] == "installers/windows.wxs"


@pytest.mark.parametrize("name", ["windows.nsi", "windows.wxs"])
@pytest.mark.parametrize("header_line", [0, 1])
def test_template_provenance_rejects_changed_headers(monkeypatch, name, header_line):
    read_text = Path.read_text

    def altered_header(path, *args, **kwargs):
        text = read_text(path, *args, **kwargs)
        if path == TEMPLATES / name:
            lines = text.splitlines(keepends=True)
            lines[header_line] = "unaudited header change\n"
            return "".join(lines)
        return text

    monkeypatch.setattr(Path, "read_text", altered_header)
    with pytest.raises(AssertionError):
        test_custom_templates_preserve_pinned_upstream_outside_refusal_blocks()


def test_nsis_checks_ownership_before_reinstall_and_copy():
    text = (TEMPLATES / "windows.nsi").read_text(encoding="utf-8")
    for section, end in (("Function .onInit", "FunctionEnd"), ("Function PageReinstall", "FunctionEnd"), ("Section Install", "SectionEnd")):
        body = text.split(section + "\n", 1)[1].split(end, 1)[0]
        assert ("Call TokenPlaceVerifyOwnership" if section == "Section Install" else "Call TokenPlacePreviewOwnership") in body
        if "SetOutPath" in body:
            assert body.index("Call TokenPlaceVerifyOwnership") < body.index("SetOutPath")
    assert "$WixMode" not in text
    assert "msiexec" not in text
    assert "TOKEN_PLACE_UNSAFE_LEGACY_UNINSTALL" in text
    reinstall = text.split("Function PageLeaveReinstall\n", 1)[1].split("FunctionEnd", 1)[0]
    assert "ExecWait" not in reinstall
    assert "CheckIfAppIsRunning" not in text
    assert "TOKEN_PLACE_INTERRUPTED_UPGRADE" in text
    assert "DeleteAppDataCheckbox" not in text
    assert 'RmDir /r "$APPDATA' not in text
    assert 'RmDir /r "$LOCALAPPDATA' not in text


def test_msi_verifies_final_target_before_major_upgrade():
    text = (TEMPLATES / "windows.wxs").read_text(encoding="utf-8")
    block = text.split("<!-- TOKEN_PLACE_GUARD_BEGIN -->", 1)[1].split("<!-- TOKEN_PLACE_GUARD_END -->", 1)[0]
    root = ET.fromstring("<Product>" + block + "</Product>")
    sequence = root.find("InstallExecuteSequence")
    assert sequence.find("Custom[@Action='TokenPlaceVerify']").attrib["Before"] == "InstallInitialize"
    assert sequence.find("Custom[@Action='TokenPlaceResolve']").attrib["Before"] == "CostInitialize"
    assert "PrevInstallDirNoName" not in text
    assert "PrevInstallDirWithName" not in text
    assert '<MajorUpgrade Schedule="afterInstallInitialize"' in text
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    assert "MsiGetTargetPathW" in source
    assert "MsiEnumRelatedProductsW" in source
    resolve = source.split('UINT __stdcall TokenPlaceResolve', 1)[1].split('UINT __stdcall TokenPlaceVerify', 1)[0]
    assert resolve.index('verify_requested_upgrade_target(requested, own.root)') < resolve.index('MsiSetPropertyW')
    assert "GetFinalPathNameByHandleW" in source
    assert "HKEY_USERS" not in source
    assert "RegLoad" not in source
    config = json.loads((ROOT / "desktop-tauri/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    expected = config["bundle"]["windows"]["wix"].get("upgradeCode") or str(uuid.uuid5(uuid.NAMESPACE_DNS, config["productName"] + ".exe.app.x64"))
    assert "{" + expected.strip("{}").upper() + "}" in source


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le"])
@pytest.mark.parametrize("marker", ["TOKEN_PLACE_COMPETING_INSTALLER", "TOKEN_PLACE_UNSAFE_MSI_PREDECESSOR", "TOKEN_PLACE_APP_RUNNING"])
def test_msi_silent_diagnostic_only_exposes_bounded_refusal_message(encoding, marker):
    guard = load_guard()
    message = MESSAGE.replace("TOKEN_PLACE_COMPETING_INSTALLER", marker)
    data = ("private irrelevant diagnostic\n" + message + "\n").encode(encoding)
    diagnostic = guard.msi_rejection_diagnostic(data)
    assert message in diagnostic
    assert "private" not in diagnostic
    assert guard.is_actionable_competing_installer_rejection(subprocess.CompletedProcess([], 1603, diagnostic)) == (marker == "TOKEN_PLACE_COMPETING_INSTALLER")
    assert not guard.is_actionable_competing_installer_rejection(subprocess.CompletedProcess([], 0, diagnostic))
    assert not guard.is_actionable_competing_installer_rejection(subprocess.CompletedProcess([], 1603, "remove token.place existing installation"))


@pytest.mark.parametrize("persistent_log", [False, True])
def test_msi_install_retains_native_failure_and_guidance(monkeypatch, tmp_path, persistent_log):
    guard = load_guard()
    def run(command, **kwargs):
        native_log = Path(command[command.index("/L*V") + 1])
        native_log.write_text(MESSAGE, encoding="utf-16")
        if kwargs["log_path"]:
            kwargs["log_path"].write_text("exit=1603\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 1603, "")
    monkeypatch.setattr(guard, "_run", run)
    log = tmp_path / "install.log" if persistent_log else None
    result = guard.install(guard.Installer(tmp_path / "candidate.msi", "msi", "0.1.25"), log, install_root=tmp_path)
    assert result.returncode == 1603
    assert MESSAGE in result.stdout
    if log:
        assert MESSAGE in log.read_text(encoding="utf-8")
        assert log.with_suffix(".msi.log").is_file()


@pytest.mark.parametrize("payload", [{"ownershipPreflight": True, "rows": []}, [], {}])
def test_msi_location_searches_require_verified_guard_or_actual_searches(monkeypatch, tmp_path, payload):
    guard = load_guard()
    monkeypatch.setattr(guard, "_run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, json.dumps(payload)))
    package = guard.Installer(tmp_path / "candidate.msi", "msi", "0.1.25")
    if payload == {"ownershipPreflight": True, "rows": []}:
        assert guard.msi_location_searches(package) == []
    else:
        with pytest.raises(guard.InstallerIdentityError, match="no supported INSTALLDIR registry searches"):
            guard.msi_location_searches(package)


@pytest.mark.parametrize("target_count", [0, 2])
def test_refusal_preservation_rejects_ambiguous_authority(tmp_path, target_count):
    guard = load_guard()
    targets = [tmp_path / str(index) / "app.exe" for index in range(target_count)]
    authority = guard.AuthoritySnapshot(guard.ShortcutInventory([], targets, []), [])
    with pytest.raises(guard.InstallerIdentityError, match="ambiguous installation"):
        guard.capture_rejection_preservation(authority, tmp_path / "config", tmp_path / "model")


@pytest.mark.parametrize("missing", ["installed", "settings", "models"])
def test_refusal_preservation_rejects_missing_root(tmp_path, missing):
    guard = load_guard()
    roots = {label: tmp_path / label for label in ("installed", "settings", "models")}
    for label, root in roots.items():
        if label != missing:
            root.mkdir()
    exe = roots["installed"] / "app.exe"
    authority = guard.AuthoritySnapshot(guard.ShortcutInventory([], [exe], []), [])
    with pytest.raises(guard.InstallerIdentityError, match=f"root is missing: {missing}"):
        guard.capture_rejection_preservation(authority, roots["settings"] / "config", roots["models"] / "model")


@pytest.mark.parametrize("changed", ["installed", "settings", "models", "added", "deleted", "directory"])
def test_refusal_preservation_detects_content_mutation_even_with_same_size_and_time(tmp_path, changed):
    guard = load_guard()
    roots = {label: tmp_path / label for label in ("installed", "settings", "models")}
    files = {}
    for label, root in roots.items():
        root.mkdir()
        files[label] = root / "preserve.bin"
        files[label].write_bytes(b"original")
    exe = files["installed"]
    (roots["settings"] / "empty-folder").mkdir()
    authority = guard.AuthoritySnapshot(guard.ShortcutInventory([guard.Shortcut(tmp_path / "app.lnk", exe)], [exe], []), [])
    before = guard.capture_rejection_preservation(authority, files["settings"], files["models"])
    assert before == guard.capture_rejection_preservation(authority, files["settings"], files["models"])
    if changed == "added":
        (roots["installed"] / "new.bin").touch()
    elif changed == "deleted":
        files["models"].unlink()
    elif changed == "directory":
        (roots["settings"] / "empty-folder").rmdir()
    else:
        path = files[changed]
        stat = path.stat()
        path.write_bytes(b"modified")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    after = guard.capture_rejection_preservation(authority, files["settings"], files["models"])
    assert before != after


def test_hosted_ci_checks_refusals_and_same_format_upgrades():
    text = (ROOT / ".github/workflows/desktop-operator-e2e.yml").read_text(encoding="utf-8")
    assert text.count("'desktop-tauri/src-tauri/installers/**'") == 2
    assert text.count("'tests/unit/test_windows_installer_refusal.py'") == 2
    assert "python -m pytest -q -p no:cacheprovider tests/unit/test_windows_installer_refusal.py" in text
    assert "@('upgrade-nsis-to-nsis', 'refuse-unsafe-msi-predecessor', 'cross-nsis-to-msi', 'cross-msi-to-nsis')" in text
    assert 'Upload current-package validation and preservation evidence\n        if: always()' in text



@pytest.mark.parametrize("outcome", ["preserved", "mutated", "success", "wrong-diagnostic"])
@pytest.mark.parametrize("unsafe_msi", [False, True])
def test_scenario_accepts_only_refusal_with_preserved_state(monkeypatch, tmp_path, outcome, unsafe_msi):
    guard = load_guard()
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(guard, "durable_install_parent", lambda: tmp_path.resolve())
    monkeypatch.setattr(guard, "_terminate_processes", lambda: None)
    monkeypatch.setattr(guard, "uninstall_best_effort", lambda *args: None)
    monkeypatch.setattr(guard, "verify_no_authority_remains", lambda: None)
    monkeypatch.setattr(guard, "reset_msi_remembered_locations", lambda *args: None)
    exe = tmp_path / "existing.exe"
    exe.touch()
    shortcut = guard.Shortcut(tmp_path / "existing.lnk", exe)
    authority = guard.AuthoritySnapshot(guard.ShortcutInventory([shortcut], [exe], []), [])
    monkeypatch.setattr(guard, "capture_authority_snapshot", lambda: authority)
    monkeypatch.setattr(guard, "verify_installed_authority", lambda *args, **kwargs: shortcut)
    snapshots = iter([{"owned": "original"}, {"owned": "changed" if outcome == "mutated" else "original"}])
    monkeypatch.setattr(guard, "capture_rejection_preservation", lambda *args: next(snapshots))
    diagnostic = MESSAGE.replace("TOKEN_PLACE_COMPETING_INSTALLER", "TOKEN_PLACE_UNSAFE_MSI_PREDECESSOR") if unsafe_msi else MESSAGE
    def install(installer, *args, **kwargs):
        code = 1603 if installer.path.name == "new.msi" and outcome != "success" else 0
        return subprocess.CompletedProcess([], code, "unrelated failure" if outcome == "wrong-diagnostic" else diagnostic)
    monkeypatch.setattr(guard, "install", install)
    scenario = guard.Scenario("refusal", guard.Installer(tmp_path / "new.msi", "msi", "0.1.25"), guard.Installer(tmp_path / "old.exe", "msi" if unsafe_msi else "nsis", "0.1.24"), "TOKEN_PLACE_UNSAFE_MSI_PREDECESSOR:" if unsafe_msi else None)
    artifacts = guard.ScenarioArtifactDir(tmp_path / "logs")
    if outcome == "preserved":
        guard.run_scenario(scenario, "abcdef123456", artifacts)
        before = json.loads(artifacts.path(scenario.name, "preservation-before").with_suffix(".json").read_text(encoding="utf-8"))
        after = json.loads(artifacts.path(scenario.name, "preservation-after").with_suffix(".json").read_text(encoding="utf-8"))
        assert before == after == {"owned": "original"}
    else:
        message = {"mutated": "changed installed files", "success": "must refuse", "wrong-diagnostic": "current installer failed"}[outcome]
        with pytest.raises(guard.InstallerIdentityError, match=message):
            guard.run_scenario(scenario, "abcdef123456", artifacts)


def test_process_refusal_precedes_mutation_and_never_uses_kill_macro():
    nsis = (TEMPLATES / "windows.nsi").read_text(encoding="utf-8")
    for section, prefix, mutation in (("Section Install", "", "SetOutPath"), ("Section Uninstall", "un.", "NSIS_HOOK_PREUNINSTALL")):
        body = nsis.split(section + "\n", 1)[1].split("SectionEnd", 1)[0]
        assert body.index(f"Call {prefix}TokenPlaceCheckProcesses") < body.index(mutation)
    assert "CheckIfAppIsRunning" not in nsis
    assert "KillProcess" not in nsis
    uninit = nsis.split("Function un.onInit\n", 1)[1].split("FunctionEnd", 1)[0]
    assert "InitPluginsDir" in uninit and "ownership.exe" in uninit
    wix = (TEMPLATES / "windows.wxs").read_text(encoding="utf-8")
    block = wix.split("<!-- TOKEN_PLACE_GUARD_BEGIN -->", 1)[1].split("<!-- TOKEN_PLACE_GUARD_END -->", 1)[0]
    root = ET.fromstring("<Product>" + block + "</Product>")
    assert root.find("Property[@Id='MSIRESTARTMANAGERCONTROL']").attrib["Value"] == "DisableShutdown"
    check = root.find("InstallExecuteSequence/Custom[@Action='TokenPlaceProcesses']")
    assert check.attrib["Before"] == "InstallValidate" and check.text == "1"
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    assert "PROCESS_TERMINATE" not in source and "TerminateProcess" not in source
    assert "PROCESS_QUERY_LIMITED_INFORMATION" in source


def test_msi_process_identity_comes_from_packaged_file_table():
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    assert "SELECT `FileName` FROM `File` WHERE `File` = 'Path'" in source
    assert 'property(session, L"TOKEN_PLACE_BINARY")' not in source
    assert 'property(session, L"MSIRESTARTMANAGERCONTROL") == L"DisableShutdown"' in source


def test_msi_predecessor_policy_uses_registered_exact_identity_before_removal():
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    assert "MsiOpenDatabaseW(" not in source and "MsiOpenProductW(" not in source
    assert "MsiGetProductInfoExW" in source and "MSIINSTALLCONTEXT_MACHINE" in source
    for field in ("PACKAGECODE", "PRODUCTSTATE", "TRANSFORMS"):
        assert f"INSTALLPROPERTY_{field}" in source
    assert "MsiEnumPatchesExW" in source and "MSIPATCHSTATE_ALL" in source
    assert "const std::vector<tp::PackageIdentity> audited_predecessors{};" in source
    assert 'database_property(session, database.value, L"ProductCode")' in source
    assert "MsiGetSummaryInformationW" in source
    verify = source.split("UINT __stdcall TokenPlaceVerify", 1)[1].split("UINT __stdcall TokenPlaceProcesses", 1)[0]
    install = verify.split("auto target = target_path(session)", 1)[1]
    assert install.index("tp::authorize") < install.index("verify_predecessor_protection") < install.index("return ERROR_SUCCESS")
    assert "tp::predecessor_message" in verify
    harness = (ROOT / "desktop-tauri/scripts/test_windows_installer_coexistence.py").read_text(encoding="utf-8")
    assert 'seeds = {"msi": packages["msi"], "nsis": previous["nsis"]}' in harness
    assert '"mixed-maintenance-msi"' in harness


@pytest.mark.parametrize("command,label", [
    ('"C:\\fixture path\\uninstall.exe" /S _?=C:\\fixture path', '"C:\\fixture path\\uninstall.exe" /S _?=C:\\fixture path'),
    ([r"C:\fixture path\uninstall.exe", "/S"], r"C:\fixture path\uninstall.exe"),
])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_command_diagnostics_preserve_string_and_argv_labels(monkeypatch, tmp_path, command, label, exit_code):
    guard = load_guard()
    calls = []
    def run(actual, **kwargs):
        calls.append((actual, kwargs))
        return subprocess.CompletedProcess(actual, exit_code, "fixture output")
    monkeypatch.setattr(guard.subprocess, "run", run)
    log = tmp_path / "command.log"
    if exit_code:
        with pytest.raises(guard.InstallerIdentityError) as error:
            guard._run(command, log_path=log)
        assert str(error.value) == f"command failed ({label}): exit=7\nfixture output"
    else:
        assert guard._run(command, log_path=log).returncode == 0
    assert log.read_text() == f"$ {label}\nexit={exit_code}\nfixture output"
    assert calls[0][0] == command
    assert calls[0][1]["check"] is False and "shell" not in calls[0][1]


def test_msi_predecessor_diagnostics_preserve_refusal_and_summary_outputs():
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    helper = source.split("void predecessor_check", 1)[1].split("std::wstring packaged_binary", 1)[0]
    assert "&integer_value, &time_value, package, &size" in helper
    assert "TOKEN_PLACE_MSI_PREDECESSOR_CHECK: [1] status=[2] expected=[3]" in helper
    assert "INSTALLMESSAGE_INFO" in helper and "tp::require(false)" in helper
    assert 'L"registered-patches-empty"' in helper and "ERROR_NO_MORE_ITEMS" in helper
    assert "tp::verify_predecessor(installed, current, audited_predecessors, machine, clean)" in helper


def test_full_uninstall_checks_ownership_before_mutation_in_both_formats():
    nsis = (TEMPLATES / "windows.nsi").read_text(encoding="utf-8")
    body = nsis.split("Section Uninstall\n", 1)[1].split("SectionEnd", 1)[0]
    first, second = [match.start() for match in re.finditer(r"Call un.TokenPlaceCheckOwnership", body)]
    assert first < body.index("NSIS_HOOK_PREUNINSTALL") < second < body.index('Delete "$INSTDIR')
    assert '--uninstall "$INSTDIR" "${PRODUCTNAME}" "${MANUFACTURER}" "${MAINBINARYNAME}.exe"' in nsis
    assert "TOKEN_PLACE_UNINSTALL_REFUSED" in nsis

    wix = (TEMPLATES / "windows.wxs").read_text(encoding="utf-8")
    block = wix.split("<!-- TOKEN_PLACE_GUARD_BEGIN -->", 1)[1].split("<!-- TOKEN_PLACE_GUARD_END -->", 1)[0]
    root = ET.fromstring("<Product>" + block + "</Product>")
    action = root.find("CustomAction[@Id='TokenPlaceVerify']")
    assert action.attrib["Execute"] == "immediate" and action.attrib["Return"] == "check"
    gate = root.find("InstallExecuteSequence/Custom[@Action='TokenPlaceVerify']")
    assert gate.attrib["Before"] == "InstallInitialize" and gate.text == "1"

    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    verify = source.split("UINT __stdcall TokenPlaceVerify", 1)[1].split("UINT __stdcall TokenPlaceProcesses", 1)[0]
    remove = verify.split('L"REMOVE"', 1)[1].split("auto target = target_path(session)", 1)[0]
    assert 'L"ALL"' in remove
    assert 'database_property(session, database.value, L"ProductCode")' in remove
    assert "tp::verify_uninstall_target(true" in remove and "tp::uninstall_message" in remove
    assert 'L"--uninstall"' in source and "tp::verify_uninstall_target(false" in source


def test_temporary_install_targets_are_refused_but_removal_is_still_allowed():
    nsis = (TEMPLATES / "windows.nsi").read_text(encoding="utf-8")
    source = (TEMPLATES / "ownership.cpp").read_text(encoding="utf-8")
    verify = source.split("UINT __stdcall TokenPlaceVerify", 1)[1].split("UINT __stdcall TokenPlaceProcesses", 1)[0]
    assert verify.index("verify_uninstall_target") < verify.index("in_temporary_storage") < verify.index("tp::authorize(")
    helper = source.split("int wmain", 1)[1]
    assert helper.index("verify_uninstall_target") < helper.index("in_temporary_storage") < helper.index("write_result")
    assert helper.index("in_temporary_storage") < helper.index("tp::authorize(")
    assert "if (tp::inventory(argv[2], argv[3], argv[4]).empty()) return 21;" in helper
    assert "return 20;" in helper
    init = nsis.split("Function .onInit", 1)[1].split("FunctionEnd", 1)[0]
    assert init.index('StrCpy $TokenPlaceDefaultTarget $INSTDIR') < init.index('Call RestorePreviousInstallLocation')
    assert init.index('Call TokenPlacePreviewOwnership') < init.index('StrCpy $TokenPlaceDefaultTarget ""')
    guard = nsis.split("Function TokenPlaceVerifyOwnership", 1)[1].split("FunctionEnd", 1)[0]
    assert "TOKEN_PLACE_TEMP_INSTALL_DIR:" in guard
    assert guard.index("StrCpy $INSTDIR $TokenPlaceDefaultTarget") < guard.index("Call TokenPlaceVerifyOwnership")


def test_native_windows_validation_uses_a_durable_disposable_parent(monkeypatch, tmp_path):
    from scripts import validate_windows_desktop_release_artifacts as validator

    temp = tmp_path / "Temp"
    local = tmp_path / "Local"
    monkeypatch.setattr(validator.tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert validator.durable_windows_install_parent() == local / "Programs" / "token-place-installer-tests"
    monkeypatch.setenv("LOCALAPPDATA", str(temp / "nested"))
    with pytest.raises(validator.ValidationError, match="under temporary storage"):
        validator.durable_windows_install_parent()


@pytest.mark.parametrize("local", ["", "relative-local-appdata"])
def test_durable_destination_requires_absolute_localappdata(monkeypatch, local):
    from scripts import validate_windows_desktop_release_artifacts as validator

    monkeypatch.setenv("LOCALAPPDATA", local)
    with pytest.raises(validator.ValidationError, match="LOCALAPPDATA must name an absolute"):
        validator.durable_windows_install_parent()


def test_durable_destination_rejects_windows_temp_even_when_temp_is_redirected(monkeypatch, tmp_path):
    from scripts import validate_windows_desktop_release_artifacts as validator

    windows = tmp_path / "Windows"
    local = windows / "Temp" / "redirected-local"
    redirected = tmp_path / "RedirectedTemp"
    monkeypatch.setenv("SystemRoot", str(windows))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("TEMP", str(redirected))
    monkeypatch.setenv("TMP", str(redirected))
    monkeypatch.setattr(validator.tempfile, "gettempdir", lambda: str(redirected))

    with pytest.raises(validator.ValidationError, match="under temporary storage"):
        validator.durable_windows_install_parent()
    assert not local.exists()


@pytest.mark.parametrize("cleanup_verified", [False, True])
def test_windows_exe_validation_materializes_under_durable_parent_and_cleans_up(monkeypatch, tmp_path, capsys, cleanup_verified):
    from scripts import validate_windows_desktop_release_artifacts as validator

    durable = tmp_path / "durable"
    durable.mkdir()
    installer = tmp_path / "token-place-0.1.25-x64-setup.exe"
    installer.touch()
    destinations, cleaned = [], []

    def materialize(artifact, destination, *, verify_cleanup):
        assert artifact == installer
        assert destination.parent.parent == durable
        destinations.append(destination)
        (destination / "uninstall.exe").touch()
        def cleanup():
            cleaned.append(destination)
            if cleanup_verified:
                verify_cleanup()
        return cleanup

    def validate_runtime(runtime, manifest):
        assert runtime == destinations[0] / "python-runtime"
        raise validator.ValidationError("fixture runtime failure")

    monkeypatch.setattr(validator.platform, "system", lambda: "Windows")
    monkeypatch.setattr(validator, "durable_windows_install_parent", lambda: durable)
    monkeypatch.setattr(validator, "_run_extract", materialize)
    monkeypatch.setattr(validator, "_find_runtime", lambda destination: destination / "python-runtime")
    monkeypatch.setattr(validator, "_validate_runtime_tree", validate_runtime)

    with pytest.raises(validator.ValidationError, match="fixture runtime failure"):
        validator.validate_artifact(installer, "0.1.25", "NSIS", {})
    assert cleaned == destinations
    assert len(destinations) == 1
    assert (destinations[0] / "uninstall.exe").is_file() is not cleanup_verified
    assert ("retained recovery directory" in capsys.readouterr().err) is not cleanup_verified


@pytest.mark.parametrize("previous", [None, ("other durable install", 1)])
@pytest.mark.parametrize("owner_remains,other_hint", [(False, False), (True, False), (False, True)])
def test_restore_nsis_hint_only_after_verified_cleanup(monkeypatch, tmp_path, previous, owner_remains, other_hint):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from scripts import validate_windows_desktop_release_artifacts as validator

    destination = tmp_path / "install with spaces"
    live = ("newer unowned hint", 1) if other_hint else (str(destination.resolve()), 1)
    writes = []

    def open_key(root, key, *args):
        assert root == "HKCU"
        if "Uninstall" in key and not owner_remains:
            raise FileNotFoundError
        return nullcontext(key)

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1,
        OpenKey=open_key, QueryValueEx=lambda *_: live,
        DeleteValue=lambda *args: writes.append(("deleted", args[-1])),
        SetValueEx=lambda *args: writes.append(("restored", args[-1])),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(validator.sys, "platform", "win32")

    assert validator.snapshot_nsis_location() == live
    validator.restore_nsis_location(destination, previous)
    expected = [("restored", previous[0])] if previous else [("deleted", "")]
    assert writes == ([] if owner_remains or other_hint else expected)


def test_absent_registry_hint_needs_no_restore(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from scripts import validate_windows_desktop_release_artifacts as validator

    def absent(*args):
        raise FileNotFoundError

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, OpenKey=absent,
    ))
    monkeypatch.setattr(validator.sys, "platform", "win32")
    assert validator.snapshot_nsis_location() is None
    assert validator.restore_nsis_location(tmp_path, None) is True


@pytest.mark.parametrize("cleanup_succeeds", [False, True])
def test_failed_nsis_materialization_cleans_partial_install(monkeypatch, tmp_path, cleanup_succeeds):
    from scripts import validate_windows_desktop_release_artifacts as validator

    events = []
    primary = validator.ValidationError("partial install")
    previous = object()

    def materialize(*args):
        events.append("install")
        raise primary

    def cleanup(root):
        assert root == tmp_path.resolve()
        events.append("uninstall")
        if not cleanup_succeeds:
            raise OSError("uninstall failed")
        return True

    monkeypatch.setattr(validator.platform, "system", lambda: "Windows")
    monkeypatch.setattr(validator, "snapshot_nsis_location", lambda: previous)
    monkeypatch.setattr(validator, "_run_native_materializer", materialize)
    monkeypatch.setattr(validator, "_cleanup_nsis_install", cleanup)

    def restore(root, saved):
        assert root == tmp_path.resolve() and saved is previous
        events.append("restore")

    monkeypatch.setattr(validator, "restore_nsis_location", restore)
    with pytest.raises(validator.ValidationError) as exc:
        validator._run_extract(tmp_path / "setup.exe", tmp_path)
    assert exc.value is primary
    assert events == (["install", "uninstall", "restore"] if cleanup_succeeds else ["install", "uninstall"])


@pytest.mark.parametrize("cleanup_verified", [False, True])
def test_successful_artifact_validation_requires_cleanup_confirmation(monkeypatch, tmp_path, cleanup_verified):
    from scripts import validate_windows_desktop_release_artifacts as validator

    installer = tmp_path / "token.place-0.1.25-setup.exe"
    installer.touch()
    monkeypatch.setattr(validator.platform, "system", lambda: "Windows")
    monkeypatch.setattr(validator, "durable_windows_install_parent", lambda: tmp_path)
    monkeypatch.setattr(validator, "_find_runtime", lambda dest: dest)
    monkeypatch.setattr(validator, "_validate_runtime_tree", lambda *_: None)
    monkeypatch.setattr(validator, "_validate_version_metadata", lambda *_: None)
    monkeypatch.setattr(validator, "snapshot_nsis_location", lambda: None)
    monkeypatch.setattr(validator, "_run_native_materializer", lambda _, __, dest: (dest / "uninstall.exe").touch())
    monkeypatch.setattr(validator, "_cleanup_nsis_install", lambda _: True)
    monkeypatch.setattr(validator, "restore_nsis_location", lambda *_: cleanup_verified)
    if cleanup_verified:
        validator.validate_artifact(installer, "0.1.25", "NSIS", {})
        assert list(tmp_path.iterdir()) == [installer]
    else:
        with pytest.raises(validator.ValidationError, match="installer cleanup unverified"):
            validator.validate_artifact(installer, "0.1.25", "NSIS", {})
        assert len(list(tmp_path.glob("token-place-NSIS-*/extract/uninstall.exe"))) == 1


@pytest.mark.parametrize("kind_is_supported", [False, True])
def test_recovery_does_not_erase_an_unverified_registry_hint(monkeypatch, tmp_path, kind_is_supported):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from scripts import validate_windows_desktop_release_artifacts as validator

    def key(_hive, name, *args):
        if "\\Uninstall\\" in name:
            raise FileNotFoundError
        return nullcontext(object())

    def no_write(*args):
        pytest.fail("recovery must not write an unverified registry value")

    value = (17, 1) if kind_is_supported else (str(tmp_path), 2)
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1,
        OpenKey=key, QueryValueEx=lambda *_: value, DeleteValue=no_write, SetValueEx=no_write,
    ))
    monkeypatch.setattr(validator.sys, "platform", "win32")
    assert validator.restore_nsis_location(tmp_path, None) is False


@pytest.mark.parametrize("has_primary", [False, True])
def test_owned_recovery_directory_delete_failure_preserves_primary(monkeypatch, tmp_path, capsys, has_primary):
    from scripts import validate_windows_desktop_release_artifacts as validator

    primary = RuntimeError("primary validation failure")
    removal = OSError("cannot delete verified test directory")
    roots = []

    def reject_removal(path):
        assert path == roots[0]
        raise removal

    monkeypatch.setattr(validator.shutil, "rmtree", reject_removal)
    with pytest.raises(RuntimeError if has_primary else OSError) as exc:
        with validator.nsis_recovery_directory("disposable-", tmp_path) as (root, verify):
            roots.append(root)
            verify()
            if has_primary:
                raise primary
    assert exc.value is (primary if has_primary else removal)
    assert roots[0].is_dir()
    assert ("removal also failed" in capsys.readouterr().err) is has_primary


def test_artifact_cleanup_failure_does_not_hide_validation_error(monkeypatch, tmp_path, capsys):
    from scripts import validate_windows_desktop_release_artifacts as validator

    installer = tmp_path / "token.place-0.1.25-setup.exe"
    installer.touch()
    primary = validator.ValidationError("runtime inspection failed")
    monkeypatch.setattr(validator.platform, "system", lambda: "Windows")
    monkeypatch.setattr(validator, "durable_windows_install_parent", lambda: tmp_path)
    monkeypatch.setattr(validator, "snapshot_nsis_location", lambda: None)
    monkeypatch.setattr(validator, "_run_native_materializer", lambda _, __, dest: (dest / "uninstall.exe").touch())

    def reject_runtime(_):
        raise primary

    def refused_uninstall(_):
        raise OSError("uninstall refused")

    monkeypatch.setattr(validator, "_find_runtime", reject_runtime)
    monkeypatch.setattr(validator, "_cleanup_nsis_install", refused_uninstall)
    with pytest.raises(validator.ValidationError) as exc:
        validator.validate_artifact(installer, "0.1.25", "NSIS", {})
    assert exc.value is primary
    assert "validation cleanup also failed" in capsys.readouterr().err
    assert len(list(tmp_path.glob("token-place-NSIS-*/extract/uninstall.exe"))) == 1


def test_gpu_restore_exception_fails_successful_workload_and_retains_installer(monkeypatch, tmp_path):
    from scripts import validate_windows_desktop_release_artifacts as validator

    module_path = ROOT / "desktop-tauri/scripts/windows_nvidia_gpu_smoke_test.py"
    spec = importlib.util.spec_from_file_location("gpu_cleanup_success_guard", module_path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    restoration = OSError("remembered hint write failed")
    monkeypatch.setattr(validator, "durable_windows_install_parent", lambda: tmp_path)
    monkeypatch.setattr(smoke, "validate_canonical_model", lambda p: p)
    calls = []

    def materialize(_, root):
        (root / "uninstall.exe").touch()
        return root / "token-place.exe"

    def reject_restore(*_):
        raise restoration

    monkeypatch.setattr(smoke, "materialize_nsis", materialize)
    monkeypatch.setattr(smoke.subprocess, "run", lambda command, **_: calls.append(command))
    monkeypatch.setattr(validator, "restore_nsis_location", reject_restore)
    with pytest.raises(OSError) as exc:
        smoke.run_installed_hardware_gate(tmp_path / "setup.exe", tmp_path / "model.gguf", "8k-fast")
    assert exc.value is restoration
    assert len(calls) == 2
    assert len(list(tmp_path.glob("token-place-rtx-installed-*/uninstall.exe"))) == 1


def test_live_unc_fixture_is_hosted_loopback_only_and_failure_is_not_a_skip():
    fixture = (ROOT / "desktop-tauri/scripts/test_windows_unc_temp.ps1").read_text()
    workflow = (ROOT / ".github/workflows/desktop-operator-e2e.yml").read_text()
    guard = fixture.index("$env:RUNNER_ENVIRONMENT -cne 'github-hosted'")
    assert guard < fixture.index("New-SmbShare") < fixture.index("New-SmbMapping")
    assert r"'\\127.0.0.1\' + $share" in fixture
    assert "-FullAccess $account -Temporary" in fixture
    assert "-RemotePath $unc -Persistent $false" in fixture
    assert 'Assert-Probe \'unc-temp-refuses-mapped-missing\'' in fixture
    assert 'Assert-Probe \'mapped-temp-refuses-unc-missing\'' in fixture
    assert fixture.index("Remove-SmbMapping") < fixture.index("Remove-SmbShare") < fixture.index("Remove-Item -LiteralPath $root")
    assert "if ($primary) { throw $primary }" in fixture
    assert "if ($issues.Count) { throw" in fixture
    statements = [line.strip() for line in fixture.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert statements[-3:] == [
        "if ($primary) { throw $primary }",
        "if ($issues.Count) { throw 'Disposable SMB fixture cleanup could not be verified.' }",
        "exit 0",
    ]
    assert statements.count("exit 0") == 1
    assert "continue-on-error" not in workflow.split("Test UNC TEMP ownership on a disposable loopback share", 1)[1].split("- name:", 1)[0]
