# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""appinfra/scripts/pg.sh started from a project, against stub container tools."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.helpers.pg_sh import CONTAINER, IMAGE, PORT, ROLE, run_pg_sh

MODES = ["single", "repl"]
REPLICATION = f"{CONTAINER}-primary {CONTAINER}-standby"
UNNAMED = "a" * 64  # a volume that the image declares and nobody named


def _mounted_files(compose: dict) -> list[Path]:
    """Host paths of every bind mount in the compose file."""
    sources = []
    for service in compose["services"].values():
        for volume in service.get("volumes", []):
            source = volume.split(":", 1)[0]
            if source.startswith("/"):
                sources.append(Path(source))
    return sources


def _published(compose: dict) -> list[str]:
    """Every published port mapping, across services."""
    return [p for s in compose["services"].values() for p in s.get("ports", [])]


# Where the containers mount the shipped pg_hba file, and the copy the server reads
_HBA_MOUNT = "/opt/appinfra/pg_hba.conf"
_HBA_COPY = "/etc/postgresql/pg_hba.conf"


def _hba_file(service: dict) -> Path:
    """The host file a service mounts as its pg_hba.conf."""
    for volume in service.get("volumes", []):
        source, _, rest = volume.partition(":")
        if rest.startswith(_HBA_MOUNT):
            return Path(source)
    raise AssertionError(f"no pg_hba.conf mounted: {service.get('volumes')}")


def _startup(service: dict) -> str:
    """What a service runs at start: its entrypoint and command, as one string."""
    entrypoint = service.get("entrypoint") or ""
    if isinstance(entrypoint, list):
        entrypoint = " ".join(entrypoint)
    return f"{entrypoint} {' '.join(service.get('command') or [])}"


def _hba_lines(service: dict) -> list[list[str]]:
    """The rules of the pg_hba.conf a service mounts, comments dropped."""
    text = _hba_file(service).read_text()
    return [
        line.split() for line in text.splitlines() if line.split() and line[0] != "#"
    ]


def _services(compose: dict) -> list[dict]:
    return list(compose["services"].values())


def _up(tmp_path: Path, mode: str, **env: str):
    run = run_pg_sh(tmp_path, "up", env={"_APPINFRA_PG_MODE": mode, **env})
    assert run.result.returncode == 0, run.result.stderr
    return run


@pytest.mark.parametrize("mode", MODES)
def test_every_mounted_file_exists_from_a_project(tmp_path: Path, mode: str) -> None:
    """Compose mounts files shipped with appinfra, not paths under the project."""
    run = _up(tmp_path, mode)
    missing = [p for p in _mounted_files(run.compose_file()) if not p.exists()]
    assert missing == []


class TestBind:
    """Which host address the published ports listen on."""

    @pytest.mark.parametrize("mode", MODES)
    def test_ports_publish_on_loopback_by_default(
        self, tmp_path: Path, mode: str
    ) -> None:
        ports = _published(_up(tmp_path, mode).compose_file())
        assert ports and all(p.startswith("127.0.0.1:") for p in ports), ports

    @pytest.mark.parametrize("mode", MODES)
    def test_bind_sets_the_host_address(self, tmp_path: Path, mode: str) -> None:
        run = _up(tmp_path, mode, _APPINFRA_PG_BIND="0.0.0.0", _APPINFRA_PG_PASS="pw")
        ports = _published(run.compose_file())
        assert all(p.startswith("0.0.0.0:") for p in ports), ports

    def test_an_ipv6_bind_is_bracketed(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_BIND="::1")
        assert _published(run.compose_file()) == [f"[::1]:{PORT}:{PORT}"]

    def test_lan_bind_without_password_warns(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_BIND="0.0.0.0")
        output = run.result.stdout + run.result.stderr
        assert "0.0.0.0" in output and "without a password" in output

    @pytest.mark.parametrize(
        "env",
        [
            {},
            {"_APPINFRA_PG_BIND": "127.0.0.2"},
            {"_APPINFRA_PG_BIND": "::1"},
            {"_APPINFRA_PG_BIND": "0.0.0.0", "_APPINFRA_PG_PASS": "pw"},
        ],
        ids=["default", "loopback", "ipv6-loopback", "lan-with-password"],
    )
    def test_no_warning_otherwise(self, tmp_path: Path, env: dict[str, str]) -> None:
        run = _up(tmp_path, "single", **env)
        assert "without a password" not in run.result.stdout + run.result.stderr


