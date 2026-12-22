#!/bin/bash
# Shell script to run all tests for token.place

# Fail on errors, unset variables, and pipeline failures
set -euo pipefail

# Keep the unit collection intact: tests in that invocation may share fixtures
# or process state. The remaining suites retain their original serial order.
SUITE="${TOKENPLACE_TEST_SUITE:-all}"
case "$SUITE" in
    all|unit|remaining) ;;
    *) echo "Invalid TOKENPLACE_TEST_SUITE: $SUITE" >&2; exit 2 ;;
esac


# Enable coverage collection if TEST_COVERAGE=1
if [ "${TEST_COVERAGE:-0}" = "1" ]; then
    echo "Coverage mode enabled"
    COVERAGE_ARGS="--cov=. --cov-append"
    COVERAGE_MODE=true
else
    COVERAGE_ARGS=""
    COVERAGE_MODE=false
fi

echo "======================================================"
echo " token.place Test Runner"
echo "======================================================"

# Determine Python executable
if command -v python >/dev/null 2>&1; then
    PYTHON_CMD=python
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD=python3
else
    echo "Error: Python is not installed. Please install Python to run these tests."
    exit 1
fi

# Check if Node.js is installed
if ! command -v node &> /dev/null; then
    echo "Error: Node.js is not installed. Please install Node.js to run these tests."
    exit 1
fi

# Get Node.js version
node -v

# Ensure Playwright browsers are installed. We prefer to detect whether a
# Chromium download already exists before attempting to install to avoid
# repeated downloads on subsequent runs. If no browser binaries are available,
# try installing with system dependencies first and fall back to a browser-only
# install when that fails (as happens in GitHub Actions where apt is
# unavailable).
ensure_playwright_browsers() {
    if ! "$PYTHON_CMD" -m playwright --version >/dev/null 2>&1; then
        return
    fi

    local cache_dir
    local chromium_binary
    local chromium_patterns

    if [ -n "${PLAYWRIGHT_BROWSERS_PATH:-}" ]; then
        cache_dir="$PLAYWRIGHT_BROWSERS_PATH"
    elif [ "$(uname -s)" = "Darwin" ]; then
        cache_dir="$HOME/Library/Caches/ms-playwright"
    else
        cache_dir="$HOME/.cache/ms-playwright"
    fi
    chromium_patterns=(
        # Linux cache layouts used by current and older Playwright releases.
        "*/chrome-linux/headless_shell"
        "*/chrome-headless-shell-linux64/chrome-headless-shell"
        "*/chrome-linux/chrome"
        "*/chrome-linux64/chrome"
        # macOS cache layouts used by GitHub Actions' macos-latest runner.
        # Include both Intel (chrome-mac) and Apple Silicon
        # (chrome-mac-arm64) bundle directories; macos-latest can resolve to
        # arm64 runners where Playwright stores Chromium under the suffixed
        # directory.
        "*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"
        "*/chrome-mac*/headless_shell"
        "*/chrome-headless-shell-mac*/chrome-headless-shell"
    )

    detect_chromium_binary() {
        local pattern
        local found_binary

        if [ ! -d "$cache_dir" ]; then
            return
        fi

        for pattern in "${chromium_patterns[@]}"; do
            # Use portable find options only: macOS/BSD find does not support
            # GNU find's -maxdepth, and this script is exercised directly on
            # macos-latest in PR checks. The Playwright cache is small enough
            # that an unrestricted cache-dir search is cheap and avoids falsely
            # missing preinstalled Chromium on macOS.
            found_binary=$(find "$cache_dir" -path "$pattern" -type f 2>/dev/null | head -n 1 || true)
            if [ -n "$found_binary" ]; then
                echo "$found_binary"
                return
            fi
        done
    }

    chromium_binary="$(detect_chromium_binary || true)"

    if [ -z "$chromium_binary" ]; then
        echo "Installing Playwright Chromium browser binaries..."

        # CI workflow already installs Playwright browser and system deps in a dedicated step.
        if [ "${CI:-}" = "true" ]; then
            if ! "$PYTHON_CMD" -m playwright install chromium; then
                echo "Warning: playwright browser installation failed"
            fi
        elif ! "$PYTHON_CMD" -m playwright install --with-deps chromium; then
            echo "Warning: playwright install --with-deps failed; retrying without system deps"
            if ! "$PYTHON_CMD" -m playwright install chromium; then
                echo "Warning: playwright browser installation failed"
            fi
        fi

        chromium_binary="$(detect_chromium_binary || true)"

        if [ -z "$chromium_binary" ]; then
            echo "Warning: Playwright Chromium browser binaries are still missing after installation attempts"
        fi
    fi
}

ensure_playwright_browsers

