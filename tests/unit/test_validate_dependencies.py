import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import scripts.validate_dependencies as vd

# Helper to set up fake project structure
def _setup(tmp_path):
    project_root = tmp_path / "proj"
    project_root.mkdir()
    req = project_root / "requirements.txt"
    req.write_text("flask==3.0.0\n")
    fake_script = project_root / "scripts" / "validate_dependencies.py"
    fake_script.parent.mkdir()
    fake_script.write_text("")
    return project_root, fake_script


def test_run_command_success():
    success, out, err = vd.run_command("echo hello")
    assert success and "hello" in out and err == ""


def test_run_command_failure():
    success, out, err = vd.run_command("sh -c 'exit 1'")
    assert not success


def test_run_command_exception(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError('fail')
    monkeypatch.setattr(vd.subprocess, 'run', boom)
    success, _, err = vd.run_command('echo')
    assert not success and err


def test_run_command_split_error():
    success, _, err = vd.run_command("echo '")
    assert not success and err


def test_validate_dependencies_success(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    outputs = [
        (True, "", ""),
        (True, "Successfully installed pip", ""),
        (True, "", ""),
        (True, "Name: pytest\nVersion: 8.2.0\n", ""),
        (True, "Name: pytest-playwright\nVersion: 0.5\n", ""),
        (True, "Name: playwright\nVersion: 1.0\n", ""),
    ]
    def fake_run_command(cmd, cwd=None):
        return outputs.pop(0)
    monkeypatch.setattr(vd, "run_command", fake_run_command)
    assert vd.validate_dependencies() is True


def test_validate_dependencies_missing_file(tmp_path, monkeypatch):
    project_root = tmp_path / "proj"
    project_root.mkdir()
    fake_script = project_root / "scripts" / "validate_dependencies.py"
    fake_script.parent.mkdir()
    fake_script.write_text("")
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    with patch.object(vd, "run_command") as mock_run:
        result = vd.validate_dependencies()
        mock_run.assert_not_called()
    assert result is False


def test_validate_dependencies_venv_fail(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    def fake_run_command(cmd, cwd=None):
        return False, "", "err"
    monkeypatch.setattr(vd, "run_command", fake_run_command)
    assert vd.validate_dependencies() is False


def test_validate_dependencies_pip_upgrade_fail(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    outputs = [
        (True, "", ""),
        (False, "", "pip error"),
    ]
    def fake_run_command(cmd, cwd=None):
        return outputs.pop(0)
    monkeypatch.setattr(vd, "run_command", fake_run_command)
    assert vd.validate_dependencies() is False


def test_validate_dependencies_install_fail_conflict(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    outputs = [
        (True, "", ""),
        (True, "", ""),
        (False, "", "ResolutionImpossible"),
    ]
    def fake_run_command(cmd, cwd=None):
        return outputs.pop(0)
    monkeypatch.setattr(vd, "run_command", fake_run_command)
    assert vd.validate_dependencies() is False


def test_validate_dependencies_old_pytest(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    outputs = [
        (True, "", ""),
        (True, "", ""),
        (True, "", ""),
        (True, "Name: pytest\nVersion: 7.0.0\n", ""),
    ]
    def fake_run_command(cmd, cwd=None):
        return outputs.pop(0)
    monkeypatch.setattr(vd, "run_command", fake_run_command)
    assert vd.validate_dependencies() is False


def test_validate_dependencies_windows_paths(tmp_path, monkeypatch):
    project_root, fake_script = _setup(tmp_path)
    monkeypatch.setattr(vd, "__file__", str(fake_script))
    monkeypatch.setattr(vd, 'os', type('osmod', (), {'name': 'nt'}))
    outputs = [
        (True, '', ''),
        (True, 'Successfully installed pip', ''),
        (True, '', ''),
        (True, 'Name: pytest\nVersion: 8.2.0\n', ''),
        (True, '', ''),
        (True, '', ''),
    ]
    def fake_run_command(cmd, cwd=None):
        return outputs.pop(0)
    monkeypatch.setattr(vd, 'run_command', fake_run_command)
    assert vd.validate_dependencies() is True


def test_main_success(monkeypatch):
    monkeypatch.setattr(vd, "validate_dependencies", lambda: True)
    exits = []
    monkeypatch.setattr(sys, "exit", lambda c: exits.append(c))
    vd.main([])
    assert exits == [0]


def test_main_failure(monkeypatch):
    monkeypatch.setattr(vd, "validate_dependencies", lambda: False)
    exits = []
    monkeypatch.setattr(sys, "exit", lambda c: exits.append(c))
    vd.main([])
    assert exits == [1]


def test_main_called_via_exec(monkeypatch):
    code = "\n" * 133 + "main()"
    called = []
    monkeypatch.setattr(vd, "main", lambda: called.append(True))
    compiled = compile(code, vd.__file__, "exec")
    exec(compiled, {"main": vd.main})
    assert called == [True]


def test_installed_validates_exact_interpreter_without_reinstall(monkeypatch):
    monkeypatch.setattr(vd.sys, "prefix", "/isolated env")
    monkeypatch.setattr(vd.sys, "base_prefix", "/base")
    monkeypatch.setattr(vd.sys, "executable", "/isolated env/bin/python")
    with patch.object(vd, "run_command", side_effect=[
        (True, "No broken requirements found.", ""),
        (True, "Version: 8.1.0", ""),
        (True, "Version: 0.7.1", ""),
        (True, "Version: 1.40.0", ""),
    ]) as run:
        assert vd.validate_installed_dependencies() is True
    assert [args[0] for args, _ in run.call_args_list] == [
        ["/isolated env/bin/python", "-m", "pip", *command]
        for command in (
            ["check"], ["show", "pytest"], ["show", "pytest-playwright"], ["show", "playwright"]
        )
    ]


def test_installed_rejects_base_python(monkeypatch):
    monkeypatch.setattr(vd.sys, "prefix", vd.sys.base_prefix)
    with patch.object(vd, "run_command") as run:
        assert vd.validate_installed_dependencies() is False
    run.assert_not_called()


def test_installed_rejects_broken_dependencies(monkeypatch):
    monkeypatch.setattr(vd.sys, "prefix", "/isolated")
    monkeypatch.setattr(vd.sys, "base_prefix", "/base")
    with patch.object(vd, "run_command", return_value=(False, "dependency is missing", "")) as run:
        assert vd.validate_installed_dependencies() is False
    run.assert_called_once_with([vd.sys.executable, "-m", "pip", "check"])


def test_main_installed_uses_no_standalone_install(monkeypatch):
    exits = []
    monkeypatch.setattr(vd.sys, "exit", exits.append)
    with patch.object(vd, "validate_installed_dependencies", return_value=True) as installed:
        with patch.object(vd, "validate_dependencies") as standalone:
            vd.main(["--installed"])
    installed.assert_called_once()
    standalone.assert_not_called()
    assert exits == [0]


@pytest.mark.parametrize("output", [
    (False, "", "pytest missing"),
    (True, "Name: pytest", ""),
    (True, "Version: unknown", ""),
])
def test_critical_versions_reject_missing_or_invalid_pytest(monkeypatch, output):
    monkeypatch.setattr(vd, "run_command", lambda *_: output)
    assert vd.validate_critical_versions(["python", "-m", "pip"]) is False
