# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Tests for cli/tools/pg_tool.py.

Covers the YAML → ``_APPINFRA_PG_*`` wire-protocol projection, per-verb env
and arg mapping, PgUrlTool URL computation, and PgTool subtool
registration.
"""

import sys
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from appinfra.cli.tools.pg_tool import (
    PgCleanTool,
    PgDownTool,
    PgEraseTool,
    PgInfoTool,
    PgLogsTool,
    PgPsqlTool,
    PgRebootTool,
    PgStatusTool,
    PgTool,
    PgTopTool,
    PgUpTool,
    PgUrlTool,
    _created_databases,
    _detect_runtime_env,
    _exec_pg,
    _pg_script_path,
    _pgserver_configured,
    _project_env,
    _project_postgres_conf,
    _render_conf_value,
    _report_no_pgserver,
    _resolve_image,
)
from appinfra.dot_dict import DotDict
from appinfra.envelope import Envelope

# =============================================================================
# _render_conf_value — postgres_conf value serialization
# =============================================================================


@pytest.mark.unit
class TestRenderConfValue:
    """Test postgres_conf value rendering."""

    def test_bool_true_renders_on(self):
        assert _render_conf_value("autovacuum", True) == "autovacuum=on"

    def test_bool_false_renders_off(self):
        assert _render_conf_value("autovacuum", False) == "autovacuum=off"

    def test_list_joined_with_commas(self):
        assert (
            _render_conf_value("shared_preload_libraries", ["a", "b"])
            == "shared_preload_libraries=a,b"
        )

    def test_scalar_int(self):
        assert _render_conf_value("max_connections", 500) == "max_connections=500"

    def test_scalar_string(self):
        assert _render_conf_value("work_mem", "16MB") == "work_mem=16MB"


# =============================================================================
# _resolve_image — image / version → resolved image
# =============================================================================


@pytest.mark.unit
class TestResolveImage:
    """Test container image resolution."""

    def test_explicit_image_wins(self):
        assert _resolve_image("pgvector/pgvector:pg18", 17) == "pgvector/pgvector:pg18"

    def test_version_produces_qualified_default(self):
        assert _resolve_image("", 18) == "docker.io/postgres:18"

    def test_empty_when_neither_set(self):
        assert _resolve_image("", "") == ""


# =============================================================================
# _project_postgres_conf — whitelist + rendering
# =============================================================================


@pytest.mark.unit
class TestProjectPostgresConf:
    """Test postgres_conf whitelist and rendering."""

    def test_supported_keys_render(self):
        knobs = _project_postgres_conf(
            {"max_connections": 500, "shared_preload_libraries": ["pg_stat_statements"]}
        )
        assert knobs["MAX_CONNECTIONS"] == "max_connections=500"
        assert knobs["SHARED_PRELOAD_LIBRARIES"] == (
            "shared_preload_libraries=pg_stat_statements"
        )

    def test_unknown_key_raises(self):
        with pytest.raises(ValueError, match="unsupported key"):
            _project_postgres_conf({"nonsense": 1})

    def test_null_value_raises(self):
        with pytest.raises(ValueError, match="null"):
            _project_postgres_conf({"max_connections": None})

    def test_non_dict_raises(self):
        with pytest.raises(ValueError, match="mapping"):
            _project_postgres_conf([1, 2, 3])

    def test_empty_returns_empty(self):
        assert _project_postgres_conf({}) == {}


# =============================================================================
# _project_env — full projection matches Makefile.pg
# =============================================================================


@pytest.mark.unit
class TestProjectEnv:
    """Test config → _APPINFRA_PG_* env projection."""

    def _cfg(self, **overrides):
        base = {
            "name": "test-pg",
            "version": 18,
            "port": 25432,
            "host": "127.0.0.1",
            "user": "postgres",
            "image": "",
            "replica": {"enabled": False, "port": ""},
            "postgres_conf": {},
        }
        base.update(overrides)
        return DotDict({"pgserver": base})

    def test_minimal_projection(self):
        env = _project_env(self._cfg())
        assert env["_APPINFRA_PG_CONTAINER_NAME"] == "test-pg"
        assert env["_APPINFRA_PG_VERSION"] == "18"
        assert env["_APPINFRA_PG_PORT"] == "25432"
        assert env["_APPINFRA_PG_HOST"] == "127.0.0.1"
        assert env["_APPINFRA_PG_USER"] == "postgres"
        assert env["_APPINFRA_PG_REPLICA_ENABLED"] == "false"
        assert env["_APPINFRA_PG_IMAGE"] == "docker.io/postgres:18"

    def test_replica_enabled(self):
        env = _project_env(self._cfg(replica={"enabled": True, "port": 25433}))
        assert env["_APPINFRA_PG_REPLICA_ENABLED"] == "true"
        assert env["_APPINFRA_PG_PORT_R"] == "25433"

    def test_explicit_image_overrides_version(self):
        env = _project_env(self._cfg(image="pgvector/pgvector:pg18"))
        assert env["_APPINFRA_PG_IMAGE"] == "pgvector/pgvector:pg18"

    def test_postgres_conf_flows_through(self):
        env = _project_env(
            self._cfg(postgres_conf={"max_connections": 500, "work_mem": "16MB"})
        )
        assert env["_APPINFRA_PG_MAX_CONNECTIONS"] == "max_connections=500"
        assert env["_APPINFRA_PG_WORK_MEM"] == "work_mem=16MB"

    def test_host_defaults_when_missing(self):
        cfg = self._cfg()
        del cfg["pgserver"]["host"]
        env = _project_env(cfg)
        assert env["_APPINFRA_PG_HOST"] == "127.0.0.1"

    def test_bind_and_pass_empty_when_missing(self):
        # Empty leaves the default to pg.sh: bind 127.0.0.1, no password
        env = _project_env(self._cfg())
        assert env["_APPINFRA_PG_BIND"] == ""
        assert env["_APPINFRA_PG_PASS"] == ""

    def test_bind_flows_through(self):
        env = _project_env(self._cfg(bind="0.0.0.0"))
        assert env["_APPINFRA_PG_BIND"] == "0.0.0.0"

    def test_pass_flows_through(self):
        env = _project_env(self._cfg(**{"pass": "s3cret"}))
        assert env["_APPINFRA_PG_PASS"] == "s3cret"

    def test_pass_in_an_envelope_is_revealed(self):
        env = _project_env(self._cfg(**{"pass": Envelope("s3cret")}))
        assert env["_APPINFRA_PG_PASS"] == "s3cret"

    def test_reads_the_given_key(self):
        cfg = DotDict({"db_server": self._cfg()["pgserver"]})
        env = _project_env(cfg, key="db_server")
        assert env["_APPINFRA_PG_CONTAINER_NAME"] == "test-pg"
        assert env["_APPINFRA_PG_PORT"] == "25432"


# =============================================================================
# _pg_script_path & _exec_pg
# =============================================================================


@pytest.mark.unit
class TestExec:
    """Test pg.sh location + exec."""

    def test_pg_script_path_resolves_under_package(self):
        p = _pg_script_path()
        assert p.name == "pg.sh"
        assert p.parent.name == "scripts"
        assert p.exists()

    def test_detect_runtime_honors_explicit_env(self, monkeypatch):
        monkeypatch.setenv("APPINFRA_CONTAINER_CMD", "docker")
        assert _detect_runtime_env() == {}

    def test_detect_runtime_prefers_podman(self, monkeypatch):
        monkeypatch.delenv("APPINFRA_CONTAINER_CMD", raising=False)
        monkeypatch.delenv("APPINFRA_COMPOSE_CMD", raising=False)
        with patch(
            "appinfra.cli.tools.pg_tool.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}" if name == "podman" else None,
        ):
            env = _detect_runtime_env()
        assert env == {
            "APPINFRA_CONTAINER_CMD": "podman",
            "APPINFRA_COMPOSE_CMD": "podman compose",
        }

    def test_detect_runtime_falls_back_to_docker(self, monkeypatch):
        monkeypatch.delenv("APPINFRA_CONTAINER_CMD", raising=False)
        monkeypatch.delenv("APPINFRA_COMPOSE_CMD", raising=False)
        with patch(
            "appinfra.cli.tools.pg_tool.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}" if name == "docker" else None,
        ):
            env = _detect_runtime_env()
        assert env["APPINFRA_CONTAINER_CMD"] == "docker"
        assert env["APPINFRA_COMPOSE_CMD"] == "docker compose"

    def test_detect_runtime_empty_when_neither_present(self, monkeypatch):
        monkeypatch.delenv("APPINFRA_CONTAINER_CMD", raising=False)
        with patch("appinfra.cli.tools.pg_tool.shutil.which", return_value=None):
            assert _detect_runtime_env() == {}

    def test_exec_pg_calls_subprocess_with_env(self):
        cfg = DotDict(
            {
                "pgserver": {
                    "name": "n",
                    "version": 18,
                    "port": 25432,
                    "user": "postgres",
                    "host": "127.0.0.1",
                    "postgres_conf": {},
                }
            }
        )
        with patch("appinfra.cli.tools.pg_tool.subprocess.call") as mock_call:
            mock_call.return_value = 0
            rc = _exec_pg(
                cfg, "up", extra_args=["-x"], extra_env={"_APPINFRA_PG_MODE": "single"}
            )
        assert rc == 0
        args, kwargs = mock_call.call_args
        cmd = args[0]
        assert cmd[1] == "up"
        assert cmd[2] == "-x"
        env = kwargs["env"]
        assert env["_APPINFRA_PG_CONTAINER_NAME"] == "n"
        assert env["_APPINFRA_PG_MODE"] == "single"

    def test_detect_runtime_prefers_podman_compose_binary(self, monkeypatch):
        """When podman-compose is on PATH, use it directly so the
        ``podman compose`` shim's banner stays out of user output."""
        monkeypatch.delenv("APPINFRA_CONTAINER_CMD", raising=False)
        monkeypatch.delenv("APPINFRA_COMPOSE_CMD", raising=False)
        with patch(
            "appinfra.cli.tools.pg_tool.shutil.which",
            side_effect=lambda name: (
                f"/usr/bin/{name}" if name in ("podman", "podman-compose") else None
            ),
        ):
            env = _detect_runtime_env()
        assert env == {
            "APPINFRA_CONTAINER_CMD": "podman",
            "APPINFRA_COMPOSE_CMD": "podman-compose",
        }

    def test_detect_runtime_falls_back_to_podman_compose_shim(self, monkeypatch):
        """Without ``podman-compose`` on PATH, fall back to the shim."""
        monkeypatch.delenv("APPINFRA_CONTAINER_CMD", raising=False)
        monkeypatch.delenv("APPINFRA_COMPOSE_CMD", raising=False)
        with patch(
            "appinfra.cli.tools.pg_tool.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}" if name == "podman" else None,
        ):
            env = _detect_runtime_env()
        assert env["APPINFRA_COMPOSE_CMD"] == "podman compose"


