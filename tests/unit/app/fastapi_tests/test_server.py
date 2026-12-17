# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for Server runtime."""

import asyncio
import sys
from unittest.mock import MagicMock, call, patch

import pytest

from appinfra.app.fastapi.config.api import ApiConfig
from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.errors import ConfigError, StartError
from appinfra.app.fastapi.runtime.ipc import Request
from appinfra.runtime import Chan, StoppedError, Target


class TestServer:
    """Tests for Server class."""

    @pytest.fixture
    def mock_lg(self):
        """Mock logger."""
        return MagicMock()

    @pytest.fixture
    def mock_dependencies(self):
        """Mock FastAPI dependencies."""
        with (
            patch("appinfra.app.fastapi.runtime.server.FASTAPI_AVAILABLE", True),
            patch("appinfra.app.fastapi.runtime.server.FastAPI") as mock_fastapi,
        ):
            mock_fastapi.return_value = MagicMock()
            yield mock_fastapi

    def test_initialization(self, mock_dependencies, mock_lg):
        """Test server initialization."""
        from appinfra.app.fastapi.runtime.server import Server

        config = ApiConfig()
        adapter = MagicMock()

        server = Server(mock_lg, name="test-server", config=config, adapter=adapter)

        assert server.name == "test-server"
        assert server.config is config
        assert server._adapter is adapter
        assert server.inbox is None

    def test_is_subprocess_mode_false(self, mock_dependencies, mock_lg):
        """Test is_subprocess_mode without a requests Chan."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(mock_lg, name="test", config=ApiConfig(), adapter=MagicMock())

        assert server.is_subprocess_mode is False

    def test_is_subprocess_mode_true(self, mock_dependencies, mock_lg):
        """Test is_subprocess_mode with a requests Chan."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(
            mock_lg,
            name="test",
            config=ApiConfig(),
            adapter=MagicMock(),
            requests=Chan(1),
        )

        assert server.is_subprocess_mode is True

    def test_is_running_no_subprocess(self, mock_dependencies, mock_lg):
        """Test is_running when no subprocess started."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(mock_lg, name="test", config=ApiConfig(), adapter=MagicMock())

        assert server.is_running is False

    def test_inbox_reads_the_requests_chan(self, mock_dependencies, mock_lg):
        from appinfra.app.fastapi.runtime.server import Server

        requests: Chan = Chan(1)
        server = Server(
            mock_lg,
            name="test",
            config=ApiConfig(),
            adapter=MagicMock(),
            requests=requests,
        )
        server._bind_run(1)  # Private: as the first run's launch does
        requests.send(Request("x", Chan(1), 1, 1))

        assert server.inbox is not None
        assert server.inbox.recv(timeout=0) == (1, "x")

    def test_each_launch_takes_its_own_runs_requests(self, mock_dependencies, mock_lg):
        """Those a run sent before it ended are not taken from the next."""
        from appinfra.app.fastapi.runtime.server import Server

        requests: Chan = Chan(2)
        server = Server(
            mock_lg, "test", ApiConfig(), adapter=MagicMock(), requests=requests
        )
        server._launch(MagicMock(), Chan(None))  # Private: the first run
        requests.send(Request("old", Chan(1), 1, 1))
        server._launch(MagicMock(), Chan(None))  # its restart
        requests.send(Request("new", Chan(1), 2, 1))

        assert server.inbox is not None
        assert server.inbox.recv(timeout=0)[1] == "new"

    def test_app_property_builds_on_demand(self, mock_dependencies, mock_lg):
        """Test app property builds app on first access."""
        from appinfra.app.fastapi.runtime.server import Server

        adapter = MagicMock()
        adapter.build.return_value = MagicMock()

        server = Server(mock_lg, name="test", config=ApiConfig(), adapter=adapter)

        app1 = server.app
        app2 = server.app

        # Should only build once
        adapter.build.assert_called_once()
        assert app1 is app2


@pytest.fixture
def runtime_deps():
    """FastAPI, the Runtime and the Supervisor, mocked where Server uses them:
    no runtime, task or process is made. The supervisor is not running."""
    with (
        patch("appinfra.app.fastapi.runtime.server.FASTAPI_AVAILABLE", True),
        patch("appinfra.app.fastapi.runtime.server.FastAPI"),
        patch("appinfra.app.fastapi.runtime.server.Runtime") as runtime_cls,
        patch("appinfra.app.fastapi.runtime.server.Supervisor") as supervisor_cls,
    ):
        supervisor_cls.return_value.running = False
        yield {
            "runtime_cls": runtime_cls,
            "runtime": runtime_cls.return_value,
            "supervisor_cls": supervisor_cls,
            "supervisor": supervisor_cls.return_value,
        }


def _subprocess_server(config: ApiConfig | None = None, **kwargs):
    from appinfra.app.fastapi.runtime.server import Server

    return Server(
        MagicMock(),
        name="test",
        config=config or ApiConfig(),
        adapter=MagicMock(),
        requests=Chan(1),
        **kwargs,
    )


def _supervised(server, running: bool) -> MagicMock:
    """Give *server* a supervisor, *running* or done for good."""
    supervisor = MagicMock()
    supervisor.running = running
    server._supervisor = supervisor
    return supervisor


class TestServerSubprocessMode:
    """start_subprocess() and stop(), on a mocked supervisor."""

    def test_start_subprocess_requires_subprocess_mode(self, runtime_deps):
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(
            MagicMock(), name="test", config=ApiConfig(), adapter=MagicMock()
        )

        with pytest.raises(RuntimeError, match="subprocess mode"):
            server.start_subprocess()

    def test_start_subprocess_raises_if_running(self, runtime_deps):
        """Running, or waiting to restart: the supervisor's answer."""
        server = _subprocess_server()
        _supervised(server, running=True)

        with pytest.raises(RuntimeError, match="already running"):
            server.start_subprocess()

    def test_a_server_no_longer_supervised_starts_again(self, runtime_deps):
        """Failed with no restart left, say: the server can be started anew."""
        server = _subprocess_server()
        _supervised(server, running=False)

        server.start_subprocess()

        runtime_deps["supervisor"].start.assert_called_once()

    def test_start_subprocess_supervises_on_a_runtime_of_its_own(self, runtime_deps):
        """Without a runtime given, it starts one, and returns once the
        supervisor's first run serves."""
        from appinfra.app.fastapi.runtime.server import START_TIMEOUT

        server = _subprocess_server()

        assert server.start_subprocess() is None

        runtime = runtime_deps["runtime"]
        runtime.start.assert_called_once()
        lg, rt, name, *_ = runtime_deps["supervisor_cls"].call_args.args
        assert (rt, name) == (runtime, "uvicorn-test")
        runtime_deps["supervisor"].start.assert_called_once_with(START_TIMEOUT)

    def test_a_runs_end_ends_its_requests(self, runtime_deps):
        """The supervisor reports it: no route of that run waits any more."""
        server = _subprocess_server()
        server.start_subprocess()
        ended = runtime_deps["supervisor_cls"].call_args.args[5]
        server._bind_run(1)  # Private: as the run's launch does
        server._requests.send(Request("x", Chan(1), 1, 1))  # Private: as a route
        key, _ = server.inbox.recv(timeout=0)

        ended()

        assert server.inbox.pending_count == 0
        assert not server.inbox.reply(key, "late")

    def test_start_subprocess_runs_on_a_given_runtime(self, runtime_deps):
        """A given runtime is used as is: neither made nor started here."""
        given = MagicMock()
        server = _subprocess_server(runtime=given)

        server.start_subprocess()

        runtime_deps["runtime_cls"].assert_not_called()
        given.start.assert_not_called()
        assert runtime_deps["supervisor_cls"].call_args.args[1] is given

    @pytest.mark.parametrize("auto_restart", [True, False])
    @pytest.mark.parametrize("max_restarts", [0, 3])
    def test_the_restarts_are_the_configs(
        self, runtime_deps, auto_restart, max_restarts
    ):
        """max_restarts=0 is no limit, as Restarts reads its limit."""
        from appinfra.app.fastapi.runtime.supervisor import Restarts

        config = ApiConfig(
            auto_restart=auto_restart, max_restarts=max_restarts, restart_delay=2.5
        )
        _subprocess_server(config).start_subprocess()

        restarts = runtime_deps["supervisor_cls"].call_args.args[4]
        assert restarts == Restarts(auto_restart, max_restarts, 2.5)

    def test_a_run_is_a_process_task_reporting_on_its_events(self, runtime_deps):
        """The launch spawns serve() in a process, its end sent with its port."""
        from appinfra.app.fastapi.runtime.child import serve

        server = _subprocess_server()
        rt, events = MagicMock(), Chan(None)

        task = server._launch(rt, events)

        assert task is rt.spawn.return_value
        args = (
            "uvicorn-test",
            server._adapter,
            server._config,
            server._requests,
            events,
            1,  # the first run
        )
        rt.spawn.assert_called_once_with(
            serve, *args, name="uvicorn-test", target=Target.ISOLATED, done=events
        )

    def test_start_subprocess_sets_default_ipc_config(self, runtime_deps):
        config = ApiConfig()
        assert config.ipc is None
        server = _subprocess_server(config)

        server.start_subprocess()

        assert isinstance(server._config.ipc, IPCConfig)

    def test_a_bad_config_is_refused_before_anything_starts(self, runtime_deps):
        server = _subprocess_server(ApiConfig(port=70000))

        with pytest.raises(ConfigError, match="port"):
            server.start_subprocess()

        runtime_deps["runtime_cls"].assert_not_called()
        runtime_deps["supervisor_cls"].assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [StartError("ended"), TimeoutError("not up"), KeyboardInterrupt()],
    )
    def test_a_start_that_does_not_serve_leaves_nothing_running(
        self, runtime_deps, error
    ):
        """The first run fails, times out or is interrupted: the supervisor
        and the server's own runtime are stopped, and the error raised."""
        supervisor = runtime_deps["supervisor"]
        supervisor.start.side_effect = error
        server = _subprocess_server()

        with pytest.raises(type(error)) as raised:
            server.start_subprocess()

        assert raised.value is error
        supervisor.stop.assert_called_once_with(5.0)
        runtime_deps["runtime"].shutdown.assert_called_once()
        assert server._own_runtime is None

    def test_a_start_failure_outlives_a_stop_that_cannot_kill(self, runtime_deps):
        """The cleanup's stop times out on a hung child: the start's own
        failure is the one raised."""
        supervisor = runtime_deps["supervisor"]
        supervisor.start.side_effect = StartError("ended")
        supervisor.stop.side_effect = TimeoutError("outlived its kill")

        with pytest.raises(StartError, match="ended"):
            _subprocess_server().start_subprocess()

    def test_an_interrupt_outlives_a_stop_that_cannot_kill(self, runtime_deps):
        """Ctrl-C in a blocking start(), its child hung: the interrupt is the
        one raised."""
        supervisor = runtime_deps["supervisor"]
        supervisor.wait.side_effect = KeyboardInterrupt
        supervisor.stop.side_effect = TimeoutError("outlived its kill")

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start()

    def test_a_stop_that_cannot_kill_after_a_clean_end_raises(self, runtime_deps):
        """Nothing else to report: the blocking start() raises the stop's failure."""
        runtime_deps["supervisor"].stop.side_effect = TimeoutError("outlived its kill")

        with pytest.raises(TimeoutError, match="outlived its kill"):
            _subprocess_server().start()

    def test_a_stop_before_the_supervisor_is_known_stops_it(self, runtime_deps):
        """stop() from another thread as the supervisor is made finds none
        yet: the start stops it before its first run."""
        server = _subprocess_server(runtime=MagicMock())
        supervisor = runtime_deps["supervisor"]

        def made(*_args):
            server.stop()
            return supervisor

        runtime_deps["supervisor_cls"].side_effect = made

        server.start_subprocess()

        assert supervisor.method_calls[:2] == [call.stop(0), call.start(30.0)]

    def test_stop_stops_the_supervisor_and_its_own_runtime(self, runtime_deps):
        """Its own runtime gets what is left of the timeout: the supervisor's
        stop took 2 of its 3 seconds."""
        server = _subprocess_server()
        server.start_subprocess()
        now = [100.0]
        supervisor = runtime_deps["supervisor"]
        supervisor.stop.side_effect = lambda _timeout: now.__setitem__(0, 102.0)

        with patch("appinfra.app.fastapi.runtime.server.time") as clock:
            clock.monotonic.side_effect = lambda: now[0]
            server.stop(timeout=3.0)

        supervisor.stop.assert_called_once_with(3.0)
        runtime_deps["runtime"].shutdown.assert_called_once_with(timeout=1.0)
        assert server._own_runtime is None

    def test_stop_leaves_a_given_runtime_running(self, runtime_deps):
        given = MagicMock()
        server = _subprocess_server(runtime=given)
        server.start_subprocess()

        server.stop()

        runtime_deps["supervisor"].stop.assert_called_once()
        given.shutdown.assert_not_called()

    def test_a_failed_stop_still_stops_its_own_runtime(self, runtime_deps):
        runtime_deps["supervisor"].stop.side_effect = TimeoutError("outlived its kill")
        server = _subprocess_server()
        server.start_subprocess()

        with pytest.raises(TimeoutError):
            server.stop()

        runtime_deps["runtime"].shutdown.assert_called_once()

    def test_a_stop_after_a_failed_one_in_a_given_runtime_returns(self, runtime_deps):
        """The child outlived its kill: a later stop() asks the supervisor
        again, which has none left to stop."""
        given = MagicMock()
        supervisor = runtime_deps["supervisor"]
        supervisor.stop.side_effect = [TimeoutError("outlived its kill"), None]
        server = _subprocess_server(runtime=given)
        server.start_subprocess()

        with pytest.raises(TimeoutError):
            server.stop()
        server.stop()

        assert supervisor.stop.call_args_list == [call(5.0), call(5.0)]
        given.shutdown.assert_not_called()

    def test_stop_in_a_coroutine_is_refused_and_stops_nothing(self, runtime_deps):
        """It would block the event loop: refused before anything is asked
        to stop, naming the way off the loop."""
        server = _subprocess_server()
        server.start_subprocess()

        async def stops() -> None:
            server.stop()

        with pytest.raises(RuntimeError, match="to_thread"):
            asyncio.run(stops())
        runtime_deps["supervisor"].stop.assert_not_called()
        runtime_deps["runtime"].shutdown.assert_not_called()

    def test_start_in_a_coroutine_is_refused_and_starts_nothing(self, runtime_deps):
        """Its wait for the server to come up would block the event loop."""
        server = _subprocess_server()

        async def starts() -> None:
            server.start_subprocess()

        with pytest.raises(RuntimeError, match="to_thread"):
            asyncio.run(starts())
        runtime_deps["runtime_cls"].assert_not_called()

    def test_a_negative_stop_timeout_changes_nothing(self, runtime_deps):
        server = _subprocess_server()
        server.start_subprocess()

        with pytest.raises(ValueError, match="negative"):
            server.stop(timeout=-1.0)

        runtime_deps["supervisor"].stop.assert_not_called()
        runtime_deps["runtime"].shutdown.assert_not_called()

    def test_stop_does_nothing_if_not_started(self, runtime_deps):
        server = _subprocess_server()

        server.stop()

        runtime_deps["runtime_cls"].assert_not_called()


