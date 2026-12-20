#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# Code quality check runner with progress indicators
# Supports parallel execution, coverage checking, and fail-fast mode
#
# IMPORTANT: Run via 'make check', not directly. The Makefile exports required
# variables (PYTHON, APPINFRA_DEV_PKG_NAME, APPINFRA_DEV_CQ_STRICT, APPINFRA_DEV_PROJECT_ROOT).
# Direct execution uses fallback defaults that may not match your project configuration.

set -euo pipefail
shopt -s nullglob

# === PARAMETER PARSING ===

PARALLEL=true
NPROC=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 8)
# The pytest runs' worker options: --sequential and --raw run them in-process (-n 0); otherwise
# they come from APPINFRA_PYTEST_CHECK_WORKERS and APPINFRA_PYTEST_COVERAGE_WORKERS (below)
PYTEST_PARALLEL=""
PYTEST_PARALLEL_COVERAGE=""
COVERAGE_TARGET=""
FAIL_FAST=false
RAW=false
SUMMARY=false
SKIP_TESTS=false

while [[ $# -gt 0 ]]; do
    case $1 in
        --sequential) PARALLEL=false; PYTEST_PARALLEL="-n 0"; PYTEST_PARALLEL_COVERAGE="-n 0"; shift ;;
        --coverage-target) COVERAGE_TARGET="$2"; shift 2 ;;
        --fail-fast) FAIL_FAST=true; shift ;;
        --raw)
            RAW=true
            PARALLEL=false
            PYTEST_PARALLEL="-n 0"
            PYTEST_PARALLEL_COVERAGE="-n 0"
            FAIL_FAST=true
            shift
            ;;
        --raw-parallel)
            RAW=true
            PARALLEL=false
            FAIL_FAST=true
            # Keep PYTEST_PARALLEL at default for parallel pytest
            shift
            ;;
        --summary) SUMMARY=true; shift ;;
        --skip-tests) SKIP_TESTS=true; shift ;;
        *)
            echo "Unknown option: $1"
            echo "Usage: $0 [--sequential] [--coverage-target <percentage>] [--fail-fast] [--raw] [--raw-parallel] [--summary] [--skip-tests]"
            exit 1
            ;;
    esac
done

# === CONFIGURATION ===

# shellcheck source=./_ui.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_ui.sh"
# shellcheck source=./_settings.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_settings.sh"
appinfra_trim_settings

# Exit code for "warnings but ok" from cq tool (violations in non-strict mode)
EXIT_CODE_WARNING=42

PYTHON="${PYTHON:-$(command -v python3)}"
PKG_NAME="$(appinfra_setting APPINFRA_DEV_PKG_NAME appinfra package)" || exit 2
CQ_STRICT="$(appinfra_bool APPINFRA_DEV_CQ_STRICT false)" || exit 2
CHECK_EXAMPLES="$(appinfra_bool APPINFRA_DEV_CHECK_EXAMPLES false)" || exit 2
CQ_SPDX="$(appinfra_bool APPINFRA_DEV_CQ_SPDX false)" || exit 2
INLINE_FAILURES="$(appinfra_bool APPINFRA_DEV_CHECK_INLINE_FAILURES false)" || exit 2
# Config file and key run_examples.py reads the pg endpoint from; Makefile.dev
# derives them from Makefile.pg.
EXAMPLES_PG_CONFIG="${_APPINFRA_DEV_EXAMPLES_PG_CONFIG:-}"
EXAMPLES_PG_KEY="${_APPINFRA_DEV_EXAMPLES_PG_KEY:-pgserver}"
COVERAGE_MARKERS="${APPINFRA_PYTEST_COVERAGE_MARKERS:-unit}"

# Coverage threshold precedence: CLI arg > env var > default (80)
# Set to 0 to disable coverage checking entirely
DEFAULT_COVERAGE_TARGET="$(appinfra_setting APPINFRA_PYTEST_COVERAGE_THRESHOLD 80 percent)" || exit 2
COVERAGE_TARGET="${COVERAGE_TARGET:-$DEFAULT_COVERAGE_TARGET}"
COVERAGE_TARGET="$(appinfra_setting COVERAGE_TARGET "" percent)" || exit 2

# Docstring coverage threshold (0 to disable)
DOCSTRING_THRESHOLD="$(appinfra_setting APPINFRA_DEV_DOCSTRING_THRESHOLD 80 percent)" || exit 2
# Decorators dead private code counts as registering what they decorate
CQ_KEEP_DECORATORS="$(appinfra_setting APPINFRA_DEV_CQ_DEAD_KEEP_DECORATORS "" decorators)" || exit 2
# Extra ruff rules reported over the package as warnings, never failing: a comma-separated list
# of rule codes (empty or false = off). Rules that should fail the build belong in the project's
# ruff config.
CQ_LINT_SELECT="$(appinfra_setting APPINFRA_DEV_CQ_LINT_SELECT C90,SIM,RET,PIE,PERF,FURB,C4 rules)" || exit 2
# Suites collected from their tests/<suite>/ directory alone
BOUND_SUITES="$(appinfra_setting APPINFRA_PYTEST_BOUND_SUITES "" suites)" || exit 2

# Workers for each standalone suite and for the coverage run. The default shares: standalone
# suites take a quarter of the CPUs so several suites in the parallel group don't oversubscribe
# cores; coverage takes half because it absorbs one or more standalone suites (see
# FOLDED_MARKERS below), stays alive longer, and benefits from more workers as the others drop
# out. --dist=worksteal (xdist >= 3.2): idle workers pull tests from busy peers, smoothing the
# tail when one shard's tests are slower than others'.
CHECK_WORKERS="$(appinfra_setting APPINFRA_PYTEST_CHECK_WORKERS 0.25 share)" || exit 2
COVERAGE_WORKERS="$(appinfra_setting APPINFRA_PYTEST_COVERAGE_WORKERS 0.5 share)" || exit 2

PYTEST_PARALLEL="${PYTEST_PARALLEL:--n $(appinfra_worker_count "$CHECK_WORKERS" "$NPROC") --dist=worksteal}"
PYTEST_PARALLEL_COVERAGE="${PYTEST_PARALLEL_COVERAGE:--n $(appinfra_worker_count "$COVERAGE_WORKERS" "$NPROC") --dist=worksteal}"

# Coverage's marker expression can subsume standalone test suites. When
# check.sh runs both a standalone suite and coverage over the same marker
# set, both execute the same work with only a fraction of the effective
# parallelism. Parse the marker expression so we can drop the redundant
# standalone lines.
#
# Recognizes:
#   ""            → coverage runs all tests → fold every standalone suite
#   "<name>"      → fold that suite if it's in the standalone set
#   "<a> or <b>…" → fold each named suite in the standalone set
# Anything else (`and`, `not`, parens, unknown names) → no folding.
# Performance is never folded — perf runs isolated for accurate timing.
#
# Only fold when coverage will actually run. When COVERAGE_TARGET is 0
# (coverage disabled per-project), folding a suite would drop it without
# anywhere to fold it INTO — the standalone line vanishes and no tests
# from that marker execute at all.
FOLDED_MARKERS=""
_STANDALONE_MARKERS="unit integration e2e security"
if awk "BEGIN {exit !($COVERAGE_TARGET > 0)}" 2>/dev/null; then
    if [ -z "$COVERAGE_MARKERS" ]; then
        FOLDED_MARKERS="$_STANDALONE_MARKERS"
    elif [[ "$COVERAGE_MARKERS" =~ ^[a-z0-9_]+([[:space:]]+or[[:space:]]+[a-z0-9_]+)*$ ]]; then
        for _m in $(echo "$COVERAGE_MARKERS" | sed -E 's/[[:space:]]+or[[:space:]]+/ /g'); do
            case " $_STANDALONE_MARKERS " in
                *" $_m "*) FOLDED_MARKERS="${FOLDED_MARKERS:+$FOLDED_MARKERS }$_m" ;;
            esac
        done
    fi
fi

# Coverage subcheck's display label: fold-prefixed. E.g. FOLDED_MARKERS
# = "unit integration" → "Unit & Integration & Coverage"; empty → just
# "Coverage".
_cov_prefix=""
for _m in unit integration e2e security; do
    case " $FOLDED_MARKERS " in
        *" $_m "*)
            case "$_m" in
                unit) _label="Unit" ;;
                integration) _label="Integration" ;;
                e2e) _label="E2E" ;;
                security) _label="Security" ;;
            esac
            _cov_prefix="${_cov_prefix}${_label} & "
            ;;
    esac
done
COVERAGE_LABEL="${_cov_prefix}Coverage tests"
MYPY_FLAGS="${APPINFRA_DEV_MYPY_FLAGS:-}"
# Extra arguments for every test run, after check.sh's own (with_pytest_args); not for the
# configuration probe below, which runs without the project's conftest.py, where such an option
# may be defined
PYTEST_ARGS="$(appinfra_pytest_args APPINFRA_PYTEST_ARGS)" || exit 2

# with_pytest_args CMD: prints CMD, with PYTEST_ARGS appended when CMD runs pytest. They join the
# command only when it runs, not in the TEST_SUBCHECKS records, which split on |: a pytest
# argument may hold one, as a parametrized test's id can.
with_pytest_args() {
    if [[ "$1" == *" -m pytest "* ]] && [ -n "$PYTEST_ARGS" ]; then
        printf '%s %s' "$1" "$PYTEST_ARGS"
    else
        printf '%s' "$1"
    fi
}
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${APPINFRA_DEV_PROJECT_ROOT:-$(dirname "$SCRIPT_DIR")}"

MAIN_PID=$$
DISPLAY_LOCK="/tmp/infra-check-display-lock-${MAIN_PID}"
STATUS_DIR="/tmp/infra-check-status-${MAIN_PID}"
mkdir -p "$STATUS_DIR"
# Full output of failed checks and of checks with slow tests, copied out of STATUS_DIR (removed
# on exit) so a failure or hang that does not reproduce on rerun can still be read. Each run, a
# concurrent one included, replaces the previous run's logs; concurrent runs in one tree also
# share .mypy_cache.
KEPT_LOG_DIR="${PROJECT_ROOT}/.build/check"
# Rows added below the checklist (add_display_row). The count lives in a file because every
# check draws from its own background process and needs the current count to find its line.
DISPLAY_ROWS="${STATUS_DIR}/display-rows"

# A test still running after this many seconds is reported by check_pytest/pytest_hang.py: its
# node id and the stacks of its process go to the check's log, and the check gets a row below
# the checklist. The test is neither stopped nor failed, so on a slow machine this only adds
# rows. 0 disables it.
HANG_DUMP_SECONDS="${APPINFRA_PYTEST_HANG_DUMP_SECONDS:-120}"
if ! [[ "$HANG_DUMP_SECONDS" =~ ^[0-9]+$ ]]; then
    echo "Error: Invalid APPINFRA_PYTEST_HANG_DUMP_SECONDS: $HANG_DUMP_SECONDS" >&2
    exit 1
fi
export APPINFRA_PYTEST_HANG_DUMP_SECONDS="$HANG_DUMP_SECONDS"
# Prefix and flags for the pytest commands: check_pytest/pytest_hang.py (above),
# check_pytest/pytest_exit_warnings.py, which makes warnings raised at interpreter exit print
# (see check_warnings), and check_pytest/pytest_gc_freeze.py, which keeps the collected tests
# out of the garbage collector's reach, except in the performance run (_pytest_cmd_for asks
# appinfra_check_pytest_plugins in _settings.sh per suite). The plugins are files of their own
# next to this script, not part of the appinfra package: -p imports a plugin before pytest-cov
# starts, and importing anything under appinfra that early would leave the package's
# module-level lines unmeasured. Their directory holds only the plugins, so nothing else becomes
# importable in the tests.
PYTEST_PLUGIN_PATH="PYTHONPATH=$(printf '%q' "${SCRIPT_DIR}/check_pytest${PYTHONPATH:+:${PYTHONPATH}}") "
PYTEST_PLUGINS="$(appinfra_check_pytest_plugins)"

