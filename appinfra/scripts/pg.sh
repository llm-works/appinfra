#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# pg.sh — PostgreSQL lifecycle dispatcher
#
# Single entry point for pg operations, invoked by both Makefile.pg shims
# (repo cloners) and the `appinfra pg` CLI (wheel installers). All inputs
# arrive via env — no positional-arg channel — so the caller layer owns
# YAML parsing and flag parsing, and this script owns execution.
#
# Usage:
#   pg.sh <cmd> [args]
#
# Wire-protocol env vars (internal; caller sets before exec):
#   _APPINFRA_PG_CONTAINER_NAME     container --name for the pg server
#   _APPINFRA_PG_VERSION            postgres major version (e.g. 18)
#   _APPINFRA_PG_HOST               connection host
#   _APPINFRA_PG_PORT               primary connection port
#   _APPINFRA_PG_PORT_R             standby port (only when _APPINFRA_PG_REPLICA_ENABLED=true)
#   _APPINFRA_PG_USER               postgres user
#   _APPINFRA_PG_BIND               host address the published ports listen on (default 127.0.0.1)
#   _APPINFRA_PG_PASS               password of _APPINFRA_PG_USER; empty = trust, set = scram
#   _APPINFRA_PG_REPLICA_ENABLED    "true" enables replica-aware behavior
#   _APPINFRA_PG_IMAGE              pre-resolved container image (e.g. docker.io/postgres:18)
#   _APPINFRA_PG_MAX_CONNECTIONS    postgres_conf: max_connections (optional)
#   _APPINFRA_PG_SHARED_PRELOAD_LIBRARIES  postgres_conf: shared_preload_libraries (optional)
#   _APPINFRA_PG_WORK_MEM           postgres_conf: work_mem (optional)
#   _APPINFRA_PG_AUTOVACUUM         postgres_conf: autovacuum (optional)
#   _APPINFRA_PG_DATABASES          space-separated databases the `clean` verb drops
#   _APPINFRA_PG_MODE               "single" | "repl" — target mode for `up` / `reboot`
#   _APPINFRA_PG_WAIT               "0" to skip readiness/teardown wait on up/down/reboot
#   _APPINFRA_PG_WAIT_TIMEOUT       wait-up / wait-down loop timeout in seconds (default 30)
#   APPINFRA_CONTAINER_CMD       container runtime (docker/podman); default docker
#   APPINFRA_COMPOSE_CMD         compose runtime (docker compose / podman compose); default docker compose
#
# The `_APPINFRA_PG_*` prefix marks these as an internal wire protocol between the
# caller layer and pg.sh — subject to change, not part of the public
# APPINFRA_PG_* / INFRA_PGSERVER_* user-facing configuration surface.

# All _APPINFRA_PG_* / APPINFRA_* vars are supplied by the caller (Makefile shim or
# `appinfra pg` CLI), not assigned here — silence "may not be assigned" hints.
# shellcheck disable=SC2153

set -euo pipefail

# ---------------------------------------------------------------------------
# Shared: color codes + status marks (see appinfra/scripts/_ui.sh)
# ---------------------------------------------------------------------------

# shellcheck source=./_ui.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_ui.sh"

# ---------------------------------------------------------------------------
# Shared: container / compose helpers
# ---------------------------------------------------------------------------

_pg_script_dir() {
    cd "$(dirname "${BASH_SOURCE[0]}")" && pwd
}

_pg_compose_yaml() {
    # $1 = single|repl
    local script_dir
    script_dir="$(_pg_script_dir)"
    if [ "$1" = "repl" ]; then
        echo "${script_dir}/docker/pg/docker-compose.repl.yaml"
    else
        echo "${script_dir}/docker/pg/docker-compose.single.yaml"
    fi
}

_pg_container_runtime() {
    echo "${APPINFRA_CONTAINER_CMD:-docker}"
}

_pg_ensure_runtime() {
    # Verify the container runtime resolves to an executable on PATH so we can
    # emit actionable install guidance instead of a cryptic
    # `command not found` from the first ${runtime} invocation.
    local runtime explicit
    runtime="$(_pg_container_runtime)"
    if command -v "${runtime}" >/dev/null 2>&1; then
        return 0
    fi
    explicit="${APPINFRA_CONTAINER_CMD:-}"
    if [ -n "${explicit}" ]; then
        printf '%b' "${UI_RED}pg.sh: APPINFRA_CONTAINER_CMD='${explicit}' but '${explicit}' is not on PATH.${UI_RESET}\n" >&2
        local other=""
        if [ "${explicit}" = "podman" ] && command -v docker >/dev/null 2>&1; then other="docker"; fi
        if [ "${explicit}" = "docker" ] && command -v podman >/dev/null 2>&1; then other="podman"; fi
        if [ -n "${other}" ]; then
            echo "Hint: '${other}' is available — set APPINFRA_CONTAINER_CMD=${other} or unset it to auto-detect." >&2
        fi
        return 2
    fi
    # Default "docker" not found; check if podman is available before
    # printing install guidance (avoid "no runtime" when one exists).
    if command -v podman >/dev/null 2>&1; then
        cat >&2 <<'MSG'
pg.sh: 'docker' not found, but 'podman' is available.

Set the runtime explicitly:
  export APPINFRA_CONTAINER_CMD=podman

Or install docker if you prefer it over podman.
MSG
        return 2
    fi
    cat >&2 <<'MSG'
pg.sh: no container runtime found on PATH.

pg requires podman (preferred) or docker to manage the PostgreSQL
container. Install one:

  Linux (Fedora/RHEL):    sudo dnf install podman
  Linux (Debian/Ubuntu):  sudo apt install podman
  macOS:                  brew install podman
                          (then: podman machine init && podman machine start)

Or set APPINFRA_CONTAINER_CMD to point at an installed binary if it lives
under a non-standard name.
MSG
    return 2
}

_pg_bind() {
    echo "${_APPINFRA_PG_BIND:-127.0.0.1}"
}

_pg_is_loopback() {
    # $1 = address; true when only this machine can reach it
    case "$1" in
        127.* | ::1 | localhost) return 0 ;;
        *) return 1 ;;
    esac
}

_pg_publish_host() {
    # The bind address as compose's ports syntax takes it: IPv6 in brackets.
    local bind
    bind="$(_pg_bind)"
    case "${bind}" in
        *:*) echo "[${bind}]" ;;
        *) echo "${bind}" ;;
    esac
}