class TestServerRun:
    """What the server reads of its current run."""

    @pytest.fixture
    def server(self, runtime_deps):
        return _subprocess_server()

    def test_process_is_the_current_runs(self, server):
        supervisor = _supervised(server, running=True)

        assert server.process is supervisor.task.process

    def test_no_task_no_process(self, server):
        """Between a crash and its restart, or before the first: no subprocess."""
        supervisor = _supervised(server, running=True)
        supervisor.task = None

        assert server.process is None
        assert server.pid is None
        assert server.is_running is False

    @pytest.mark.parametrize("alive", [True, False])
    def test_pid_and_is_running_read_the_current_detail(self, server, alive):
        supervisor = _supervised(server, running=True)
        detail = supervisor.task.process.detail.return_value
        detail.pid, detail.alive = 4321, alive

        assert server.pid == 4321
        assert server.is_running is alive

    @pytest.mark.parametrize(("bound", "port"), [(0, 8000), (8123, 8123)])
    def test_the_port_is_the_runs_once_it_serves(self, runtime_deps, bound, port):
        server = _subprocess_server(ApiConfig(port=8000))
        _supervised(server, running=True).port = bound

        assert server.port == port

    def test_the_subprocess_is_named_after_the_server(self, server):
        """Two servers on OS-picked ports are told apart in process and log names."""
        assert server.subprocess_name == "uvicorn-test"


