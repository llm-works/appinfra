#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# make test.profile: the tests make check runs, but for the performance tests, one pytest run
# after another, with check_pytest/pytest_profile.py recording each; profile_report.py reports
# where each run's wall-clock time went.
#
# First the coverage run, built as check.sh builds it, from the same settings: markers
# (APPINFRA_PYTEST_COVERAGE_MARKERS), workers (APPINFRA_PYTEST_COVERAGE_WORKERS), plugins,
# coverage tracer, test-health reports and APPINFRA_PYTEST_ARGS. Then each suite those markers
# leave out (all of them with the coverage threshold at 0), on APPINFRA_PYTEST_CHECK_WORKERS. make
# check runs these side by side; here each has the machine to itself.
#
# Usage: test_profile.sh [-c|--cores N] [RUN...]   (via make test.profile, which exports the
# settings and passes APPINFRA_DEV_TEST_PROFILE_ARGS)
#   RUN         coverage (the coverage run, as above) or a suite: unit, integration, e2e,
#               security, run on its own even where coverage takes it in. None: as above.
#   -c, --cores at most N workers for each run (1: one xdist worker)

set -euo pipefail

usage() {
    echo "Usage: $(basename "$0") [-c|--cores N] [coverage|unit|integration|e2e|security]..." >&2
    exit 2
}

CORES=""
RUNS=""
while [ $# -gt 0 ]; do
    case "$1" in
        -c | --cores) [[ "${2:-}" =~ ^[1-9][0-9]*$ ]] || usage; CORES="$2"; shift 2 ;;
        coverage | unit | integration | e2e | security) RUNS="$RUNS $1"; shift ;;
        *) usage ;;
    esac
done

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

PLUGINS="$(appinfra_check_pytest_plugins)"
status=0

# profile TITLE NAME SUITE SHARE ENV ARGS: one profiled pytest run, its files in PROFILE_DIR/NAME;
# ENV (assignments) and ARGS (pytest's) are shell text. The command is evaluated as check.sh
# evaluates its own, so PYTHON and APPINFRA_PYTEST_ARGS may hold a ~ path, arguments or quotes.
# Exit 5, no tests selected, is no failure, as in make check. --cores caps the share's workers.
profile() {
    local name="$2" env="$5" rc=0 workers
    workers="$(appinfra_worker_count "$4" "$NPROC")"
    [ -z "$CORES" ] || [ "$workers" -le "$CORES" ] || workers="$CORES"
    case " $HEALTH_TARGETS " in
        *" test.$name "*)
            [ "$HEALTH" = false ] ||
                env+="_APPINFRA_CHECK_SUITE_HEALTH_DIR=$(printf '%q' "${PROFILE_DIR}/${name}/suite-health") "
            ;;
    esac
    eval "${PYTHON} $(printf '%q ' "${SCRIPT_DIR}/profile_report.py" --dir "${PROFILE_DIR}/${name}" \
        --title "$1") -- env ${env}_APPINFRA_CHECK_PYTEST_SUITE=$3 \
        ${PYTHON} -m pytest $6 ${PLUGINS} -p pytest_profile -q -rEfs \
        -n ${workers} --dist=worksteal ${PYTEST_ARGS}" || rc=$?
    [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ] || status=$rc
    echo
}

# No runs named: make check's, the coverage run (if on) and the suites it leaves out
chosen="$RUNS"
if [ -z "$chosen" ]; then
    covered="$(appinfra_folded_suites "$COVERAGE_TARGET" "$MARKERS")"
    if awk "BEGIN {exit !($COVERAGE_TARGET > 0)}"; then chosen="coverage"; fi
    for suite in unit integration e2e security; do
        case " $covered " in *" $suite "*) ;; *) chosen="$chosen $suite" ;; esac
    done
fi
# The test-health reports come from the runs that write them in make check: the coverage run for
# the suites its markers take in, and unit, integration and e2e run on their own
in_coverage="$(appinfra_folded_suites 1 "$MARKERS")"
HEALTH_TARGETS="$(appinfra_health_targets "$in_coverage") $(appinfra_health_targets "")"

cd "$PROJECT_ROOT"
rm -rf "$PROFILE_DIR"
mkdir -p "$PROFILE_DIR"
echo "*" > "${PROFILE_DIR}/.gitignore"

found=" $(appinfra_suite_markers | tr '\n' ' ') "
for run in coverage unit integration e2e security; do
    case " $chosen " in *" $run "*) ;; *) continue ;; esac
    if [ "$run" = coverage ]; then
        # The coverage settings go on the command, as check.sh passes them: the coverage data
        # file and, where sys.monitoring can measure the run, COVERAGE_CORE=sysmon
        core="$(eval "${PYTHON} $(printf '%q' "${SCRIPT_DIR}/coverage_core.py")" 2>/dev/null)" ||
            core=""
        markers=""
        [ -z "$MARKERS" ] || markers="-m $(printf '%q' "$MARKERS")"
        profile "Coverage: ${MARKERS:-every suite}" coverage cov "$COVERAGE_WORKERS" \
            "${core:+$core }COVERAGE_FILE=$(printf '%q' "${PROFILE_DIR}/coverage/data") " \
            "tests/ ${markers} --cov=${PKG_NAME} --cov-report=term"
        continue
    fi
    if ! path="$(appinfra_suite_path "$run" "$BOUND_SUITES" "$found")"; then
        # Named, so said; make check's own selection skips a suite without tests quietly
        [ -z "$RUNS" ] || echo "Suite: ${run}: no tests"
        continue
    fi
    # check.sh's name for the suite's run (its _standalone_suite calls): pg test schemas use it
    case "$run" in integration) id=integ ;; security) id=sec ;; *) id="$run" ;; esac
    profile "Suite: ${run}" "$run" "$id" "$CHECK_WORKERS" "" "$path -m $run"
done
exit "$status"