_pg_hba_file() {
    # The pg_hba.conf every server mounts: trust without a password, scram
    # for connections through the published ports with one. Shipped next to
    # this script, so it resolves the same from any project directory.
    local auth="trust"
    [ -n "${_APPINFRA_PG_PASS:-}" ] && auth="scram"
    echo "$(_pg_script_dir)/docker/pg/pg_hba.${auth}.conf"
}

_pg_warn_open_bind() {
    local bind
    bind="$(_pg_bind)"
    if ! _pg_is_loopback "${bind}" && [ -z "${_APPINFRA_PG_PASS:-}" ]; then
        ui_warn "pgserver.bind is ${bind}: other hosts reach the server without a password; set pgserver.pass (INFRA_PGSERVER_PASS) to require one"
    fi
}

_pg_warn_unsynced_password() {
    # Started without waiting: the role's password can only be set on a ready
    # server; a new volume has it from initialization, an existing one only
    # after wait-up.
    if [ -n "${_APPINFRA_PG_PASS:-}" ]; then
        ui_warn "pgserver.pass is set: the role's password is applied once the server is ready; run make pg.server.wait.up (or appinfra pg up without --no-wait) before connecting"
    fi
}

_pg_compose_run() {
    # Invoke compose with the mode-appropriate YAML. $1 = single|repl,
    # remaining args pass through to compose. The compose YAMLs read the
    # _APPINFRA_PG_* wire variables straight from the environment, so they
    # are exported here (the caller may have set them unexported).
    local mode="$1"; shift
    local compose_yaml compose_cmd
    compose_yaml="$(_pg_compose_yaml "${mode}")"
    compose_cmd="${APPINFRA_COMPOSE_CMD:-docker compose}"

    _APPINFRA_PG_PUBLISH_HOST="$(_pg_publish_host)"
    _APPINFRA_PG_HBA_FILE="$(_pg_hba_file)"
    export _APPINFRA_PG_CONTAINER_NAME _APPINFRA_PG_PORT _APPINFRA_PG_PORT_R
    export _APPINFRA_PG_IMAGE _APPINFRA_PG_MAX_CONNECTIONS
    export _APPINFRA_PG_SHARED_PRELOAD_LIBRARIES _APPINFRA_PG_WORK_MEM
    export _APPINFRA_PG_AUTOVACUUM _APPINFRA_PG_PASS _APPINFRA_PG_USER
    export _APPINFRA_PG_PUBLISH_HOST _APPINFRA_PG_HBA_FILE

    # ${compose_cmd} is intentionally unquoted: it commonly holds
    # "docker compose" or "podman compose" (two words) that must word-split.
    # shellcheck disable=SC2086
    ${compose_cmd} -p "${_APPINFRA_PG_CONTAINER_NAME}" -f "${compose_yaml}" "$@"
}

# True when a container whose whole name matches the ERE <pattern> is listed by
# `<runtime> ps [ps-args...]`. The listing is read in full before matching: with
# pipefail, `ps | grep -q` fails when grep stops at its match while ps is still
# writing (ps dies of SIGPIPE), so a listed container would count as absent.
# A ps that fails says nothing about the container: the script ends with its error.
_pg_container_listed() {
    local runtime="$1" pattern="$2" names
    shift 2
    names="$(${runtime} ps "$@" --format '{{.Names}}')" || exit 1
    grep -qE "^(${pattern})$" <<<"${names}"
}

_pg_detect_running_mode() {
    # Echoes: "single" | "repl" | "none"
    local runtime
    runtime="$(_pg_container_runtime)"
    if _pg_container_listed "${runtime}" "${_APPINFRA_PG_CONTAINER_NAME}-primary"; then
        echo "repl"
    elif _pg_container_listed "${runtime}" "${_APPINFRA_PG_CONTAINER_NAME}"; then
        echo "single"
    else
        echo "none"
    fi
}

_pg_remove_containers() {
    # Remove the server's containers by name, in either mode; their volumes stay.
    # Tries every one and fails if one is left, after the runtime's error. The
    # standby goes first: podman keeps a primary that a standby depends on.
    local runtime name="${_APPINFRA_PG_CONTAINER_NAME}" there container status=0
    runtime="$(_pg_container_runtime)"
    there="$(_pg_containers "${runtime}")" || exit 1
    for container in "${name}-standby" "${name}-primary" "${name}"; do
        if grep -qxF "${container}" <<<"${there}"; then
            ui_running "Removing container ${container}..."
            ${runtime} stop "${container}" >/dev/null 2>&1 || true
            ${runtime} rm -f "${container}" >/dev/null || status=1
        fi
    done
    return "${status}"
}

# ---------------------------------------------------------------------------
# Shared: PostgreSQL version of the server, and the volumes nobody named
# ---------------------------------------------------------------------------

# The oldest major version the server runs. An image older than 18 declares a
# volume at /var/lib/postgresql/data, below the one the compose files mount: the
# data goes there, into a volume without a name, which no other container gets.
_PG_MIN_MAJOR=18

_pg_containers() {
    # The server's containers that exist, running or not, one per line
    local runtime="$1" name="${_APPINFRA_PG_CONTAINER_NAME}" names container
    names="$(${runtime} ps -a --format '{{.Names}}')" || exit 1
    for container in "${name}" "${name}-primary" "${name}-standby"; do
        if grep -qxF "${container}" <<<"${names}"; then
            echo "${container}"
        fi
    done
}

_pg_env_value() {
    # A variable in the environment of a container or image; empty when unset.
    # $1 = runtime, $2 = container|image, $3 = its name, $4 = the variable
    local env
    env="$("$1" inspect --type "$2" --format '{{range .Config.Env}}{{println .}}{{end}}' "$3")" || exit 1
    sed -n "s/^$4=//p" <<<"${env}"
}

_pg_major() {
    # The major version a container or image states; empty when it states none.
    # $1 = runtime, $2 = container|image, $3 = its name
    local version
    version="$(_pg_env_value "$1" "$2" "$3" PG_MAJOR)" || exit 1
    grep -oE '^[0-9]+' <<<"${version}" || true
}

_pg_too_old() {
    # $1 = major version, or empty when not known
    [ -n "$1" ] && [ "$1" -lt "${_PG_MIN_MAJOR}" ]
}

_pg_unnamed_volumes() {
    # The volumes of a container that got no name, only an id of 64 hex digits.
    # $1 = runtime, $2 = container
    local mounts
    mounts="$("$1" inspect --type container \
        --format '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}' "$2")" || exit 1
    grep -xE '[0-9a-f]{64}' <<<"${mounts}" || true
}