# Default to the CI guardrail model path when present so the explicit
# landing-page desktop-bridge API v1 check can run in verification contexts
# without requiring an extra export command.
if [ -z "${TOKENPLACE_REAL_E2E_MODEL_PATH:-}" ] && [ -f ".ci-models/stories15M-q4_0.gguf" ]; then
    TOKENPLACE_REAL_E2E_MODEL_PATH="$PWD/.ci-models/stories15M-q4_0.gguf"
fi
if [ -n "${TOKENPLACE_REAL_E2E_MODEL_PATH:-}" ]; then
    export TOKENPLACE_REAL_E2E_MODEL_PATH
fi

llama_cpp_runtime_available() {
    # Ignore the checkout's tracked shim and caller-supplied module paths.
    # Import and initialize the installed backend, not merely its module spec.
    "$PYTHON_CMD" -I - <<'PY'
from llama_cpp import llama_cpp

llama_cpp.llama_backend_init()
PY
}

# Array to track test failures
FAILED_TESTS=()

# Function to run tests
run_test() {
    TEST_NAME=$1
    COMMAND=$2
    DESCRIPTION=$3

    echo ""
    echo "======================================================"
    echo " Running $TEST_NAME"
    echo "======================================================"
    echo "$DESCRIPTION"
    echo ""

    if eval $COMMAND; then
        echo -e "\e[32m✅ $TEST_NAME passed\e[0m"
    else
        echo -e "\e[31m❌ $TEST_NAME failed\e[0m"
        FAILED_TESTS+=("$TEST_NAME")
    fi
}

# 1. Run main Python tests
if [ "$SUITE" != remaining ]; then
    run_test "Python Unit Tests" "$PYTHON_CMD -m pytest tests/unit/ -v $COVERAGE_ARGS" "Testing individual components in isolation"
fi

