# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
PostgreSQL lifecycle commands.

Parent tool `pg` with per-verb sub-tools. Each sub-tool projects the
resolved YAML config (``pgserver.*`` / ``dbs.*``) into the ``_APPINFRA_PG_*``
wire protocol and execs ``appinfra/scripts/pg.sh <verb>``. Location of
pg.sh is resolved from ``appinfra.__file__`` so wheel installs work
without a repo checkout.

The ``make pg.*`` targets run the same projection through ``pg_make``, so
``make pg.server.up`` and ``appinfra pg up`` resolve to identical container
state.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import appinfra

from ...app.tools import Tool, ToolConfig
from ...app.tracing.traceable import Traceable
from ...envelope import Envelope
from ...errors import DependencyError
from ...net.address import reaches_listener

_SUPPORTED_POSTGRES_CONF = {
    "max_connections",
    "shared_preload_libraries",
    "work_mem",
    "autovacuum",
}


def _pg_script_path() -> Path:
    """Resolve pg.sh via the installed package (wheel-install safe)."""
    return Path(appinfra.__file__).parent / "scripts" / "pg.sh"


def _render_conf_value(key: str, value: Any) -> str:
    """Render a postgres_conf value as ``key=value`` for pg.sh env."""
    if isinstance(value, bool):
        return f"{key}=" + ("on" if value else "off")
    if isinstance(value, list):
        return f"{key}=" + ",".join(str(v) for v in value)
    return f"{key}={value}"


def _resolve_image(image: Any, version: Any) -> str:
    """Resolve the container image: explicit ``pgserver.image`` wins, else
    ``docker.io/postgres:<version>``. Fully qualifies the default because
    podman doesn't assume docker.io for bare image names.
    """
    if image:
        return str(image)
    if version != "":
        return f"docker.io/postgres:{version}"
    return ""


def _project_postgres_conf(postgres_conf: Any) -> dict[str, str]:
    """Validate a curated ``postgres_conf`` mapping and render each entry
    as ``KEY: 'key=value'``. Unknown keys and null values hard-fail.
    """
    if not isinstance(postgres_conf, dict):
        raise ValueError(
            f"pgserver.postgres_conf must be a mapping, got {type(postgres_conf).__name__}"
        )
    unknown = sorted(set(postgres_conf) - _SUPPORTED_POSTGRES_CONF)
    if unknown:
        raise ValueError(
            f"pgserver.postgres_conf has unsupported key(s) {unknown}. "
            f"Supported: {sorted(_SUPPORTED_POSTGRES_CONF)}"
        )
    knobs: dict[str, str] = {}
    for k, v in postgres_conf.items():
        if v is None:
            raise ValueError(
                f"pgserver.postgres_conf.{k} is null; provide a value or remove the key"
            )
        knobs[k.upper()] = _render_conf_value(k, v)
    return knobs


def _plain(value: Any) -> str:
    """A config value as plain text, revealed when it is held in an Envelope;
    empty when unset."""
    if value is None:
        return ""
    if isinstance(value, Envelope):
        return value.reveal()
    return str(value)