_pg_refuse_old_server() {
    # $1 = container, $2 = its major version, $3 = mode of the server to load into
    local runtime old_user new="${_APPINFRA_PG_CONTAINER_NAME}" make_up="up" cli_up="up"
    runtime="$(_pg_container_runtime)"
    if [ "$3" = "repl" ]; then
        new+="-primary" make_up="up.repl" cli_up="up --repl"
    fi
    # Its superuser, which pgserver.user need not be: appinfra 0.15 and older
    # named none, so the image made it postgres
    old_user="$(_pg_env_value "${runtime}" container "$1" POSTGRES_USER)" || exit 1
    ui_fail "$1 runs PostgreSQL $2; pgserver needs ${_PG_MIN_MAJOR} or later"
    cat >&2 <<MSG
  Nothing was changed: a new container would start without its data. To keep the data, dump it
  (start the container first if it is stopped):
    ${runtime} exec $1 pg_dumpall -h 127.0.0.1 -U ${old_user:-postgres} > $1.sql
  Set PostgreSQL ${_PG_MIN_MAJOR} in the config, run make pg.server.down and make pg.server.${make_up}
  (appinfra pg down, appinfra pg ${cli_up}), and load it:
    ${runtime} exec -i ${new} psql -h 127.0.0.1 -U ${_APPINFRA_PG_USER:-postgres} -d postgres < $1.sql
MSG
    exit 2
}

_pg_require_version() {
    # Refuse a server that is too old, before anything is stopped or replaced:
    # the containers there are, then the image a new one would run.
    # $1 = mode of the server to start, single|repl
    local runtime containers container major image="${_APPINFRA_PG_IMAGE:-}"
    runtime="$(_pg_container_runtime)"
    containers="$(_pg_containers "${runtime}")" || exit 1
    for container in ${containers}; do
        major="$(_pg_major "${runtime}" container "${container}")" || exit 1
        if _pg_too_old "${major}"; then
            _pg_refuse_old_server "${container}" "${major}" "$1"
        fi
    done

    [ -n "${image}" ] || return 0  # compose reports it missing
    if ! "${runtime}" image inspect "${image}" >/dev/null 2>&1; then
        ui_running "Pulling ${image}..."
        "${runtime}" pull "${image}" || exit 1
    fi
    major="$(_pg_major "${runtime}" image "${image}")" || exit 1
    if _pg_too_old "${major}"; then
        ui_fail "${image} is PostgreSQL ${major}; pgserver needs ${_PG_MIN_MAJOR} or later"
        echo "  Set pgserver.version, or pgserver.image if there is one, to ${_PG_MIN_MAJOR} or later" >&2
        exit 2
    fi
}

_pg_data_left_behind() {
    # The unnamed volumes that hold the data of a server that is too old, one
    # line each with its container
    local runtime containers container major volumes volume
    runtime="$(_pg_container_runtime)"
    containers="$(_pg_containers "${runtime}")" || exit 1
    for container in ${containers}; do
        major="$(_pg_major "${runtime}" container "${container}")" || exit 1
        if _pg_too_old "${major}"; then
            volumes="$(_pg_unnamed_volumes "${runtime}" "${container}")" || exit 1
            for volume in ${volumes}; do
                echo "  ${container} (PostgreSQL ${major}): ${volume}"
            done
        fi
    done
}

# ---------------------------------------------------------------------------
# up — start server (single or repl mode)
# ---------------------------------------------------------------------------

_pg_up() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_MODE:=single}"
    : "${_APPINFRA_PG_WAIT:=1}"

    if [ "${_APPINFRA_PG_MODE}" != "single" ] && [ "${_APPINFRA_PG_MODE}" != "repl" ]; then
        echo "pg.sh up: _APPINFRA_PG_MODE must be 'single' or 'repl' (got '${_APPINFRA_PG_MODE}')" >&2
        exit 2
    fi
    if [ "${_APPINFRA_PG_MODE}" = "repl" ] && [ "${_APPINFRA_PG_REPLICA_ENABLED:-false}" != "true" ]; then
        echo "pg.sh up: replication mode needs pgserver.replica.enabled: true" >&2
        exit 2
    fi
    if [ "${_APPINFRA_PG_MODE}" = "repl" ] && [ -z "${_APPINFRA_PG_PORT_R:-}" ]; then
        echo "pg.sh up: replication mode needs pgserver.replica.port" >&2
        exit 2
    fi

    local running_mode
    running_mode="$(_pg_detect_running_mode)"
    _pg_require_version "${_APPINFRA_PG_MODE}"

    # Toggle: stop conflicting mode first to free the port.
    if [ "${_APPINFRA_PG_MODE}" = "single" ] && [ "${running_mode}" = "repl" ]; then
        ui_running "Stopping replication mode..."
        if [ -n "${_APPINFRA_PG_PORT_R:-}" ]; then
            _pg_compose_run repl down
        else
            _pg_remove_containers || exit 1  # the replica was disabled after prior use
        fi
    elif [ "${_APPINFRA_PG_MODE}" = "repl" ] && [ "${running_mode}" = "single" ]; then
        ui_running "Stopping single instance..."
        _pg_compose_run single down
    fi

    # Header describes the action, not the assumed state. When the
    # desired mode is already running, compose up -d is a no-op and
    # _pg_wait_up serves as the ground-truth check — if detection was
    # wrong and pg isn't actually responsive, the wait will time out
    # and surface the failure.
    local _already_up="false"
    [ "${_APPINFRA_PG_MODE}" = "${running_mode}" ] && _already_up="true"
    if [ "${_APPINFRA_PG_MODE}" = "repl" ]; then
        if [ "${_already_up}" = "true" ]; then
            ui_running "pgserver '${_APPINFRA_PG_CONTAINER_NAME}' already up (repl mode; primary ${_APPINFRA_PG_PORT}, standby ${_APPINFRA_PG_PORT_R}) — verifying"
        else
            ui_running "Starting pgserver '${_APPINFRA_PG_CONTAINER_NAME}' (repl mode; primary ${_APPINFRA_PG_PORT}, standby ${_APPINFRA_PG_PORT_R})"
        fi
    else
        if [ "${_already_up}" = "true" ]; then
            ui_running "pgserver '${_APPINFRA_PG_CONTAINER_NAME}' already up (single mode, port ${_APPINFRA_PG_PORT}) — verifying"
        else
            ui_running "Starting pgserver '${_APPINFRA_PG_CONTAINER_NAME}' (single mode, port ${_APPINFRA_PG_PORT})"
        fi
    fi
    _pg_warn_open_bind
    _pg_compose_run "${_APPINFRA_PG_MODE}" up -d

    if [ "${_APPINFRA_PG_WAIT}" != "0" ]; then
        _pg_wait_up
    else
        _pg_warn_unsynced_password
    fi
}