# =============================================================================
# No-pgserver precheck — friendly refusal instead of pg.sh wire-var leak
# =============================================================================


@pytest.mark.unit
class TestNoPgserverPrecheck:
    """Verify verbs on an unconfigured pgserver print a friendly message
    instead of leaking ``_APPINFRA_PG_CONTAINER_NAME required`` from pg.sh."""

    def _no_pgserver_cfg(self):
        return DotDict({"other": {"key": "value"}})

    def _configured_cfg(self):
        return DotDict(
            {
                "pgserver": {
                    "name": "n",
                    "version": 18,
                    "port": 25432,
                    "user": "postgres",
                    "host": "127.0.0.1",
                    "postgres_conf": {},
                }
            }
        )

    def test_pgserver_configured_false_when_missing(self):
        assert _pgserver_configured(self._no_pgserver_cfg()) is False

    def test_pgserver_configured_true_when_set(self):
        assert _pgserver_configured(self._configured_cfg()) is True

    def test_pgserver_configured_false_when_empty_string(self):
        cfg = DotDict({"pgserver": {"name": ""}})
        assert _pgserver_configured(cfg) is False

    @pytest.mark.parametrize("verb", ["down", "info", "logs"])
    def test_no_pgserver_idempotent_verbs_exit_zero(self, verb, capsys):
        """Idempotent verbs on an unconfigured pgserver are quiet no-ops."""
        rc = _report_no_pgserver(verb)
        assert rc == 0
        err = capsys.readouterr().err
        assert f"appinfra pg {verb}" in err
        assert "nothing to do" in err

    @pytest.mark.parametrize("verb", ["up", "reboot", "clean", "erase", "psql"])
    def test_no_pgserver_active_verbs_exit_two(self, verb, capsys):
        """Verbs that can't proceed without config refuse with a hint."""
        rc = _report_no_pgserver(verb)
        assert rc == 2
        err = capsys.readouterr().err
        assert f"appinfra pg {verb}" in err
        assert "set `pgserver:`" in err

    def test_exec_pg_short_circuits_without_pgserver(self):
        """``_exec_pg`` returns the precheck code without invoking pg.sh."""
        with patch("appinfra.cli.tools.pg_tool.subprocess.call") as mock_call:
            rc = _exec_pg(self._no_pgserver_cfg(), "down")
        assert rc == 0
        mock_call.assert_not_called()

    def test_exec_pg_short_circuits_up_returns_two(self):
        """``up`` on an unconfigured pgserver returns 2, not 0."""
        with patch("appinfra.cli.tools.pg_tool.subprocess.call") as mock_call:
            rc = _exec_pg(self._no_pgserver_cfg(), "up")
        assert rc == 2
        mock_call.assert_not_called()