# How a warning in a passing check ends, whichever check printed it (tests, examples, a tool's
# own "warning:" line): strict when the project's pytest filterwarnings has a bare "error" (every
# warning an error), so the check fails; warn otherwise, so the check passes with a warning.
#
# warnings_mode LOG prints it, for a check that passed with warnings in LOG; no other check needs
# it. A pytest check finds it in its own log: pytest_exit_warnings prints "=== exit warnings:
# <mode> ===" in every run. Any other check asks pytest then, in a run that only reads the
# configuration, and keeps the answer in STATUS_DIR for the checks after it, so a run without
# warnings starts no pytest run for it. Prints nothing when pytest cannot read the configuration.
warnings_mode() {
    local cache="${STATUS_DIR}/warnings-mode" mode
    mode=$(_mode_line < "$1")
    if [ -z "$mode" ] && [ -f "$cache" ]; then
        mode=$(cat "$cache")
    fi
    if [ -z "$mode" ]; then
        mode=$({ cd "$PROJECT_ROOT" && eval "COVERAGE_FILE=${STATUS_DIR}/probe.coverage ${PYTEST_PLUGIN_PATH}${PYTHON} -m pytest -p pytest_exit_warnings --collect-only -q --noconftest --ignore-glob='*'" 2>&1 || true; } \
            | _mode_line)
        # Written whole, then moved: checks finishing together each see the answer or none
        if [ -n "$mode" ]; then
            { echo "$mode" > "${cache}.${BASHPID}" && mv "${cache}.${BASHPID}" "$cache"; } 2>/dev/null || true
        fi
    fi
    echo "$mode"
}

# The mode in pytest_exit_warnings' line on stdin, the last one if several
_mode_line() {
    sed -nE 's/^=== exit warnings: (strict|warn) ===$/\1/p' | tail -1
}

# The failure for warnings whose mode could not be read
_MODE_UNREAD="pytest could not read the project's configuration (run: ${PYTHON} -m pytest --collect-only)"

# Size of the terminal on stdout, the one the display is drawn on. stty reports the terminal on
# its stdin, so it gets stdout, saved as fd 3: inside < <(...) stdout is a pipe. The width is for
# fit_slow_row, the height for update_line, which cannot reach a row scrolled off the screen.
# Both empty without a terminal (CI), where rows are not cut and every row is redrawn.
DISPLAY_COLS=""
DISPLAY_HEIGHT=""
if [ -t 1 ]; then
    { read -r DISPLAY_HEIGHT DISPLAY_COLS < <(stty size <&3 2>/dev/null) || true; } 3>&1
    # a pseudo-terminal with no size set
    [ "$DISPLAY_COLS" != 0 ] || DISPLAY_COLS=""
    [ "$DISPLAY_HEIGHT" != 0 ] || DISPLAY_HEIGHT=""
fi

# Coverage tracer: sys.monitoring (PEP 669) via COVERAGE_CORE=sysmon, roughly 2x faster than
# the default C tracer on Python-heavy suites, where it can measure the run; coverage_core.py
# decides from the Python version and the project's coverage settings. Run through eval, as
# every command here is: PYTHON may hold a ~ path. If it fails, the default tracer measures.
COVERAGE_CORE_ENV="$(eval "${PYTHON} $(printf '%q' "${SCRIPT_DIR}/coverage_core.py")" 2>/dev/null)" ||
    COVERAGE_CORE_ENV=""
[ -z "$COVERAGE_CORE_ENV" ] || COVERAGE_CORE_ENV+=" "

MAX_INLINE_LINES=30

# Check definitions: "Name|Make Target|Command|Fix Target", listed from a file's outside in
# (license header, layout, lint, types, docstrings), then the slow ones: code quality, tests
declare -a CHECKS=()

# SPDX header check only if opted in (APPINFRA_DEV_CQ_SPDX=true).
# Off by default so closed-source repos that reuse this framework don't
# fail on files without SPDX-License-Identifier headers.
if [ "$CQ_SPDX" = "true" ]; then
    CHECKS+=("SPDX header check|cq.spdx|${PYTHON} -m appinfra.cli.cli -l error cq spdx|")
fi

CHECKS+=(
    "Formatting check|fmt.check|${PYTHON} -m ruff format --check .|fmt"
    "Linting|lint|lint_check|lint.fix"
    "Type checking|type|${PYTHON} -m mypy ${PKG_NAME}/ --exclude 'examples/' --cache-dir .mypy_cache/pkg ${MYPY_FLAGS}|"
)

# Add examples type check only if directory exists (top-level or inside package)
EXAMPLES_DIR=""
if [ -d "examples" ]; then
    EXAMPLES_DIR="examples"
elif [ -d "${PKG_NAME}/examples" ]; then
    EXAMPLES_DIR="${PKG_NAME}/examples"
fi
if [ -n "$EXAMPLES_DIR" ]; then
    CHECKS+=("Type checking (examples)|type|${PYTHON} -m mypy ${EXAMPLES_DIR}/ --disable-error-code=no-untyped-def --disable-error-code=import-untyped --ignore-missing-imports --cache-dir .mypy_cache/examples ${MYPY_FLAGS}|")
fi

# Build exclude flags from APPINFRA_DEV_CQ_EXCLUDE (subshell contains set -f scope). %q quotes
# each pattern for the eval in cq_tool, which then passes it to cq as written.
CQ_EXCLUDE_FLAGS=""
if [ -n "${APPINFRA_DEV_CQ_EXCLUDE:-}" ]; then
    CQ_EXCLUDE_FLAGS=$(
        set -f  # Disable glob expansion to preserve patterns like "examples/*"
        sep=""
        for pat in ${APPINFRA_DEV_CQ_EXCLUDE}; do
            printf '%s--exclude %q' "$sep" "$pat"
            sep=" "
        done
    )
fi

# The same for the decorators dead private code counts as registering what they decorate
CQ_KEEP_DECORATOR_FLAGS=""
for dec in $CQ_KEEP_DECORATORS; do
    CQ_KEEP_DECORATOR_FLAGS+="${CQ_KEEP_DECORATOR_FLAGS:+ }--keep-decorator ${dec}"
done

# Duplicated code (pylint) and dead private code checks over the package. Each takes false (off),
# warn (default: report the count, never fail) or strict (fail on findings); any case.
CQ_DUP="$(printf '%s' "${APPINFRA_DEV_CQ_DUP:-warn}" | tr '[:upper:]' '[:lower:]')"
CQ_DEAD="$(printf '%s' "${APPINFRA_DEV_CQ_DEAD:-warn}" | tr '[:upper:]' '[:lower:]')"
for _cq_var in APPINFRA_DEV_CQ_DUP:"$CQ_DUP" APPINFRA_DEV_CQ_DEAD:"$CQ_DEAD"; do
    case "${_cq_var#*:}" in
        false|warn|strict) ;;
        *) echo "Error: ${_cq_var%%:*} must be false, warn or strict, got: ${_cq_var#*:}" >&2; exit 1 ;;
    esac
done

# Test structure health (check_suite_health.py): how the tests keep to the suite rules, from the
# reports appinfra.pytest_suites writes into HEALTH_DIR while the pytest checks run. Same modes as
# above; off unless the project turns it on.
TEST_HEALTH="$(printf '%s' "${APPINFRA_DEV_TEST_HEALTH:-false}" | tr '[:upper:]' '[:lower:]')"
case "$TEST_HEALTH" in
    false|warn|strict) ;;
    *) echo "Error: APPINFRA_DEV_TEST_HEALTH must be false, warn or strict, got: $TEST_HEALTH" >&2; exit 1 ;;
esac
# The share of a class's tests that may be of another suite before it is a finding, and the count
# of such tests any class may hold
TEST_HEALTH_THRESHOLD="${APPINFRA_DEV_TEST_HEALTH_THRESHOLD:-15}"
TEST_HEALTH_OUTLIERS="${APPINFRA_DEV_TEST_HEALTH_OUTLIERS:-3}"
if ! [[ "$TEST_HEALTH_THRESHOLD" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "Error: Invalid APPINFRA_DEV_TEST_HEALTH_THRESHOLD: $TEST_HEALTH_THRESHOLD" >&2
    exit 1
fi
if ! [[ "$TEST_HEALTH_OUTLIERS" =~ ^[0-9]+$ ]]; then
    echo "Error: Invalid APPINFRA_DEV_TEST_HEALTH_OUTLIERS: $TEST_HEALTH_OUTLIERS" >&2
    exit 1
fi
HEALTH_DIR="${STATUS_DIR}/suite-health"
HEALTH_ENV=""
if [ "$TEST_HEALTH" != false ]; then
    HEALTH_ENV="_APPINFRA_CHECK_SUITE_HEALTH_DIR=$(printf '%q' "$HEALTH_DIR") "
fi
# The runs that execute unit, integration or e2e tests write the reports: each records the
# placement of the tests it runs, and what its unit tests did (appinfra/_suite_behavior.py),
# with the fixtures they share. That is the coverage run for the suites it
# folds, and the suite's own run for the rest. The Test structure health line follows the last
# of them to finish.
HEALTH_MARKERS="unit integration e2e"
HEALTH_TARGETS=""
for _m in $HEALTH_MARKERS; do
    case " $FOLDED_MARKERS " in
        *" $_m "*) case " $HEALTH_TARGETS " in *" test.coverage "*) ;; *) HEALTH_TARGETS="$HEALTH_TARGETS test.coverage" ;; esac ;;
        *) HEALTH_TARGETS="$HEALTH_TARGETS test.$_m" ;;
    esac
done
HEALTH_TARGETS="${HEALTH_TARGETS# }"

# A check that warns ends its output with "Warnings: <summary>", which its line shows.

# Linting: the project's ruff rules fail the check; the CQ_LINT_SELECT rules only warn.
lint_check() {
    eval "${PYTHON} -m ruff check ." || return 1
    [ -n "$CQ_LINT_SELECT" ] && [ "$CQ_LINT_SELECT" != false ] || return 0
    local out count
    out=$(eval "${PYTHON} -m ruff check ${PKG_NAME}/ --select ${CQ_LINT_SELECT} --no-fix --exit-zero --output-format concise") || return 1
    count=$(printf '%s\n' "$out" | grep -cE '^[^ ].*:[0-9]+:[0-9]+: ' || true)
    [ "$count" -gt 0 ] || return 0
    printf '%s\n' "$out"
    echo "Warnings: ${count} warnings"
    return "$EXIT_CODE_WARNING"
}

# --strict for a cq tool whose mode is strict (true for APPINFRA_DEV_CQ_STRICT)
cq_strict_flag() {
    case "$1" in strict|true) echo "--strict" ;; esac
}

# Run one cq subcommand: a warning adds "<count> <label>" to CQ_SUMMARY, a failure sets CQ_FAILED.
# Without --strict, findings exit with EXIT_CODE_WARNING, so another nonzero exit is the tool
# failing; that only warns too, so a broken tool does not fail make check.
cq_tool() {
    local label="$1" strict="$2" args="$3" out rc=0 count
    out=$(eval "${PYTHON} -m appinfra.cli.cli -l error cq ${args} ${strict}" 2>&1) || rc=$?
    printf '%s\n' "$out"
    if [ "$rc" -eq "$EXIT_CODE_WARNING" ]; then
        count=$(printf '%s\n' "$out" | sed -nE 's/.*Violations( found)?: ([0-9]+).*/\2/p' | head -1)
        CQ_SUMMARY+=("${count:-?} ${label}")
    elif [ "$rc" -ne 0 ] && [ -z "$strict" ]; then
        CQ_SUMMARY+=("${label} did not run")
    elif [ "$rc" -ne 0 ]; then
        CQ_FAILED=true
    fi
}