# ---------------------------------------------------------------------------
# down — stop server (auto-detects mode)
# ---------------------------------------------------------------------------

_pg_down() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_WAIT:=1}"

    local running_mode left_behind
    running_mode="$(_pg_detect_running_mode)"
    # Asked first: once a container is gone, nothing tells which volume it had
    left_behind="$(_pg_data_left_behind)" || exit 1

    # By name and before compose runs, which would leave stopped replication
    # containers there. With an old server it would even delete the data: at the
    # end podman-compose removes the pod, and podman then takes the containers
    # still in it along with their unnamed volumes.
    if [ -n "${left_behind}" ] || [ "${running_mode}" = "none" ]; then
        if _pg_remove_containers; then
            running_mode="none"
        elif [ -n "${left_behind}" ]; then
            ui_fail "a container could not be removed; the data is still in these volumes:"
            echo "${left_behind}" >&2
            exit 1
        fi
    fi

    case "${running_mode}" in
        repl)
            ui_running "Stopping pgserver '${_APPINFRA_PG_CONTAINER_NAME}' (repl mode)"
            if [ -n "${_APPINFRA_PG_PORT_R:-}" ]; then
                _pg_compose_run repl down || true
            else
                _pg_remove_containers || true  # the replica was disabled after prior use
            fi
            ;;
        single)
            ui_running "Stopping pgserver '${_APPINFRA_PG_CONTAINER_NAME}' (single mode)"
            _pg_compose_run single down || true
            ;;
        none)
            # Header describes the state so the output reads honestly on
            # the idempotent no-op path. _pg_wait_down still runs and
            # serves as the ground-truth check — if detection is wrong
            # and containers are actually present, the wait catches it.
            ui_running "pgserver '${_APPINFRA_PG_CONTAINER_NAME}' already down — verifying"
            # Still run single-mode down to sweep any lingering
            # network/volume artifacts. Matches historic Makefile behavior.
            # Filter podman's "no such container/pod" lines from stderr —
            # those are expected when there is nothing to stop and would
            # contradict the "Server is DOWN" message that follows. Any
            # other stderr line still surfaces so real failures aren't lost.
            _pg_compose_run single down \
                2> >(grep -vE '^Error: no (container|pod) with .*: no such (container|pod)$' >&2) \
                || true
            ;;
    esac

    if [ "${_APPINFRA_PG_WAIT}" != "0" ]; then
        _pg_wait_down
    fi
    if [ -n "${left_behind}" ]; then
        ui_warn "the data stays in a volume without a name, which a new server does not get:"
        echo "${left_behind}"
    fi
}

# ---------------------------------------------------------------------------
# reboot — restart server (auto-detects mode)
# ---------------------------------------------------------------------------

_pg_reboot() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_WAIT:=1}"

    local running_mode
    running_mode="$(_pg_detect_running_mode)"

    # A reboot recreates the containers from the current config, as up does
    if [ "${running_mode}" != "none" ]; then
        _pg_require_version "${running_mode}"
        _pg_warn_open_bind
    fi
    case "${running_mode}" in
        repl)
            if [ -z "${_APPINFRA_PG_PORT_R:-}" ]; then
                echo "pg.sh reboot: _APPINFRA_PG_PORT_R required for repl mode" >&2
                exit 2
            fi
            _pg_compose_run repl down
            _pg_compose_run repl up -d
            ;;
        single)
            _pg_compose_run single down
            _pg_compose_run single up -d
            ;;
        none)
            echo "pg.sh reboot: no server running" >&2
            exit 1
            ;;
    esac

    if [ "${_APPINFRA_PG_WAIT}" != "0" ]; then
        _pg_wait_up
    else
        _pg_warn_unsynced_password
    fi
}

# ---------------------------------------------------------------------------
# logs — tail server logs (auto-detects mode)
# ---------------------------------------------------------------------------

_pg_logs() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"

    local running_mode
    running_mode="$(_pg_detect_running_mode)"

    case "${running_mode}" in
        repl)
            if [ -z "${_APPINFRA_PG_PORT_R:-}" ]; then
                echo "pg.sh logs: _APPINFRA_PG_PORT_R required for repl mode" >&2
                exit 2
            fi
            _pg_compose_run repl logs -f
            ;;
        single)
            _pg_compose_run single logs -f
            ;;
        none)
            echo "pg.sh logs: no server running" >&2
            exit 1
            ;;
    esac
}

# ---------------------------------------------------------------------------
# erase — remove this instance's containers, volumes, networks (destructive)
# ---------------------------------------------------------------------------
#
# Scope guarantee: erase touches ONLY resources named after
# $_APPINFRA_PG_CONTAINER_NAME, and the unnamed volumes of its containers.
# It never removes images — the image store is shared across every container
# on the podman/docker runtime, and reaching into it would silently take down
# siblings. A post-erase advisory tells the user which other containers
# currently reference the image and, if any, that manual `rmi` will affect
# them.

_pg_erase() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    if [ $# -ne 0 ]; then
        echo "pg.sh erase: takes no arguments (got '$*')" >&2
        exit 2
    fi

    local runtime name volumes vol containers container unnamed="" left=""
    runtime="$(_pg_container_runtime)"
    name="${_APPINFRA_PG_CONTAINER_NAME}"
    # Before any removal, so that a runtime that does not answer ends it here,
    # and because only an existing container tells which unnamed volumes it has
    volumes="$(${runtime} volume ls --format '{{.Name}}')" || exit 1
    containers="$(_pg_containers "${runtime}")" || exit 1
    for container in ${containers}; do
        unnamed+=" $(_pg_unnamed_volumes "${runtime}" "${container}")" || exit 1
    done

    # One that stays keeps its volumes in use, so erase fails below
    _pg_remove_containers || true

    # Volumes: enumerate the exact set compose creates for this instance
    # (project=${name}, volumes pgdata / pgdata_primary / pgdata_standby).
    # Substring filters could catch unrelated volumes like ${name}-backup.
    # The unnamed ones go first: no later erase finds them. They all hold data,
    # so erase fails if one stays, after trying the others.
    ui_running "Removing volumes..."
    for vol in ${unnamed} "${name}_pgdata" "${name}_pgdata_primary" "${name}_pgdata_standby"; do
        if grep -qxF "${vol}" <<<"${volumes}"; then
            ${runtime} volume rm "${vol}" || left+=" ${vol}"
        fi
    done
    if [ -n "${left}" ]; then
        ui_fail "volumes not removed, which may still hold the server's data; to remove them:"
        for vol in ${left}; do
            echo "  ${runtime} volume rm ${vol}" >&2
        done
        exit 1
    fi

    # Networks: compose creates ${project}_default, matched by its exact name too.
    ui_running "Removing networks..."
    ${runtime} network rm "${name}_default" 2>/dev/null || true

    ui_ok "Erase complete."
    _pg_erase_image_advisory "${runtime}"
}