# =============================================================================
# Per-verb _extra_env / _extra_args mappings
# =============================================================================


@pytest.mark.unit
class TestVerbTools:
    """Test that each verb tool maps flags to the right env/args."""

    def test_up_default_env(self):
        t = PgUpTool()
        t._parsed_args = Namespace(repl=False, no_wait=False, timeout=None)
        assert t._extra_env() == {
            "_APPINFRA_PG_MODE": "single",
            "_APPINFRA_PG_WAIT": "1",
        }

    def test_up_repl_and_no_wait(self):
        t = PgUpTool()
        t._parsed_args = Namespace(repl=True, no_wait=True, timeout=None)
        assert t._extra_env() == {"_APPINFRA_PG_MODE": "repl", "_APPINFRA_PG_WAIT": "0"}

    def test_up_with_timeout(self):
        t = PgUpTool()
        t._parsed_args = Namespace(repl=False, no_wait=False, timeout=60)
        env = t._extra_env()
        assert env["_APPINFRA_PG_WAIT_TIMEOUT"] == "60"

    def test_down_no_wait(self):
        t = PgDownTool()
        t._parsed_args = Namespace(no_wait=True, timeout=None)
        assert t._extra_env() == {"_APPINFRA_PG_WAIT": "0"}

    def test_down_with_timeout(self):
        t = PgDownTool()
        t._parsed_args = Namespace(no_wait=False, timeout=45)
        env = t._extra_env()
        assert env["_APPINFRA_PG_WAIT_TIMEOUT"] == "45"

    def test_reboot_wait_default(self):
        t = PgRebootTool()
        t._parsed_args = Namespace(no_wait=False, timeout=None)
        assert t._extra_env() == {"_APPINFRA_PG_WAIT": "1"}

    def test_reboot_with_timeout(self):
        t = PgRebootTool()
        t._parsed_args = Namespace(no_wait=False, timeout=90)
        env = t._extra_env()
        assert env["_APPINFRA_PG_WAIT_TIMEOUT"] == "90"

    def test_info_short_flag(self):
        t = PgInfoTool()
        t._parsed_args = Namespace(short=True)
        assert t._extra_args() == ["--short"]

    def test_info_full_when_not_short(self):
        t = PgInfoTool()
        t._parsed_args = Namespace(short=False)
        assert t._extra_args() == []

    def test_status_always_short(self):
        t = PgStatusTool()
        assert t._extra_args() == ["--short"]

    def test_psql_target_primary_by_default(self):
        t = PgPsqlTool()
        t._parsed_args = Namespace(target="primary")
        assert t._extra_args() == ["--target", "primary"]

    def test_psql_target_standby(self):
        t = PgPsqlTool()
        t._parsed_args = Namespace(target="standby")
        assert t._extra_args() == ["--target", "standby"]

    def test_psql_shell_alias(self):
        assert "shell" in PgPsqlTool().config.aliases

    def test_logs_and_top_have_no_flags(self):
        assert PgLogsTool()._extra_args() == []
        assert PgLogsTool()._extra_env() == {}
        assert PgTopTool()._extra_args() == []