class TestServerValidation:
    """Tests for Server validation methods."""

    def test_validate_subprocess_mode_not_configured(self, runtime_deps):
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(
            MagicMock(), name="test", config=ApiConfig(), adapter=MagicMock()
        )

        with pytest.raises(RuntimeError, match="subprocess mode"):
            server._validate_subprocess_mode()

    def test_validate_subprocess_mode_passes(self, runtime_deps):
        _subprocess_server()._validate_subprocess_mode()


class TestBuildUvicornLogConfig:
    """Tests for _build_uvicorn_log_config function."""

    @pytest.fixture
    def mock_dependencies(self):
        """Mock dependencies."""
        with (
            patch("appinfra.app.fastapi.runtime.server.FASTAPI_AVAILABLE", True),
            patch("appinfra.app.fastapi.runtime.server.FastAPI"),
        ):
            yield

    def test_default_config(self, mock_dependencies):
        """Test log config with defaults."""
        from appinfra.app.fastapi.runtime.server import _build_uvicorn_log_config

        config = ApiConfig()
        log_config = _build_uvicorn_log_config(config)

        assert log_config["version"] == 1
        assert log_config["disable_existing_loggers"] is True
        assert "uvicorn" in log_config["loggers"]
        assert log_config["loggers"]["uvicorn"]["level"] == "WARNING"

    def test_access_log_enabled(self, mock_dependencies):
        """Test log config with access logging enabled."""
        from appinfra.app.fastapi.config.uvicorn import UvicornConfig
        from appinfra.app.fastapi.runtime.server import _build_uvicorn_log_config

        config = ApiConfig(uvicorn=UvicornConfig(access_log=True, log_level="info"))
        log_config = _build_uvicorn_log_config(config)

        assert log_config["loggers"]["uvicorn.access"]["level"] == "INFO"