_pg_erase_image_advisory() {
    # Print the image left behind + which other containers reference it, so
    # the user can decide whether a manual `rmi` is safe. Query is
    # runtime-native (--filter ancestor=X) and works on both podman/docker.
    local runtime="$1"
    [ -n "${_APPINFRA_PG_IMAGE:-}" ] || return 0

    local users
    users="$(${runtime} ps -a --filter "ancestor=${_APPINFRA_PG_IMAGE}" \
        --format '{{.Names}} ({{.Status}})' 2>/dev/null || true)"

    printf '\n'
    printf 'Image not removed (shared runtime resource): %s\n' "${_APPINFRA_PG_IMAGE}"
    if [ -n "${users}" ]; then
        printf '\nStill used by:\n'
        while IFS= read -r user; do
            [ -n "${user}" ] && printf '  - %s\n' "${user}"
        done <<< "${users}"
        printf '\nRemoving the image would affect the above containers.\n'
        printf 'To erase the image anyway:  %s rmi %s\n' "${runtime}" "${_APPINFRA_PG_IMAGE}"
    else
        printf 'No other containers use it.\n'
        printf 'To erase the image:  %s rmi %s\n' "${runtime}" "${_APPINFRA_PG_IMAGE}"
    fi
}

# ---------------------------------------------------------------------------
# wait-up / wait-down — readiness / teardown probes
# ---------------------------------------------------------------------------

_pg_wait_container_up() {
    # $1 = container name, $2 = timeout seconds
    local target="$1" timeout="$2"
    local runtime i error
    runtime="$(_pg_container_runtime)"

    # Probe over TCP, not the unix socket. On a fresh volume the image
    # entrypoint runs a socket-only temporary server (listen_addresses='')
    # for init scripts; it answers a socket probe seconds before the real
    # server accepts TCP connections, so a socket probe reports ready early.
    for i in $(seq 1 "${timeout}"); do
        if error=$(${runtime} exec "${target}" psql -h 127.0.0.1 -U "${_APPINFRA_PG_USER}" \
            -d postgres -c "SELECT 1" 2>&1 >/dev/null); then
            return 0
        fi
        # No use waiting: a volume gets its role when it is initialized
        if [[ "${error}" == *"role \"${_APPINFRA_PG_USER}\" does not exist"* ]]; then
            ui_fail "${target} has no role '${_APPINFRA_PG_USER}': the server was created with another user"
            echo "  To keep its data, set pgserver.user to that user (postgres, if appinfra 0.15 or older created it)"
            echo "  To start over, run make pg.server.clean (appinfra pg erase), which deletes all its data"
            exit 1
        fi
        if [ $((i % 5)) -eq 0 ]; then
            echo "  still waiting (${i}s elapsed)"
        fi
        sleep 1
    done
    ui_fail "${target} did not become ready within ${timeout}s"
    exit 1
}

_pg_sync_password() {
    # Give the role the configured password, or none: POSTGRES_PASSWORD only
    # applies when a volume is initialized, so an existing one follows the
    # config from here. The statement goes in on stdin, off the command line,
    # over the container's own loopback, which both pg_hba files trust.
    local target="$1" runtime role sql
    runtime="$(_pg_container_runtime)"
    role="${_APPINFRA_PG_USER//\"/\"\"}"
    if [ -n "${_APPINFRA_PG_PASS:-}" ]; then
        # Pinned for the statement whatever the server's defaults: the scram
        # pg_hba rule cannot check a password stored as md5, and the escaping
        # below doubles quotes only, which leaves backslashes literal only with
        # standard_conforming_strings on
        sql="SET password_encryption = 'scram-sha-256'; SET standard_conforming_strings = on; ALTER ROLE \"${role}\" PASSWORD '${_APPINFRA_PG_PASS//\'/\'\'}';"
    else
        sql="ALTER ROLE \"${role}\" PASSWORD NULL;"
    fi
    if ! printf '%s\n' "${sql}" | ${runtime} exec -i "${target}" \
        psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "${_APPINFRA_PG_USER}" -d postgres >/dev/null; then
        ui_fail "could not set the password of role ${_APPINFRA_PG_USER} on ${target}"
        exit 1
    fi
    if [ -n "${_APPINFRA_PG_PASS:-}" ]; then
        ui_ok "Password required on port ${_APPINFRA_PG_PORT} (role ${_APPINFRA_PG_USER})"
    fi
}

_pg_wait_up() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_USER:?_APPINFRA_PG_USER required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_WAIT_TIMEOUT:=30}"

    local runtime
    runtime="$(_pg_container_runtime)"

    local primary_target="${_APPINFRA_PG_CONTAINER_NAME}"
    if _pg_container_listed "${runtime}" "${_APPINFRA_PG_CONTAINER_NAME}-primary"; then
        primary_target="${_APPINFRA_PG_CONTAINER_NAME}-primary"
    fi

    ui_running "Waiting for ${primary_target} to accept connections..."
    _pg_wait_container_up "${primary_target}" "${_APPINFRA_PG_WAIT_TIMEOUT}"
    ui_ok "Server is UP (${primary_target} on port ${_APPINFRA_PG_PORT})"
    # Before the standby wait: on an existing volume the standby's base backup
    # authenticates with the password this sets.
    _pg_sync_password "${primary_target}"

    # In repl mode the standby container's psql only answers once basebackup
    # completes. Fixes the historic wait-up quirk where the target went ready
    # while the standby was still cloning.
    if [ "${primary_target}" = "${_APPINFRA_PG_CONTAINER_NAME}-primary" ]; then
        local standby_target="${_APPINFRA_PG_CONTAINER_NAME}-standby"
        if _pg_container_listed "${runtime}" "${standby_target}"; then
            ui_running "Waiting for ${standby_target} to accept connections (basebackup)..."
            _pg_wait_container_up "${standby_target}" "${_APPINFRA_PG_WAIT_TIMEOUT}"
            ui_ok "Standby is UP (${standby_target} on port ${_APPINFRA_PG_PORT_R:-?})"
        fi
    fi
}