# =============================================================================
# clean — the databases the project creates on the server
# =============================================================================


def _with_dbs(bind: str = "", **dbs) -> DotDict:
    """A config with the server listening on bind:25432 and the given dbs entries;
    its host, the address clients use, is another machine."""
    server = {"name": "test-pg", "host": "db.example", "bind": bind, "port": 25432}
    return DotDict({"pgserver": server, "dbs": dbs})


@pytest.mark.unit
class TestCreatedDatabases:
    """Which databases clean may drop: those a dbs entry creates on the server."""

    def test_only_entries_that_create_their_database(self):
        url = "postgresql://postgres@127.0.0.1:25432"
        cfg = _with_dbs(
            main={"url": f"{url}/app", "create_db": True},
            shared={"url": f"{url}/shared"},
            off={"url": f"{url}/off", "create_db": False},
            reader={"url": f"{url}/ro", "create_db": True, "readonly": True},
            no_url={"url": "", "create_db": True},
            unset=None,
        )
        assert _created_databases(cfg) == {"main": "app"}

    def test_no_dbs_section(self):
        assert _created_databases(DotDict({"pgserver": {"name": "test-pg"}})) == {}

    @pytest.mark.parametrize(
        ("bind", "url", "on_server"),
        [
            ("", "postgresql://127.0.0.1:25432/app", True),
            ("", "postgresql+psycopg://u:p@127.0.0.1:25432/app?a=b", True),
            ("", "postgresql://u:a#b/c@127.0.0.1:25432/app", True),
            ("::1", "postgresql://u@[::1]:25432/app", True),
            ("", "postgresql:///app?host=127.0.0.1&port=25432", True),
            ("", "postgresql://127.0.0.1:25432/app?host=db.example", False),
            ("", "postgresql://127.0.0.1:25432/app?hostaddr=10.0.0.5", False),
            ("", "postgresql://127.0.0.1:5432/app", False),
            ("", "postgresql://127.0.0.1/app", False),
            ("", "postgresql://u@db.example:25432/app", False),
            ("", "postgresql:///app", False),
            ("", "sqlite:////tmp/app.db", False),
        ],
    )
    def test_only_databases_on_the_server(self, bind, url, on_server, monkeypatch):
        """The server is where it listens; pgserver.host may be another machine."""

        def reaches(host, port, *, bind_host, bind_port):
            return (host, port) == (bind_host, bind_port)

        monkeypatch.setattr("appinfra.cli.tools.pg_tool.reaches_listener", reaches)
        cfg = _with_dbs(bind, main={"url": url, "create_db": True})
        assert _created_databases(cfg) == ({"main": "app"} if on_server else {})

    def test_a_secret_url_is_read(self):
        url = Envelope("postgresql://u:pw@127.0.0.1:25432/app")
        cfg = _with_dbs(main={"url": url, "create_db": True})
        assert _created_databases(cfg) == {"main": "app"}

    def test_a_name_with_a_space_stays_one_name(self):
        """pg.sh splits its list at spaces, and refuses a name it cannot use."""
        url = "postgresql://127.0.0.1:25432/my app"
        cfg = _with_dbs(main={"url": url, "create_db": True})
        assert _created_databases(cfg) == {"main": "my%20app"}