def _project_env(cfg: Any, key: str = "pgserver") -> dict[str, str]:
    """
    Project resolved YAML config → ``_APPINFRA_PG_*`` wire-protocol env vars.

    The one projection for both callers: the ``appinfra pg`` tools and the
    ``make pg.*`` targets (through ``pg_make``). ``key`` names the server's
    section. Missing optional fields become empty strings (pg.sh treats
    those as unset, and owns the defaults of bind and pass).
    """
    version = cfg.get(f"{key}.version", "") or ""
    replica_enabled = bool(cfg.get(f"{key}.replica.enabled", False))
    resolved_image = _resolve_image(cfg.get(f"{key}.image", ""), version)
    knobs = _project_postgres_conf(cfg.get(f"{key}.postgres_conf", {}) or {})

    return {
        "_APPINFRA_PG_CONTAINER_NAME": str(cfg.get(f"{key}.name", "") or ""),
        "_APPINFRA_PG_VERSION": str(version),
        "_APPINFRA_PG_HOST": str(cfg.get(f"{key}.host", "127.0.0.1") or "127.0.0.1"),
        "_APPINFRA_PG_PORT": str(cfg.get(f"{key}.port", "") or ""),
        "_APPINFRA_PG_PORT_R": str(cfg.get(f"{key}.replica.port", "") or ""),
        "_APPINFRA_PG_USER": str(cfg.get(f"{key}.user", "postgres") or "postgres"),
        "_APPINFRA_PG_BIND": str(cfg.get(f"{key}.bind", "") or ""),
        "_APPINFRA_PG_PASS": _plain(cfg.get(f"{key}.pass")),
        "_APPINFRA_PG_REPLICA_ENABLED": "true" if replica_enabled else "false",
        "_APPINFRA_PG_IMAGE": resolved_image,
        "_APPINFRA_PG_MAX_CONNECTIONS": knobs.get("MAX_CONNECTIONS", ""),
        "_APPINFRA_PG_SHARED_PRELOAD_LIBRARIES": knobs.get(
            "SHARED_PRELOAD_LIBRARIES", ""
        ),
        "_APPINFRA_PG_WORK_MEM": knobs.get("WORK_MEM", ""),
        "_APPINFRA_PG_AUTOVACUUM": knobs.get("AUTOVACUUM", ""),
    }


def _parse_url(entry: str, url: str) -> tuple[str, int, str]:
    """The host, port and database the application connects to with an entry's URL."""
    # Imported here: the other pg verbs work without the sql extra
    try:
        from sqlalchemy import exc, make_url
    except ImportError as e:
        raise DependencyError("sqlalchemy", "sql", "reading the dbs URLs") from e

    try:
        parsed = make_url(url)
        _, args = parsed.get_dialect()().create_connect_args(parsed)
        port = int(args.get("port", 5432))
    except (ValueError, exc.ArgumentError):
        # Without the cause: its message can quote the password
        raise ValueError(f"dbs.{entry}.url is not a valid database URL") from None
    # libpq connects to hostaddr, if given; host is then only a name
    host = args.get("hostaddr") or args.get("host", "")
    # Quoted, as pg.sh splits its list of names at spaces
    return host, port, quote(args.get("dbname", ""))


def _created_databases(cfg: Any, key: str = "pgserver") -> dict[str, str]:
    """The databases the project creates on the server, by their ``dbs`` entry.

    These are its own to drop: an entry creates its database if it sets
    ``create_db`` and is not readonly.
    """
    # Where the server listens: its host may name another machine
    bind = str(cfg.get(f"{key}.bind", "") or "127.0.0.1")
    server_port = int(cfg.get(f"{key}.port", 0) or 5432)
    created = {}
    for name, entry in (cfg.get("dbs", {}) or {}).items():
        if not entry or entry.get("create_db") is not True or entry.get("readonly"):
            continue
        url = _plain(entry.get("url"))
        if not url:
            continue
        host, port, database = _parse_url(name, url)
        if reaches_listener(host, port, bind_host=bind, bind_port=server_port):
            created[name] = database
    return created


def _databases_env(databases: Iterable[str]) -> dict[str, str]:
    """The wire variable that tells pg.sh clean what to drop."""
    return {"_APPINFRA_PG_DATABASES": " ".join(dict.fromkeys(databases))}


def _detect_runtime_env() -> dict[str, str]:
    """
    Auto-detect a container runtime for pg.sh when the caller didn't set one.

    Precedence: honor an explicit ``APPINFRA_CONTAINER_CMD`` (Makefile.config
    does this); else prefer ``podman`` if on PATH; else ``docker``. Sets
    ``APPINFRA_COMPOSE_CMD`` to a matching ``<runtime> compose`` when
    unset. Falls through empty if neither is present — pg.sh will then
    report its own missing-runtime error.

    For podman, calls ``podman-compose`` directly when it is on PATH so
    the ``podman compose`` shim's ``>>>> Executing external compose
    provider <<<<`` banner stays out of the user's output. The shim was
    only going to invoke ``podman-compose`` anyway.
    """
    if os.environ.get("APPINFRA_CONTAINER_CMD"):
        return {}
    for runtime in ("podman", "docker"):
        if shutil.which(runtime):
            env = {"APPINFRA_CONTAINER_CMD": runtime}
            if not os.environ.get("APPINFRA_COMPOSE_CMD"):
                if runtime == "podman" and shutil.which("podman-compose"):
                    env["APPINFRA_COMPOSE_CMD"] = "podman-compose"
                else:
                    env["APPINFRA_COMPOSE_CMD"] = f"{runtime} compose"
            return env
    return {}