class TestAuth:
    """Trust without a password, scram with one; in-container connections stay trusted."""

    @pytest.mark.parametrize("mode", MODES)
    def test_every_server_uses_the_mounted_hba_file(
        self, tmp_path: Path, mode: str
    ) -> None:
        compose = _up(tmp_path, mode).compose_file()
        for service in _services(compose):
            started = _startup(service)
            assert f"hba_file={_HBA_COPY}" in started
            _hba_file(service)

    @pytest.mark.parametrize("mode", MODES)
    def test_the_server_reads_a_copy_postgres_owns(
        self, tmp_path: Path, mode: str
    ) -> None:
        # The mount keeps the host file's mode, which postgres may not read
        compose = _up(tmp_path, mode).compose_file()
        copy = f"install -D -m 0600 -o postgres -g postgres {_HBA_MOUNT} {_HBA_COPY}"
        for service in _services(compose):
            started = _startup(service)
            assert copy in started
            assert started.index(copy) < started.index(f"hba_file={_HBA_COPY}")

    @pytest.mark.parametrize("mode", MODES)
    def test_without_password_every_connection_is_trusted(
        self, tmp_path: Path, mode: str
    ) -> None:
        for service in _services(_up(tmp_path, mode).compose_file()):
            methods = {rule[-1] for rule in _hba_lines(service)}
            assert methods == {"trust"}

    @pytest.mark.parametrize("mode", MODES)
    def test_with_password_only_in_container_connections_are_trusted(
        self, tmp_path: Path, mode: str
    ) -> None:
        compose = _up(tmp_path, mode, _APPINFRA_PG_PASS="pw").compose_file()
        for service in _services(compose):
            rules = _hba_lines(service)
            trusted = [r for r in rules if r[-1] == "trust"]
            assert all(
                r[0] == "local" or r[3] in ("127.0.0.1/32", "::1/128") for r in trusted
            )
            assert ["host", "all", "all", "all", "scram-sha-256"] in rules
            assert ["host", "replication", "all", "all", "scram-sha-256"] in rules

    @pytest.mark.parametrize("mode", MODES)
    def test_a_new_volume_gets_the_password(self, tmp_path: Path, mode: str) -> None:
        compose = _up(tmp_path, mode, _APPINFRA_PG_PASS="pw").compose_file()
        first = _services(compose)[0]
        assert "POSTGRES_PASSWORD=pw" in first["environment"]

    def test_the_role_name_stays_out_of_the_standby_script(
        self, tmp_path: Path
    ) -> None:
        # Compose substitutes into the bash -c script before bash parses it, so
        # spaces, quotes or $ there would reach bash as code
        role = 'app "$owner"'
        run = _up(tmp_path, "repl", _APPINFRA_PG_USER=role)
        standby = run.compose_file()["services"]["postgres-standby"]
        assert f"PGUSER={role}" in standby["environment"]
        assert "owner" not in standby["entrypoint"]

    def test_the_standby_copies_with_the_password(self, tmp_path: Path) -> None:
        compose = _up(tmp_path, "repl", _APPINFRA_PG_PASS="pw").compose_file()
        standby = compose["services"]["postgres-standby"]
        # The password is the configured role's, so the copy logs in as that role
        assert "PGPASSWORD=pw" in standby["environment"]
        assert f"PGUSER={ROLE}" in standby["environment"]
        assert (
            f"until pg_basebackup -w -h postgres-primary -p {PORT} -D"
            in (standby["entrypoint"])
        )

    def test_the_standby_stops_retrying_a_refused_copy(self, tmp_path: Path) -> None:
        # A role or password the primary never accepts must not retry forever
        compose = _up(tmp_path, "repl").compose_file()
        entrypoint = compose["services"]["postgres-standby"]["entrypoint"]
        assert 'if [ \\"$attempt\\" -ge 15 ]' in entrypoint
        assert "Base backup failed 15 times; check pgserver.user and pgserver.pass" in (
            entrypoint
        )
        assert "exit 1" in entrypoint