if [ "$SUITE" != unit ]; then

    # 2. Run integration tests if they exist
    if [ -d "tests/integration/" ]; then
        run_test "Python Integration Tests" "$PYTHON_CMD -m pytest tests/integration/ -v $COVERAGE_ARGS" "Testing interactions between components"
    fi

    # 3. Run API tests
    run_test "API Tests" "$PYTHON_CMD -m pytest tests/test_api.py -v $COVERAGE_ARGS" "Testing API functionality and compatibility"

    # 3a. Run relay API v1 lifecycle tests (registration, queueing, polling,
    # progress, cancellation, control, and eviction contracts).
    run_test "Relay API v1 Lifecycle Tests" "$PYTHON_CMD -m pytest tests/test_relay.py -v $COVERAGE_ARGS" "Testing the relay's API v1 registration/queue/lifecycle contract"

    # 3b. Run security audits (Bandit)
    run_test "Security Audit (Bandit)" "$PYTHON_CMD -m pytest tests/test_security_bandit.py -v $COVERAGE_ARGS" "Scanning the codebase for medium/high Bandit findings"

    # 4. Run crypto compatibility tests - simple
    run_test "Crypto Compatibility Tests (Simple)" "$PYTHON_CMD tests/test_crypto_compatibility_simple.py $COVERAGE_ARGS" "Testing cross-language compatibility for encryption (simple tests)"

    # 5. Run crypto compatibility tests - local
    run_test "Crypto Compatibility Tests (Local)" "$PYTHON_CMD tests/test_crypto_compatibility_local.py $COVERAGE_ARGS" "Testing cross-language compatibility for encryption (local tests)"

    # 6. Run crypto compatibility tests - Playwright
    run_test "Crypto Compatibility Tests (Playwright)" "$PYTHON_CMD -m pytest tests/test_crypto_compatibility_playwright.py -v $COVERAGE_ARGS" "Testing cross-language compatibility in browsers with Playwright"

    # 7. Run JavaScript tests
    run_test "JavaScript Tests" "npm run test:js" "Testing JavaScript functionality"

    # 7b. Test Raspberry Pi cgroup setup script
    run_test "Cgroup Setup Script Tests" "bash tests/test_cgroup.sh" "Validating prepare-pi-cgroups.sh logic"

    # 8. Run E2E tests
    if [ "${RUN_E2E:-0}" = "1" ]; then
        run_test "End-to-End Tests" "$PYTHON_CMD -m pytest tests/test_e2e_*.py -v $COVERAGE_ARGS" "Testing complete workflows"
    else
        echo "Skipping End-to-End Tests (set RUN_E2E=1 to enable)"
    fi

    # 8a. Always-on relay landing-page Markdown regression
    run_test \
        "Relay Landing Page Markdown Rendering" \
        "$PYTHON_CMD -m pytest -q tests/e2e/test_ui.py::test_markdown_rendering_stream_updates -x $COVERAGE_ARGS" \
        "Verifying user and assistant fenced Markdown renders as safe code blocks"

    # 8b. Relay landing-page real desktop-bridge API v1 guardrail (requires local GGUF model path)
    if [ -n "${TOKENPLACE_REAL_E2E_MODEL_PATH:-}" ] && [ -f "${TOKENPLACE_REAL_E2E_MODEL_PATH}" ] && llama_cpp_runtime_available; then
        # Use a tiny real GGUF model here so CI still validates true inference plumbing
        # end-to-end instead of passing with a mock/stub-only desktop bridge path.
        real_guardrail="tests/e2e/test_ui.py::test_landing_chat_real_inference_with_desktop_bridge_api_v1"
        required_pytest_plugin=""
        if [ "${TOKENPLACE_REQUIRE_REAL_E2E:-0}" = 1 ]; then
            required_pytest_plugin="-p scripts.ci_require_one_pytest_pass"
        fi
        run_test \
            "Relay Landing Page Real Desktop-Bridge API v1 Guardrail" \
            "RUN_RELAY_REGISTRATION_TESTS=1 $PYTHON_CMD -m pytest $required_pytest_plugin $real_guardrail -v $COVERAGE_ARGS" \
            "Verifying browser -> relay/API v1 -> desktop bridge runtime with non-streaming guardrails"
    elif [ "${TOKENPLACE_REQUIRE_REAL_E2E:-0}" = 1 ]; then
        if [ -z "${TOKENPLACE_REAL_E2E_MODEL_PATH:-}" ] || [ ! -f "$TOKENPLACE_REAL_E2E_MODEL_PATH" ]; then
            echo "Required real desktop-bridge GGUF model is missing" >&2
        else
            echo "Required real desktop-bridge native runtime is not importable" >&2
        fi
        exit 1
    elif [ -n "${TOKENPLACE_REAL_E2E_MODEL_PATH:-}" ] && [ -f "${TOKENPLACE_REAL_E2E_MODEL_PATH}" ]; then
        echo "Skipping Relay Landing Page Real Desktop-Bridge API v1 Guardrail (real llama_cpp runtime is not importable in this environment)"
    else
        echo "Skipping Relay Landing Page Real Desktop-Bridge API v1 Guardrail (set TOKENPLACE_REAL_E2E_MODEL_PATH to a local GGUF file to enable)"
    fi

    # 9. Run failure recovery tests
    if [ "${RUN_E2E:-0}" = "1" ]; then
        run_test "Failure Recovery Tests" "$PYTHON_CMD -m pytest tests/test_failure_recovery.py -v $COVERAGE_ARGS" "Testing system resilience against errors"
    else
        echo "Skipping Failure Recovery Tests (set RUN_E2E=1 to enable)"
    fi

    # 9b. Run stress tests
    if [ "${RUN_STRESS_TESTS:-0}" = "1" ]; then
        run_test "Stress Tests" "$PYTHON_CMD -m pytest tests/test_stress_streaming.py -v $COVERAGE_ARGS" "Testing system performance under sustained load"
        run_test "Performance Benchmarks" "$PYTHON_CMD -m pytest tests/test_performance_benchmarks.py -v $COVERAGE_ARGS" "Benchmarking encryption and decryption performance"
    else
        echo "Skipping Stress Tests (set RUN_STRESS_TESTS=1 to enable)"
    fi

    # 10. Run DSPACE integration tests
    if [ -d "integration_tests/" ]; then
        echo ""
        echo "======================================================"
        echo " Running DSPACE Integration Tests"
        echo "======================================================"
        echo "Testing token.place as a drop-in replacement for OpenAI in DSPACE"
        echo ""

        cd integration_tests
        ./run_integration_test.sh
        DSPACE_STATUS=$?
        cd ..

        if [ $DSPACE_STATUS -ne 0 ]; then
            echo -e "\e[31m❌ DSPACE Integration Tests failed with exit code: $DSPACE_STATUS\e[0m"
            FAILED_TESTS+=("DSPACE Integration Tests")
        else
            echo -e "\e[32m✅ DSPACE Integration Tests passed\e[0m"
        fi
    fi

fi

# Generate coverage report if enabled
if [ "$COVERAGE_MODE" = true ] && [ "$SUITE" = all ]; then
    coverage xml
fi

# Summary
echo ""
echo "======================================================"
echo " Test Summary"
echo "======================================================"

if [ ${#FAILED_TESTS[@]} -eq 0 ]; then
    echo -e "\e[32mAll tests passed! 🎉\e[0m"
    exit 0
else
    echo -e "\e[31mThe following tests failed:\e[0m"
    for test in "${FAILED_TESTS[@]}"; do
        echo -e "\e[31m  - $test\e[0m"
    done
    echo ""
    echo -e "\e[31m${#FAILED_TESTS[@]} test(s) failed\e[0m"
    exit 1
fi