@pytest.mark.unit
class TestPgCleanTool:
    """--db takes dbs entries, and only those whose database the project creates."""

    _URL = "postgresql://127.0.0.1:25432"
    _CFG = _with_dbs(
        main={"url": f"{_URL}/app", "create_db": True},
        jobs={"url": f"{_URL}/app_jobs", "create_db": True},
        shared={"url": f"{_URL}/shared"},
    )

    def _run(self, *db: str, cfg: DotDict = _CFG) -> tuple[int, MagicMock]:
        """Run the tool with --db for each name; its exit code and the pg.sh call."""
        t = PgCleanTool()
        t._parsed_args = Namespace(db=list(db))
        app = SimpleNamespace(config=cfg)
        with (
            patch.object(PgCleanTool, "app", new=property(lambda s: app)),
            patch("appinfra.cli.tools.pg_tool.subprocess.call", return_value=0) as call,
        ):
            return t.run(), call

    def test_drops_the_databases_of_the_named_entries(self):
        code, call = self._run("jobs", "main")
        assert code == 0
        env = call.call_args.kwargs["env"]
        assert env["_APPINFRA_PG_DATABASES"] == "app_jobs app"

    @pytest.mark.parametrize("db", [("main", "shared"), ("app",), ()])
    def test_anything_else_drops_nothing(self, db, capsys):
        code, call = self._run(*db)
        assert code == 2
        call.assert_not_called()
        assert "main, jobs" in capsys.readouterr().err

    @pytest.mark.parametrize("url", ["postgresql://user:secret/app", "secret"])
    def test_an_unreadable_url_is_named_not_shown(self, url, capsys):
        cfg = _with_dbs(
            main={"url": f"{self._URL}/app", "create_db": True},
            bad={"url": url, "create_db": True},
        )
        code, call = self._run("main", cfg=cfg)
        assert code == 2
        call.assert_not_called()
        err = capsys.readouterr().err
        assert "dbs.bad.url" in err and "secret" not in err

    def test_without_sqlalchemy_it_names_the_extra(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "sqlalchemy", None)
        code, call = self._run("main")
        assert code == 2
        call.assert_not_called()
        assert "appinfra[sql]" in capsys.readouterr().err

    def test_without_a_server_it_says_so(self, capsys):
        code, call = self._run("main", cfg=DotDict({}))
        assert code == 2
        call.assert_not_called()
        assert "no pgserver configured" in capsys.readouterr().err


# =============================================================================
# PgEraseTool — preview + confirmation gate
# =============================================================================


_ERASE_CFG = DotDict(
    {
        "pgserver": {
            "name": "test-pg",
            "version": 18,
            "port": 25432,
            "user": "postgres",
            "host": "127.0.0.1",
            "image": "docker.io/pgvector/pgvector:pg18",
            "postgres_conf": {},
        }
    }
)


def _erase_tool(yes: bool = False, cfg: DotDict = _ERASE_CFG) -> PgEraseTool:
    """Build a PgEraseTool with faked args + faked app.config."""
    t = PgEraseTool()
    t._parsed_args = Namespace(yes=yes)
    t._logger = MagicMock()
    fake_app = SimpleNamespace(config=cfg, config_path="/tmp/etc/infra.yaml")
    patch.object(PgEraseTool, "app", new=property(lambda s: fake_app)).start()
    return t


