import json
import shutil
import subprocess
from zipfile import ZipFile
from unittest.mock import Mock

import pytest
import yaml

from scripts import ci_llama_wheel as cache

VERSION = "0.3.32"
WHEEL = f"llama_cpp_python-{VERSION}-py3-none-linux_x86_64.whl"
KEY = cache.PREFIX + "a" * 64


@pytest.fixture
def key_environment(monkeypatch):
    monkeypatch.setenv("ImageOS", "ubuntu26")
    monkeypatch.setenv("ImageVersion", "20261214.36")
    monkeypatch.setenv("CMAKE_ARGS", cache.CPU_FLAGS)
    for name in (
        "CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS",
        "CMAKE_TOOLCHAIN_FILE", "CMAKE_GENERATOR", "CMAKE_PREFIX_PATH", "SKBUILD_CMAKE_ARGS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cache.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(cache.sys, "platform", "linux")
    monkeypatch.setattr(cache.sys, "version_info", (3, 12, 16))
    monkeypatch.setattr(cache, "compiler", lambda n: (f"/usr/bin/{n}", "version 14"))
    monkeypatch.setattr(cache.os, "confstr", lambda _: "glibc 2.42")


@pytest.mark.usefixtures("key_environment")
def test_fingerprint_changes_with_image_and_build_recipe(monkeypatch, tmp_path):
    key = cache.cache_key()
    assert key.startswith(cache.PREFIX)
    assert key == cache.cache_key()
    monkeypatch.setenv("ImageVersion", "20261215.1")
    changed = cache.cache_key()
    assert changed and changed != key
    recipe = tmp_path / "recipe.txt"
    recipe.write_text(cache.BUILD_TOOLS.read_text() + "# update\n")
    monkeypatch.setattr(cache, "BUILD_TOOLS", recipe)
    assert cache.cache_key() not in ("", key, changed)


@pytest.mark.parametrize("change", ["missing-image", "native-flags", "next-version"])
@pytest.mark.usefixtures("key_environment")
def test_unsupported_coordinates_use_no_cache(monkeypatch, tmp_path, change):
    if change == "missing-image":
        monkeypatch.delenv("ImageVersion")
    elif change == "native-flags":
        monkeypatch.setenv("CFLAGS", "-march=native")
    else:
        req = tmp_path / "requirements.txt"
        req.write_text("llama_cpp_python==2.0.0\n")
        monkeypatch.setattr(cache, "REQUIREMENTS", req)
    assert cache.cache_key() == ""


def make_wheel(wheel, tag="py3-none-linux_x86_64"):
    with ZipFile(wheel, "w") as archive:
        directory = f"llama_cpp_python-{VERSION}.dist-info"
        archive.writestr(f"{directory}/METADATA", f"Name: llama_cpp_python\nVersion: {VERSION}\n")
        archive.writestr(f"{directory}/WHEEL", f"Root-Is-Purelib: false\nTag: {tag}\n")


def make_cache(folder, key=KEY):
    folder.mkdir()
    wheel = folder / WHEEL
    make_wheel(wheel)
    receipt = folder / cache.RECEIPT
    receipt.write_text(json.dumps({
        "key": key, "wheel": WHEEL, "sha256": cache.digest(wheel),
    }))
    return wheel, receipt


def test_accepts_only_exact_wheel_and_receipt(tmp_path):
    folder = tmp_path / "cache"
    wheel, _ = make_cache(folder)
    assert cache.cached_wheel(folder, KEY, VERSION) == wheel
    assert cache.cached_wheel(folder, KEY, "0.3.33") is None
    assert cache.cached_wheel(folder, "different-key", VERSION) is None
    assert cache.cached_wheel(tmp_path / "absent", KEY, VERSION) is None


@pytest.mark.parametrize("damage", [
    "malformed", "oversize", "recursive", "tampered", "symlink", "unexpected",
    "broken-zip", "incorrect-wheel-tag",
])
def test_damaged_cache_is_a_miss(tmp_path, damage):
    folder = tmp_path / "cache"
    wheel, receipt = make_cache(folder)
    if damage == "malformed":
        receipt.write_text("[")
    elif damage == "oversize":
        receipt.write_bytes(b" " * 4097)
    elif damage == "recursive":
        receipt.write_text("[" * 1750 + "]" * 1750)
    elif damage == "tampered":
        wheel.write_bytes(b"wrong bytes")
    elif damage in ("broken-zip", "incorrect-wheel-tag"):
        if damage == "broken-zip":
            wheel.write_bytes(b"not a wheel ZIP")
        else:
            make_wheel(wheel, tag="py3-none-linux_aarch64")
        data = json.loads(receipt.read_text())
        data["sha256"] = cache.digest(wheel)
        receipt.write_text(json.dumps(data))
    elif damage == "symlink":
        elsewhere = tmp_path / WHEEL
        shutil.move(wheel, elsewhere)
        try:
            wheel.symlink_to(elsewhere)
        except OSError:
            pytest.skip("host does not allow creating symlinks")
    else:
        (folder / "extra.whl").touch()
    assert cache.cached_wheel(folder, KEY, VERSION) is None


def test_disabled_cache_uses_original_source_install(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "cache_key", lambda: "")
    install = Mock()
    build = Mock()
    monkeypatch.setattr(cache, "pip", install)
    monkeypatch.setattr(cache, "build_wheel", build)
    cache.install("python", tmp_path / "old", tmp_path / "new", KEY, save=True)
    install.assert_called_once_with(
        "python", "install", "--no-cache-dir", "--no-binary=llama-cpp-python", "-r",
        str(cache.REQUIREMENTS),
    )
    build.assert_not_called()


@pytest.mark.parametrize("hit", [False, True])
@pytest.mark.parametrize("save", [False, True])
def test_install_reuses_verified_wheel_or_builds_it_once(monkeypatch, tmp_path, hit, save):
    restore, output = tmp_path / "restore", tmp_path / "output"
    if hit:
        supplied, _ = make_cache(restore)
    else:
        supplied = tmp_path / WHEEL
        make_wheel(supplied)
    build = Mock(return_value=supplied)
    install = Mock()
    monkeypatch.setattr(cache, "cache_key", lambda: KEY)
    monkeypatch.setattr(cache, "build_wheel", build)
    monkeypatch.setattr(cache, "pip", install)

    cache.install("python", restore, output, KEY, save=save, restored=hit)

    assert build.call_count == (0 if hit else 1)
    assert install.call_count == 1
    assert install.call_args.args[-1] == str(supplied)
    assert output.exists() == (save and not hit)
    if output.exists():
        assert cache.cached_wheel(output, KEY, VERSION) == output / WHEEL


def test_failed_install_cannot_seed_a_cache(monkeypatch, tmp_path):
    wheel = tmp_path / WHEEL
    wheel.touch()
    output = tmp_path / "output"
    monkeypatch.setattr(cache, "cache_key", lambda: KEY)
    monkeypatch.setattr(cache, "build_wheel", Mock(return_value=wheel))
    monkeypatch.setattr(cache, "pip", Mock(side_effect=subprocess.CalledProcessError(1, "pip")))
    with pytest.raises(subprocess.CalledProcessError):
        cache.install("python", tmp_path / "empty", output, KEY, save=True)
    assert not output.exists()


def test_workflows_use_same_exact_cache_and_only_main_saves():
    jobs = []
    for name, job in [("ci.yml", "test"), ("run-all-tests-pr.yml", "linux-run-all-tests")]:
        path = cache.ROOT / ".github" / "workflows" / name
        steps = yaml.safe_load(path.read_text())["jobs"][job]["steps"]
        restore, = (step for step in steps if step.get("uses") == "actions/cache/restore@v4")
        assert set(restore["with"]) == {"key", "path"}
        assert restore["id"] == "native_restore"
        install = next(s for s in steps if s.get("name") == "Install and validate isolated Python dependencies")
        assert install["env"]["WHEEL_CACHE_HIT"] == "${{ steps.native_restore.outputs.cache-hit }}"
        assert '--cache-hit "$WHEEL_CACHE_HIT"' in install["run"]
        jobs.append((steps, restore))
    (ci, ci_restore), (pr, pr_restore) = jobs
    assert ci_restore["with"] == pr_restore["with"]
    save, = (step for step in ci if step.get("uses") == "actions/cache/save@v4")
    assert ci_restore["with"] == save["with"]
    assert "github.event_name == 'push'" in save["if"]
    assert "github.ref == 'refs/heads/main'" in save["if"]
    assert "always()" not in save["if"]
    assert not any("actions/cache/save" in step.get("uses", "") for step in pr)
    real_job = next(step for step in ci if step.get("id") == "native_inference")
    full_tests = next(step for step in ci if step.get("name") == "Run tests")
    assert ci.index(real_job) < ci.index(full_tests) < ci.index(save)


def test_build_uses_pinned_source_and_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(cache.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if "wheel" in args:
            folder = cache.Path(args[args.index("--wheel-dir") + 1])
            (folder / WHEEL).write_bytes(b"locally built wheel")

    monkeypatch.setattr(cache, "run", fake_run)
    folder = tmp_path / "built"
    wheel = cache.build_wheel(folder, VERSION)
    assert wheel.read_bytes() == b"locally built wheel"
    assert calls[0][0][1:3] == ["-m", "venv"]
    assert calls[1][0][-1] == str(cache.BUILD_TOOLS)
    assert calls[2][0][-1] == "check"
    assert "--require-hashes" in calls[3][0]
    assert "--no-binary=:all:" in calls[3][0]
    assert str(cache.SOURCE) in calls[3][0]
    assert "--no-build-isolation" in calls[4][0]
    assert calls[4][0][-1].endswith(f"llama_cpp_python-{VERSION}.tar.gz")
    assert calls[4][1]["env"]["CC"] == "/usr/bin/gcc"
    assert calls[4][1]["env"]["CXX"] == "/usr/bin/g++"


def test_build_without_expected_wheel_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(cache.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    def build_empty_wheel(args, **_kwargs):
        if "wheel" in args:
            folder = cache.Path(args[args.index("--wheel-dir") + 1])
            (folder / WHEEL).touch()

    monkeypatch.setattr(cache, "run", build_empty_wheel)
    with pytest.raises(ValueError, match="expected one bounded Linux CPU wheel"):
        cache.build_wheel(tmp_path / "built", VERSION)


def test_compiler_identity(monkeypatch):
    monkeypatch.setattr(cache.shutil, "which", lambda _: "/does/not/exist/gcc")
    check = Mock(return_value="gcc 14.2")
    monkeypatch.setattr(cache.subprocess, "check_output", check)
    assert cache.compiler("gcc") == ("/does/not/exist/gcc", "gcc 14.2")
    check.assert_called_once_with(["/does/not/exist/gcc", "--version"], text=True, timeout=10)
    monkeypatch.setattr(cache.shutil, "which", lambda _: None)
    assert cache.compiler("gcc") is None


@pytest.mark.usefixtures("key_environment")
def test_missing_compiler_identity_disables_cache(monkeypatch):
    monkeypatch.setattr(cache, "compiler", lambda _: None)
    assert cache.cache_key() == ""
    monkeypatch.setattr(cache, "compiler", Mock(side_effect=OSError("compiler unavailable")))
    assert cache.cache_key() == ""


def test_key_entry_point(monkeypatch, capsys):
    monkeypatch.setattr(cache, "cache_key", lambda: KEY)
    monkeypatch.setattr(cache.sys, "argv", ["ci_llama_wheel.py", "key"])
    cache.main()
    assert capsys.readouterr().out == KEY + "\n"


def test_install_entry_point(monkeypatch):
    target = Mock()
    monkeypatch.setattr(cache, "install", target)
    monkeypatch.setattr(cache.sys, "argv", [
        "ci_llama_wheel.py", "install", "--python", "py", "--restore", "existing",
        "--output", "new", "--expected-key", KEY, "--save", "--cache-hit", "true",
    ])
    cache.main()
    target.assert_called_once_with(
        cache.Path("py"), cache.Path("existing"), cache.Path("new"), KEY, True, restored=True,
    )



def test_nonexact_service_restore_does_not_use_even_valid_receipt(monkeypatch, tmp_path):
    restore = tmp_path / "restore"
    wheel, _ = make_cache(restore)
    assert cache.cached_wheel(restore, KEY, VERSION) == wheel
    build = Mock(return_value=wheel)
    monkeypatch.setattr(cache, "cache_key", lambda: KEY)
    monkeypatch.setattr(cache, "build_wheel", build)
    monkeypatch.setattr(cache, "pip", Mock())
    cache.install("python", restore, tmp_path / "output", KEY, save=False, restored=False)
    build.assert_called_once()


def test_missing_or_oversize_wheel_metadata_is_rejected(tmp_path):
    wheel = tmp_path / WHEEL
    with ZipFile(wheel, "w"):
        pass
    assert cache.wheel_metadata_valid(wheel, VERSION) is False
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"llama_cpp_python-{VERSION}.dist-info/METADATA", "x" * 65537)
    assert cache.wheel_metadata_valid(wheel, VERSION) is False