class TestServerStart:
    """Tests for server start methods."""

    def test_start_returns_once_no_run_will_follow_and_stops(self, runtime_deps):
        """Blocking start() in subprocess mode waits on the supervisor: once
        it returns, the server is stopped."""
        server = _subprocess_server()

        with patch.object(server, "stop", wraps=server.stop) as stop:
            server.start()

        runtime_deps["supervisor"].wait.assert_called_once_with()
        stop.assert_called_once()

    def test_a_stop_ends_a_blocking_start_quietly(self, runtime_deps):
        """The runtime's stop ends the supervision: start() returns."""
        runtime_deps["supervisor"].wait.side_effect = StoppedError()

        _subprocess_server().start()

    def test_a_server_that_failed_for_good_fails_a_blocking_start(self, runtime_deps):
        """No restart left: start() raises what the server failed with, and
        stops the server still."""
        runtime_deps["supervisor"].wait.side_effect = RuntimeError("crashed")

        with pytest.raises(RuntimeError, match="crashed"):
            _subprocess_server().start()

        runtime_deps["runtime"].shutdown.assert_called_once()

    def test_ctrl_c_while_blocking_stops_the_server(self, runtime_deps):
        runtime_deps["supervisor"].wait.side_effect = KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start()

        runtime_deps["supervisor"].stop.assert_called_once()
        runtime_deps["runtime"].shutdown.assert_called_once()

    def test_start_direct_mode(self, runtime_deps):
        """Test start() in direct mode."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(
            MagicMock(), name="test", config=ApiConfig(), adapter=MagicMock()
        )

        with patch.object(server, "_run_direct") as mock_run:
            server.start()
            mock_run.assert_called_once()

    def test_run_direct(self, runtime_deps):
        """Test _run_direct runs uvicorn."""
        from appinfra.app.fastapi.runtime.server import Server

        mock_adapter = MagicMock()
        mock_app = MagicMock()
        mock_adapter.build.return_value = mock_app

        server = Server(
            MagicMock(),
            name="test",
            config=ApiConfig(host="127.0.0.1", port=9000),
            adapter=mock_adapter,
        )

        # uvicorn is lazily imported, so mock it in sys.modules
        mock_uvicorn = MagicMock()
        with patch.dict(sys.modules, {"uvicorn": mock_uvicorn}):
            server._run_direct()

            mock_uvicorn.run.assert_called_once()
            call_args = mock_uvicorn.run.call_args
            assert call_args[0][0] is mock_app
            assert call_args[1]["host"] == "127.0.0.1"
            assert call_args[1]["port"] == 9000


class TestCheckConfig:
    """The configuration is checked in the parent, before a run starts."""

    def test_rejects_multiple_workers(self):
        """workers != 1 is refused: the subprocess passes uvicorn an app object."""
        from appinfra.app.fastapi.config.uvicorn import UvicornConfig
        from appinfra.app.fastapi.runtime.child import check_config

        with pytest.raises(ConfigError, match="workers"):
            check_config(ApiConfig(uvicorn=UvicornConfig(workers=4)))

    @pytest.mark.parametrize("port", [-1, 65536])
    def test_rejects_a_port_out_of_range(self, port: int):
        from appinfra.app.fastapi.runtime.child import check_config

        with pytest.raises(ConfigError, match="port"):
            check_config(ApiConfig(port=port))

    def test_rejects_no_host(self):
        from appinfra.app.fastapi.runtime.child import check_config

        with pytest.raises(ConfigError, match="Host"):
            check_config(ApiConfig(host=""))

    def test_rejects_a_telemetry_option_on_a_fastapi_without_telemetry(self):
        """Refused in the parent, before a spawn, as in direct mode."""
        from appinfra.app.fastapi.runtime.child import check_config

        config = ApiConfig(telemetry={"tracing": False})
        with (
            patch("appinfra.app.fastapi.runtime.adapter.NATIVE_TELEMETRY", False),
            pytest.raises(ConfigError, match="needs FastAPI 0.142"),
        ):
            check_config(config)

    @pytest.mark.parametrize("port", [0, 8000, 65535])
    def test_accepts_a_port_in_range(self, port: int):
        from appinfra.app.fastapi.runtime.child import check_config

        check_config(ApiConfig(port=port))

    def test_rejects_a_negative_reply_capacity(self):
        """Refused in the parent, not by every request in the subprocess."""
        from appinfra.app.fastapi.runtime.child import check_config

        with pytest.raises(ConfigError, match="reply_capacity"):
            check_config(ApiConfig(ipc=IPCConfig(reply_capacity=-1)))

    @pytest.mark.parametrize("capacity", [0, 64, None])
    def test_accepts_a_reply_capacity_of_0_or_more_or_none(self, capacity: int | None):
        from appinfra.app.fastapi.runtime.child import check_config

        check_config(ApiConfig(ipc=IPCConfig(reply_capacity=capacity)))