# Verbs that are safe no-ops when the resolved config carries no
# ``pgserver.name`` — nothing to stop, inspect, or tail. The rest need a
# configured server and refuse with a hint instead of leaking pg.sh's
# ``_APPINFRA_PG_CONTAINER_NAME required`` guard error.
_NO_CONFIG_NOOP_VERBS = frozenset({"down", "info", "logs"})


def _pgserver_configured(cfg: Any, key: str = "pgserver") -> bool:
    """True iff the resolved config declares a non-empty ``<key>.name``."""
    return bool(str(cfg.get(f"{key}.name", "") or ""))


def _report_no_pgserver(verb: str) -> int:
    """Print a user-facing message when the resolved config has no
    ``pgserver:`` block, and return the exit code for ``verb``. Read-only
    and teardown verbs (``down``/``info``/``logs``) exit 0 so idempotent
    scripts don't fail on the no-op; every other verb exits 2."""
    idempotent = verb in _NO_CONFIG_NOOP_VERBS
    tail = "nothing to do" if idempotent else "set `pgserver:` in the resolved config"
    print(f"appinfra pg {verb}: no pgserver configured — {tail}", file=sys.stderr)
    return 0 if idempotent else 2


def _exec_pg(
    cfg: Any,
    verb: str,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    key: str = "pgserver",
) -> int:
    """Project env + exec pg.sh <verb>. Returns exit code."""
    if not _pgserver_configured(cfg, key):
        return _report_no_pgserver(verb)
    env = {**os.environ, **_detect_runtime_env(), **_project_env(cfg, key)}
    if extra_env:
        env.update(extra_env)
    cmd = [str(_pg_script_path()), verb, *(extra_args or [])]
    return subprocess.call(cmd, env=env)


class _PgVerbTool(Tool):
    """Base for pg sub-tools that project env and exec a pg.sh verb."""

    VERB: str = ""
    NAME: str = ""
    HELP: str = ""
    ALIASES: list[str] = []

    def __init__(self, parent: Traceable | None = None):
        config = ToolConfig(
            name=self.NAME,
            aliases=list(self.ALIASES),
            help_text=self.HELP,
            description=self.HELP,
        )
        super().__init__(parent, config)

    def _extra_args(self) -> list[str]:
        """Extra positional args to append after the verb. Overridable."""
        return []

    def _extra_env(self) -> dict[str, str]:
        """Extra env vars specific to this verb (added on top of _project_env). Overridable."""
        return {}

    def run(self, **kwargs: Any) -> int:
        """Project env + exec pg.sh <verb>."""
        return _exec_pg(
            self.app.config,
            self.VERB,
            extra_args=self._extra_args(),
            extra_env=self._extra_env(),
        )


class PgUpTool(_PgVerbTool):
    """Start the postgres server (single or replication mode)."""

    VERB = "up"
    NAME = "up"
    HELP = "Start postgres server (single mode by default; --repl for primary+standby)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --repl, --no-wait, and --timeout flags."""
        parser.add_argument(
            "--repl",
            action="store_true",
            help="Start in replication mode (primary + standby)",
        )
        parser.add_argument(
            "--no-wait",
            action="store_true",
            help="Skip readiness wait after start",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            metavar="SECS",
            help="Readiness wait timeout in seconds (default: 30)",
        )

    def _extra_env(self) -> dict[str, str]:
        """Set _APPINFRA_PG_MODE, _APPINFRA_PG_WAIT, and _APPINFRA_PG_WAIT_TIMEOUT from flags."""
        env = {
            "_APPINFRA_PG_MODE": "repl" if self.args.repl else "single",
            "_APPINFRA_PG_WAIT": "0" if self.args.no_wait else "1",
        }
        if self.args.timeout is not None:
            env["_APPINFRA_PG_WAIT_TIMEOUT"] = str(self.args.timeout)
        return env


