#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# Run runtime_stress.py on every supported Python version, against this
# checkout. Each version gets an environment of its own, made by uv with the
# package's dependencies, under $INFRA_STRESS_ENVS (default: a directory
# in $TMPDIR), and kept for the next run.
#
#   runtime_stress_all.sh                    # "all" on every version
#   runtime_stress_all.sh service -n 10000   # one command, its arguments
#   INFRA_STRESS_PYTHONS="3.13 3.14" runtime_stress_all.sh
#
# Exits 1 if a command failed on any version.

set -u

# -P: the script may be reached through a symlink (scripts -> appinfra/scripts)
here="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd -P "$here/../.." && pwd -P)"
envs="${INFRA_STRESS_ENVS:-${TMPDIR:-/tmp}/appinfra-runtime-stress}"
pythons="${INFRA_STRESS_PYTHONS:-3.11 3.12 3.13 3.14}"

# Ctrl-C ends the whole run, not the version under way alone: the script it
# interrupts handles the signal and exits by itself, so the loop would go on
trap 'echo "interrupted"; exit 130' INT TERM

failed=0
for version in $pythons; do
    env="$envs/py$version"
    # .ready marks an environment whose install finished
    if [ ! -e "$env/.ready" ]; then
        uv venv --quiet --clear --python "$version" "$env" &&
            uv pip install --quiet --python "$env/bin/python" "$root" &&
            touch "$env/.ready" || {
            echo "Python $version: no environment (uv could not make it)"
            failed=1
            continue
        }
    fi
    # At info: a result line for each command, without the script's progress
    # (debug); -l among the arguments, coming later, overrides it
    "$env/bin/python" "$here/runtime_stress.py" -l info "$@" || failed=1
done
exit "$failed"
