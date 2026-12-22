#!/usr/bin/env python3
"""
Dependency validation script to prevent version conflicts.

This script checks that all dependencies in requirements.txt can be installed
together without conflicts, and validates specific compatibility requirements.
"""

import argparse
import re
import subprocess
import sys
import tempfile
import os
import shlex
from pathlib import Path


def run_command(cmd, cwd=None):
    """Run a command and return success status and output.

    Any ``shlex.split`` failures are caught and surfaced as errors instead of
    raising exceptions.
    """
    try:
        cmd_list = shlex.split(cmd) if isinstance(cmd, str) else cmd
        result = subprocess.run(
            cmd_list,
            shell=False,
            capture_output=True,
            text=True,
            cwd=cwd,
            check=False,
        )
        return result.returncode == 0, result.stdout, result.stderr
    except Exception as e:
        return False, "", str(e)

def validate_dependencies():
    """Validate that all dependencies can be installed together."""
    print("🔍 Validating dependency compatibility...")

    # Get the project root directory
    project_root = Path(__file__).parent.parent
    requirements_file = project_root / "requirements.txt"

    if not requirements_file.exists():
        print("❌ requirements.txt not found!")
        return False

    # Create a temporary virtual environment
    with tempfile.TemporaryDirectory() as temp_dir:
        venv_path = Path(temp_dir) / "test_env"

        print("📦 Creating temporary virtual environment...")
        success, _, stderr = run_command(f"python -m venv {venv_path}")
        if not success:
            print(f"❌ Failed to create virtual environment: {stderr}")
            return False

        # Determine python and pip paths based on OS
        if os.name == 'nt':  # Windows
            python_path = venv_path / "Scripts" / "python.exe"
            pip_cmd = f'"{python_path}" -m pip'
        else:  # Unix/Linux/macOS
            python_path = venv_path / "bin" / "python"
            pip_cmd = f'"{python_path}" -m pip'

        print("⬆️ Upgrading pip...")
        success, stdout, stderr = run_command(f'{pip_cmd} install --upgrade pip')
        # Note: pip upgrade often shows warnings but still succeeds
        if not success and "Successfully installed pip" not in stdout:
            print(f"❌ Failed to upgrade pip: {stderr}")
            print(f"STDOUT: {stdout}")
            return False

        print("📋 Installing dependencies from requirements.txt...")
        success, stdout, stderr = run_command(f'{pip_cmd} install -r "{requirements_file}"')

        if not success:
            print("❌ Dependency installation failed!")
            print("STDOUT:", stdout[-1000:] if len(stdout) > 1000 else stdout)  # Last 1000 chars
            print("STDERR:", stderr[-1000:] if len(stderr) > 1000 else stderr)  # Last 1000 chars
            if "ResolutionImpossible" in stderr or "conflicting dependencies" in stderr:
                print("\n🔧 Dependency conflict detected!")
                print("This usually means version constraints are incompatible.")
                print("Check the comments in requirements.txt for compatibility notes.")
            return False

        print("✅ All dependencies installed successfully!")

        return validate_critical_versions(shlex.split(pip_cmd))


def validate_critical_versions(pip_cmd):
    """Check tooling compatibility using the selected interpreter."""
    print("🧪 Validating critical dependency versions...")
    for package in ("pytest", "pytest-playwright", "playwright"):
        success, stdout, stderr = run_command([*pip_cmd, "show", package])
        version = next(
            (line.partition(":")[2].strip() for line in stdout.splitlines()
             if line.startswith("Version:")),
            "",
        )
        if not success or not version:
            if package == "pytest":
                print(f"❌ Could not read pytest version: {stderr}")
                return False
            # These versions were informational in the standalone check.
            continue
        print(f"  📌 {package}: {version}")
        if package == "pytest":
            match = re.match(r"^(\d+)\.(\d+)", version)
            if not match or tuple(map(int, match.groups())) < (8, 1):
                print(
                    f"❌ pytest version {version} is incompatible! "
                    "pytest-benchmark 5.1.0+ requires pytest>=8.1"
                )
                return False

    print("✅ All dependency versions look good!")
    return True


def validate_installed_dependencies():
    """Validate the isolated environment populated by the CI install step."""
    if sys.prefix == sys.base_prefix:
        print("❌ --installed requires an isolated Python virtual environment")
        return False
    pip_cmd = [sys.executable, "-m", "pip"]
    success, stdout, stderr = run_command([*pip_cmd, "check"])
    if not success:
        print("❌ Installed dependency check failed!")
        print(stdout, stderr)
        return False
    return validate_critical_versions(pip_cmd)


def main(argv=None):
    """Validate a standalone installation or the isolated CI environment."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--installed", action="store_true",
        help="check the current isolated virtualenv without reinstalling dependencies",
    )
    args = parser.parse_args(argv)
    print("=" * 60)
    print(" Dependency Compatibility Validator")
    print("=" * 60)

    success = (validate_installed_dependencies() if args.installed
               else validate_dependencies())

    if success:
        print("\n🎉 All dependencies are compatible!")
        print("💡 Tip: Run this script before updating dependencies to catch conflicts early.")
        sys.exit(0)
    else:
        print("\n💥 Dependency validation failed!")
        print("🔧 Please fix the dependency conflicts before proceeding.")
        sys.exit(1)

if __name__ == "__main__":
    main()