class PgDownTool(_PgVerbTool):
    """Stop the postgres server."""

    VERB = "down"
    NAME = "down"
    HELP = "Stop postgres server (auto-detects mode)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --no-wait and --timeout flags."""
        parser.add_argument(
            "--no-wait",
            action="store_true",
            help="Skip teardown-verification wait",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            metavar="SECS",
            help="Teardown wait timeout in seconds (default: 30)",
        )

    def _extra_env(self) -> dict[str, str]:
        """Set _APPINFRA_PG_WAIT and _APPINFRA_PG_WAIT_TIMEOUT from flags."""
        env = {"_APPINFRA_PG_WAIT": "0" if self.args.no_wait else "1"}
        if self.args.timeout is not None:
            env["_APPINFRA_PG_WAIT_TIMEOUT"] = str(self.args.timeout)
        return env


class PgRebootTool(_PgVerbTool):
    """Restart the postgres server."""

    VERB = "reboot"
    NAME = "reboot"
    HELP = "Restart postgres server (auto-detects mode)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --no-wait and --timeout flags."""
        parser.add_argument(
            "--no-wait",
            action="store_true",
            help="Skip readiness wait after restart",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            metavar="SECS",
            help="Readiness wait timeout in seconds (default: 30)",
        )

    def _extra_env(self) -> dict[str, str]:
        """Set _APPINFRA_PG_WAIT and _APPINFRA_PG_WAIT_TIMEOUT from flags."""
        env = {"_APPINFRA_PG_WAIT": "0" if self.args.no_wait else "1"}
        if self.args.timeout is not None:
            env["_APPINFRA_PG_WAIT_TIMEOUT"] = str(self.args.timeout)
        return env


class PgLogsTool(_PgVerbTool):
    """Tail postgres server logs."""

    VERB = "logs"
    NAME = "logs"
    HELP = "Tail postgres server logs (auto-detects mode)"


class PgInfoTool(_PgVerbTool):
    """Comprehensive server + database status report."""

    VERB = "info"
    NAME = "info"
    HELP = "Comprehensive server + database status (use --short for one-line summary)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --short flag."""
        parser.add_argument(
            "--short",
            action="store_true",
            help="One-line summary instead of full report",
        )

    def _extra_args(self) -> list[str]:
        """Pass --short to pg.sh info when set."""
        return ["--short"] if self.args.short else []


class PgStatusTool(_PgVerbTool):
    """One-line server status. Alias for `pg info --short`."""

    VERB = "info"
    NAME = "status"
    HELP = "One-line server status summary (alias for `info --short`)"

    def _extra_args(self) -> list[str]:
        """Always pass --short to pg.sh info."""
        return ["--short"]


class PgCleanTool(_PgVerbTool):
    """Drop databases the project creates (server keeps running)."""

    VERB = "clean"
    NAME = "clean"
    HELP = "Drop databases the project creates (server keeps running)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add repeatable --db flag."""
        parser.add_argument(
            "--db",
            action="append",
            default=[],
            metavar="NAME",
            help="`dbs.<name>` entry whose database to drop; it must have "
            "create_db: true and be on the pgserver (repeatable, required)",
        )

    def run(self, **kwargs: Any) -> int:
        """Drop the databases of the --db entries, or none if one is refused."""
        cfg = self.app.config
        if not _pgserver_configured(cfg):
            return _report_no_pgserver(self.VERB)
        try:
            created = _created_databases(cfg)
        except (DependencyError, ValueError) as e:
            print(f"appinfra pg clean: {e}", file=sys.stderr)
            return 2
        refused = [name for name in self.args.db if name not in created]
        if refused or not self.args.db:
            what = f"cannot drop {', '.join(refused)}" if refused else "--db is missing"
            print(
                f"appinfra pg clean: {what}; dbs entries that create a database on "
                f"this server: {', '.join(created) or '(none)'}",
                file=sys.stderr,
            )
            return 2
        databases = _databases_env(created[name] for name in self.args.db)
        return _exec_pg(cfg, self.VERB, extra_env=databases)