@pytest.mark.unit
class TestPgErasePreview:
    """Preview rendering — reflects live runtime state without touching it."""

    def test_gather_returns_only_existing(self):
        from appinfra.cli.tools.pg_tool import _gather_erase_targets

        with (
            patch("appinfra.cli.tools.pg_tool._container_status") as cs,
            patch("appinfra.cli.tools.pg_tool._resource_exists") as re,
            patch("appinfra.cli.tools.pg_tool._unnamed_volumes", return_value=[]),
        ):
            cs.side_effect = lambda rt, n: "Up 2 hours" if n == "test-pg" else None
            re.side_effect = lambda rt, kind, n: (
                n
                in {
                    "test-pg_pgdata",
                    "test-pg_default",
                }
            )
            containers, volumes, networks = _gather_erase_targets("podman", "test-pg")

        assert containers == ["test-pg (Up 2 hours)"]
        assert volumes == ["test-pg_pgdata"]
        assert networks == ["test-pg_default"]

    def test_gather_lists_the_volumes_nobody_named(self):
        """Those the image declares, 64 hex digits each, with their container."""
        from appinfra.cli.tools.pg_tool import _gather_erase_targets

        unnamed = "a" * 64

        def query(cmd):
            if cmd[1] == "ps":
                return ["Up 2 hours"] if "name=^test-pg$" in cmd else []
            volumes = ["test-pg_pgdata", "shared", unnamed]
            return {"inspect": volumes, "volume": volumes}.get(cmd[1], [])

        with patch("appinfra.cli.tools.pg_tool._run_query", side_effect=query):
            _, volumes, _ = _gather_erase_targets("podman", "test-pg")

        assert volumes == ["test-pg_pgdata", f"{unnamed} (unnamed, of test-pg)"]

    def test_render_puts_image_in_separate_section(self):
        """Boundary check: image sits under 'Left in place', not under
        'Will be removed' — the old single-column layout read as if the
        image were also affected."""
        from appinfra.cli.tools.pg_tool import _render_erase_preview

        out = _render_erase_preview(
            "test-pg",
            "img:tag",
            "/etc/x",
            ["test-pg (Up 2h)"],
            ["test-pg_pgdata"],
            ["test-pg_default"],
        )
        will_ix = out.index("Will be removed:")
        left_ix = out.index("Left in place")
        img_ix = out.index("image:       img:tag")
        assert will_ix < left_ix < img_ix
        # Image line must appear AFTER the 'Left in place' section header.
        assert "test-pg (Up 2h)" in out[will_ix:left_ix]
        assert "test-pg_pgdata" in out[will_ix:left_ix]

    def test_render_all_missing_shows_none(self):
        from appinfra.cli.tools.pg_tool import _render_erase_preview

        out = _render_erase_preview("test-pg", "", "", [], [], [])
        assert "containers: (none)" in out
        assert "volumes:    (none)" in out
        assert "networks:   (none)" in out
        assert "image:       (none configured)" in out
        assert "(not tracked)" in out

    def test_container_status_uses_anchored_regex(self):
        """`test-pg` query must not match `test-pg-primary`."""
        from appinfra.cli.tools.pg_tool import _container_status

        with patch("appinfra.cli.tools.pg_tool._run_query") as q:
            q.return_value = []
            _container_status("podman", "test-pg")
            cmd = q.call_args.args[0]
            assert "name=^test-pg$" in cmd

    def test_resource_exists_takes_the_exact_name(self):
        """`v` must not match a volume named `v-backup`."""
        from appinfra.cli.tools.pg_tool import _resource_exists

        with patch("appinfra.cli.tools.pg_tool._run_query") as q:
            q.return_value = ["v-backup", "w"]
            assert _resource_exists("docker", "volume", "v") is False
            assert _resource_exists("docker", "volume", "w") is True

    def test_queries_raise_on_nonzero_returncode(self):
        """Daemon-down must not be mistaken for a missing container or volume."""
        from appinfra.cli.tools.pg_tool import (
            _container_status,
            _QueryUnavailableError,
            _resource_exists,
        )

        with patch("appinfra.cli.tools.pg_tool.subprocess.run") as run:
            run.return_value = SimpleNamespace(
                returncode=1, stdout="", stderr="Cannot connect to daemon"
            )
            with pytest.raises(_QueryUnavailableError, match="Cannot connect"):
                _container_status("docker", "x")
            with pytest.raises(_QueryUnavailableError, match="Cannot connect"):
                _resource_exists("docker", "volume", "x")

    def test_config_source_uses_config_path(self):
        """The preview shows the app's resolved config path as a string."""
        from pathlib import Path

        from appinfra.cli.tools.pg_tool import _config_source_path

        app = SimpleNamespace(config_path=Path("/x/etc/infra.yaml"))
        assert _config_source_path(app) == "/x/etc/infra.yaml"

    def test_config_source_empty_when_no_path(self):
        from appinfra.cli.tools.pg_tool import _config_source_path

        assert _config_source_path(SimpleNamespace()) == ""
        assert _config_source_path(SimpleNamespace(config_path=None)) == ""


