# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# _settings.sh — helpers for appinfra's scripts (sourced, not run)
#
# One rule for every on/off setting, the same as Makefile.config's and
# appinfra/ui/_env.py's: true, 1, y, yes turn it on; false, 0, n, no turn it
# off; any case; surrounding whitespace ignored; unset takes the default;
# anything else, empty included, is an error.

# appinfra_trim VALUE: prints VALUE without leading or trailing whitespace.
appinfra_trim() {
    local value="$1"
    value="${value#"${value%%[![:space:]]*}"}"
    printf '%s' "${value%"${value##*[![:space:]]}"}"
}

# appinfra_trim_settings: trims every APPINFRA_* variable in place. make keeps
# the spaces before a trailing comment (APPINFRA_X ?= true  # note) and
# exports the value as written.
appinfra_trim_settings() {
    local name
    for name in ${!APPINFRA_@}; do
        printf -v "$name" '%s' "$(appinfra_trim "${!name}")"
    done
}

# appinfra_bool NAME DEFAULT: prints true or false for the variable NAME, or
# prints an error to stderr and returns 2.
appinfra_bool() {
    local name="$1" value
    value="$(appinfra_trim "${!name-$2}" | tr '[:upper:]' '[:lower:]')"
    case "$value" in
        true|1|y|yes) echo true ;;
        false|0|n|no) echo false ;;
        *)
            echo "Error: $name=${!name:-} is not a boolean: use true, 1, y, yes or false, 0, n, no" >&2
            return 2
            ;;
    esac
}

# appinfra_setting NAME DEFAULT TYPE: prints the variable NAME's value, DEFAULT
# when it is unset, or prints an error to stderr and returns 2 when the value is
# not of TYPE. check.sh puts these values into the commands it runs, so no type
# admits anything the shell would read as syntax:
#   percent     a number from 0 to 100, e.g. 80 or 95.5 (as Makefile.config's)
#   package     a Python identifier: the package's directory
#   decorators  dotted names separated by whitespace, e.g. router.get; may be empty
#   rules       ruff rule codes separated by commas, e.g. C90,SIM; empty or false: none
#   suites      suite names (unit integration e2e security performance) separated by
#               whitespace; may be empty
#   share       a worker share: a fraction below 1, e.g. 0.25 or .5 (that share of the
#               CPUs), or a whole number above 0, e.g. 8 (that many workers)
appinfra_setting() {
    local name="$1" kind="$3" value pattern what
    local dotted='[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*'
    value="${!name-$2}"
    case "$kind" in
        percent) pattern='^([0-9]{1,2}(\.[0-9]+)?|100(\.0+)?)$'
            what='a percent: use a number from 0 to 100, e.g. 80 or 95.5' ;;
        package) pattern='^[A-Za-z_][A-Za-z0-9_]*$'
            what='a package name: use a Python identifier, e.g. mypkg' ;;
        decorators) pattern="^[[:space:]]*(${dotted}([[:space:]]+${dotted})*)?[[:space:]]*\$"
            what='a list of decorator names: use dotted names separated by spaces, e.g. router.get' ;;
        rules) pattern='^(false|[A-Z]+[0-9]*(,[A-Z]+[0-9]*)*)?$'
            what='a list of ruff rule codes: use codes separated by commas, e.g. C90,SIM, or false' ;;
        suites) local suite='(unit|integration|e2e|security|performance)'
            pattern="^[[:space:]]*(${suite}([[:space:]]+${suite})*)?[[:space:]]*\$"
            what='a list of suites: use unit, integration, e2e, security or performance separated by spaces, e.g. e2e security' ;;
        share) pattern='^(0?\.[0-9]*[1-9][0-9]*|[1-9][0-9]*)$'
            what='a worker share: use a fraction below 1 for a share of the CPUs, e.g. 0.25, or a whole number of workers, e.g. 8' ;;
        *) echo "Error: unknown setting type: $kind" >&2
            return 2 ;;
    esac
    if ! [[ "$value" =~ $pattern ]]; then
        echo "Error: $name=$value is not $what" >&2
        return 2
    fi
    printf '%s' "$value"
}

# appinfra_worker_count SHARE CPUS: prints the worker count for a share (a value
# appinfra_setting accepted as a share): a whole number as it is; a fraction, that
# share of CPUS, at least 2.
appinfra_worker_count() {
    case "$1" in
        *.*) awk -v cpus="$2" -v share="$1" 'BEGIN { n = int(cpus * share); print (n > 2 ? n : 2) }' ;;
        *) echo "$1" ;;
    esac
}

# appinfra_pytest_args NAME: prints the variable NAME's value, pytest arguments,
# or prints an error to stderr and returns 2 when one is an xdist worker option.
# The arguments come after check.sh's own, so -n there would override the
# worker counts check.sh sets from APPINFRA_PYTEST_CHECK_WORKERS and
# APPINFRA_PYTEST_COVERAGE_WORKERS, and the serial performance run's -n 1. Makefile.pytest checks the same options for make test*
# (_APPINFRA_PYTEST_WORKER_OPTS), whose workers come from APPINFRA_PYTEST_WORKERS.
appinfra_pytest_args() {
    local name="$1" arg
    local -a args
    read -ra args <<< "${!name-}"
    for arg in "${args[@]}"; do
        case "$arg" in
            -n*|--numprocesses*|--maxprocesses*|--dist*)
                echo "Error: $name=${!name} sets xdist workers ($arg): make check sets its own worker counts; remove it, and set APPINFRA_PYTEST_CHECK_WORKERS or APPINFRA_PYTEST_COVERAGE_WORKERS instead" >&2
                return 2
                ;;
        esac
    done
    printf '%s' "${!name-}"
}