# Exact resource names touched by `pg erase` for a given pgserver.name.
# Enumerated (not substring-matched) so unrelated resources with a shared
# prefix — a hypothetical `${name}-backup` volume, say — can't be caught up.
_ERASE_CONTAINER_SUFFIXES = ("", "-primary", "-standby")
_ERASE_VOLUME_SUFFIXES = ("_pgdata", "_pgdata_primary", "_pgdata_standby")
_ERASE_NETWORK_SUFFIXES = ("_default",)
# The id a runtime gives a volume nobody named
_UNNAMED_VOLUME = re.compile(r"[0-9a-f]{64}")
_VOLUMES_FORMAT = (
    '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}'
)


def _resolve_preview_runtime() -> str | None:
    """Runtime binary to use for the pre-erase inventory query. None means
    the check is skipped and pg.sh's own runtime pre-flight will fire."""
    explicit = os.environ.get("APPINFRA_CONTAINER_CMD", "").strip()
    if explicit:
        return explicit if shutil.which(explicit) else None
    for r in ("podman", "docker"):
        if shutil.which(r):
            return r
    return None


class _QueryUnavailableError(Exception):
    """A runtime query failed, which says nothing about the resource."""


def _run_query(cmd: list[str]) -> list[str]:
    """The output lines of a read-only runtime query, with a short timeout."""
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise _QueryUnavailableError(str(e)) from e
    if out.returncode != 0:
        raise _QueryUnavailableError(out.stderr.strip() or f"exit {out.returncode}")
    return out.stdout.strip().splitlines()


def _container_status(runtime: str, name: str) -> str | None:
    """Container status line if the container exists (any state), else None.
    Uses regex-anchored name filter so `${name}-primary` doesn't spuriously
    match a query for `${name}`."""
    query = [runtime, "ps", "-a", "--filter", f"name=^{name}$"]
    lines = _run_query([*query, "--format", "{{.Status}}"])
    return lines[0] if lines else None


def _resource_exists(runtime: str, kind: str, name: str) -> bool:
    """True iff the runtime lists a volume or network of exactly this name."""
    # Not `inspect`: it fails for a missing one as for any error, and the
    # messages that tell them apart differ between runtimes
    return name in _run_query([runtime, kind, "ls", "--format", "{{.Name}}"])


def _unnamed_volumes(runtime: str, container: str) -> list[str]:
    """The volumes of an existing container that nobody named."""
    query = [runtime, "inspect", "--type", "container", "--format", _VOLUMES_FORMAT]
    return [v for v in _run_query([*query, container]) if _UNNAMED_VOLUME.fullmatch(v)]


def _gather_erase_targets(
    runtime: str, name: str
) -> tuple[list[str], list[str], list[str]]:
    """Read-only inventory of what erase would touch for this instance.
    Split from rendering so the caller can short-circuit when everything
    is missing (no point prompting for a no-op)."""
    names = [f"{name}{s}" for s in _ERASE_CONTAINER_SUFFIXES]
    statuses = {
        container: status
        for container in names
        if (status := _container_status(runtime, container)) is not None
    }
    containers = [f"{container} ({status})" for container, status in statuses.items()]
    volumes = [
        f"{name}{s}"
        for s in _ERASE_VOLUME_SUFFIXES
        if _resource_exists(runtime, "volume", f"{name}{s}")
    ]
    volumes += [
        f"{volume} (unnamed, of {container})"
        for container in statuses
        for volume in _unnamed_volumes(runtime, container)
    ]
    networks = [
        f"{name}{s}"
        for s in _ERASE_NETWORK_SUFFIXES
        if _resource_exists(runtime, "network", f"{name}{s}")
    ]
    return containers, volumes, networks


