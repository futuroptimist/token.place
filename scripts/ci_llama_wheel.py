#!/usr/bin/env python3
"""Reuse only a trusted, compatible Linux CPU wheel in the CI test jobs."""

import argparse
from email.parser import Parser
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
BUILD_TOOLS = ROOT / "config" / "requirements_ci_llama_build.txt"
SOURCE = ROOT / "config" / "requirements_ci_llama_source.txt"
CPU_FLAGS = "-DGGML_NATIVE=OFF"
RECEIPT = "receipt.json"
PREFIX = "tokenplace-linux-llama-v1-"


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def pin(path):
    matches = re.findall(
        r"^llama[-_]cpp[-_]python==(\d+\.\d+\.\d+)(?=\s|$)",
        path.read_text(encoding="utf-8"), flags=re.MULTILINE,
    )
    return matches[0] if len(matches) == 1 else None


def compiler(name):
    path = shutil.which(name)
    if path:
        text = subprocess.check_output([path, "--version"], text=True, timeout=10)
        return str(Path(path).resolve()), text


def cache_key():
    """A missing or unsupported build coordinate disables cache use."""
    image = (os.environ.get("ImageOS"), os.environ.get("ImageVersion"))
    if (
        sys.platform != "linux"
        or platform.machine() != "x86_64"
        or sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 12)
        or not all(image)
        or not sysconfig.get_config_var("SOABI")
        or not pin(REQUIREMENTS)
        or pin(REQUIREMENTS) != pin(SOURCE)
        or os.environ.get("CMAKE_ARGS") != CPU_FLAGS
        or any(os.environ.get(flag) for flag in (
            "CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "CMAKE_TOOLCHAIN_FILE",
            "CMAKE_GENERATOR", "CMAKE_PREFIX_PATH", "SKBUILD_CMAKE_ARGS",
        ))
    ):
        return ""

    try:
        compilers = [compiler(name) for name in ("gcc", "g++")]
        libc = os.confstr("CS_GNU_LIBC_VERSION")
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if not all(compilers) or not libc:
        return ""

    fields = {
        "image": image,
        "machine": platform.machine(),
        "python": platform.python_version(),
        "abi": sysconfig.get_config_var("SOABI"),
        "libc": libc,
        "compilers": compilers,
        "cpu_flags": CPU_FLAGS,
        "recipe": digest(Path(__file__)),
        "requirements": digest(REQUIREMENTS),
        "build_tools": digest(BUILD_TOOLS),
        "source": digest(SOURCE),
    }
    raw = json.dumps(fields, sort_keys=True).encode()
    return PREFIX + hashlib.sha256(raw).hexdigest()


def wheel_name(name, version):
    return name == f"llama_cpp_python-{version}-py3-none-linux_x86_64.whl"


def regular(path, max_bytes):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and 0 < info.st_size <= max_bytes


def wheel_metadata_valid(path, version):
    """Check bounded wheel metadata without extracting or executing it."""
    directory = f"llama_cpp_python-{version}.dist-info"
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.namelist()
            headers = []
            for leaf in ("METADATA", "WHEEL"):
                name = f"{directory}/{leaf}"
                if entries.count(name) != 1:
                    return False
                info = archive.getinfo(name)
                if not 0 < info.file_size <= 64 * 1024:
                    return False
                headers.append(Parser().parsestr(archive.read(info).decode("utf-8")))
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
        return False
    metadata, wheel = headers
    return (
        re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower() == "llama-cpp-python"
        and metadata.get("Version") == version
        and wheel.get("Root-Is-Purelib", "").lower() == "false"
        and wheel.get_all("Tag") == ["py3-none-linux_x86_64"]
    )