@pytest.mark.unit
class TestPgEraseConfirmation:
    """Confirmation gate — bypass paths, prompt paths, refusal paths."""

    def teardown_method(self, method):
        patch.stopall()

    def test_yes_flag_shows_what_goes_without_asking(self, capsys):
        t = _erase_tool(yes=True)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                return_value=(["c"], ["test-pg_pgdata"], []),
            ),
            patch("builtins.input") as inp,
            patch("appinfra.cli.tools.pg_tool._exec_pg", return_value=0) as ex,
        ):
            rc = t.run()
        assert rc == 0
        assert "volumes:    test-pg_pgdata\n" in capsys.readouterr().out
        inp.assert_not_called()
        ex.assert_called_once()
        assert ex.call_args.args[1:] == ("erase",)

    def test_empty_pgserver_name_returns_2(self, capsys):
        cfg = DotDict({"pgserver": {"name": "", "port": 25432, "user": "p"}})
        t = _erase_tool(cfg=cfg)
        rc = t.run()
        assert rc == 2
        err = capsys.readouterr().err
        assert "appinfra pg erase" in err
        assert "no pgserver configured" in err

    def test_nothing_to_erase_short_circuits_with_exit_0(self, capsys):
        """When no target resources exist, skip the prompt entirely and
        exit 0 — erase would be a no-op and the prompt would just annoy."""
        t = _erase_tool(yes=False)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                return_value=([], [], []),
            ),
            patch("builtins.input") as inp,
            patch("appinfra.cli.tools.pg_tool._exec_pg") as ex,
        ):
            rc = t.run()

        assert rc == 0
        assert "Nothing to erase" in capsys.readouterr().out
        inp.assert_not_called()
        ex.assert_not_called()

    def test_non_tty_without_yes_refuses_with_exit_2(self, capsys):
        t = _erase_tool(yes=False)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                return_value=(["c"], [], []),
            ),
            patch("appinfra.cli.tools.pg_tool.sys.stdin") as stdin,
            patch("appinfra.cli.tools.pg_tool._exec_pg") as ex,
        ):
            stdin.isatty.return_value = False
            rc = t.run()

        assert rc == 2
        assert "refusing without --yes on non-tty" in capsys.readouterr().err
        ex.assert_not_called()

    def test_tty_confirm_string_erase_proceeds(self):
        t = _erase_tool(yes=False)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                return_value=(["c"], [], []),
            ),
            patch("appinfra.cli.tools.pg_tool.sys.stdin") as stdin,
            patch("builtins.input", return_value="erase"),
            patch("appinfra.cli.tools.pg_tool._exec_pg", return_value=0) as ex,
        ):
            stdin.isatty.return_value = True
            rc = t.run()

        assert rc == 0
        ex.assert_called_once()

    def test_tty_wrong_confirm_aborts_with_exit_1(self, capsys):
        t = _erase_tool(yes=False)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                return_value=(["c"], [], []),
            ),
            patch("appinfra.cli.tools.pg_tool.sys.stdin") as stdin,
            patch("builtins.input", return_value="y"),
            patch("appinfra.cli.tools.pg_tool._exec_pg") as ex,
        ):
            stdin.isatty.return_value = True
            rc = t.run()

        assert rc == 1
        assert "aborted" in capsys.readouterr().err
        ex.assert_not_called()

    @pytest.mark.parametrize("yes", [False, True])
    def test_no_runtime_available_falls_through_to_pg_sh(self, yes):
        """When podman/docker missing, pg.sh runs its own pre-flight, asked only
        to list — the CLI does not duplicate the install message."""
        t = _erase_tool(yes=yes)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime", return_value=None
            ),
            patch("appinfra.cli.tools.pg_tool._exec_pg", return_value=2) as ex,
        ):
            rc = t.run()
        assert rc == 2
        ex.assert_called_once()
        assert ex.call_args.args[2] == ["--list"]

    def test_it_asks_with_the_network_gone(self, capsys):
        """`down` removes the network and leaves the volume with the data."""

        def podman(cmd, **_):
            if cmd[1:3] == ["network", "inspect"]:
                error = "Error: unable to find network: network not found"
                return SimpleNamespace(returncode=125, stdout="", stderr=error)
            names = {"volume": "test-pg_pgdata\n", "network": "podman\n"}
            return SimpleNamespace(returncode=0, stdout=names.get(cmd[1], ""))

        t = _erase_tool(yes=False)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch("appinfra.cli.tools.pg_tool.subprocess.run", side_effect=podman),
            patch("appinfra.cli.tools.pg_tool.sys.stdin") as stdin,
            patch("appinfra.cli.tools.pg_tool._exec_pg", return_value=0) as ex,
        ):
            stdin.isatty.return_value = False
            rc = t.run()

        assert rc == 2
        ex.assert_not_called()
        out = capsys.readouterr().out
        assert "volumes:    test-pg_pgdata\n" in out
        assert "networks:   (none)" in out

    @pytest.mark.parametrize("yes", [False, True])
    def test_a_failed_query_erases_nothing(self, yes, capsys):
        """Without a preview there is nothing to confirm, or to show."""
        from appinfra.cli.tools.pg_tool import _QueryUnavailableError

        t = _erase_tool(yes=yes)
        with (
            patch(
                "appinfra.cli.tools.pg_tool._resolve_preview_runtime",
                return_value="podman",
            ),
            patch(
                "appinfra.cli.tools.pg_tool._gather_erase_targets",
                side_effect=_QueryUnavailableError("timeout"),
            ),
            patch("appinfra.cli.tools.pg_tool._exec_pg", return_value=0) as ex,
        ):
            rc = t.run()
        assert rc == 1
        assert "timeout" in capsys.readouterr().err
        ex.assert_not_called()