class TestPasswordOnUp:
    """The role's password follows the configured one on every up."""

    def test_up_sets_the_password(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_PASS="it's")
        assert f"ALTER ROLE \"{ROLE}\" PASSWORD 'it''s';" in run.exec_log

    @pytest.mark.parametrize(
        "setting",
        [
            # The scram pg_hba rule cannot check a password stored as md5
            "SET password_encryption = 'scram-sha-256';",
            # The escaping doubles quotes only: a backslash must stay literal
            "SET standard_conforming_strings = on;",
        ],
    )
    def test_the_password_statement_pins_its_session_settings(
        self, tmp_path: Path, setting: str
    ) -> None:
        log = _up(tmp_path, "single", _APPINFRA_PG_PASS="pw").exec_log
        assert setting in log
        assert log.index(setting) < log.index("ALTER ROLE")

    def test_up_without_password_clears_it(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single")
        assert f'ALTER ROLE "{ROLE}" PASSWORD NULL;' in run.exec_log

    def test_the_password_is_not_on_a_command_line(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_PASS="s3cret")
        command_lines = [
            line for line in run.exec_log.splitlines() if line.startswith("exec ")
        ]
        assert not any("s3cret" in line for line in command_lines)

    def test_no_wait_with_a_password_says_when_it_applies(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_PASS="pw", _APPINFRA_PG_WAIT="0")
        output = run.result.stdout + run.result.stderr
        assert "applied once the server is ready" in output
        assert "pg.server.wait.up" in output

    @pytest.mark.parametrize(
        "env",
        [{"_APPINFRA_PG_WAIT": "0"}, {"_APPINFRA_PG_PASS": "pw"}],
        ids=["no-wait-without-password", "wait-with-password"],
    )
    def test_no_password_note_otherwise(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run = _up(tmp_path, "single", **env)
        assert "applied once the server is ready" not in (
            run.result.stdout + run.result.stderr
        )

    def test_no_wait_leaves_the_password_to_wait_up(self, tmp_path: Path) -> None:
        run = _up(tmp_path, "single", _APPINFRA_PG_PASS="pw", _APPINFRA_PG_WAIT="0")
        assert "ALTER ROLE" not in run.exec_log
        waited = run_pg_sh(tmp_path, "wait-up", env={"_APPINFRA_PG_PASS": "pw"})
        assert waited.result.returncode == 0, waited.result.stderr
        assert f"ALTER ROLE \"{ROLE}\" PASSWORD 'pw';" in waited.exec_log


class TestReboot:
    """A reboot starts the server again with the current config, so it warns as up does."""

    _RUNNING = {"single": CONTAINER, "repl": f"{CONTAINER}-primary {CONTAINER}-standby"}

    def _reboot(self, tmp_path: Path, mode: str, **env: str) -> str:
        run = run_pg_sh(
            tmp_path, "reboot", env={"PG_STUB_RUNNING": self._RUNNING[mode], **env}
        )
        assert run.result.returncode == 0, run.result.stderr
        assert run.compose_args, "reboot started nothing"
        return run.result.stdout + run.result.stderr

    @pytest.mark.parametrize("mode", MODES)
    def test_lan_bind_without_password_warns(self, tmp_path: Path, mode: str) -> None:
        output = self._reboot(tmp_path, mode, _APPINFRA_PG_BIND="0.0.0.0")
        assert "without a password" in output

    def test_no_wait_with_a_password_says_when_it_applies(self, tmp_path: Path) -> None:
        output = self._reboot(
            tmp_path, "single", _APPINFRA_PG_PASS="pw", _APPINFRA_PG_WAIT="0"
        )
        assert "applied once the server is ready" in output

    def test_loopback_reboot_warns_nothing(self, tmp_path: Path) -> None:
        output = self._reboot(tmp_path, "single")
        assert "without a password" not in output
        assert "applied once the server is ready" not in output

    @pytest.mark.parametrize("mode", MODES)
    def test_finds_the_server_among_many_containers(
        self, tmp_path: Path, mode: str
    ) -> None:
        """The server is found however much `ps` lists after it.

        ~100 KB of other names overflow the pipe, so a check that stops reading at
        the first match leaves `ps` to die of SIGPIPE mid-output.
        """
        env = {"PG_STUB_RUNNING": self._RUNNING[mode], "PG_STUB_OTHERS": "5000"}
        run = run_pg_sh(tmp_path, "reboot", env=env)
        assert run.result.returncode == 0, run.result.stderr
        for name in self._RUNNING[mode].split():  # each container waited on
            assert f"exec {name} " in run.exec_log


@pytest.mark.parametrize("verb", ["clean", "down", "wait-down", "erase"])
def test_a_runtime_that_cannot_answer_is_not_a_server_down(
    tmp_path: Path, verb: str
) -> None:
    env = {"PG_STUB_RUNTIME_ERROR": "no daemon", "_APPINFRA_PG_DATABASES": "one"}
    run = run_pg_sh(tmp_path, verb, env=env)
    assert run.result.returncode == 1
    assert run.result.stderr == "no daemon\n"
    assert run.result.stdout == ""


@pytest.mark.parametrize("error", ["", "volume is being used"])
def test_erase_is_complete_only_without_the_data(tmp_path: Path, error: str) -> None:
    """It removes the server's volume, not the others, or says why it could not."""
    volumes = "stub-pg_pgdata stub-pg_pgdata-backup"
    env = {"PG_STUB_VOLUMES": volumes, "PG_STUB_VOLUME_ERROR": error}
    run = run_pg_sh(tmp_path, "erase", env=env)
    assert (run.result.returncode, "Erase complete" in run.result.stdout) == (
        (1, False) if error else (0, True)
    )
    assert error in run.result.stderr
    removed = (run.stub_dir / "volume.log").read_text()
    assert removed == "volume rm stub-pg_pgdata\n"


@pytest.mark.parametrize("names", [CONTAINER, REPLICATION], ids=MODES)
def test_erase_also_removes_the_volumes_the_image_declares(
    tmp_path: Path, names: str
) -> None:
    """They have no name of their own, only 64 hex digits."""
    mounts = f"stub-pg_pgdata shared {UNNAMED}"
    env = {"PG_STUB_RUNNING": names, "PG_STUB_MOUNTS": mounts}
    env["PG_STUB_VOLUMES"] = f"{mounts} {'b' * 64}"
    run = run_pg_sh(tmp_path, "erase", env=env)
    assert run.result.returncode == 0, run.result.stderr
    gone = (run.stub_dir / "rm.log").read_text().split()
    assert set(names.split()) <= set(gone)
    removed = (run.stub_dir / "volume.log").read_text().splitlines()
    assert set(removed) == {f"volume rm {UNNAMED}", "volume rm stub-pg_pgdata"}


def test_erase_tries_every_volume_and_names_those_left(tmp_path: Path) -> None:
    """Once the container is gone, nothing else tells the unnamed one was its."""
    volumes = f"stub-pg_pgdata {UNNAMED}"
    env = {"PG_STUB_RUNNING": CONTAINER, "PG_STUB_MOUNTS": volumes}
    env |= {"PG_STUB_VOLUMES": volumes, "PG_STUB_VOLUME_ERROR": "volume is being used"}
    run = run_pg_sh(tmp_path, "erase", env=env)
    assert run.result.returncode == 1
    tried = (run.stub_dir / "volume.log").read_text()
    assert tried == f"volume rm {UNNAMED}\nvolume rm stub-pg_pgdata\n"
    left = run.result.stderr.partition("not removed")[2]
    assert UNNAMED in left and "stub-pg_pgdata" in left
    assert "Erase complete" not in run.result.stdout


def test_erase_with_an_argument_removes_nothing(tmp_path: Path) -> None:
    """`--list` is not taken for an erase."""
    env = {"PG_STUB_VOLUMES": "stub-pg_pgdata"}
    run = run_pg_sh(tmp_path, "erase", "--list", env=env)
    assert run.result.returncode == 2
    assert not (run.stub_dir / "volume.log").exists()


_NO_REPLICA_PORT = {"PG_STUB_RUNNING": REPLICATION, "_APPINFRA_PG_PORT_R": ""}


@pytest.mark.parametrize(
    "env",
    [{"PG_STUB_STOPPED": REPLICATION}, _NO_REPLICA_PORT],
    ids=["stopped", "no-replica-port"],
)
def test_down_removes_replication_containers_compose_would_leave(
    tmp_path: Path, env: dict[str, str]
) -> None:
    run = run_pg_sh(tmp_path, "down", env={"PG_STUB_CONTAINER_MAJOR": "18", **env})
    assert run.result.returncode == 0, run.result.stderr
    assert set((run.stub_dir / "rm.log").read_text().split()) == set(
        REPLICATION.split()
    )
    assert "Server is DOWN" in run.result.stdout


def test_up_removes_replication_that_lost_its_port_setting(tmp_path: Path) -> None:
    """The compose file for replication needs the port, so compose cannot do it."""
    run = _up(tmp_path, "single", **_NO_REPLICA_PORT)
    assert set((run.stub_dir / "rm.log").read_text().split()) == set(
        REPLICATION.split()
    )
    assert run.compose_args


def test_up_starts_nothing_beside_a_container_it_cannot_remove(tmp_path: Path) -> None:
    env = {**_NO_REPLICA_PORT, "PG_STUB_RM_ERROR": "device is busy"}
    run = run_pg_sh(tmp_path, "up", env={"_APPINFRA_PG_MODE": "single", **env})
    assert run.result.returncode == 1
    assert "device is busy" in run.result.stderr
    assert not run.compose_calls


class TestVersion:
    """The server needs PostgreSQL 18: older images keep the data in a volume that
    the next container does not get."""

    _OLD_SERVER = {
        "PG_STUB_CONTAINER_MAJOR": "16",
        "PG_STUB_MOUNTS": f"stub-pg_pgdata {UNNAMED}",
    }

    def _refused(self, tmp_path: Path, verb: str, **env: str) -> str:
        run = run_pg_sh(tmp_path, verb, env=env)
        assert run.result.returncode == 2, run.result.stdout
        assert not run.compose_calls
        assert not (run.stub_dir / "rm.log").exists()
        return run.result.stdout + run.result.stderr

    @pytest.mark.parametrize("major", ["17", "9.6"])
    def test_up_refuses_an_older_image(self, tmp_path: Path, major: str) -> None:
        output = self._refused(tmp_path, "up", PG_STUB_IMAGE_MAJOR=major)
        assert f"PostgreSQL {major.partition('.')[0]}" in output
        assert "18 or later" in output

    @pytest.mark.parametrize("major", ["18", "19", ""])
    def test_up_takes_any_other(self, tmp_path: Path, major: str) -> None:
        """An image that does not state its version is taken too."""
        _up(tmp_path, "single", PG_STUB_IMAGE_MAJOR=major)

    @pytest.mark.parametrize("verb", ["up", "reboot"])
    @pytest.mark.parametrize(
        "names", [CONTAINER, f"{CONTAINER}-primary {CONTAINER}-standby"], ids=MODES
    )
    def test_an_older_server_is_left_alone(
        self, tmp_path: Path, verb: str, names: str
    ) -> None:
        """Also with a newer image configured: its data would not come along."""
        env = {"PG_STUB_RUNNING": names, "PG_STUB_IMAGE_MAJOR": "18"}
        output = self._refused(tmp_path, verb, **env, **self._OLD_SERVER)
        assert f"{names.split()[0]} runs PostgreSQL 16" in output
        assert "pg_dumpall" in output

    @pytest.mark.parametrize("user", ["", "old_owner"])
    def test_the_dump_is_made_by_the_user_the_old_server_has(
        self, tmp_path: Path, user: str
    ) -> None:
        """postgres where the container names none; the new server has the config's."""
        env = {"PG_STUB_RUNNING": CONTAINER, "PG_STUB_CONTAINER_USER": user}
        output = self._refused(tmp_path, "up", **env, **self._OLD_SERVER)
        assert f"pg_dumpall -h 127.0.0.1 -U {user or 'postgres'} >" in output
        assert f"psql -h 127.0.0.1 -U {ROLE} -d postgres <" in output

    @pytest.mark.parametrize(
        ("verb", "old", "new"),
        [
            ("up", "single", "single"),
            ("up", "single", "repl"),
            ("up", "repl", "single"),
            ("up", "repl", "repl"),
            ("reboot", "single", "single"),
            ("reboot", "repl", "repl"),
        ],
    )
    def test_the_dump_is_loaded_into_the_server_asked_for(
        self, tmp_path: Path, verb: str, old: str, new: str
    ) -> None:
        """The mode of an up need not be the old server's; a reboot keeps it."""
        primary, standby = f"{CONTAINER}-primary", f"{CONTAINER}-standby"
        env = {
            "PG_STUB_RUNNING": f"{primary} {standby}" if old == "repl" else CONTAINER
        }
        if verb == "up":
            env["_APPINFRA_PG_MODE"] = new
        output = self._refused(tmp_path, verb, **env, **self._OLD_SERVER)
        source = primary if old == "repl" else CONTAINER
        target = primary if new == "repl" else CONTAINER
        make, cli = (".repl", " --repl") if new == "repl" else ("", "")
        assert re.search(rf"exec {source} pg_dumpall .* > {source}\.sql", output)
        assert f"make pg.server.up{make}\n" in output
        assert f"appinfra pg up{cli})" in output
        assert re.search(rf"exec -i {target} psql .* < {source}\.sql", output)

    @pytest.mark.parametrize("missing", ["", "1"])
    def test_an_image_is_pulled_only_if_missing(
        self, tmp_path: Path, missing: str
    ) -> None:
        run = _up(tmp_path, "single", PG_STUB_NO_IMAGE=missing)
        pulled = run.stub_dir / "pull.log"
        assert pulled.exists() is bool(missing)
        assert not missing or pulled.read_text() == f"pull {IMAGE}\n"

    @pytest.mark.parametrize("major", ["16", "18"])
    def test_down_names_the_volume_that_keeps_the_data(
        self, tmp_path: Path, major: str
    ) -> None:
        """Of an older server; a newer one has it in the named volume."""
        env = {**self._OLD_SERVER, "PG_STUB_CONTAINER_MAJOR": major}
        env |= {"PG_STUB_RUNNING": CONTAINER, "_APPINFRA_PG_WAIT": "0"}
        run = run_pg_sh(tmp_path, "down", env=env)
        assert run.result.returncode == 0, run.result.stderr
        assert any("down" in call for call in run.compose_calls)
        assert (UNNAMED in run.result.stdout) is (major == "16")

    @pytest.mark.parametrize("state", ["PG_STUB_RUNNING", "PG_STUB_STOPPED"])
    @pytest.mark.parametrize("names", [CONTAINER, REPLICATION], ids=MODES)
    def test_down_removes_an_old_server_before_compose_runs(
        self, tmp_path: Path, state: str, names: str
    ) -> None:
        """podman-compose removes the pod, and with a container the unnamed volumes."""
        run = run_pg_sh(tmp_path, "down", env={state: names, **self._OLD_SERVER})
        assert run.result.returncode == 0, run.result.stderr
        assert (run.stub_dir / "down.log").read_text() == ""
        assert "Server is DOWN" in run.result.stdout
        assert UNNAMED in run.result.stdout

    @pytest.mark.parametrize("state", ["PG_STUB_RUNNING", "PG_STUB_STOPPED"])
    def test_down_ends_at_an_old_container_it_cannot_remove(
        self, tmp_path: Path, state: str
    ) -> None:
        env = {state: REPLICATION, "PG_STUB_RM_ERROR": "device is busy"}
        run = run_pg_sh(tmp_path, "down", env={**env, **self._OLD_SERVER})
        assert run.result.returncode == 1
        assert "device is busy" in run.result.stderr
        assert UNNAMED in run.result.stderr
        assert not run.compose_calls
        assert "Server is DOWN" not in run.result.stdout


@pytest.mark.parametrize(
    ("env", "needs"),
    [
        ({"_APPINFRA_PG_REPLICA_ENABLED": "false"}, "pgserver.replica.enabled: true"),
        ({"_APPINFRA_PG_PORT_R": ""}, "pgserver.replica.port"),
    ],
    ids=["disabled", "no-port"],
)
def test_repl_up_names_the_missing_replica_setting(
    tmp_path: Path, env: dict[str, str], needs: str
) -> None:
    run = run_pg_sh(tmp_path, "up", env={"_APPINFRA_PG_MODE": "repl", **env})
    assert run.result.returncode == 2
    assert needs in run.result.stderr
    assert run.compose_args == []


class TestClean:
    """clean drops the listed databases on the server in the container, and only there."""

    @pytest.mark.parametrize(
        ("running", "container"),
        [
            ("stub-pg", "stub-pg"),
            ("stub-pg-primary stub-pg-standby", "stub-pg-primary"),
        ],
        ids=MODES,
    )
    def test_drops_inside_the_container(
        self, tmp_path: Path, running: str, container: str
    ) -> None:
        env = {
            "PG_STUB_RUNNING": running,
            "_APPINFRA_PG_DATABASES": "one my-app",
            "_APPINFRA_PG_HOST": "db.example",
        }
        run = run_pg_sh(tmp_path, "clean", env=env)
        assert run.result.returncode == 0, run.result.stderr
        drops = [line for line in run.exec_log.splitlines() if "DROP DATABASE" in line]
        assert [line.split()[1] for line in drops] == [container, container]
        assert ['"one"' in drops[0], '"my-app"' in drops[1]] == [True, True]
        assert all(f"-U {ROLE} " in line for line in drops)
        assert "db.example" not in run.exec_log
        assert run.psql_log == ""  # the host's psql, which could reach any server

    def test_a_name_it_cannot_drop_stops_it_before_the_first_drop(
        self, tmp_path: Path
    ) -> None:
        env = {"PG_STUB_RUNNING": "stub-pg", "_APPINFRA_PG_DATABASES": "one my%20app"}
        run = run_pg_sh(tmp_path, "clean", env=env)
        assert run.result.returncode == 1
        assert "my%20app" in run.result.stdout + run.result.stderr
        assert run.exec_log == ""

    def test_a_server_that_is_not_running_is_reported(self, tmp_path: Path) -> None:
        run = run_pg_sh(tmp_path, "clean", env={"_APPINFRA_PG_DATABASES": "one"})
        assert run.result.returncode == 1
        assert "'stub-pg' is not running" in run.result.stdout + run.result.stderr
        assert run.exec_log == run.psql_log == ""

    def test_nothing_to_drop_is_no_error(self, tmp_path: Path) -> None:
        run = run_pg_sh(tmp_path, "clean", env={"_APPINFRA_PG_DATABASES": ""})
        assert run.result.returncode == 0
        assert "create_db: true" in run.result.stdout


class TestRole:
    """The server's superuser is pgserver.user; one created with another says so."""

    @pytest.mark.parametrize("mode", MODES)
    def test_a_new_volume_gets_the_role(self, tmp_path: Path, mode: str) -> None:
        first = _services(_up(tmp_path, mode).compose_file())[0]
        assert f"POSTGRES_USER={ROLE}" in first["environment"]

    def _failing_up(self, tmp_path: Path, error: str) -> tuple[str, int]:
        """The output of an up whose probes all fail with *error*, and their number."""
        env = {"PG_STUB_EXEC_ERROR": error, "_APPINFRA_PG_WAIT_TIMEOUT": "3"}
        run = run_pg_sh(tmp_path, "up", env=env)
        assert run.result.returncode == 1
        output = run.result.stdout + run.result.stderr
        return output, len(run.exec_log.splitlines())

    def test_a_volume_without_the_role_fails_at_once(self, tmp_path: Path) -> None:
        error = (
            'psql: error: connection to server at "127.0.0.1", port 40101 failed: '
            f'FATAL:  role "{ROLE}" does not exist'
        )
        output, probes = self._failing_up(tmp_path, error)
        assert probes == 1
        assert f"no role '{ROLE}'" in output
        assert "pgserver.user" in output and "make pg.server.clean" in output
        assert "postgres, if appinfra 0.15 or older created it" in output

    def test_any_other_error_is_waited_out(self, tmp_path: Path) -> None:
        output, probes = self._failing_up(tmp_path, "psql: error: connection refused")
        assert probes == 3
        assert "did not become ready within 3s" in output

    def test_the_probe_names_a_database_that_exists(self, tmp_path: Path) -> None:
        """By default psql takes one named after the role, which may not exist."""
        probe = _up(tmp_path, "single").exec_log.splitlines()[0]
        assert "-d postgres" in probe


@pytest.mark.parametrize(
    ("verb", "shell", "last"),
    [
        ("info", {"PGDATABASE": "mine"}, "postgres"),
        ("psql", {}, "postgres"),
        ("psql", {"PGDATABASE": "mine"}, "mine"),
    ],
)
def test_client_commands_get_the_password_and_a_database(
    tmp_path: Path, verb: str, shell: dict[str, str], last: str
) -> None:
    """The shell's database is for the psql session; checks ask through postgres."""
    run = run_pg_sh(tmp_path, verb, env={"_APPINFRA_PG_PASS": "pw", **shell})
    *checks, session = run.psql_log.splitlines()
    assert set(checks) == {"PGPASSWORD=pw PGDATABASE=postgres"}
    assert session == f"PGPASSWORD=pw PGDATABASE={last}"