def _render_erase_preview(
    name: str,
    image: str,
    config_src: str,
    containers: list[str],
    volumes: list[str],
    networks: list[str],
) -> str:
    """Preview shown before the confirm prompt. Split into two visually
    distinct sections so the boundary between what erase touches and what
    it doesn't is unambiguous — the images line under the same column as
    containers/volumes/networks previously read as 'also affected'."""
    lines: list[str] = [
        f"\nAbout to erase pgserver instance '{name}':\n",
        f"  config:  {config_src or '(not tracked)'}",
        "",
        "Will be removed:",
    ]
    _append_group(lines, "containers:", containers)
    _append_group(lines, "volumes:   ", volumes)
    _append_group(lines, "networks:  ", networks)
    lines.append("")
    lines.append("Left in place (out of scope — see post-erase note):")
    lines.append(f"  image:       {image or '(none configured)'}")
    lines.append("")
    return "\n".join(lines)


def _append_group(lines: list[str], label: str, items: list[str]) -> None:
    """Render a label + wrapped list under a section heading; items are
    indented twice (heading level + list level) to sit visually inside
    their section."""
    pad = " " * (len("    " + label) + 1)
    if not items:
        lines.append(f"    {label} (none)")
        return
    lines.append(f"    {label} {items[0]}")
    lines.extend(f"{pad}{extra}" for extra in items[1:])


def _show_erase_preview(cfg: Any, config_src: str, key: str = "pgserver") -> int | None:
    """Print what an erase of this instance removes. None when there is something
    to remove, else the exit code to end with: nothing there, or no answer."""
    if not _pgserver_configured(cfg, key):
        return _report_no_pgserver("erase")
    runtime = _resolve_preview_runtime()
    if runtime is None:
        # pg.sh reports the missing runtime; asked to list, it never erases
        return _exec_pg(cfg, "erase", ["--list"], key=key)
    name = str(cfg.get(f"{key}.name"))
    try:
        targets = _gather_erase_targets(runtime, name)
    except _QueryUnavailableError as e:
        print(f"appinfra pg erase: no preview, so no erase: {e}", file=sys.stderr)
        return 1
    if not any(targets):
        print(
            f"\nNothing to erase — pgserver instance '{name}' has no "
            f"containers, volumes, or networks on {runtime}."
        )
        return 0
    version = cfg.get(f"{key}.version", "") or ""
    image = _resolve_image(cfg.get(f"{key}.image", ""), version)
    # Flushed: what pg.sh prints next must not come before it in a log
    print(_render_erase_preview(name, image, config_src, *targets), flush=True)
    return None


def _prompt_erase_confirm() -> int | None:
    """Interactive typed-confirmation prompt after the preview prints.
    Returns None on typed 'erase' (caller proceeds), or an int exit code
    when the request is fully resolved here — 2 on non-tty (destructive
    verb; needs interactive intent or explicit --yes), 1 on abort/wrong
    input."""
    if not sys.stdin.isatty():
        print(
            "appinfra pg erase: refusing without --yes on non-tty "
            "(destructive; needs interactive confirmation or explicit --yes)",
            file=sys.stderr,
        )
        return 2
    try:
        resp = input("Type 'erase' to confirm: ")
    except (EOFError, KeyboardInterrupt):
        print("\naborted", file=sys.stderr)
        return 1
    if resp.strip() != "erase":
        print("aborted", file=sys.stderr)
        return 1
    return None


def _config_source_path(app: Any) -> str:
    """Best-effort resolved-config path for the preview. Empty when the app
    was built without a config spec."""
    path = getattr(app, "config_path", None)
    return str(path) if path else ""


class PgEraseTool(_PgVerbTool):
    """Remove this instance's containers, volumes, networks (destructive)."""

    VERB = "erase"
    NAME = "erase"
    HELP = (
        "Remove this instance's containers, volumes, networks "
        "(destructive; images untouched)"
    )

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --yes to bypass the interactive confirmation. No short alias:
        erase is destructive enough that the caller should type the flag
        out — a bare `-y` is too casual for the blast radius."""
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Erase without asking, after listing what goes (for scripting)",
        )

    def run(self, **kwargs: Any) -> int:
        """Preview, confirm unless --yes, then delegate to pg.sh erase."""
        cfg = self.app.config
        code = _show_erase_preview(cfg, _config_source_path(self.app))
        if code is None and not self.args.yes:
            code = _prompt_erase_confirm()
        return _exec_pg(cfg, self.VERB) if code is None else code


class PgPsqlTool(_PgVerbTool):
    """Interactive psql shell against the primary or standby server."""

    VERB = "psql"
    NAME = "psql"
    ALIASES = ["shell"]
    HELP = "Interactive psql shell (--target primary|standby; default primary)"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --target primary|standby."""
        parser.add_argument(
            "--target",
            choices=["primary", "standby"],
            default="primary",
            help="Which server to connect to (default: primary; standby is read-only)",
        )

    def _extra_args(self) -> list[str]:
        """Pass --target through to pg.sh psql."""
        return ["--target", self.args.target]