# Code quality: function size (cq cf), plus duplicated and dead code when enabled. Every enabled
# tool runs; the check fails if one failed, and otherwise warns with a count per tool.
cq_check() {
    CQ_SUMMARY=()
    CQ_FAILED=false
    cq_tool size "$(cq_strict_flag "$CQ_STRICT")" "cf ${CQ_EXCLUDE_FLAGS}"
    [ "$CQ_DUP" = "false" ] || cq_tool dup "$(cq_strict_flag "$CQ_DUP")" "dup ${PKG_NAME}/ ${CQ_EXCLUDE_FLAGS}"
    [ "$CQ_DEAD" = "false" ] || cq_tool dead "$(cq_strict_flag "$CQ_DEAD")" "dead ${PKG_NAME}/ ${CQ_EXCLUDE_FLAGS} ${CQ_KEEP_DECORATOR_FLAGS}"
    [ "$CQ_FAILED" = false ] || return 1
    [ "${#CQ_SUMMARY[@]}" -gt 0 ] || return 0
    local summary
    printf -v summary '%s, ' "${CQ_SUMMARY[@]}"
    echo "Warnings: ${summary%, }"
    return "$EXIT_CODE_WARNING"
}

CQ_TARGET="cq"
[ "$CQ_STRICT" = "true" ] && CQ_TARGET="cq.strict"

# Docstring coverage check command (only if threshold > 0)
DOCSTRING_CMD="${PYTHON} -m interrogate -v ${PKG_NAME}/ --ignore-init-module --ignore-init-method --fail-under=${DOCSTRING_THRESHOLD}"

# Add docstring check only if threshold > 0
if awk "BEGIN {exit !($DOCSTRING_THRESHOLD > 0)}" 2>/dev/null; then
    CHECKS+=("Docstring coverage|cq.docstring.strict|${DOCSTRING_CMD}|docstring:${DOCSTRING_THRESHOLD}")
fi

# The slowest checks last: the rows above finish first, top down
CHECKS+=(
    "Code quality check|${CQ_TARGET}|cq_check|"
)

# Add test suite check only if not skipped
if [ "$SKIP_TESTS" = false ]; then
    CHECKS+=("Test suite|test.all|SPECIAL|test.v")
fi

# Test subchecks: "Name|Make Target|Command|Coverage Target"
COVERAGE_MARKER_ARG=""
if [ -n "$COVERAGE_MARKERS" ]; then
    COVERAGE_MARKER_ARG="-m \"${COVERAGE_MARKERS}\""
fi

# Scan tests/ once for every pytest marker actually declared, so empty
# suites can skip the pytest invocation entirely. Full pytest with xdist
# spends 5–20s per invocation just importing conftests and spawning
# workers before it even applies the -m filter and finds zero matches;
# on a heavy-import repo this is pure waste. A single grep pass
# extracts the marker set (~tens of ms) and standalone suites whose
# marker isn't present short-circuit to the "no tests" display.
#
# Recognizes ``pytest.mark.<name>`` — the substring shared by decorator
# usage (`@pytest.mark.X`) and module-level `pytestmark = pytest.mark.X`
# (including lists) — and suite directories (tests/<suite>/), whose tests
# take the suite's marker without naming it (_settings.sh).
_MARKERS_FOUND=$(appinfra_suite_markers | tr '\n' ' ')

# Emit the pytest command for a marker if it has tests; otherwise a
# fast `(exit 5)` subshell that hits run_check's "no tests" branch
# without paying pytest's discovery cost. The subshell parens matter:
# bare `exit 5` under ``eval`` would kill run_check's own subshell
# before it could inspect the exit code, so ``wait -n`` in the parent
# would count the check as a failure. A suite in APPINFRA_PYTEST_BOUND_SUITES
# collects from tests/<suite>/ alone and has tests when that directory holds
# test files; the suite plugin stops a run that finds one of its tests
# elsewhere. Any other suite collects the whole tree for its marker.
_pytest_cmd_for() {
    local suite="$1" marker="$2" flags="$3" path="tests/" found=false health_env=""
    case " $HEALTH_MARKERS " in *" $marker "*) health_env="$HEALTH_ENV" ;; esac
    case " ${BOUND_SUITES//[[:space:]]/ } " in
        *" $marker "*)
            path="tests/$marker/"
            appinfra_has_test_files "$path" && found=true
            ;;
        *)
            case " $_MARKERS_FOUND " in *" $marker "*) found=true ;; esac
            ;;
    esac
    if [ "$found" = true ]; then
        echo "${PYTEST_PLUGIN_PATH}${health_env}_APPINFRA_CHECK_PYTEST_SUITE=$suite ${PYTHON} -m pytest $path -m $marker $(appinfra_check_pytest_plugins "$suite") $flags"
    else
        echo "(exit 5)"
    fi
}

# _APPINFRA_CHECK_PYTEST_SUITE prevents schema collisions when test suites run in parallel.
# Each suite gets unique schema names: unit_gw0, integ_gw0, e2e_gw0, etc.
#
# Standalone suites are skipped when coverage subsumes their marker (see
# FOLDED_MARKERS above). Perf is always separate — coverage never folds it.
_standalone_suite() {
    local marker="$1" name="$2" target="$3" suite="$4"
    case " $FOLDED_MARKERS " in
        *" $marker "*) return ;;
    esac
    TEST_SUBCHECKS+=("$name|$target|$(_pytest_cmd_for "$suite" "$marker" "--tb=short --no-header -q -rEfs ${PYTEST_PARALLEL}")|")
    TEST_SUBCHECKS_RAW+=("$name|$target.v|$(_pytest_cmd_for "$suite" "$marker" "-v --tb=short -rEfs ${PYTEST_PARALLEL}")|")
}
declare -a TEST_SUBCHECKS=()
declare -a TEST_SUBCHECKS_RAW=()

# Coverage subcheck goes first — it subsumes at least one standalone
# suite (see FOLDED_MARKERS above) and stays alive longest in the
# parallel group; leading the list keeps its running/completed state
# obvious. Its workers: APPINFRA_PYTEST_COVERAGE_WORKERS (see PYTEST_PARALLEL_COVERAGE above).
# make check compares the coverage with the target in run_check; check.ci (--raw --summary)
# runs the suite through run_raw, so pytest-cov applies the target there
COVERAGE_FAIL_UNDER=""
if [ "$RAW" = true ] && [ "$SUMMARY" = true ]; then
    COVERAGE_FAIL_UNDER=" --cov-fail-under=${COVERAGE_TARGET}"
fi
COVERAGE_HEALTH_ENV=""
case " $HEALTH_TARGETS " in *" test.coverage "*) COVERAGE_HEALTH_ENV="$HEALTH_ENV" ;; esac
# The coverage data goes to the status directory, not the project root: a measured subprocess
# that exits after pytest-cov combines the data (a multiprocessing helper) still writes a file
COVERAGE_DATA_ENV="COVERAGE_FILE=$(printf '%q' "${STATUS_DIR}/coverage") "
COVERAGE_ENV="${COVERAGE_CORE_ENV}${COVERAGE_DATA_ENV}${COVERAGE_HEALTH_ENV}"
if awk "BEGIN {exit !($COVERAGE_TARGET > 0)}" 2>/dev/null; then
    TEST_SUBCHECKS+=("${COVERAGE_LABEL}|test.coverage|${PYTEST_PLUGIN_PATH}${COVERAGE_ENV}_APPINFRA_CHECK_PYTEST_SUITE=cov ${PYTHON} -m pytest tests/ ${COVERAGE_MARKER_ARG} ${PYTEST_PLUGINS} --cov=${PKG_NAME} --cov-report=term${COVERAGE_FAIL_UNDER} -q -rEfs ${PYTEST_PARALLEL_COVERAGE}|${COVERAGE_TARGET}")
    TEST_SUBCHECKS_RAW+=("${COVERAGE_LABEL}|test.coverage|${PYTEST_PLUGIN_PATH}${COVERAGE_ENV}_APPINFRA_CHECK_PYTEST_SUITE=cov ${PYTHON} -m pytest tests/ ${COVERAGE_MARKER_ARG} ${PYTEST_PLUGINS} --cov=${PKG_NAME} --cov-report=term-missing -rEfs ${PYTEST_PARALLEL_COVERAGE}|${COVERAGE_TARGET}")
fi

_standalone_suite unit        "Unit tests"        test.unit        unit
_standalone_suite integration "Integration tests" test.integration integ
_standalone_suite e2e         "E2E tests"         test.e2e         e2e
_standalone_suite security    "Security tests"    test.security    sec
# Performance tests run on one worker: timing tests measure against one quiet
# process rather than sibling workers, and only one process re-imports the test
# tree. A worker rather than in-process: a test that leaves a non-daemon thread
# running costs the controller's 10s exit timeout instead of hanging the run.
TEST_SUBCHECKS+=("Performance tests|test.perf|$(_pytest_cmd_for perf performance "--tb=short --no-header -q -rEfs -n 1")|")
TEST_SUBCHECKS_RAW+=("Performance tests|test.perf.v|$(_pytest_cmd_for perf performance "-v --tb=short -rEfs -n 1")|")

# Whether a test run reads the whole tree: coverage does, and so does every unbound suite
# that has tests
_whole_tree_runs() {
    awk "BEGIN {exit !($COVERAGE_TARGET > 0)}" 2>/dev/null && return 0
    local marker
    for marker in unit integration e2e security performance; do
        case " ${BOUND_SUITES//[[:space:]]/ } " in *" $marker "*) continue ;; esac
        case " $_MARKERS_FOUND " in *" $marker "*) return 0 ;; esac
    done
    return 1
}

# The --ignore options for the bound suite directories, when files that may hold tests lie
# outside them; fails when there are none
_outside_bound_args() {
    local suite args=() prune=()
    for suite in $BOUND_SUITES; do
        args+=("--ignore=tests/$suite/")
        prune+=(-path "tests/$suite" -prune -o)
    done
    [ -n "$(find tests "${prune[@]}" -name '*.py' ! -name __init__.py ! -name conftest.py \
        -print -quit 2>/dev/null)" ] || return 1
    echo "${args[*]}"
}

# A bound suite's run reads its directory alone. When no run reads the whole tree, a test
# outside the bound directories would never be collected, so neither run nor stopped on by the
# suite plugin: Suite placement collects those files, in one process, without running them.
if [ -n "${BOUND_SUITES//[[:space:]]/}" ] && ! _whole_tree_runs && _outside=$(_outside_bound_args); then
    _PLACEMENT_CMD="${PYTEST_PLUGIN_PATH}_APPINFRA_CHECK_PYTEST_SUITE=place ${PYTHON} -m pytest tests/ ${_outside} --collect-only -q ${PYTEST_PLUGINS}"
    TEST_SUBCHECKS+=("Suite placement||${_PLACEMENT_CMD}|")
    TEST_SUBCHECKS_RAW+=("Suite placement||${_PLACEMENT_CMD}|")
fi