_pg_wait_down() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_WAIT_TIMEOUT:=30}"

    local runtime i containers="${_APPINFRA_PG_CONTAINER_NAME}(-primary|-standby)?"
    runtime="$(_pg_container_runtime)"

    # No "Waiting…" line when nothing is there (idempotent no-op path)
    if ! _pg_container_listed "${runtime}" "${containers}" -a; then
        ui_ok "Server is DOWN"
        return 0
    fi

    ui_running "Waiting for ${_APPINFRA_PG_CONTAINER_NAME} containers to be removed..."
    for i in $(seq 1 "${_APPINFRA_PG_WAIT_TIMEOUT}"); do
        if ! _pg_container_listed "${runtime}" "${containers}" -a; then
            ui_ok "Server is DOWN"
            return 0
        fi
        if [ $((i % 5)) -eq 0 ]; then
            echo "  still waiting (${i}s elapsed)"
        fi
        sleep 1
    done
    ui_fail "containers for ${_APPINFRA_PG_CONTAINER_NAME} still present after teardown"
    exit 1
}

# ---------------------------------------------------------------------------
# info — comprehensive server + database status (also --short summary line)
# ---------------------------------------------------------------------------

_pg_require_env() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_VERSION:?_APPINFRA_PG_VERSION required}"
    : "${_APPINFRA_PG_HOST:?_APPINFRA_PG_HOST required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_USER:?_APPINFRA_PG_USER required}"
    : "${_APPINFRA_PG_REPLICA_ENABLED:=false}"
    : "${_APPINFRA_PG_PORT_R:=}"
}

_pg_check_status() {
    export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-5}"
    if psql -w -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -c "SELECT 1" >/dev/null 2>&1; then
        _primary_up=true
        _primary_status="${UI_GREEN}UP${UI_RESET}"
    else
        _primary_up=false
        _primary_status="${UI_RED}DOWN${UI_RESET}"
    fi

    _standby_up=false
    _standby_status="${UI_RED}DOWN${UI_RESET}"
    if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
        if psql -w -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT_R}" -U "${_APPINFRA_PG_USER}" -c "SELECT 1" >/dev/null 2>&1; then
            _standby_up=true
            _standby_status="${UI_GREEN}UP${UI_RESET}"
        fi
    fi
}

_pg_info_short() {
    if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
        echo -e "${UI_BOLD}Endpoints:${UI_RESET} Primary ${_primary_status} (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT}) | Standby ${_standby_status} (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT_R})"
    else
        echo -e "${UI_BOLD}Endpoint:${UI_RESET} ${_primary_status} (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT})"
    fi

    if [ "$_primary_up" = true ]; then
        if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
            local repl_state repl_sync
            repl_state=$(psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -t -A -c "SELECT state FROM pg_stat_replication LIMIT 1;" 2>/dev/null)
            if [ -n "$repl_state" ]; then
                repl_sync=$(psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -t -A -c "SELECT sync_state FROM pg_stat_replication LIMIT 1;" 2>/dev/null)
                echo -e "${UI_BOLD}Replication:${UI_RESET} ${UI_YELLOW}${repl_state}${UI_RESET} (${repl_sync})"
            else
                echo -e "${UI_BOLD}Replication:${UI_RESET} ${UI_GRAY}not active${UI_RESET}"
            fi
        fi

        local db_info db_count db_size active_conns
        db_info=$(psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -t -A -c "SELECT COUNT(*), pg_size_pretty(SUM(pg_database_size(datname))) FROM pg_database WHERE datistemplate = false;" 2>/dev/null)
        db_count=$(echo "$db_info" | cut -d'|' -f1)
        db_size=$(echo "$db_info" | cut -d'|' -f2)
        active_conns=$(psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -t -A -c "SELECT COUNT(*) FROM pg_stat_activity WHERE state != 'idle' AND pid != pg_backend_pid();" 2>/dev/null)

        echo -e "${UI_BOLD}Databases:${UI_RESET} ${UI_BLUE}${db_count}${UI_RESET} (${db_size}) | ${UI_BOLD}Active connections:${UI_RESET} ${UI_BLUE}${active_conns}${UI_RESET}"
    else
        echo -e "${UI_BOLD}Status:${UI_RESET} ${UI_RED}Primary server is down${UI_RESET}"
    fi
}

# ---------------------------------------------------------------------------
# info — full output helpers (each ~10-15 lines, single responsibility)
# ---------------------------------------------------------------------------

