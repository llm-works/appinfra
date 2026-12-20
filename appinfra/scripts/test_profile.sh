#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# make test.profile: the tests make check runs, but for the performance tests, one pytest run
# after another, with check_pytest/pytest_profile.py recording each; profile_report.py reports
# where each run's wall-clock time went.
#
# First the coverage run, built as check.sh builds it, from the same settings: markers
# (APPINFRA_PYTEST_COVERAGE_MARKERS), workers (APPINFRA_PYTEST_COVERAGE_WORKERS), plugins,
# coverage tracer and APPINFRA_PYTEST_ARGS. Then each suite those markers leave out (all of them
# with the coverage threshold at 0), on APPINFRA_PYTEST_CHECK_WORKERS. make check runs these side
# by side; here each has the machine to itself.
#
# Usage: test_profile.sh [--top N]   (run via make test.profile, which exports the settings)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_settings.sh
. "${SCRIPT_DIR}/_settings.sh"
appinfra_trim_settings

PYTHON="${PYTHON:-$(command -v python3)}"
PROJECT_ROOT="${APPINFRA_DEV_PROJECT_ROOT:-$(dirname "$SCRIPT_DIR")}"
PROFILE_DIR="${PROJECT_ROOT}/.build/profile"
NPROC=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 8)

PKG_NAME="$(appinfra_setting APPINFRA_DEV_PKG_NAME appinfra package)" || exit 2
COVERAGE_TARGET="$(appinfra_setting APPINFRA_PYTEST_COVERAGE_THRESHOLD 80 percent)" || exit 2
COVERAGE_WORKERS="$(appinfra_setting APPINFRA_PYTEST_COVERAGE_WORKERS 0.5 share)" || exit 2
CHECK_WORKERS="$(appinfra_setting APPINFRA_PYTEST_CHECK_WORKERS 0.25 share)" || exit 2
BOUND_SUITES="$(appinfra_setting APPINFRA_PYTEST_BOUND_SUITES "" suites)" || exit 2
PYTEST_ARGS="$(appinfra_pytest_args APPINFRA_PYTEST_ARGS)" || exit 2
MARKERS="${APPINFRA_PYTEST_COVERAGE_MARKERS:-unit}"
# Test structure health (false, warn or strict, as check.sh reads it): when on, the runs that
# write its reports in make check do here too, into their own run's directory
HEALTH="$(printf '%s' "${APPINFRA_DEV_TEST_HEALTH:-false}" | tr '[:upper:]' '[:lower:]')"

export PYTHONPATH="${SCRIPT_DIR}/check_pytest${PYTHONPATH:+:${PYTHONPATH}}"
export APPINFRA_PYTEST_HANG_DUMP_SECONDS="${APPINFRA_PYTEST_HANG_DUMP_SECONDS:-120}"

read -ra plugins <<< "$(appinfra_check_pytest_plugins)"
read -ra extra <<< "$PYTEST_ARGS"
status=0

# profile TITLE NAME SUITE SHARE ENV... -- PYTEST_ARGS...: one profiled pytest run, its files in
# PROFILE_DIR/NAME. ${a[@]+...}: an empty array is an unbound variable to set -u in bash 3.2
profile() {
    local title="$1" name="$2" suite="$3" share="$4" cmd=(env "_APPINFRA_CHECK_PYTEST_SUITE=$3")
    shift 4
    while [ "$1" != -- ]; do cmd+=("$1"); shift; done
    shift
    case " $HEALTH_TARGETS " in
        *" test.$name "*)
            [ "$HEALTH" = false ] ||
                cmd+=("_APPINFRA_CHECK_SUITE_HEALTH_DIR=${PROFILE_DIR}/${name}/suite-health")
            ;;
    esac
    cmd+=("$PYTHON" -m pytest "$@" "${plugins[@]}" -p pytest_profile -q -rEfs)
    cmd+=(-n "$(appinfra_worker_count "$share" "$NPROC")" --dist=worksteal)
    cmd+=(${extra[@]+"${extra[@]}"})
    "$PYTHON" "${SCRIPT_DIR}/profile_report.py" --dir "${PROFILE_DIR}/${name}" \
        --title "$title" ${top[@]+"${top[@]}"} -- "${cmd[@]}" || status=$?
    echo
}

covered="$(appinfra_folded_suites "$COVERAGE_TARGET" "$MARKERS")"
HEALTH_TARGETS="$(appinfra_health_targets "$covered")"

top=("$@")
cd "$PROJECT_ROOT"
rm -rf "$PROFILE_DIR"
mkdir -p "$PROFILE_DIR"
echo "*" > "${PROFILE_DIR}/.gitignore"

if awk "BEGIN {exit !($COVERAGE_TARGET > 0)}"; then
    # The coverage settings go on the command, as check.sh passes them: the coverage data file
    # and, where sys.monitoring can measure the run, COVERAGE_CORE=sysmon (coverage_core.py)
    cov_env=("COVERAGE_FILE=${PROFILE_DIR}/coverage/data")
    core="$("$PYTHON" "${SCRIPT_DIR}/coverage_core.py" 2>/dev/null)" || core=""
    [ -z "$core" ] || cov_env+=("$core")
    markers=()
    [ -z "$MARKERS" ] || markers=(-m "$MARKERS")
    profile "Coverage: ${MARKERS:-every suite}" coverage cov "$COVERAGE_WORKERS" \
        "${cov_env[@]}" -- tests/ ${markers[@]+"${markers[@]}"} \
        "--cov=${PKG_NAME}" --cov-report=term
fi

found=" $(appinfra_suite_markers | tr '\n' ' ') "
for suite in unit integration e2e security; do
    case " $covered " in *" $suite "*) continue ;; esac
    path="tests/"
    case " ${BOUND_SUITES//[[:space:]]/ } " in
        *" $suite "*) path="tests/$suite/"; appinfra_has_test_files "$path" || continue ;;
        *) case "$found" in *" $suite "*) ;; *) continue ;; esac ;;
    esac
    profile "Suite: ${suite}" "$suite" "$suite" "$CHECK_WORKERS" -- "$path" -m "$suite"
done
exit "$status"