# Run the example scripts as the last test subcheck when opted in
# (APPINFRA_DEV_CHECK_EXAMPLES=true) and an examples directory exists. Same
# runner and flags as `make examples.check`; raw mode adds -v.
if [ "$CHECK_EXAMPLES" = "true" ] && [ -n "$EXAMPLES_DIR" ]; then
    # --full-output: the runner prints a failed example's whole output, so the kept log has it
    # Quoted for the eval that runs it: the paths may hold spaces
    EXAMPLES_CMD="${PYTHON} $(printf '%q ' "${SCRIPT_DIR}/run_examples.py" "$EXAMPLES_DIR" --full-output)"
    if [ -n "$EXAMPLES_PG_CONFIG" ]; then
        EXAMPLES_CMD+="$(printf '%q ' --pg-config "$EXAMPLES_PG_CONFIG" --pg-key "$EXAMPLES_PG_KEY")"
    fi
    TEST_SUBCHECKS+=("Examples|examples.check|${EXAMPLES_CMD}|")
    TEST_SUBCHECKS_RAW+=("Examples|examples.check|${EXAMPLES_CMD} -v|")
fi

declare -A CHECK_LINES
declare -A SUBCHECK_LINES
TOTAL_LINES=0
INTERRUPTED=false

# === CLEANUP ===

# Every process under check.sh, comma-separated, from one ps snapshot of the process table
process_tree() {
    ps -e -o pid= -o ppid= | awk -v root="$MAIN_PID" '
        { parent[$1] = $2 }
        END {
            for (pid in parent) {
                p = parent[pid]
                while (p != root && p in parent && p > 1) p = parent[p]
                if (p == root) list = list (list ? "," : "") pid
            }
            print list
        }'
}

# Stop every process check.sh started, at once, with KILL: pytest, the examples runner and the
# tools have no TERM cleanup worth waiting for. The tree is listed before the signal, from one
# snapshot. Signalling the background jobs alone is not enough: bash starts them with SIGINT
# ignored, and a signal to a check's subshell does not reach the pytest, xdist workers or
# examples runner running under it.
stop_children() {
    local pids
    pids=$(process_tree)
    # Bash reports a job killed by KILL ("line N: PID Killed run_check ..."), which is noise
    # to the user and moves the cursor under the display; a disowned job is not reported
    disown -a 2>/dev/null || true
    [ -z "$pids" ] || kill -KILL ${pids//,/ } 2>/dev/null || true
}

cleanup() {
    if [ "$BASHPID" -eq "$MAIN_PID" ]; then
        stop_children
        # Reap direct children before removing STATUS_DIR so killed bg subshells
        # can't still be in the middle of writing to it.
        wait 2>/dev/null || true
        close_display
        rm -rf "$STATUS_DIR" "$DISPLAY_LOCK" "${DISPLAY_LOCK}.d" 2>/dev/null || true
    fi
}

handle_interrupt() {
    INTERRUPTED=true
    stop_children
}

check_interrupted() {
    if [ "$INTERRUPTED" = true ]; then
        close_display
        tput cnorm 2>/dev/null || printf "\033[?25h"
        echo ""
        echo -e "${UI_MARK_FAIL} ${UI_RED}Interrupted by user${UI_RESET}"
        display_slow_logs
        cleanup
        exit 130
    fi
}

trap cleanup EXIT
trap handle_interrupt INT TERM HUP

# === DISPLAY HELPERS ===

# Serialize drawing. Every cursor move is relative to the bottom of the display, which moves
# when a row is added, so a writer holds the lock while it reads the row count and draws.
# flock where it exists; macOS has none, so fall back to a mkdir lock, waited on for at most 2s
# so a writer killed while holding it cannot freeze the display. Call inside a block that
# opens fd 200 on DISPLAY_LOCK.
lock_display() {
    if command -v flock &>/dev/null; then
        flock -x 200
        return 0
    fi
    local tries=200
    until mkdir "${DISPLAY_LOCK}.d" 2>/dev/null; do
        tries=$((tries - 1))
        [ "$tries" -gt 0 ] || return 0
        sleep 0.01
    done
}

# flock's lock goes with fd 200 at the end of the block; the mkdir lock is removed here
unlock_display() {
    command -v flock &>/dev/null || rmdir "${DISPLAY_LOCK}.d" 2>/dev/null || true
}

# True while checks may draw: until main prints below the display (close_display), and until
# STATUS_DIR, which holds the row count, is gone
display_open() {
    [ -d "$STATUS_DIR" ] && [ ! -e "${STATUS_DIR}/display-closed" ]
}

# Once main prints below the display, its last line is no longer where the row count says, so
# nothing may draw any more
close_display() {
    {
        lock_display
        [ -d "$STATUS_DIR" ] && : > "${STATUS_DIR}/display-closed"
        unlock_display
    } 200>"$DISPLAY_LOCK"
}

# A line's text in the color of its mark: bright yellow under a warning, red under a failure, gray
# under an empty box, a check with nothing to run. The detail after it keeps its own color.
status_tint() {
    local status="$1" text="$2" color=""
    case "$status" in
        "$UI_MARK_WARN") color="$UI_BRIGHT_YELLOW" ;;
        "$UI_MARK_FAIL") color="$UI_RED" ;;
        "$UI_MARK_PENDING") color="$UI_GRAY" ;;
    esac
    if [ -n "$color" ]; then
        printf '%s%s%s' "$color" "$text" "$UI_RESET"
    else
        printf '%s' "$text"
    fi
}

# Each line's latest text, by line number, for reprint_display
DISPLAY_LINES="${STATUS_DIR}/display-lines"
# The lines update_line could not redraw: scrolled off the screen
DISPLAY_SKIPPED="${STATUS_DIR}/display-skipped"

# Keep a line's text for reprint_display. Call while holding the display lock.
remember_line() {
    mkdir -p "$DISPLAY_LINES" && printf '%s' "$2" > "${DISPLAY_LINES}/$1"
}

# The optional fifth argument separates the mark from the text: two spaces on the checklist
# (the default), one on the report rows below it (add_display_row). A line scrolled off the
# screen is not drawn: the cursor cannot move above the screen, so it would overwrite another
# line. It is noted for reprint_display instead.
update_line() {
    local line_num=$1 status=$2 name=$3 extra=$4 sep=${5:-  }
    name=$(status_tint "$status" "$name")
    local text
    text=$(printf "%b%s%s%b" "$status" "$sep" "$name" "$extra")
    {
        lock_display
        if display_open; then
            local added
            added=$(cat "$DISPLAY_ROWS" 2>/dev/null) || added=0
            local lines_up=$((TOTAL_LINES + added - line_num))
            remember_line "$line_num" "$text"
            if [ -n "$DISPLAY_HEIGHT" ] && [ "$lines_up" -ge "$DISPLAY_HEIGHT" ]; then
                echo "$line_num" >> "$DISPLAY_SKIPPED"
            else
                [ $lines_up -gt 0 ] && printf "\033[${lines_up}A"
                printf "\r%b%s\n" "$UI_CLEAR" "$text"
                [ $lines_up -gt 1 ] && printf "\033[$((lines_up - 1))B"
                printf "\r"
            fi
        fi
        unlock_display
    } 200>"$DISPLAY_LOCK"
}

# After the display closes, when a line could not be redrawn: the checklist again, as it ends,
# then each row below it whose last redraw was skipped
reprint_display() {
    [ -s "$DISPLAY_SKIPPED" ] || return 0
    echo ""
    local line
    for ((line = 1; line < TOTAL_LINES; line++)); do
        cat "${DISPLAY_LINES}/${line}" 2>/dev/null
        echo ""
    done
    while read -r line; do
        if [ "$line" -gt "$TOTAL_LINES" ]; then
            cat "${DISPLAY_LINES}/${line}" 2>/dev/null
            echo ""
        fi
    done < <(sort -nu "$DISPLAY_SKIPPED")
}

# Add a row below the checklist, the first after a blank line that sets the rows apart, and set
# ADDED_ROW to its line number for update_line (0 if the display is closed). A report row has
# one space after its mark, where the checklist has two.
add_display_row() {
    local status=$1 text=$2 extra=$3
    text=$(status_tint "$status" "$text")
    ADDED_ROW=0
    {
        lock_display
        if display_open; then
            local added
            added=$(cat "$DISPLAY_ROWS" 2>/dev/null) || added=0
            if [ "$added" -eq 0 ]; then
                printf "\r%b\n" "$UI_CLEAR"
                added=1
            fi
            printf "\r%b%s %s%b\n" "$UI_CLEAR" "$status" "$text" "$extra"
            ADDED_ROW=$((TOTAL_LINES + added))
            echo "$((added + 1))" > "$DISPLAY_ROWS"
        fi
        unlock_display
    } 200>"$DISPLAY_LOCK"
}

format_log_output() {
    local logfile="$1" max_lines="$2"
    local total_lines
    total_lines=$(wc -l < "$logfile" 2>/dev/null || echo "0")
    [ "$total_lines" -eq 0 ] && return

    echo ""
    local failed_lines
    failed_lines=$(grep -E "^(FAILED|ERROR) " "$logfile" 2>/dev/null || true)
    if [ -n "$failed_lines" ]; then
        echo -e "${UI_GRAY}Failed tests:${UI_RESET}"
        echo "$failed_lines"
        echo ""
        local error_lines
        error_lines=$(grep -E "^E\s+" "$logfile" 2>/dev/null | head -10 || true)
        [ -n "$error_lines" ] && echo -e "${UI_GRAY}Errors:${UI_RESET}" && echo "$error_lines"
    else
        echo -e "${UI_GRAY}Output:${UI_RESET}"
        if [ "$total_lines" -le "$max_lines" ]; then
            cat "$logfile"
        else
            local hidden=$((total_lines - max_lines))
            echo -e "${UI_GRAY}... ($hidden lines hidden)${UI_RESET}"
            tail -n "$max_lines" "$logfile"
        fi
    fi
}