# =============================================================================
# PgUrlTool.run — URL computation
# =============================================================================


@pytest.mark.unit
class TestPgUrlTool:
    """Test URL computation for --db and server-level cases."""

    def _run(self, cfg, **args):
        """Build a PgUrlTool with faked args + faked app.config, run it."""
        t = PgUrlTool()
        defaults = {"db": None, "target": "primary"}
        defaults.update(args)
        t._parsed_args = Namespace(**defaults)
        t._logger = MagicMock()
        fake_app = SimpleNamespace(config=DotDict(cfg))
        with patch.object(PgUrlTool, "app", new=property(lambda s: fake_app)):
            return t.run()

    def test_server_url_primary(self, capsys):
        cfg = {"pgserver": {"host": "h", "user": "u", "port": 5555}}
        rc = self._run(cfg)
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://u@h:5555"

    def test_server_url_standby(self, capsys):
        cfg = {
            "pgserver": {
                "host": "h",
                "user": "u",
                "port": 5555,
                "replica": {"port": 5556},
            }
        }
        rc = self._run(cfg, target="standby")
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://u@h:5556"

    def test_server_url_standby_missing_returns_1(self):
        cfg = {"pgserver": {"host": "h", "user": "u", "port": 5555}}
        assert self._run(cfg, target="standby") == 1

    def test_server_url_primary_missing_returns_1(self):
        cfg = {"pgserver": {"host": "h", "user": "u"}}
        assert self._run(cfg, target="primary") == 1

    def test_db_url_lookup(self, capsys):
        cfg = {"dbs": {"main": {"url": "postgresql://x/main"}}}
        rc = self._run(cfg, db="main")
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://x/main"

    def test_db_url_lookup_prints_a_secret_url(self, capsys):
        """Printing the URL is the command's purpose, so a secret one is revealed."""
        cfg = {"dbs": {"main": {"url": Envelope("postgresql://u:pw@x/main")}}}
        rc = self._run(cfg, db="main")
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://u:pw@x/main"

    def test_db_url_missing_returns_1(self):
        assert self._run({"dbs": {}}, db="nope") == 1

    def test_server_url_ipv6_host_bracketed(self, capsys):
        cfg = {"pgserver": {"host": "::1", "user": "u", "port": 5555}}
        rc = self._run(cfg)
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://u@[::1]:5555"

    def test_server_url_user_percent_encoded(self, capsys):
        cfg = {"pgserver": {"host": "h", "user": "user@domain", "port": 5555}}
        rc = self._run(cfg)
        assert rc == 0
        assert capsys.readouterr().out.strip() == "postgresql://user%40domain@h:5555"


# =============================================================================
# PgTool — grouping tool
# =============================================================================


@pytest.mark.unit
class TestPgTool:
    """Test PgTool subtool registration and defaults."""

    def test_all_verbs_registered(self):
        t = PgTool()
        names = set(t.group._tools.keys())
        expected = {
            "status",
            "up",
            "down",
            "reboot",
            "logs",
            "info",
            "url",
            "clean",
            "erase",
            "psql",
            "top",
        }
        assert expected.issubset(names)

    def test_default_subtool_is_status(self):
        t = PgTool()
        assert t.group._default == "status"

    def test_help_and_description(self):
        t = PgTool()
        assert t.name == "pg"
        assert t.config.description