class PgTopTool(_PgVerbTool):
    """pg_top process/query monitor for the primary server."""

    VERB = "top"
    NAME = "top"
    HELP = "pg_top for the primary server"


class PgUrlTool(Tool):
    """Print a postgres connection URL derived from config."""

    def __init__(self, parent: Traceable | None = None):
        config = ToolConfig(
            name="url",
            help_text="Print postgres connection URL from config",
            description=(
                "Print a postgresql:// URL. With --db NAME, prints the resolved "
                "URL for that entry under `dbs.<name>`; otherwise prints the "
                "server-level URL (postgresql://<user>@<host>:<port>). Use "
                "--target standby to select the replica port."
            ),
        )
        super().__init__(parent, config)

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Add --db NAME and --target primary|standby flags."""
        parser.add_argument(
            "--db",
            metavar="NAME",
            help="Name of a `dbs.<name>` entry — prints its resolved url",
        )
        parser.add_argument(
            "--target",
            choices=["primary", "standby"],
            default="primary",
            help="Which server port to use (default: primary)",
        )

    def run(self, **kwargs: Any) -> int:
        """Print the resolved URL for --db, or the server-level URL."""
        cfg = self.app.config

        if self.args.db:
            url = cfg.get(f"dbs.{self.args.db}.url")
            if not url:
                self.lg.error("no dbs entry found", extra={"name": self.args.db})
                return 1
            # Printing the URL is this command's purpose: open a secret one
            print(Envelope(url).reveal())
            return 0

        host = cfg.get("pgserver.host", "127.0.0.1") or "127.0.0.1"
        user = cfg.get("pgserver.user", "postgres") or "postgres"
        if self.args.target == "standby":
            port = cfg.get("pgserver.replica.port")
            if not port:
                self.lg.error("pgserver.replica.port not set")
                return 1
        else:
            port = cfg.get("pgserver.port")
            if not port:
                self.lg.error("pgserver.port not set")
                return 1
        url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        print(f"postgresql://{quote(str(user), safe='')}@{url_host}:{port}")
        return 0


class PgTool(Tool):
    """
    Parent tool for postgres lifecycle commands.

    Grouping-only; requires an explicit subcommand. Each subcommand reads
    the resolved YAML config and execs ``appinfra/scripts/pg.sh`` under the
    ``_APPINFRA_PG_*`` wire protocol.
    """

    def __init__(self, parent: Traceable | None = None):
        config = ToolConfig(
            name="pg",
            help_text="PostgreSQL lifecycle commands",
            description=(
                "Manage the local PostgreSQL container. Same substrate as "
                "`make pg.server.*` — wraps appinfra/scripts/pg.sh so wheel "
                "installers get the same lifecycle without a repo clone. "
                "Config comes from the resolved YAML (--etc-dir / --config / "
                "XDG / packaged base)."
            ),
        )
        super().__init__(parent, config)

        # `status` registered first so it becomes the group default —
        # bare `appinfra pg` runs it instead of printing help.
        self.add_tool(PgStatusTool(self), default="status")
        self.add_tool(PgUpTool(self))
        self.add_tool(PgDownTool(self))
        self.add_tool(PgRebootTool(self))
        self.add_tool(PgLogsTool(self))
        self.add_tool(PgInfoTool(self))
        self.add_tool(PgUrlTool(self))
        self.add_tool(PgCleanTool(self))
        self.add_tool(PgEraseTool(self))
        self.add_tool(PgPsqlTool(self))
        self.add_tool(PgTopTool(self))

    def run(self, **kwargs: Any) -> int:
        """Dispatch to the selected sub-tool (defaults to `status`)."""
        return self.group.run(**kwargs)