# Copy a check's log to KEPT_LOG_DIR and print the copy's path relative to PROJECT_ROOT. The
# file is named after the check's display name, which is unique (make targets are not: both
# mypy checks use "type"). The directory ignores itself, so projects need no .gitignore entry.
keep_log() {
    local logfile="$1" name="$2"
    mkdir -p "$KEPT_LOG_DIR"
    [ -f "${KEPT_LOG_DIR}/.gitignore" ] || echo "*" > "${KEPT_LOG_DIR}/.gitignore"
    local slug
    slug=$(echo "$name" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-|-$//g')
    local kept="${KEPT_LOG_DIR}/${slug}.log"
    cp "$logfile" "$kept" && echo "${kept#"$PROJECT_ROOT"/}"
}

# Fit a slow-test row to the terminal: a wrapped row would shift every line below it. The node
# id loses its start, so the file and test name stay. Without a terminal (CI) the row is kept
# whole: a log has no width, and a CI log keeps every row even when the job is killed.
fit_slow_row() {
    local name="$1" test_id="$2" extra_len="$3"
    if [ -n "$DISPLAY_COLS" ]; then
        # 4: "[⚠] "; 2: ": "; 1: margin, so the row never touches the last column
        local room=$((DISPLAY_COLS - 4 - ${#name} - 2 - extra_len - 1))
        if [ "${#test_id}" -gt "$room" ] && [ "$room" -gt 3 ]; then
            test_id="...${test_id: -$((room - 3))}"
        fi
    fi
    echo "${name}: ${test_id}"
}

# Fit a warning row to the terminal, like fit_slow_row, but the message loses its middle: its
# start says what was raised, its end where (the source location, a connection's dbname). Without
# a terminal (CI) the row is kept whole.
fit_warning_row() {
    local name="$1" message="$2" extra_len="$3" cut="${4:-middle}"
    if [ -n "$DISPLAY_COLS" ]; then
        # 4: "[⚠] "; 2: ": "; 1: margin, so the row never touches the last column
        local room=$((DISPLAY_COLS - 4 - ${#name} - 2 - extra_len - 1))
        if [ "${#message}" -gt "$room" ] && [ "$room" -gt 3 ] && [ "$cut" = end ]; then
            # A row whose start says it all loses its end
            message="${message:0:$((room - 3))}..."
        elif [ "${#message}" -gt "$room" ] && [ "$room" -gt 3 ]; then
            # The start up to the object's repr ("connection "), the rest of the room to the end
            local head=$(((room - 3) / 2))
            if [[ "$message" == *" <"* ]]; then
                local lead="${message%% <*} "
                if [ "${#lead}" -lt "$head" ]; then
                    head=${#lead}
                fi
            fi
            local tail=$((room - 3 - head))
            message="${message:0:$head}...${message: -$tail}"
        fi
    fi
    echo "${name}: ${message}"
}

# While a pytest check runs, turn the lines pytest_hang writes to its log into rows below the
# checklist: a row for each test reported running past HANG_DUMP_SECONDS, rewritten once the
# test ends, and one for each test that left a thread running at exit. A check with a report
# has its log, which holds the stacks, kept and recorded for display_slow_logs. run_check's
# TERM means the command ended: one last pass reads what it wrote last.
watch_slow_tests() {
    local logfile="$1" name="$2"
    local stop=0 seen=0 line test_id took text kept=""
    local -A rows=()
    # The node id runs to the closing " ===": parametrized ids can contain spaces
    local report_re='=== test running >[0-9.]+s: (.+) ===' done_re='=== test done after ([0-9.]+s): (.+) ==='
    local thread_re='=== thread left running by (.+) ==='
    trap 'stop=1' TERM
    while :; do
        sleep 1 &
        wait $! 2>/dev/null || true
        display_open || return 0
        local lines=()
        mapfile -t lines < <(grep -oE "${report_re}|${done_re}|${thread_re}" "$logfile" 2>/dev/null)
        for line in "${lines[@]:$seen}"; do
            if [[ "$line" =~ $thread_re ]]; then
                # 20: room for " thread left running"
                text=$(fit_slow_row "$name" "${BASH_REMATCH[1]}" 20)
                add_display_row "${UI_MARK_WARN}" "$text" " ${UI_BRIGHT_YELLOW}thread left running${UI_RESET}"
            elif [[ "$line" =~ $report_re ]]; then
                test_id="${BASH_REMATCH[1]}"
                # 16: room for the longer note, " running >NNNNs" or " took NNNN.Ns"
                text=$(fit_slow_row "$name" "$test_id" 16)
                add_display_row "${UI_MARK_WARN}" "$text" " ${UI_BRIGHT_YELLOW}running >${HANG_DUMP_SECONDS}s${UI_RESET}"
                rows["$test_id"]=$ADDED_ROW
            elif [[ "$line" =~ $done_re ]] && [ -n "${rows[${BASH_REMATCH[2]}]:-}" ]; then
                took="${BASH_REMATCH[1]}"
                test_id="${BASH_REMATCH[2]}"
                text=$(fit_slow_row "$name" "$test_id" 16)
                update_line "${rows[$test_id]}" "${UI_MARK_WARN}" "$text" " ${UI_GRAY}took ${took}${UI_RESET}" " "
            fi
        done
        # Copy on news, and once more at the end for the complete log; record the first copy
        # at once, so an interrupt that stops this loop early still lists it
        if [ "${#lines[@]}" -gt "$seen" ] || { [ "$stop" -eq 1 ] && [ -n "$kept" ]; }; then
            seen=${#lines[@]}
            if [ -n "$kept" ]; then
                keep_log "$logfile" "$name" > /dev/null || true
            else
                kept=$(keep_log "$logfile" "$name") || kept=""
                [ -z "$kept" ] || echo "${name}|${kept}" >> "${STATUS_DIR}/slow"
            fi
        fi
        [ "$stop" -eq 0 ] || break
    done
}

# Name the kept logs of the checks that had slow tests, threads left running or leaks at exit;
# all are marked on the display above. A line's third field says what the log holds.
display_slow_logs() {
    [ -f "${STATUS_DIR}/slow" ] || return 0
    local name kept what
    while IFS='|' read -r name kept what; do
        echo -e "→ ${name}: ${what:-stacks} in ${UI_YELLOW}${kept}${UI_RESET}"
    done < "${STATUS_DIR}/slow"
    echo ""
}

display_failures() {
    [ -f "${STATUS_DIR}/failures" ] || return 0

    while IFS='|' read -r name make_target fix_target logfile extra; do
        echo -e "${UI_RED}ERROR: ${name} failed${UI_RESET}"
        [ -n "$extra" ] && echo -e "→ ${extra}"
        [ -n "$make_target" ] && echo -e "→ To investigate: ${UI_YELLOW}make ${make_target}${UI_RESET}"
        [ -n "$fix_target" ] && echo -e "→ To fix: ${UI_YELLOW}make ${fix_target}${UI_RESET}"
        if [ -n "$logfile" ] && [ -f "$logfile" ]; then
            local kept
            kept=$(keep_log "$logfile" "$name") && echo -e "→ Full output: ${UI_YELLOW}${kept}${UI_RESET}"
            if [ "$FAIL_FAST" = true ] || [ "$INLINE_FAILURES" = true ]; then
                format_log_output "$logfile" "$MAX_INLINE_LINES"
            fi
        fi
        echo ""
    done < "${STATUS_DIR}/failures"
}

# === COVERAGE HELPERS ===

parse_coverage() {
    local val=$(grep "^TOTAL" "$1" 2>/dev/null | awk '{print $NF}' | tr -d '%')
    val="${val:-0}"  # Default to 0 if empty
    # Floor to 1 decimal (pessimistic rounding)
    awk "BEGIN {printf \"%.1f\", int($val * 10) / 10}"
}

parse_docstring_coverage() {
    # Parse interrogate output: "RESULT: PASSED (minimum: 95.0%, actual: 95.3%)"
    # Using portable grep+sed instead of grep -oP (not available on macOS BSD grep)
    local val=$(grep -o 'actual: [0-9.]*' "$1" 2>/dev/null | sed 's/actual: //')
    val="${val:-0}"  # Default to 0 if empty
    # Floor to 1 decimal (pessimistic rounding)
    awk "BEGIN {printf \"%.1f\", int($val * 10) / 10}"
}

check_coverage_threshold() {
    local actual="$1" target="$2"
    awk "BEGIN {exit !($actual >= $target)}" 2>/dev/null
}

# Parse fix_target field for embedded coverage target (format: "type:threshold")
# Returns: "coverage_target|actual_fix_target" (pipe-separated)
parse_fix_target() {
    local fix_target="$1"
    if [[ "$fix_target" == docstring:* ]]; then
        echo "${fix_target#docstring:}|"
    else
        echo "|$fix_target"
    fi
}

# === CHECK EXECUTION ===

record_failure() {
    local name="$1" make_target="$2" fix_target="$3" logfile="$4" extra="${5:-}"
    echo "$name|$make_target|$fix_target|$logfile|$extra" >> "${STATUS_DIR}/failures"
}

# A check that warned: its name, its summary, and how many warnings it counts (1 when its
# summary is free text)
record_warning() {
    local name="$1" count="${2:-}" warnings="${3:-1}"
    echo "$name|$count|$warnings" >> "${STATUS_DIR}/warnings"
}

# A status note: an [i] line in the report below the checklist, for something worth knowing that
# is neither a failure nor a warning (where a passing check left its findings)
record_note() {
    local name="$1" text="$2"
    echo "${name}: ${text}" >> "${STATUS_DIR}/notes"
}

# The status notes, muted, as one block of the report
display_notes() {
    [ -f "${STATUS_DIR}/notes" ] || return 0
    local note
    while IFS= read -r note; do
        echo -e "${UI_MARK_INFO} ${UI_GRAY}${note}${UI_RESET}"
    done < "${STATUS_DIR}/notes"
    echo ""
}

record_skips() {
    local name="$1" logfile="$2"
    [ -d "$STATUS_DIR" ] || return 0
    # Parses pytest's `SKIPPED [count] location: reason` short-summary lines.
    # This format is only emitted when pytest is invoked with `-r` containing
    # `s` (e.g. `-rEfs`) — all test subchecks in TEST_SUBCHECKS use `-rEfs`.
    # If that flag is ever dropped, this banner silently empties.
    #
    # mapfile + for-loop, NOT `grep | while`: a pipeline runs the loop body in a
    # grandchild subshell that can outlive a SIGKILL on this bg job and keep
    # writing to STATUS_DIR after main has rm -rf'd it.
    local lines=()
    mapfile -t lines < <(grep -E "^SKIPPED \[" "$logfile" 2>/dev/null) || true
    local line count reason
    for line in "${lines[@]}"; do
        count=$(echo "$line" | sed -E 's/^SKIPPED \[([0-9]+)\].*/\1/')
        reason=$(echo "$line" | sed -E 's/^SKIPPED \[[0-9]+\] [^:]+:([0-9]+:)? //')
        # Skip reasons prefixed with [expected] (from @pytest.mark.expected_skip)
        if [[ "$reason" == "[expected] "* ]]; then
            continue
        fi
        if [ -n "$count" ] && [ -n "$reason" ]; then
            [ -d "$STATUS_DIR" ] || return 0
            printf '%s\t%s\n' "$count" "$reason" >> "${STATUS_DIR}/skips"
        fi
    done
}

# Print one "N <noun> skipped" block from a tab-delimited "count<TAB>reason"
# file, reasons aggregated and sorted by count. Silent when the file is
# absent or empty.
display_skips() {
    local skipfile="$1" noun="$2"
    [ -f "$skipfile" ] || return 0

    declare -A skip_reasons
    local total_skipped=0

    while IFS=$'\t' read -r count reason; do
        skip_reasons["$reason"]=$((${skip_reasons["$reason"]:-0} + count))
        total_skipped=$((total_skipped + count))
    done < "$skipfile"

    [ $total_skipped -eq 0 ] && return 0

    local word="${noun}"
    [ $total_skipped -eq 1 ] && word="${noun%s}"
    echo -e "${UI_MARK_WARN} ${UI_BRIGHT_YELLOW}Warning: ${total_skipped} ${word} skipped${UI_RESET}"

    # Tab delimiter keeps reasons with spaces or colons intact
    for reason in "${!skip_reasons[@]}"; do
        printf '%s\t%s\n' "${skip_reasons[$reason]}" "$reason"
    done | sort -t$'\t' -k1 -rn | while IFS=$'\t' read -r count reason; do
        printf "  ${UI_GRAY}- %s skipped: %s${UI_RESET}\n" "$count" "$reason"
    done
    echo ""
}

display_skip_summary() {
    display_skips "${STATUS_DIR}/skips" "tests"
    display_skips "${STATUS_DIR}/example_skips" "examples"
}

# The distinct warnings check_warnings.py finds in a log, as "count<TAB>kind<TAB>message". Run
# through eval like every check command: PYTHON may hold "~/..." or arguments. A scan that fails
# is a warning of its own, never "no warnings".
found_warnings() {
    local out rc=0
    out=$(eval "${PYTHON} $(printf '%q ' "${SCRIPT_DIR}/check_warnings.py" "$1" --root "$PROJECT_ROOT")" 2>&1) || rc=$?
    if [ "$rc" -ne 0 ]; then
        printf '1\ttool\tcheck_warnings.py failed (exit %s): %s\n' "$rc" "$(tail -1 <<< "$out")"
        return 0
    fi
    [ -z "$out" ] || printf '%s\n' "$out"
}

# What a warning row says after its message: where the warning was raised (nothing for a tool's
# own line), and how often when it repeats
warning_note() {
    local kind="$1" count="$2" note=""
    case "$kind" in
        session) note="in tests" ;;
        exit) note="at exit" ;;
    esac
    if [ "$count" -gt 1 ]; then
        note="${note:+${note} }(${count}×)"
    fi
    echo "$note"
}

# A passing check's warnings: a row below the checklist for each of the first REPORT_ROWS
# distinct ones, like the slow-test rows, then a bold row for the rest, in the kept log; the
# check's own line is left to the caller. Warn records a warning and has the log listed by
# display_slow_logs. Strict, or a mode that could not be read, returns 1 and sets
# warning_failure, a local of the caller, to the reason, so the caller records one failure even
# when coverage fails the check too.
check_warnings() {
    local name="$1" make_target="$2" logfile="$3"
    local found
    found=$(found_warnings "$logfile")
    [ -n "$found" ] || return 0
    local mode mark="${UI_MARK_WARN}"
    mode=$(warnings_mode "$logfile")
    if [ "$mode" != warn ]; then
        mark="${UI_MARK_FAIL}"
    fi
    local kept=""
    kept=$(keep_log "$logfile" "$name") || kept=""
    local count kind message note total=0 shown=0 distinct=0
    while IFS=$'\t' read -r count kind message; do
        distinct=$((distinct + 1))
        total=$((total + count))
        [ "$shown" -lt "$REPORT_ROWS" ] || continue
        shown=$((shown + 1))
        note=$(warning_note "$kind" "$count")
        add_display_row "$mark" "$(fit_warning_row "$name" "$message" "$((${#note} ? ${#note} + 1 : 0))")" \
            "${note:+ ${UI_GRAY}${note}${UI_RESET}}"
    done <<< "$found"
    if [ "$distinct" -gt "$shown" ]; then
        # after status_tint's color, whose leading 0 would reset the bold
        add_display_row "$mark" \
            "${UI_BOLD}$(fit_warning_row "$name" "$((distinct - shown)) more${kept:+ in ${kept}}" 0)" ""
    fi
    local text="${total} warning"
    if [ "$total" -gt 1 ]; then
        text="${text}s"
    fi
    if [ "$mode" = strict ]; then
        warning_failure="${text}: filterwarnings makes every warning an error"
        return 1
    fi
    if [ "$mode" != warn ]; then
        warning_failure="${text}: ${_MODE_UNREAD}"
        return 1
    fi
    record_warning "$name" "$text"
    if [ -n "$kept" ]; then
        echo "${name}|${kept}|warnings" >> "${STATUS_DIR}/slow"
    fi
    return 0
}

# check_suite_health.py over the reports the pytest checks wrote: "kind<TAB>where<TAB>detail" per
# finding; exit 3 when there is no report, as in a project that does not load
# appinfra.pytest_suites
suite_health_report() {
    eval "${PYTHON} $(printf '%q ' "${SCRIPT_DIR}/check_suite_health.py" "$HEALTH_DIR" --root "$PROJECT_ROOT" --threshold "$TEST_HEALTH_THRESHOLD" --outliers "$TEST_HEALTH_OUTLIERS")"
}

# The line's name
HEALTH_NAME="Test structure health"
# The rows a check's warnings, or the health findings, get below the checklist; the rest are in
# the kept log, with a row that says how many
REPORT_ROWS=5

# Whether a run that writes the health reports (HEALTH_TARGETS) completes the set: it marks
# itself done, and the one that sees every target done, and takes the lock, builds the line.
# Parallel runs can finish together; mkdir is atomic, so the line is built once.
health_reports_complete() {
    local target="$1" t done_dir="${STATUS_DIR}/health-done"
    case " $HEALTH_TARGETS " in *" $target "*) ;; *) return 1 ;; esac
    mkdir -p "$done_dir" && : > "${done_dir}/${target}"
    for t in $HEALTH_TARGETS; do
        [ -f "${done_dir}/${t}" ] || return 1
    done
    mkdir "${STATUS_DIR}/health-line" 2>/dev/null
}

# A test subcheck. The last of the runs that write the health reports then brings the Test
# structure health line up to date, so the line does not wait for the other subchecks.
run_test_subcheck() {
    local rc=0
    run_check "$@" || rc=$?
    if [ "$TEST_HEALTH" != false ] && [ -d "$STATUS_DIR" ] && health_reports_complete "$7"; then
        run_test_structure || rc=1
    fi
    return "$rc"
}

# The Test structure health summary from the share of tests that keep to the suite rules and the
# count of findings: "98.2%, clean", "95.1%, 1 finding" or "90.4%, 17 findings"
health_summary() {
    case "$2" in
        0) echo "$1%, clean" ;;
        1) echo "$1%, 1 finding" ;;
        *) echo "$1%, $2 findings" ;;
    esac
}

# Rows below the checklist for the first REPORT_ROWS of the $3 findings in the log $1, then a bold
# row for the rest, in the kept log $2. A misfiled row drops its evidence, "(fs-write /tmp/...)",
# which the kept log keeps.
show_health_rows() {
    local log="$1" kept="$2" count="$3" mark="$4" kind where detail
    while IFS=$'\t' read -r kind where detail; do
        [ "$kind" = misfiled ] && detail="${detail%% (*}"
        add_display_row "$mark" "$(fit_warning_row "$HEALTH_NAME" "${where}: ${detail}" 0 end)" ""
    done < <(sed -n "2,$((REPORT_ROWS + 1))p" "$log")
    if [ "$count" -gt "$REPORT_ROWS" ]; then
        # after status_tint's color, whose leading 0 would reset the bold
        add_display_row "$mark" \
            "${UI_BOLD}$(fit_warning_row "$HEALTH_NAME" "$((count - REPORT_ROWS)) more in ${kept}" 0)" ""
    fi
}

# The Test structure health line: it passes with no finding. Each finding gets a row below the
# checklist; warn records a warning, strict a failure. No report: the project does not load
# appinfra.pytest_suites, or has no unit tests.
run_test_structure() {
    [ "$TEST_HEALTH" != false ] && [ -d "$STATUS_DIR" ] || return 0
    local name="$HEALTH_NAME" line_num=${SUBCHECK_LINES["$HEALTH_NAME"]}
    local log="${STATUS_DIR}/check-test-structure.log" rc=0
    update_line "$line_num" "${UI_MARK_RUNNING}" "  ${name}" ""
    suite_health_report > "$log" 2>&1 || rc=$?
    if [ "$rc" -eq 3 ]; then
        update_line "$line_num" "${UI_MARK_PENDING}" "  ${name}" " ${UI_GRAY}(no report: is appinfra.pytest_suites loaded?)${UI_RESET}"
        return 0
    elif [ "$rc" -ne 0 ]; then
        update_line "$line_num" "${UI_MARK_FAIL}" "  ${name}" ""
        record_failure "$name" "" "" "$log"
        return 1
    fi
    local percent count summary kept=""
    read -r percent < "$log"
    # Arithmetic drops the padding BSD wc puts before the number
    count=$(($(wc -l < "$log") - 1))
    summary=$(health_summary "$percent" "$count")
    if [ "$count" -eq 0 ]; then
        update_line "$line_num" "${UI_MARK_OK}" "  ${name}" " ${UI_GRAY}(${summary})${UI_RESET}"
        return 0
    fi
    kept=$(keep_log "$log" "$name") || kept=""
    local mark="${UI_MARK_WARN}"
    [ "$TEST_HEALTH" = strict ] && mark="${UI_MARK_FAIL}"
    update_line "$line_num" "$mark" "  ${name}" " ${UI_GRAY}(${summary})${UI_RESET}"
    show_health_rows "$log" "$kept" "$count" "$mark"
    if [ "$TEST_HEALTH" = strict ]; then
        record_failure "$name" "" "" "$log" "$summary"
        return 1
    fi
    record_warning "$name" "$summary" "$count"
    [ -z "$kept" ] || echo "${name}|${kept}|warnings" >> "${STATUS_DIR}/slow"
    return 0
}

# The last line when every check passed and $1 warnings were recorded: the pass mark, only the
# warnings in yellow, then the time $2
passed_with_warnings() {
    local count="$1" elapsed="$2" noun="warnings"
    [ "$count" -eq 1 ] && noun="warning"
    echo -e "${UI_MARK_OK} All checks passed ${UI_BRIGHT_YELLOW}with ${count} ${noun}${UI_RESET} ${UI_GRAY}in ${elapsed}s${UI_RESET}"
}

# A run_raw check passed with $1 warnings: run_raw's last line sums them
raw_warned() {
    echo "$1" >> "${STATUS_DIR}/raw-warnings"
}

# run_raw's Test structure health: the summary and every finding. Returns 0 with no finding,
# otherwise EXIT_CODE_WARNING in warn mode or 1 in strict mode.
run_raw_test_structure() {
    [ "$TEST_HEALTH" != false ] || return 0
    echo "  → ${HEALTH_NAME}"
    echo ""
    local out rc=0
    out=$(suite_health_report 2>&1) || rc=$?
    if [ "$rc" -eq 3 ]; then
        echo "  ${UI_GRAY}[ ] ${HEALTH_NAME} (no report: is appinfra.pytest_suites loaded?)${UI_RESET}"
        return 0
    elif [ "$rc" -ne 0 ]; then
        printf '%s\n' "$out"
        echo "  ${UI_MARK_FAIL} ${HEALTH_NAME} failed"
        return 1
    fi
    local percent count summary
    read -r percent <<< "$out"
    count=$(($(wc -l <<< "$out") - 1))
    summary=$(health_summary "$percent" "$count")
    if [ "$count" -eq 0 ]; then
        echo "  ${UI_MARK_OK} ${HEALTH_NAME} (${summary})"
        return 0
    fi
    rc=$EXIT_CODE_WARNING
    local mark="${UI_MARK_WARN}"
    if [ "$TEST_HEALTH" = strict ]; then
        rc=1
        mark="${UI_MARK_FAIL}"
    else
        raw_warned "$count"
    fi
    echo "  ${mark} ${HEALTH_NAME} (${summary})"
    raw_health_findings "$out"
    return "$rc"
}

# run_raw's list of the Test structure health findings, muted, one "where: detail" line each
raw_health_findings() {
    local kind where detail
    while IFS=$'\t' read -r kind where detail; do
        # printf, not echo -e: a node id holds pytest's escapes (\n) as literal text
        printf '    %s- %s: %s%s\n' "$UI_GRAY" "$where" "$detail" "$UI_RESET"
    done < <(tail -n +2 <<< "$1")
}

# The examples runner's summary ends with "N unmet (reason[, reason])" when
# files declared a service (`# ci-requires:`) that was unreachable. Show that
# count on the Examples line with a warning mark and record it for the
# examples block of the skip summary. Returns 1 when nothing was unmet.
mark_examples_unmet() {
    local line_num="$1" label="$2" logfile="$3" timing_suffix="${4:-}"
    local clause
    clause=$(grep -oE '[0-9]+ unmet \([^)]*\)' "$logfile" 2>/dev/null | tail -1)
    [ -n "$clause" ] || return 1
    local count="${clause%% *}"
    local reasons="${clause#*(}"
    reasons="${reasons%)}"
    update_line "$line_num" "${UI_MARK_WARN}" "$label" " ${UI_GRAY}(${count} skipped: ${reasons})${UI_RESET}${timing_suffix}"
    [ -d "$STATUS_DIR" ] && printf '%s\t%s\n' "$count" "$reasons" >> "${STATUS_DIR}/example_skips"
    return 0
}

# Unified check runner - handles both main checks and subchecks
run_check() {
    local name="$1" cmd="$2" line_num="$3"
    local is_subcheck="${4:-false}" coverage_target="${5:-}"
    local fix_target="${6:-}" make_target="${7:-}"
    local check_id="${8:-$line_num}"

    local prefix=""
    [ "$is_subcheck" = true ] && prefix="  "

    # Update to running state
    update_line "$line_num" "${UI_MARK_RUNNING}" "${prefix}${name}" ""

    # For test subchecks, check if required directory exists first
    # This prevents hangs from pytest-xdist or unittest on non-existent directories
    if [ "$is_subcheck" = true ]; then
        # The leading space matches tests/ as a whole argument, not the tail of perf_tests/
        if [[ "$cmd" == *" tests/e2e"* ]] && [ ! -d "tests/e2e" ]; then
            update_line "$line_num" "${UI_MARK_PENDING}" "${prefix}${name}" " ${UI_GRAY}(no tests)${UI_RESET}"
            return 0
        elif [[ "$cmd" == *" tests/"* ]] && [ ! -d "tests" ]; then
            update_line "$line_num" "${UI_MARK_PENDING}" "${prefix}${name}" " ${UI_GRAY}(no tests)${UI_RESET}"
            return 0
        fi
    fi

    # Execute and capture output
    local tmpfile="${STATUS_DIR}/check-${check_id}.log"
    local exit_code=0
    local _start=$SECONDS
    local watch_pid=""
    if [[ "$cmd" == *" -m pytest "* ]] && [ "$HANG_DUMP_SECONDS" -gt 0 ]; then
        watch_slow_tests "$tmpfile" "$name" &
        watch_pid=$!
    fi
    eval "$(with_pytest_args "$cmd")" > "$tmpfile" 2>&1 || exit_code=$?
    if [ -n "$watch_pid" ]; then
        kill -TERM "$watch_pid" 2>/dev/null || true
        wait "$watch_pid" 2>/dev/null || true
    fi
    local _elapsed=$((SECONDS - _start))

    # Timing suffix appended to every result line for this check. Muted
    # below the noise threshold so the display stays clean — pre-test
    # lint checks that finish in a second or two aren't worth annotating.
    local timing_suffix=""
    if [ "$_elapsed" -ge 5 ]; then
        timing_suffix=" ${UI_GRAY}[${_elapsed}s]${UI_RESET}"
    fi

    # Check if cleanup happened (fail-fast triggered by another check)
    [ -d "$STATUS_DIR" ] || return 0

    # Handle result based on exit code
    case "$exit_code" in
        0)
            # Record skips for test subchecks (pytest output)
            # Skip coverage subcheck to avoid double-counting (it re-runs tests with --cov)
            if [ "$is_subcheck" = true ] && [[ "$name" != *"coverage"* ]] && grep -qE "^SKIPPED \[" "$tmpfile" 2>/dev/null; then
                record_skips "$name" "$tmpfile"
            fi

            # Warnings get rows below the checklist; in strict mode they also fail the check,
            # whose line then shows its usual text with the failure mark
            local warning_failure="" pass_mark="${UI_MARK_OK}"
            if ! check_warnings "$name" "$make_target" "$tmpfile"; then
                pass_mark="${UI_MARK_FAIL}"
            fi

            # A failed Examples check takes the failure line below, not the unmet warning line
            if [[ "$name" == "Examples" ]] && [ -z "$warning_failure" ] && mark_examples_unmet "$line_num" "${prefix}${name}" "$tmpfile" "$timing_suffix"; then
                :  # line carries the warning mark and skip count
            elif [ -n "$coverage_target" ]; then
                # Use appropriate parser based on check type
                local actual
                if [[ "$name" == *"Docstring"* ]]; then
                    actual=$(parse_docstring_coverage "$tmpfile")
                else
                    actual=$(parse_coverage "$tmpfile")
                fi
                # Format target to 1 decimal for consistent display
                local target_display=$(awk "BEGIN {printf \"%.1f\", int($coverage_target * 10) / 10}")
                if check_coverage_threshold "$actual" "$coverage_target"; then
                    update_line "$line_num" "$pass_mark" "${prefix}${name}" " ${UI_GRAY}(${actual}% ≥ ${target_display}%)${UI_RESET}${timing_suffix}"
                else
                    update_line "$line_num" "${UI_MARK_FAIL}" "${prefix}${name}" " ${UI_GRAY}(${actual}% < ${target_display}%)${UI_RESET}${timing_suffix}"
                    record_failure "$name" "$make_target" "" "$tmpfile" "Coverage: ${actual}% (target: ${target_display}%)${warning_failure:+; ${warning_failure}}"
                    return 1
                fi
            else
                update_line "$line_num" "$pass_mark" "${prefix}${name}" "${timing_suffix}"
            fi
            if [ -n "$warning_failure" ]; then
                record_failure "$name" "$make_target" "" "$tmpfile" "$warning_failure"
                return 1
            fi
            rm -f "$tmpfile"
            ;;
        1)  # For docstring check, exit code 1 means coverage below threshold
            if [[ "$name" == *"Docstring"* ]] && [ -n "$coverage_target" ]; then
                local actual=$(parse_docstring_coverage "$tmpfile")
                # Format target to 1 decimal for consistent display
                local target_display=$(awk "BEGIN {printf \"%.1f\", int($coverage_target * 10) / 10}")
                update_line "$line_num" "${UI_MARK_FAIL}" "${prefix}${name}" " ${UI_GRAY}(${actual}% < ${target_display}%)${UI_RESET}${timing_suffix}"
                record_failure "$name" "$make_target" "" "$tmpfile" "Coverage: ${actual}% (target: ${target_display}%)"
                return 1
            fi
            # Fall through to default failure handling for non-docstring checks
            update_line "$line_num" "${UI_MARK_FAIL}" "${prefix}${name}" "${timing_suffix}"
            record_failure "$name" "$make_target" "$fix_target" "$tmpfile"
            return 1
            ;;
        5)  # No tests collected
            update_line "$line_num" "${UI_MARK_PENDING}" "${prefix}${name}" " ${UI_GRAY}(no tests)${UI_RESET}${timing_suffix}"
            rm -f "$tmpfile"
            ;;
        42)  # Warning: findings that do not fail the build (EXIT_CODE_WARNING)
            # The check's "Warnings: <summary>" line, e.g. "9 dup, 22 dead"
            local warning_summary=$(sed -n 's/^Warnings: //p' "$tmpfile" 2>/dev/null | tail -1)
            if [ -n "$warning_summary" ]; then
                update_line "$line_num" "${UI_MARK_WARN}" "${prefix}${name}" " ${UI_GRAY}(${warning_summary}, run make ${make_target})${UI_RESET}${timing_suffix}"
                record_warning "$name" "$warning_summary"
            else
                update_line "$line_num" "${UI_MARK_WARN}" "${prefix}${name}" " ${UI_GRAY}(run make ${make_target})${UI_RESET}${timing_suffix}"
                record_warning "$name"
            fi
            rm -f "$tmpfile"
            # Return 0 - warnings don't fail the build in non-strict mode
            ;;
        *)  # Failure
            update_line "$line_num" "${UI_MARK_FAIL}" "${prefix}${name}" "${timing_suffix}"
            record_failure "$name" "$make_target" "$fix_target" "$tmpfile"
            return $exit_code
            ;;
    esac
    return 0
}