# appinfra_check_pytest_plugins [SUITE]: prints the -p options that load check_pytest/'s plugins
# into make check's pytest run of SUITE (check.sh's suite names: cov, unit, perf, ...); make
# test.profile (test_profile.sh) loads the same ones. The performance run does without
# pytest_gc_freeze: it collects few tests, its conftest freezes around each one, and its
# measurements are the ones a changed heap would disturb. The pytest_cov_* plugins act only in
# a run with coverage. The options, for a command that eval runs, also ignore one warning.
appinfra_check_pytest_plugins() {
    local plugins="-p pytest_hang -p pytest_exit_warnings"
    plugins+=" -p pytest_cov_precombine -p pytest_cov_analyze_once"
    [ "${1:-}" = perf ] || plugins+=" -p pytest_gc_freeze"
    # Runs side by side clean up the same old temp folders, and pytest warns when one gets in
    # another's way, which fails a strict project's run (pytest-dev/pytest#15435). Drop this
    # once the oldest supported pytest is 9.2.1, which has the fix.
    plugins+=" -W 'ignore:(rm_rf) error removing:pytest.PytestWarning'"
    printf '%s' "$plugins"
}

# appinfra_folded_suites THRESHOLD MARKERS: prints the standalone suites (unit integration e2e
# security) that make check's coverage run, with marker expression MARKERS, takes in, so that
# they need no run of their own:
#   ""            → coverage runs all tests → every standalone suite
#   "<name>"      → that suite, if it is a standalone one
#   "<a> or <b>…" → each named standalone suite
# Anything else (`and`, `not`, parens, unknown names) → none. Performance is never folded: it
# runs alone for accurate timing. None either when THRESHOLD is 0: coverage does not run, and a
# suite folded into it would not run at all.
appinfra_folded_suites() {
    local markers="$2" standalone="unit integration e2e security" folded="" m
    awk "BEGIN {exit !($1 > 0)}" 2>/dev/null || return 0
    if [ -z "$markers" ]; then
        printf '%s' "$standalone"
    elif [[ "$markers" =~ ^[a-z0-9_]+([[:space:]]+or[[:space:]]+[a-z0-9_]+)*$ ]]; then
        for m in $(echo "$markers" | sed -E 's/[[:space:]]+or[[:space:]]+/ /g'); do
            case " $standalone " in *" $m "*) folded="${folded:+$folded }$m" ;; esac
        done
        printf '%s' "$folded"
    fi
}

# appinfra_health_targets FOLDED: prints the make targets of make check's runs that write the
# test-health reports, given the suites coverage takes in (appinfra_folded_suites): the runs that
# execute unit, integration or e2e tests. Each records the placement of the tests it runs, and
# what its unit tests did (appinfra/_suite_behavior.py), with the fixtures they share. That is
# the coverage run (test.coverage) for the suites it folds, and the suite's own run (test.<suite>)
# for the rest.
appinfra_health_targets() {
    local suite targets=""
    for suite in unit integration e2e; do
        case " $1 " in
            *" $suite "*) case " $targets " in *" test.coverage "*) ;; *) targets="$targets test.coverage" ;; esac ;;
            *) targets="$targets test.$suite" ;;
        esac
    done
    printf '%s' "${targets# }"
}

# appinfra_has_test_files DIR: succeeds when DIR holds a .py file other than
# __init__.py and conftest.py, at any depth. Any such file counts, whatever the
# project's python_files: a wrongly counted directory costs a pytest run, a
# missed one would skip its tests. _APPINFRA_SUITE_RUN in make/Makefile.pytest
# applies the same find.
appinfra_has_test_files() {
    [ -n "$(find "$1" -name '*.py' ! -name __init__.py ! -name conftest.py \
        -print -quit 2>/dev/null)" ]
}

# appinfra_suite_path SUITE BOUND FOUND: prints the path make check's run of SUITE collects from,
# or fails when the suite has no tests. A suite in BOUND (APPINFRA_PYTEST_BOUND_SUITES) collects
# from tests/<suite>/ alone and has tests when that directory holds test files; the suite plugin
# stops a run that finds one of its tests elsewhere. Any other suite collects the whole tree,
# tests/, for its marker, and has tests when FOUND (appinfra_suite_markers' names) holds it.
appinfra_suite_path() {
    case " ${2//[[:space:]]/ } " in
        *" $1 "*) appinfra_has_test_files "tests/$1/" && printf '%s' "tests/$1/" ;;
        *) case " ${3//[[:space:]]/ } " in *" $1 "*) printf '%s' tests/ ;; *) return 1 ;; esac ;;
    esac
}

# appinfra_suite_markers: prints the markers named in the test files under
# tests/ and the name of each directory under tests/ that holds test files, one
# per line. A suite directory (tests/<suite>/) gives its tests the suite's
# marker without naming it. Markers applied otherwise by a
# pytest_collection_modifyitems hook are missed.
appinfra_suite_markers() {
    {
        grep -rhoE 'pytest\.mark\.[a-z_][a-z0-9_]*' tests/ --include='*.py' 2>/dev/null \
            | cut -d. -f3
        local dir
        for dir in tests/*/; do
            appinfra_has_test_files "$dir" && basename "$dir"
        done
    } | sort -u || true
}