_pg_info_containers() {
    local runtime="${APPINFRA_CONTAINER_CMD:-docker}"
    local output exit_code=0
    output=$(${runtime} ps -a --filter "name=${_APPINFRA_PG_CONTAINER_NAME}" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" 2>&1) || exit_code=$?
    if [ $exit_code -ne 0 ]; then
        echo -e "${UI_RED}Error from '${runtime}' (exit $exit_code):${UI_RESET}"
        echo "$output"
        exit $exit_code
    elif [ "$(echo "$output" | wc -l)" -le 1 ]; then
        echo "No PostgreSQL containers found"
    else
        echo "$output"
    fi
}

_pg_info_config() {
    echo -e "Version:          ${UI_BLUE}PostgreSQL ${_APPINFRA_PG_VERSION}${UI_RESET}"
    echo -e "Container Name:   ${UI_BLUE}${_APPINFRA_PG_CONTAINER_NAME}${UI_RESET}"
    if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
        echo -e "Primary Port:     ${UI_BLUE}${_APPINFRA_PG_PORT}${UI_RESET}"
        echo -e "Standby Port:     ${UI_BLUE}${_APPINFRA_PG_PORT_R}${UI_RESET}"
    else
        echo -e "Port:             ${UI_BLUE}${_APPINFRA_PG_PORT}${UI_RESET}"
    fi
    echo -e "Bind:             ${UI_BLUE}$(_pg_bind)${UI_RESET}"
    if [ -n "${_APPINFRA_PG_PASS:-}" ]; then
        echo -e "Auth:             ${UI_BLUE}password (scram-sha-256)${UI_RESET}"
    else
        echo -e "Auth:             ${UI_BLUE}trust (no password)${UI_RESET}"
    fi
}

_pg_info_endpoints() {
    if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
        printf "%-30s " "Primary (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT}):"
        echo -e "${_primary_status}"
        printf "%-30s " "Standby (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT_R}):"
        echo -e "${_standby_status}"
    else
        printf "%-30s " "Server (${_APPINFRA_PG_HOST}:${_APPINFRA_PG_PORT}):"
        echo -e "${_primary_status}"
    fi
}

_pg_info_replication() {
    psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" \
        -c "SELECT client_addr AS standby_addr, state, sync_state FROM pg_stat_replication;" 2>/dev/null \
        || echo "No replication active"
}

_pg_info_databases() {
    psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" \
        -c "SELECT datname AS database, pg_size_pretty(pg_database_size(datname)) AS size, \
            (SELECT count(*) FROM pg_stat_activity WHERE datname = d.datname) AS connections \
            FROM pg_database d WHERE datistemplate = false ORDER BY pg_database_size(datname) DESC;" 2>/dev/null
}

# The 10 largest tables of database $1, each as SQL: ", (bytes, database, table)".
# A table dropped meanwhile has no size: NULL. In UTF-8, as the last query reads them.
_pg_largest_tables() {
    PGCLIENTENCODING=UTF8 psql -X -w -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" -d "$1" \
        -t -A -c "SELECT format(', (%L, %L, %L)', pg_total_relation_size(c.oid), \
                current_database(), n.nspname || '.' || c.relname) \
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace \
            WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') \
            ORDER BY pg_total_relation_size(c.oid) DESC NULLS LAST LIMIT 10;"
}

# The 10 largest tables of all databases but postgres. A query reaches one database
# only, so each is asked for its own and a last query sorts them. If a query fails,
# psql says why and the report goes on.
_pg_info_tables() {
    local db dbs unread="" rows="(NULL::bigint, NULL, NULL)"
    dbs="$(psql -X -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" \
        -t -A -c "SELECT datname FROM pg_database WHERE datistemplate = false AND datname != 'postgres';")" || return 0
    while IFS= read -r db; do
        [ -n "${db}" ] || continue
        rows+="$(_pg_largest_tables "${db}")" || unread+="${unread:+, }${db}"
    done <<< "${dbs}"

    # On stdin: the rows of many databases are too long for an argument
    PGCLIENTENCODING=UTF8 psql -X -v ON_ERROR_STOP=1 \
        -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" \
        <<< "SELECT database, \"table\", pg_size_pretty(bytes) AS size \
            FROM (VALUES ${rows}) t (bytes, database, \"table\") WHERE bytes IS NOT NULL \
            ORDER BY bytes DESC, database, \"table\" LIMIT 10;" || true
    if [ -n "${unread}" ]; then
        echo "not read: ${unread}"
    fi
}

_pg_info_connections() {
    psql -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}" \
        -c "SELECT datname AS database, usename AS user, application_name AS app, \
            client_addr AS client, state, query_start \
            FROM pg_stat_activity WHERE state != 'idle' AND pid != pg_backend_pid() \
            ORDER BY query_start;" 2>/dev/null
}

_pg_info_full() {
    echo ""
    echo -e "${UI_BOLD}${UI_CYAN}PostgreSQL Infrastructure Status${UI_RESET}"
    echo -e "${UI_CYAN}================================${UI_RESET}"
    echo ""

    echo -e "${UI_BOLD}CONTAINERS${UI_RESET}"
    echo -e "${UI_GRAY}----------${UI_RESET}"
    _pg_info_containers
    echo ""

    echo -e "${UI_BOLD}SYSTEM CONFIGURATION${UI_RESET}"
    echo -e "${UI_GRAY}--------------------${UI_RESET}"
    _pg_info_config
    echo ""

    echo -e "${UI_BOLD}CONNECTION ENDPOINTS${UI_RESET}"
    echo -e "${UI_GRAY}--------------------${UI_RESET}"
    _pg_info_endpoints
    echo ""

    if [ "$_primary_up" = true ]; then
        if [ "$_APPINFRA_PG_REPLICA_ENABLED" = "true" ]; then
            echo -e "${UI_BOLD}REPLICATION STATUS${UI_RESET}"
            echo -e "${UI_GRAY}------------------${UI_RESET}"
            _pg_info_replication
            echo ""
        fi

        echo -e "${UI_BOLD}DATABASES${UI_RESET}"
        echo -e "${UI_GRAY}---------${UI_RESET}"
        _pg_info_databases
        echo ""

        echo -e "${UI_BOLD}TOP TABLES BY SIZE${UI_RESET}"
        echo -e "${UI_GRAY}------------------${UI_RESET}"
        _pg_info_tables
        echo ""

        echo -e "${UI_BOLD}ACTIVE CONNECTIONS${UI_RESET}"
        echo -e "${UI_GRAY}------------------${UI_RESET}"
        _pg_info_connections
        echo ""
    else
        echo -e "${UI_BOLD}DATABASES${UI_RESET}"
        echo -e "${UI_GRAY}---------${UI_RESET}"
        echo -e "${UI_RED}(Cannot connect to database - server may be down)${UI_RESET}"
        echo ""
    fi
}

_pg_info() {
    local short_mode=false
    if [ "${1:-}" = "--short" ]; then
        short_mode=true
        shift
    fi

    _pg_require_env
    # The one the shell names may be missing on a server that is up
    export PGDATABASE=postgres
    _pg_check_status

    if [ "$short_mode" = true ]; then
        _pg_info_short
    else
        _pg_info_full
    fi
}

# ---------------------------------------------------------------------------
# clean — drop the project's databases (listed in _APPINFRA_PG_DATABASES)
#
# Scope guarantee, as for erase: psql runs inside the container named after
# $_APPINFRA_PG_CONTAINER_NAME, never against $_APPINFRA_PG_HOST, so no other
# server can lose a database.
# ---------------------------------------------------------------------------