# === EXECUTION MODES ===

monitor_jobs() {
    local pids=("$@")
    local any_failed=false
    local remaining=${#pids[@]}

    # Use wait -n to wait for jobs by completion order, not launch order
    # This ensures fail-fast triggers immediately when ANY job fails
    while [ $remaining -gt 0 ]; do
        if ! wait -n 2>/dev/null; then
            any_failed=true
            if [ "$FAIL_FAST" = true ]; then
                # Stop the remaining checks, and everything they started, immediately
                stop_children
                break
            fi
        fi
        remaining=$((remaining - 1))
    done

    [ "$any_failed" = false ]
}

run_test_suite() {
    local line_num="$1"
    update_line "$line_num" "${UI_MARK_RUNNING}" "Test suite" ""

    if [ "$PARALLEL" = true ]; then
        # Run test subchecks in parallel (except performance tests - need isolated CPU)
        local pids=()
        local perf_subcheck=""
        for subcheck_def in "${TEST_SUBCHECKS[@]}"; do
            IFS='|' read -r subname submake subcmd coverage_target <<< "$subcheck_def"
            if [[ "$subname" == "Performance tests" ]]; then
                perf_subcheck="$subcheck_def"
                continue
            fi
            local subline=${SUBCHECK_LINES["$subname"]}
            run_test_subcheck "$subname" "$subcmd" "$subline" true "$coverage_target" "" "$submake" &
            pids+=($!)
        done
        monitor_jobs "${pids[@]}" || true

        # Run performance tests last (needs isolated CPU for accurate timing)
        if [ -n "$perf_subcheck" ]; then
            IFS='|' read -r subname submake subcmd coverage_target <<< "$perf_subcheck"
            local subline=${SUBCHECK_LINES["$subname"]}
            run_test_subcheck "$subname" "$subcmd" "$subline" true "$coverage_target" "" "$submake" || true
        fi
    else
        # Run test subchecks sequentially
        for subcheck_def in "${TEST_SUBCHECKS[@]}"; do
            IFS='|' read -r subname submake subcmd coverage_target <<< "$subcheck_def"
            local subline=${SUBCHECK_LINES["$subname"]}
            if ! run_test_subcheck "$subname" "$subcmd" "$subline" true "$coverage_target" "" "$submake"; then
                [ "$FAIL_FAST" = true ] && { update_line "$line_num" "${UI_MARK_FAIL}" "Test suite" ""; return 1; }
            fi
        done
    fi

    if [ -f "${STATUS_DIR}/failures" ]; then
        update_line "$line_num" "${UI_MARK_FAIL}" "Test suite" ""
        return 1
    else
        update_line "$line_num" "${UI_MARK_OK}" "Test suite" ""
        return 0
    fi
}

run_checks() {
    local any_failed=false
    local test_suite_line=""

    if [ "$PARALLEL" = true ]; then
        # Run ALL checks in parallel (except perf tests)
        local pids=()
        local perf_subcheck=""

        # Launch pre-test checks
        for check_def in "${CHECKS[@]}"; do
            IFS='|' read -r name make_target cmd fix_target <<< "$check_def"
            local line_num=${CHECK_LINES["$name"]}

            if [[ "$name" == "Test suite" ]]; then
                test_suite_line="$line_num"
                update_line "$line_num" "${UI_MARK_RUNNING}" "Test suite" ""
            else
                local parsed=$(parse_fix_target "$fix_target")
                local coverage_target="${parsed%%|*}"
                local actual_fix_target="${parsed#*|}"
                run_check "$name" "$cmd" "$line_num" false "$coverage_target" "$actual_fix_target" "$make_target" &
                pids+=($!)
            fi
        done

        # Launch test subchecks in parallel (except perf tests) - only if tests enabled
        if [ -n "$test_suite_line" ]; then
            for subcheck_def in "${TEST_SUBCHECKS[@]}"; do
                IFS='|' read -r subname submake subcmd coverage_target <<< "$subcheck_def"
                if [[ "$subname" == "Performance tests" ]]; then
                    perf_subcheck="$subcheck_def"
                    continue
                fi
                local subline=${SUBCHECK_LINES["$subname"]}
                run_test_subcheck "$subname" "$subcmd" "$subline" true "$coverage_target" "" "$submake" &
                pids+=($!)
            done
        fi

        # Wait for all parallel checks
        monitor_jobs "${pids[@]}" || any_failed=true

        # Run performance tests last (needs isolated CPU) - only if tests enabled
        if [ -n "$test_suite_line" ] && [ -n "$perf_subcheck" ]; then
            [ "$FAIL_FAST" = true ] && [ "$any_failed" = true ] && {
                update_line "$test_suite_line" "${UI_MARK_FAIL}" "Test suite" ""
                return 1
            }
            IFS='|' read -r subname submake subcmd coverage_target <<< "$perf_subcheck"
            local subline=${SUBCHECK_LINES["$subname"]}
            run_test_subcheck "$subname" "$subcmd" "$subline" true "$coverage_target" "" "$submake" || any_failed=true
        fi

        # Update test suite status - only if tests enabled
        if [ -n "$test_suite_line" ]; then
            if [ -f "${STATUS_DIR}/failures" ]; then
                update_line "$test_suite_line" "${UI_MARK_FAIL}" "Test suite" ""
            else
                update_line "$test_suite_line" "${UI_MARK_OK}" "Test suite" ""
            fi
        fi
    else
        # Sequential mode
        for check_def in "${CHECKS[@]}"; do
            IFS='|' read -r name make_target cmd fix_target <<< "$check_def"
            local line_num=${CHECK_LINES["$name"]}

            if [[ "$name" == "Test suite" ]]; then
                run_test_suite "$line_num" || { any_failed=true; [ "$FAIL_FAST" = true ] && break; }
            else
                local parsed=$(parse_fix_target "$fix_target")
                local coverage_target="${parsed%%|*}"
                local actual_fix_target="${parsed#*|}"
                run_check "$name" "$cmd" "$line_num" false "$coverage_target" "$actual_fix_target" "$make_target" || {
                    any_failed=true; [ "$FAIL_FAST" = true ] && break
                }
            fi
        done
    fi

    [ "$any_failed" = false ]
}

run_raw() {
    cd "$PROJECT_ROOT"

    local start_time=$(date +%s.%N)
    local failed=false
    local has_warnings=false

    local subchecks=()
    [ "$SUMMARY" = true ] && subchecks=("${TEST_SUBCHECKS[@]}") || subchecks=("${TEST_SUBCHECKS_RAW[@]}")

    # check.ci (--summary) applies make check's warning policy and coverage threshold;
    # check.raw runs every command plain
    local scan=plain
    if [ "$SUMMARY" = true ]; then
        scan=scan
    fi

    for check_def in "${CHECKS[@]}"; do
        IFS='|' read -r name make_target cmd fix_target <<< "$check_def"

        echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        echo "Running: $name"
        echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

        if [[ "$name" == "Test suite" ]]; then
            for subcheck_def in "${subchecks[@]}"; do
                IFS='|' read -r subname submake subcmd coverage_target <<< "$subcheck_def"
                echo "  → $subname"
                echo ""

                local sub_exit_code=0
                run_raw_check "$subname" "$subcmd" "$scan" "  " "" "" || sub_exit_code=$?
                if [ $sub_exit_code -eq "$EXIT_CODE_WARNING" ]; then
                    has_warnings=true
                elif [ $sub_exit_code -ne 0 ] && [ $sub_exit_code -ne 5 ]; then
                    failed=true
                    [ "$FAIL_FAST" = true ] && break 2
                fi
                echo ""
                # A raw target ends in .v (test.unit.v); the line follows the last report writer
                [ "$TEST_HEALTH" != false ] && health_reports_complete "${submake%.v}" || continue
                local health_exit_code=0
                run_raw_test_structure || health_exit_code=$?
                if [ $health_exit_code -eq "$EXIT_CODE_WARNING" ]; then
                    has_warnings=true
                elif [ $health_exit_code -ne 0 ]; then
                    failed=true
                fi
                echo ""
            done
        else
            # Parse fix_target for embedded coverage threshold (e.g., "docstring:95" -> "")
            local parsed=$(parse_fix_target "$fix_target")
            local actual_fix_target="${parsed#*|}"

            local cmd_exit_code=0
            run_raw_check "$name" "$cmd" "$scan" "" "$make_target" "$actual_fix_target" || cmd_exit_code=$?
            if [ $cmd_exit_code -eq "$EXIT_CODE_WARNING" ]; then
                has_warnings=true
            elif [ $cmd_exit_code -ne 0 ]; then
                failed=true
                [ "$FAIL_FAST" = true ] && break
            fi
            echo ""
        fi
    done

    local elapsed=$(printf "%.1f" $(echo "$(date +%s.%N) - $start_time" | bc))
    echo ""
    if [ "$failed" = true ]; then
        echo "${UI_MARK_FAIL} Some checks failed ${UI_GRAY}in ${elapsed}s${UI_RESET}"
        exit 1
    elif [ "$has_warnings" = true ]; then
        passed_with_warnings \
            "$(awk '{ n += $1 } END { print n + 0 }' "${STATUS_DIR}/raw-warnings" 2>/dev/null)" \
            "$elapsed"
    else
        echo "${UI_MARK_OK} All checks passed ${UI_GRAY}in ${elapsed}s${UI_RESET}"
    fi
}

# Run one check for run_raw and print its result: a check (indent "") or a test subcheck (indent
# "  "). With scan (check.ci), a copy of its output goes to a log; its warnings (see
# check_warnings) follow the result and, in strict mode (warnings_mode), fail the check. Without
# (check.raw), the plain command runs, so the outcome is the tools' own. Returns 0, 5 (a subcheck
# with no tests collected), EXIT_CODE_WARNING (passed with warnings, or a tool's own warning
# exit) or a failing code.
run_raw_check() {
    local name="$1" cmd="$2" scan="$3" indent="$4" make_target="$5" fix_target="$6"
    local log="${STATUS_DIR}/raw-check.log"
    local rc=0
    if [ "$scan" = scan ]; then
        set +e
        # -i: on Ctrl-C tee keeps passing output until the check closes the pipe, so what pytest
        # prints on its way out still reaches the terminal; stop_children ends the rest
        eval "$(with_pytest_args "$cmd")" 2>&1 | tee -i "$log"
        rc=${PIPESTATUS[0]}
        set -e
    else
        eval "$(with_pytest_args "$cmd")" || rc=$?
    fi

    local found="" note="" warnings=1
    if [ "$scan" = scan ] && [ "$rc" -eq 0 ]; then
        found=$(found_warnings "$log")
    fi
    if [ -n "$found" ]; then
        warnings=$(awk -F'\t' '{ n += $1 } END { print n }' <<< "$found")
        note=" (${warnings} warnings)"
        rc=$EXIT_CODE_WARNING
        case "$(warnings_mode "$log")" in
            warn) ;;
            strict) rc=1 ;;
            *) rc=1; note=" (${warnings} warnings; ${_MODE_UNREAD})" ;;
        esac
    fi
    [ "$rc" -ne "$EXIT_CODE_WARNING" ] || raw_warned "$warnings"
    if [ "$rc" -eq 5 ] && [ -n "$indent" ]; then
        echo "${indent}${UI_GRAY}[ ] $name (no tests)${UI_RESET}"
    elif [ "$rc" -eq 0 ]; then
        echo "${indent}${UI_MARK_OK} $name passed"
    elif [ "$rc" -eq "$EXIT_CODE_WARNING" ] && [ -z "$found" ]; then
        # A tool's own warning exit (cq in warn mode)
        echo "${indent}${UI_MARK_WARN} $name (warnings, run make ${make_target})"
    elif [ "$rc" -eq "$EXIT_CODE_WARNING" ]; then
        echo "${indent}${UI_MARK_WARN} $name passed${note}"
    else
        echo "${indent}${UI_MARK_FAIL} $name failed${note}"
        if [ -n "$fix_target" ]; then
            echo "${indent}  To fix: make $fix_target"
        fi
    fi
    local count kind message line_note
    while IFS=$'\t' read -r count kind message; do
        [ -n "$message" ] || continue
        line_note=$(warning_note "$kind" "$count")
        echo "${indent}  - ${message}${line_note:+ ${line_note}}"
    done <<< "$found"
    return "$rc"
}