def cached_wheel(folder, key, version):
    """Accept only one regular wheel with its exact identity and bounded receipt."""
    try:
        receipt = folder / RECEIPT
        if folder.is_symlink() or not regular(receipt, 4096):
            return None
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("key") != key:
            return None
        name = data.get("wheel")
        if not wheel_name(name, version) or {p.name for p in folder.iterdir()} != {name, RECEIPT}:
            return None
        wheel = folder / name
        if (
            not regular(wheel, 100 * 1024 * 1024)
            or digest(wheel) != data.get("sha256")
            or not wheel_metadata_valid(wheel, version)
        ):
            return None
        return wheel
    except (OSError, RecursionError, ValueError):
        return None


def run(args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def pip(python, *args, **kwargs):
    run([str(python), "-m", "pip", *args], **kwargs)


def build_wheel(folder, version):
    """Build from the pinned PyPI source with pinned, isolated build tools."""
    with tempfile.TemporaryDirectory(prefix="tokenplace-llama-build-") as scratch:
        work = Path(scratch)
        run([sys.executable, "-m", "venv", str(work / "builder")])
        builder = work / "builder" / "bin" / "python"
        pip(builder, "install", "--no-cache-dir", "--only-binary=:all:", "--no-deps",
            "-r", str(BUILD_TOOLS))
        pip(builder, "check")
        env = dict(os.environ, CC=shutil.which("gcc"), CXX=shutil.which("g++"))
        env["PATH"] = str(builder.parent) + os.pathsep + env["PATH"]
        pip(builder, "download", "--no-cache-dir", "--require-hashes", "--no-binary=:all:",
            "--no-deps", "--no-build-isolation", "-r", str(SOURCE), "-d", scratch, env=env)
        source = work / f"llama_cpp_python-{version}.tar.gz"
        pip(builder, "wheel", "--no-cache-dir", "--no-deps", "--no-build-isolation",
            "--wheel-dir", scratch, str(source), env=env)
        name = f"llama_cpp_python-{version}-py3-none-linux_x86_64.whl"
        wheel = work / name
        if not regular(wheel, 100 * 1024 * 1024):
            raise ValueError("expected one bounded Linux CPU wheel from the pinned source")
        folder.mkdir()
        return Path(shutil.copyfile(wheel, folder / name))


def install(python, restore, output, expected_key, save, restored=False):
    """Build on a miss; never pass an unverified cache file to pip."""
    default = ("install", "--no-cache-dir", "--no-binary=llama-cpp-python", "-r", str(REQUIREMENTS))
    key = cache_key()
    if not key or key != expected_key:
        print("Native wheel cache disabled (unsupported or changed build coordinates)", flush=True)
        pip(python, *default)
        return

    version = pin(REQUIREMENTS)
    wheel = cached_wheel(restore, key, version) if restored else None
    with tempfile.TemporaryDirectory(prefix="tokenplace-llama-wheel-") as scratch:
        built = wheel is None
        if built:
            print("Native wheel cache miss; building from source", flush=True)
            wheel = build_wheel(Path(scratch) / "output", version)
        else:
            print("Native wheel cache hit (exact image, ABI and recipe)", flush=True)
        # One resolver call keeps the normal app dependency compatibility check.
        pip(python, *default, str(wheel))
        if save and built:
            output.mkdir()
            shutil.copyfile(wheel, output / wheel.name)
            receipt = {"key": key, "wheel": wheel.name, "sha256": digest(wheel)}
            (output / RECEIPT).write_text(json.dumps(receipt) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("key")
    setup = modes.add_parser("install")
    setup.add_argument("--python", type=Path, required=True)
    setup.add_argument("--restore", type=Path, required=True)
    setup.add_argument("--output", type=Path, required=True)
    setup.add_argument("--expected-key", required=True)
    setup.add_argument("--save", action="store_true")
    setup.add_argument("--cache-hit", choices=("", "false", "true"), default="")
    args = parser.parse_args()
    if args.mode == "key":
        print(cache_key())
    else:
        install(
            args.python, args.restore, args.output, args.expected_key, args.save,
            restored=args.cache_hit == "true",
        )


if __name__ == "__main__":
    main()