_pg_clean() {
    : "${_APPINFRA_PG_CONTAINER_NAME:?_APPINFRA_PG_CONTAINER_NAME required}"
    : "${_APPINFRA_PG_USER:?_APPINFRA_PG_USER required}"

    if [ -z "${_APPINFRA_PG_DATABASES:-}" ]; then
        echo "nothing to clean: no dbs entry with create_db: true on this server"
        return 0
    fi
    # The names go into SQL, between double quotes
    local unsupported
    unsupported=$(tr ' ' '\n' <<< "${_APPINFRA_PG_DATABASES}" | grep -Evx '[A-Za-z0-9_.-]*' || true)
    if [ -n "${unsupported}" ]; then
        ui_fail "cannot drop databases with other characters than A-Z a-z 0-9 _ . - in their name: ${unsupported//$'\n'/ }"
        return 1
    fi
    if [ "${1:-}" = "--list" ]; then
        echo "databases to drop on pgserver '${_APPINFRA_PG_CONTAINER_NAME}': ${_APPINFRA_PG_DATABASES}"
        return 0
    fi

    local target="${_APPINFRA_PG_CONTAINER_NAME}" running_mode
    running_mode="$(_pg_detect_running_mode)"
    case "${running_mode}" in
        repl) target="${target}-primary" ;;
        none)
            ui_fail "pgserver '${target}' is not running; start it to clean its databases"
            return 1
            ;;
    esac
    local psql=("$(_pg_container_runtime)" exec "${target}"
        psql -X -h 127.0.0.1 -U "${_APPINFRA_PG_USER}" -d postgres)

    ui_running "Cleaning pg databases..."
    local db failed=0
    for db in ${_APPINFRA_PG_DATABASES}; do
        ui_running "  dropping db ${db}..."
        if ! "${psql[@]}" -c "DROP DATABASE IF EXISTS \"${db}\" WITH (FORCE)"; then
            ui_fail "failed to drop ${db}"
            failed=1
        fi
    done
    if [ "${failed}" = "1" ]; then
        ui_fail "cleaning pg databases finished with errors"
        return 1
    fi
    ui_ok "cleaning pg databases complete"
}

# ---------------------------------------------------------------------------
# psql — interactive shell (--target primary|standby; default primary)
# ---------------------------------------------------------------------------

_pg_psql() {
    # Connection-only checks (don't require PG_VERSION — not needed for psql).
    : "${_APPINFRA_PG_HOST:?_APPINFRA_PG_HOST required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_USER:?_APPINFRA_PG_USER required}"
    : "${_APPINFRA_PG_REPLICA_ENABLED:=false}"
    : "${_APPINFRA_PG_PORT_R:=}"

    local target="primary"
    if [ "${1:-}" = "--target" ]; then
        shift
        target="${1:?pg.sh psql --target: value required (primary|standby)}"
        shift
    fi

    local port
    case "${target}" in
        primary)
            port="${_APPINFRA_PG_PORT}"
            ;;
        standby)
            if [ "${_APPINFRA_PG_REPLICA_ENABLED}" != "true" ]; then
                echo "pg.sh psql --target standby: replica not enabled" >&2
                exit 2
            fi
            : "${_APPINFRA_PG_PORT_R:?_APPINFRA_PG_PORT_R required for --target standby}"
            port="${_APPINFRA_PG_PORT_R}"
            ;;
        *)
            echo "pg.sh psql --target: unknown target '${target}' (expected primary|standby)" >&2
            exit 2
            ;;
    esac

    PGDATABASE=postgres _pg_check_status
    PGDATABASE=postgres _pg_info_short
    echo ""
    if [ "${target}" = "standby" ]; then
        echo "Connecting to standby server (read-only)..."
    fi

    PAGER='less -S' exec psql -h "${_APPINFRA_PG_HOST}" -p "${port}" -U "${_APPINFRA_PG_USER}"
}

# ---------------------------------------------------------------------------
# top — pg_top for the primary server
# ---------------------------------------------------------------------------

_pg_top() {
    : "${_APPINFRA_PG_HOST:?_APPINFRA_PG_HOST required}"
    : "${_APPINFRA_PG_PORT:?_APPINFRA_PG_PORT required}"
    : "${_APPINFRA_PG_USER:?_APPINFRA_PG_USER required}"
    exec pg_top -h "${_APPINFRA_PG_HOST}" -p "${_APPINFRA_PG_PORT}" -U "${_APPINFRA_PG_USER}"
}

# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

_pg_usage() {
    cat >&2 <<'USAGE'
usage: pg.sh <cmd> [args]

commands:
  up                start server (mode via _APPINFRA_PG_MODE=single|repl; wait unless _APPINFRA_PG_WAIT=0)
  down              stop server (auto-detects mode; wait unless _APPINFRA_PG_WAIT=0)
  reboot            restart server (auto-detects mode; wait unless _APPINFRA_PG_WAIT=0)
  logs              tail server logs (auto-detects mode)
  wait-up           wait for server to accept connections (timeout _APPINFRA_PG_WAIT_TIMEOUT)
  wait-down         wait for containers to be fully removed
  info [--short]    server + database status (comprehensive or one-line summary)
  erase             remove this instance's containers, volumes, networks (destructive;
                    images are never touched — see the post-erase advisory)
  clean [--list]    drop the databases in _APPINFRA_PG_DATABASES (server keeps running);
                    --list only prints them
  psql [--target primary|standby]
                    interactive psql shell (default primary; standby is read-only)
  top               pg_top for the primary server

All inputs are read from environment variables; see the header of this script
for the required set per command.
USAGE
    exit 2
}

if [ $# -eq 0 ]; then
    _pg_usage
fi

cmd="$1"
shift

# Fail fast with actionable install guidance when the runtime is missing,
# BEFORE any verb tries to shell out and get a `command not found`.
case "$cmd" in
    -h | --help | help) : ;;
    *) _pg_ensure_runtime || exit $? ;;
esac

# The host's psql and pg_top (info, psql, top) authenticate with the
# configured password; without one the server trusts them.
if [ -n "${_APPINFRA_PG_PASS:-}" ]; then
    export PGPASSWORD="${_APPINFRA_PG_PASS}"
fi
# Their default is a database named after the user, which may not exist
export PGDATABASE="${PGDATABASE:-postgres}"

case "$cmd" in
    up)        _pg_up ;;
    down)      _pg_down ;;
    reboot)    _pg_reboot ;;
    logs)      _pg_logs ;;
    wait-up)   _pg_wait_up ;;
    wait-down) _pg_wait_down ;;
    info)      _pg_info "$@" ;;
    erase)     _pg_erase "$@" ;;
    clean)     _pg_clean "$@" ;;
    psql)      _pg_psql "$@" ;;
    top)       _pg_top ;;
    -h | --help | help) _pg_usage ;;
    *)
        echo "pg.sh: unknown command: $cmd" >&2
        _pg_usage
        ;;
esac