# === MAIN ===

main() {
    cd "$PROJECT_ROOT"
    rm -rf "$KEPT_LOG_DIR"

    [ "$RAW" = true ] && { run_raw; return $?; }

    # The lines under Test suite: the subchecks, with Test structure health after the pytest
    # ones, before Examples
    local subline_names=() subname
    for subcheck_def in "${TEST_SUBCHECKS[@]}"; do
        IFS='|' read -r subname _ _ _ <<< "$subcheck_def"
        if [ "$subname" = "Examples" ] && [ "$TEST_HEALTH" != false ]; then
            subline_names+=("$HEALTH_NAME")
        fi
        subline_names+=("$subname")
    done
    if [ "$TEST_HEALTH" != false ] && [[ " ${subline_names[*]} " != *" ${HEALTH_NAME} "* ]]; then
        subline_names+=("$HEALTH_NAME")
    fi

    # Calculate line numbers for cursor positioning
    local current_line=1
    for check_def in "${CHECKS[@]}"; do
        IFS='|' read -r name _ _ _ <<< "$check_def"
        CHECK_LINES["$name"]=$current_line
        current_line=$((current_line + 1))

        if [[ "$name" == "Test suite" ]]; then
            for subname in "${subline_names[@]}"; do
                SUBCHECK_LINES["$subname"]=$current_line
                current_line=$((current_line + 1))
            done
        fi
    done
    TOTAL_LINES=$current_line

    # Print initial checkboxes, kept as each line's text until a check redraws it
    local text
    for check_def in "${CHECKS[@]}"; do
        IFS='|' read -r name _ _ _ <<< "$check_def"
        text=$(printf "%b  %s" "$UI_MARK_PENDING" "$name")
        printf "%s\n" "$text"
        remember_line "${CHECK_LINES[$name]}" "$text"

        if [[ "$name" == "Test suite" ]]; then
            for subname in "${subline_names[@]}"; do
                text=$(printf "%b    %s" "$UI_MARK_PENDING" "$subname")
                printf "%s\n" "$text"
                remember_line "${SUBCHECK_LINES[$subname]}" "$text"
            done
        fi
    done

    # Hide cursor during updates
    tput civis 2>/dev/null || printf "\033[?25l"

    local start_time=$(date +%s.%N)
    local success=true

    run_checks || success=false

    check_interrupted
    close_display

    # Show cursor and display results
    tput cnorm 2>/dev/null || printf "\033[?25h"
    reprint_display
    local elapsed=$(printf "%.1f" $(echo "$(date +%s.%N) - $start_time" | bc))

    # The report below the checklist, each block ending in a blank line, then the result: the
    # result is always the last line
    echo ""
    display_failures
    display_slow_logs
    display_skip_summary
    display_notes
    if [ "$success" = false ]; then
        local failure_count=$(wc -l < "${STATUS_DIR}/failures" 2>/dev/null || echo "1")
        echo -e "${UI_MARK_FAIL} ${UI_RED}${failure_count} check(s) failed${UI_RESET} ${UI_GRAY}after ${elapsed}s${UI_RESET}"
        exit 1
    elif [ -f "${STATUS_DIR}/warnings" ]; then
        # The warnings of every check that warned, each counting the warnings it recorded
        passed_with_warnings \
            "$(awk -F'|' '{n += ($3 == "" ? 1 : $3)} END {print n + 0}' "${STATUS_DIR}/warnings")" \
            "$elapsed"
    else
        echo -e "${UI_MARK_OK} All checks passed ${UI_GRAY}in ${elapsed}s${UI_RESET}"
    fi
}

main "$@"
