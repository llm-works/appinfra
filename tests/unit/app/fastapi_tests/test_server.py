# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for Server runtime."""

import asyncio
import sys
from unittest.mock import ANY, MagicMock, call, patch

import pytest

from appinfra.app.fastapi.config.api import ApiConfig
from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.errors import ConfigError, StartError, StartTimeoutError
from appinfra.app.fastapi.runtime.app import Step
from appinfra.runtime import (
    Chan,
    RuntimeFailedError,
    StoppedError,
    Target,
    TaskState,
)
from appinfra.service import NotReadyError


def _not_ready_by(cause: BaseException) -> NotReadyError:
    """The NotReadyError of a run that ended by *cause*."""
    error = NotReadyError("uvicorn-test")
    error.__cause__ = cause
    return error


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

        server = Server(mock_lg, name="test-server", config=config, steps=[])

        assert server.name == "test-server"
        assert server.config is config
        assert server.inbox is None

    def test_the_port_0_error_names_in_process_mode(self, mock_dependencies, mock_lg):
        """The refusal says in-process mode never reports the port the OS picked."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(mock_lg, name="test", config=ApiConfig(port=0), steps=[])

        with pytest.raises(RuntimeError, match="in-process"):
            server.is_own_address("localhost", 8123)

    def test_is_subprocess_mode_false(self, mock_dependencies, mock_lg):
        """Test is_subprocess_mode without a requests Chan."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(mock_lg, name="test", config=ApiConfig(), steps=[])

        assert server.is_subprocess_mode is False

    def test_is_subprocess_mode_true(self, mock_dependencies, mock_lg):
        """Test is_subprocess_mode with a requests Chan."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(
            mock_lg,
            name="test",
            config=ApiConfig(),
            steps=[],
            requests=Chan(1),
        )

        assert server.is_subprocess_mode is True

    def test_is_running_no_subprocess(self, mock_dependencies, mock_lg):
        """Test is_running when no subprocess started."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(mock_lg, name="test", config=ApiConfig(), steps=[])

        assert server.is_running is False

    def test_inbox_reads_the_requests_chan(self, mock_dependencies, mock_lg):
        from appinfra.app.fastapi.runtime.server import Server

        requests: Chan = Chan(1)
        server = Server(
            mock_lg,
            name="test",
            config=ApiConfig(),
            steps=[],
            requests=requests,
        )
        requests.send(("x", Chan(1), (1, 7), 1))

        assert server.inbox is not None
        assert server.inbox.recv(timeout=0) == (1, "x")

    def test_app_property_builds_on_demand(self, mock_dependencies, mock_lg):
        """Test app property builds app on first access."""
        from appinfra.app.fastapi.runtime.server import Server

        config, steps = ApiConfig(), [Step("add_api_route")]
        server = Server(mock_lg, name="test", config=config, steps=steps)

        with patch("appinfra.app.fastapi.runtime.server.build_app") as build:
            app1 = server.app
            app2 = server.app

        build.assert_called_once_with(config, steps)
        assert app1 is app2


@pytest.fixture
def runtime_deps():
    """FastAPI, the Runtime and the Services, mocked where Server uses them:
    no runtime, task or process is made. The first run serves at once, and
    the follower of the runs is not running."""
    with (
        patch("appinfra.app.fastapi.runtime.server.FASTAPI_AVAILABLE", True),
        patch("appinfra.app.fastapi.runtime.server.FastAPI"),
        patch("appinfra.app.fastapi.runtime.server.Runtime") as runtime_cls,
        patch("appinfra.app.fastapi.runtime.server.Services") as services_cls,
    ):
        runtime = runtime_cls.return_value
        runtime.spawn.return_value.alive.return_value = False
        services = services_cls.start.return_value
        services.remove.return_value = None
        services.spawn.return_value.lost = False
        services.spawn.return_value.id = 1  # task ids are ints: runs compare
        yield {
            "runtime_cls": runtime_cls,
            "runtime": runtime,
            "follower": runtime.spawn.return_value,
            "services_cls": services_cls,
            "services": services,
            "run": services.spawn.return_value,
        }


def _subprocess_server(config: ApiConfig | None = None, **kwargs):
    from appinfra.app.fastapi.runtime.server import Server

    return Server(
        MagicMock(),
        name="test",
        config=config or ApiConfig(),
        steps=[],
        requests=Chan(1),
        **kwargs,
    )


def _lost_run() -> MagicMock:
    """A run that outlives its kill."""
    run = MagicMock()
    run.lost, run.id = True, 2
    return run


def _joins_and_removes(runtime_deps) -> list[str]:
    """Filled as the run is "joined", and "removed" from the Services."""
    order: list[str] = []
    run, services = runtime_deps["run"], runtime_deps["services"]
    run.join.side_effect = lambda *_, **__: order.append("joined")
    services.remove.side_effect = lambda *_, **__: order.append("removed")
    return order


class TestServerSubprocessMode:
    """start_subprocess() and stop(), on a mocked Services."""

    def test_start_subprocess_requires_subprocess_mode(self, runtime_deps):
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(MagicMock(), name="test", config=ApiConfig(), steps=[])

        with pytest.raises(RuntimeError, match="subprocess mode"):
            server.start_subprocess()

    def test_start_subprocess_raises_if_running(self, runtime_deps):
        """Running, or waiting to restart: the follower is alive."""
        server = _subprocess_server()
        server._follower = MagicMock()

        with pytest.raises(RuntimeError, match="already running"):
            server.start_subprocess()

    def test_a_server_no_longer_followed_starts_again(self, runtime_deps):
        """Failed with no restart left, say: the server can be started anew."""
        server = _subprocess_server()
        server._follower = runtime_deps["follower"]

        server.start_subprocess()

        runtime_deps["services"].spawn.assert_called_once()

    def test_start_subprocess_runs_on_a_runtime_of_its_own(self, runtime_deps):
        """Without a runtime given, it starts one, and returns once the first
        run serves."""
        server = _subprocess_server()

        assert server.start_subprocess() is None

        runtime = runtime_deps["runtime"]
        runtime.start.assert_called_once()
        assert runtime_deps["services_cls"].start.call_args.args[0] is runtime

    def test_each_run_has_the_configured_start_timeout(self, runtime_deps):
        from appinfra.service import Config as ServicesConfig

        _subprocess_server(ApiConfig(start_timeout=7.0)).start_subprocess()

        services_config = runtime_deps["services_cls"].start.call_args.args[1]
        assert services_config == ServicesConfig()
        assert runtime_deps["run"].wait_ready.call_args.args == (7.0,)

    def test_start_subprocess_runs_on_a_given_runtime(self, runtime_deps):
        """A given runtime is used as is: neither made nor started here."""
        given = MagicMock()
        server = _subprocess_server(runtime=given)

        server.start_subprocess()

        runtime_deps["runtime_cls"].assert_not_called()
        given.start.assert_not_called()
        assert runtime_deps["services_cls"].start.call_args.args[0] is given

    @pytest.mark.parametrize("auto_restart", [True, False])
    @pytest.mark.parametrize("max_restarts", [0, 3])
    def test_the_restarts_are_the_configs(
        self, runtime_deps, auto_restart, max_restarts
    ):
        """A flat delay; max_restarts=0 is no limit."""
        from appinfra.service import RestartPolicy

        config = ApiConfig(
            auto_restart=auto_restart, max_restarts=max_restarts, restart_delay=2.5
        )
        _subprocess_server(config).start_subprocess()

        policy = runtime_deps["services"].spawn.call_args.kwargs["restart"]
        limit = max_restarts or None
        expected = RestartPolicy(
            max_restarts=limit, delay=2.5, backoff=1.0, max_delay=2.5
        )
        assert policy == (expected if auto_restart else None)

    def test_a_run_is_uvicorn_in_a_process_of_its_own(self, runtime_deps):
        from appinfra.app.fastapi.runtime.child import Uvicorn

        server = _subprocess_server()
        server.start_subprocess()

        service = runtime_deps["services"].spawn.call_args.args[0]
        assert isinstance(service, Uvicorn)
        assert service.name == "uvicorn-test"
        assert service.default_target is Target.ISOLATED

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
        runtime_deps["services_cls"].start.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "raised"),
        [
            (NotReadyError("uvicorn-test"), StartError),
            (TimeoutError("not up"), StartTimeoutError),
            # The run's own start_timeout, past before the wait's
            (_not_ready_by(StartTimeoutError("not serving")), StartTimeoutError),
            # A timeout of the app's own, a lifespan hook's say: a failure
            (_not_ready_by(TimeoutError("db connect")), StartError),
            (KeyboardInterrupt(), KeyboardInterrupt),
        ],
    )
    def test_a_start_that_does_not_serve_leaves_nothing_running(
        self, runtime_deps, error, raised
    ):
        """The first run fails, times out or is interrupted: the Services and
        the server's own runtime are stopped, and the error raised."""
        runtime_deps["run"].wait_ready.side_effect = error
        server = _subprocess_server()

        with pytest.raises(raised) as info:
            server.start_subprocess()

        assert type(info.value) is raised

        runtime_deps["services"].remove.assert_called_once_with(
            "uvicorn-test", timeout=ANY
        )
        runtime_deps["services"].cancel.assert_called_once()
        runtime_deps["runtime"]._end.assert_called_once()
        assert server._own_runtime is None

    def test_a_start_failure_outlives_a_stop_that_cannot_kill(self, runtime_deps):
        """The cleanup's stop times out on a hung child: the start's own
        failure is the one raised."""
        runtime_deps["run"].wait_ready.side_effect = NotReadyError("uvicorn-test")
        runtime_deps["services"].remove.return_value = _lost_run()

        with pytest.raises(StartError, match="ended before it served"):
            _subprocess_server().start_subprocess()

    def test_an_interrupt_outlives_a_stop_that_cannot_kill(self, runtime_deps):
        """Ctrl-C in a blocking start(), its child hung: the interrupt is the
        one raised."""
        runtime_deps["follower"].join.side_effect = KeyboardInterrupt
        runtime_deps["services"].remove.return_value = _lost_run()

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start()

    def test_an_interrupt_outlives_a_failed_runtime_of_its_own(self, runtime_deps):
        """Ctrl-C in a blocking start(), the server's runtime failed: the
        interrupt is the one raised."""
        runtime_deps["follower"].join.side_effect = KeyboardInterrupt
        runtime_deps["runtime"]._end.side_effect = RuntimeFailedError("rt-io")

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start()

    def test_an_interrupt_in_start_subprocess_outlives_a_failed_runtime_of_its_own(
        self, runtime_deps
    ):
        """Ctrl-C as start_subprocess() waits to serve, the server's runtime
        failed: the interrupt is the one raised."""
        runtime_deps["run"].wait_ready.side_effect = KeyboardInterrupt
        runtime_deps["runtime"]._end.side_effect = RuntimeFailedError("rt-io")

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start_subprocess()

    def test_a_failed_runtime_of_its_own_wins_over_a_start_failure(self, runtime_deps):
        """A start failure, most likely the failure's consequence, gives way."""
        runtime_deps["run"].wait_ready.side_effect = NotReadyError("uvicorn-test")
        runtime_deps["runtime"]._end.side_effect = RuntimeFailedError("rt-io")

        with pytest.raises(RuntimeFailedError):
            _subprocess_server().start_subprocess()

    def test_a_stop_that_cannot_kill_after_a_clean_end_raises(self, runtime_deps):
        """Nothing else to report: the blocking start() raises the stop's failure."""
        runtime_deps["services"].remove.return_value = _lost_run()

        with pytest.raises(TimeoutError, match="after its kill"):
            _subprocess_server().start()

    def test_a_stop_before_the_services_is_known_stops_it(self, runtime_deps):
        """stop() from another thread as the Services starts finds none yet:
        the start stops it before its first run, and fails."""
        server = _subprocess_server(runtime=MagicMock())
        services = runtime_deps["services"]

        def started(*_args):
            server.stop()
            return services

        runtime_deps["services_cls"].start.side_effect = started

        with pytest.raises(StartError, match="stopped while starting"):
            server.start_subprocess()

        assert services.method_calls[0] == call.cancel()

    @pytest.mark.parametrize(
        "raised", [None, TimeoutError("not up")], ids=["serves", "times-out"]
    )
    def test_a_start_waits_out_the_stop_that_ends_it(self, runtime_deps, raised):
        """Its own cleanup cancels the run too, with less time than stop()
        gave it: the run has ended by then."""
        server = _subprocess_server()
        run, order = runtime_deps["run"], _joins_and_removes(runtime_deps)

        def stopped(*_args, **_kwargs):
            server.stop(timeout=60.0)
            run.state = TaskState.STOPPING
            if raised is not None:
                raise raised

        run.wait_ready.side_effect = stopped

        with pytest.raises(StartError):
            server.start_subprocess()

        assert order == ["removed", "joined", "removed"]

    def test_a_blocking_start_waits_out_its_runtimes_stop(self, runtime_deps):
        """The run keeps the time the runtime's stop gave it."""
        order = _joins_and_removes(runtime_deps)
        runtime_deps["run"].state = TaskState.STOPPING
        runtime_deps["follower"].join.side_effect = [StoppedError(), True]

        _subprocess_server().start()

        assert order == ["joined", "removed"]

    def test_stop_stops_the_services_and_its_own_runtime(self, runtime_deps):
        """Its own runtime gets what is left of the timeout: the run's stop
        took 2 of its 3 seconds."""
        server = _subprocess_server()
        server.start_subprocess()
        now = [100.0]
        services = runtime_deps["services"]
        services.remove.side_effect = lambda _name, timeout: now.__setitem__(0, 102.0)

        with patch("appinfra.app.fastapi.runtime.server.time") as clock:
            clock.monotonic.side_effect = lambda: now[0]
            server.stop(timeout=3.0)

        services.remove.assert_called_once_with("uvicorn-test", timeout=3.0)
        services.cancel.assert_called_once()
        runtime_deps["runtime"]._end.assert_called_once_with(1.0)
        assert server._own_runtime is None

    def test_stop_gives_the_removal_the_time_left_of_its_timeout(self, runtime_deps):
        """The run is killed past stop()'s timeout, not the Services' stop_timeout."""
        server = _subprocess_server()
        server.start_subprocess()
        services = runtime_deps["services"]

        with patch("appinfra.app.fastapi.runtime.server.time") as clock:
            clock.monotonic.return_value = 100.0
            server.stop(timeout=60.0)

        services.remove.assert_called_once_with("uvicorn-test", timeout=60.0)

    def test_stop_does_not_cancel_the_removed_run_again(self, runtime_deps):
        """A second cancel, given no timeout, would bring the runtime's
        stop_timeout, and the earlier deadline kills."""
        server = _subprocess_server()
        server.start_subprocess()
        run = runtime_deps["services"].remove.return_value = runtime_deps["run"]

        server.stop(timeout=60.0)

        run.cancel.assert_not_called()
        run.join.assert_called_once()

    def test_stop_leaves_a_given_runtime_running(self, runtime_deps):
        given = MagicMock()
        server = _subprocess_server(runtime=given)
        server.start_subprocess()

        server.stop()

        runtime_deps["services"].remove.assert_called_once()
        given._end.assert_not_called()

    def test_a_failed_stop_still_stops_its_own_runtime(self, runtime_deps):
        server = _subprocess_server()
        server.start_subprocess()
        runtime_deps["services"].remove.return_value = _lost_run()

        with pytest.raises(TimeoutError):
            server.stop()

        runtime_deps["services"].cancel.assert_called_once()
        runtime_deps["runtime"]._end.assert_called_once()

    def test_a_stop_after_a_failed_one_in_a_given_runtime_returns(self, runtime_deps):
        """The child outlived its kill: a later stop() finds no run to stop."""
        given = MagicMock()
        services = runtime_deps["services"]
        services.remove.side_effect = [_lost_run(), None]
        server = _subprocess_server(runtime=given)
        server.start_subprocess()

        with pytest.raises(TimeoutError):
            server.stop()
        server.stop()

        assert services.remove.call_count == 2
        given._end.assert_not_called()

    def test_stop_in_a_coroutine_is_refused_and_stops_nothing(self, runtime_deps):
        """It would block the event loop: refused before anything is asked
        to stop, naming the way off the loop."""
        server = _subprocess_server()
        server.start_subprocess()

        async def stops() -> None:
            server.stop()

        with pytest.raises(RuntimeError, match="to_thread"):
            asyncio.run(stops())
        runtime_deps["services"].remove.assert_not_called()
        runtime_deps["runtime"]._end.assert_not_called()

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

        runtime_deps["services"].remove.assert_not_called()
        runtime_deps["runtime"]._end.assert_not_called()

    def test_stop_does_nothing_if_not_started(self, runtime_deps):
        server = _subprocess_server()

        server.stop()

        runtime_deps["runtime_cls"].assert_not_called()


class TestServerRuns:
    """The inbox takes each run's requests, and ends them as the run ends."""

    def test_the_services_end_once_no_run_follows(self, runtime_deps):
        """Ended cleanly, or failed with no restart left: no stop() comes to
        cancel them, and a start again makes new ones."""
        server = _subprocess_server()
        services, run = MagicMock(), MagicMock(id=7)
        services.current.return_value = None

        with patch("appinfra.app.fastapi.runtime.server.this_task"):
            server._follow(services, 1, run)  # Private: the follower's loop

        services.cancel.assert_called_once()

    def test_no_run_following_ends_the_requests_of_every_run_of_the_start(
        self, runtime_deps
    ):
        """A restart that ended before the follower looked, the last: it never
        saw that run end."""
        server = _subprocess_server()
        server._requests.send(("x", Chan(1), (1, 8), 1))  # Private
        key, _ = server.inbox.recv(timeout=0)
        services = MagicMock()
        services.current.return_value = None

        with patch("appinfra.app.fastapi.runtime.server.this_task"):
            server._follow(services, 1, MagicMock(id=7))  # Private

        assert server.inbox.pending_count == 0
        assert not server.inbox.reply(key, "late")

    def test_a_first_run_that_fails_ends_its_requests(self, runtime_deps):
        """Sent from its startup, say: no follower or stop() ends them."""
        runtime_deps["run"].id = 7
        server = _subprocess_server()
        taken = []

        def fails(*_args, **_kwargs):
            server._requests.send(("x", Chan(1), (1, 7), 1))  # Private
            taken.append(server.inbox.recv(timeout=0)[0])
            raise NotReadyError("uvicorn-test")

        runtime_deps["run"].wait_ready.side_effect = fails

        with pytest.raises(StartError):
            server.start_subprocess()

        assert server.inbox.pending_count == 0
        assert not server.inbox.reply(taken[0], "late")

    def test_a_restarts_request_is_taken_before_its_run_is_followed(self, runtime_deps):
        """The first request of a restart can come before the follower sees
        the run it came from."""
        runtime_deps["run"].id = 7
        server = _subprocess_server()
        server.start_subprocess()

        server._requests.send(("x", Chan(1), (1, 8), 1))  # Private

        assert server.inbox.recv(timeout=0)[1] == "x"

    def test_stop_ends_the_current_runs_requests(self, runtime_deps):
        runtime_deps["run"].id = 7
        runtime_deps["services"].remove.return_value = runtime_deps["run"]
        server = _subprocess_server()
        server.start_subprocess()
        server._requests.send(("x", Chan(1), (1, 7), 1))  # Private
        key, _ = server.inbox.recv(timeout=0)

        server.stop()

        assert server.inbox.pending_count == 0
        assert not server.inbox.reply(key, "late")

    def test_a_stop_ends_its_own_starts_run_not_a_later_starts(self, runtime_deps):
        """A start on another thread, while the stop waits for the run's end:
        its run may have the task id of the one stopped."""
        runtime_deps["run"].id = 7
        runtime_deps["services"].remove.return_value = runtime_deps["run"]
        server = _subprocess_server()
        server.start_subprocess()

        def ended_meanwhile(run, timeout):
            server._starts += 1  # Private: the later start's

        with patch("appinfra.app.fastapi.runtime.server._end", ended_meanwhile):
            server.stop()
        server._requests.send(("new", Chan(1), (2, 7), 1))  # Private

        assert server.inbox.recv(timeout=0)[1] == "new"

    def test_a_server_started_again_takes_its_new_runs_requests(self, runtime_deps):
        """Its runtime of its own starts anew, task ids too: a run of the new
        start may have the task id of one ended before it."""
        runtime_deps["run"].id = 7
        runtime_deps["services"].remove.return_value = runtime_deps["run"]
        server = _subprocess_server()
        server.start_subprocess()
        server.stop()
        runtime_deps["run"].alive.return_value = False  # stop() ended it
        server.start_subprocess()

        server._requests.send(("old", Chan(1), (1, 7), 1))  # Private
        with pytest.raises(TimeoutError):  # takes it, of a run that ended
            server.inbox.recv(timeout=0)
        server._requests.send(("new", Chan(1), (2, 7), 1))  # Private

        assert server.inbox.recv(timeout=0)[1] == "new"


class TestServerRun:
    """What the server reads of its current run."""

    @pytest.fixture
    def server(self, runtime_deps):
        server = _subprocess_server(ApiConfig(port=8000))
        server._run, server._starts = MagicMock(id=7), 1  # Private
        return server

    def test_process_is_the_current_runs(self, server):
        assert server.process is server._run.process

    @pytest.mark.parametrize("run", [None, MagicMock(**{"alive.return_value": False})])
    def test_no_live_run_no_process(self, server, run):
        """Between a crash and its restart, or before the first: no subprocess."""
        server._run = run

        assert server.process is None
        assert server.pid is None
        assert server.is_running is False

    @pytest.mark.parametrize("alive", [True, False])
    def test_pid_and_is_running_read_the_current_detail(self, server, alive):
        detail = server._run.process.detail.return_value
        detail.pid, detail.alive = 4321, alive

        assert server.pid == 4321
        assert server.is_running is alive

    @pytest.mark.parametrize(
        ("reported", "port"),
        [
            ([], 8000),
            ([((1, 7), (("0.0.0.0", 8123),))], 8123),
            ([((1, 6), (("0.0.0.0", 8123),))], 8000),
        ],
    )
    def test_the_port_is_the_current_runs_once_it_serves(self, server, reported, port):
        """Until the current run reports its port, the configured one: an
        earlier run's does not count."""
        for item in reported:
            server._ports.send(item)

        assert server.port == port

    def test_own_address_is_checked_against_the_bound_port(self, server):
        """The address and port the run bound, not the configured port."""
        server._ports.send(((1, 7), (("0.0.0.0", 8123),)))
        with patch(
            "appinfra.app.fastapi.runtime.server.reaches_listener", return_value=True
        ) as fake:
            assert server.is_own_address("gpu-box", 8123)

        fake.assert_called_once_with(
            "gpu-box", 8123, bind_host="0.0.0.0", bind_port=8123
        )

    @pytest.mark.parametrize(
        ("port", "own"), [(34685, False), (42935, True)], ids=["v4-port", "v6-port"]
    )
    def test_own_address_pairs_each_socket_with_its_own_port(self, server, port, own):
        """Port 0 on a host of two addresses: a port each; ::1 is ours on its own."""
        server._config.port = 0  # the reported ports, not the configured 0, count
        server._ports.send(((1, 7), (("127.0.0.1", 34685), ("::1", 42935))))

        def same(host, port, *, bind_host, bind_port):  # an address is only itself
            return (host, port) == (bind_host, bind_port)

        with patch("appinfra.app.fastapi.runtime.server.reaches_listener", same):
            assert server.is_own_address("::1", port) is own

    def test_own_address_before_a_port_0_server_serves_is_refused(self, server):
        """No port to compare against yet: an error, not a silent "not me"."""
        server._config.port = 0  # no run reported a port yet

        with pytest.raises(RuntimeError, match="port 0"):
            server.is_own_address("localhost", 8123)

    def test_own_address_in_a_coroutine_is_refused(self, server):
        """Name resolution would block the event loop: refused before any lookup."""

        async def checks() -> None:
            server.is_own_address("localhost", 8000)

        with (
            patch("appinfra.app.fastapi.runtime.server.reaches_listener") as fake,
            pytest.raises(RuntimeError, match="to_thread"),
        ):
            asyncio.run(checks())
        fake.assert_not_called()

    def test_an_earlier_starts_port_is_not_the_current_runs(self, server):
        """A start on a runtime of its own anew: its run may have the task id
        of an earlier start's."""
        server._ports.send(((1, 7), (("0.0.0.0", 8123),)))
        server._starts = 2  # Private

        assert server.port == 8000

    def test_the_subprocess_is_named_after_the_server(self, server):
        """Two servers on OS-picked ports are told apart in process and log names."""
        assert server.subprocess_name == "uvicorn-test"


class TestServerValidation:
    """Tests for Server validation methods."""

    def test_validate_subprocess_mode_not_configured(self, runtime_deps):
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(MagicMock(), name="test", config=ApiConfig(), steps=[])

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
        """Blocking start() in subprocess mode waits on the follower of the
        runs: once it returns, the server is stopped."""
        server = _subprocess_server()

        with patch.object(server, "stop", wraps=server.stop) as stop:
            server.start()

        runtime_deps["follower"].wait.assert_called_once_with()
        stop.assert_called_once()

    def test_a_stop_ends_a_blocking_start_quietly(self, runtime_deps):
        """The runtime's stop ends the wait: start() returns."""
        runtime_deps["follower"].join.side_effect = [StoppedError(), True]

        _subprocess_server().start()

    def test_a_server_that_failed_for_good_fails_a_blocking_start(self, runtime_deps):
        """No restart left: start() raises what the server failed with, and
        stops the server still."""
        runtime_deps["follower"].wait.side_effect = RuntimeError("crashed")

        with pytest.raises(RuntimeError, match="crashed"):
            _subprocess_server().start()

        runtime_deps["runtime"]._end.assert_called_once()

    def test_ctrl_c_while_blocking_stops_the_server(self, runtime_deps):
        runtime_deps["follower"].join.side_effect = KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _subprocess_server().start()

        runtime_deps["services"].remove.assert_called_once()
        runtime_deps["runtime"]._end.assert_called_once()

    def test_start_direct_mode(self, runtime_deps):
        """Test start() in direct mode."""
        from appinfra.app.fastapi.runtime.server import Server

        server = Server(MagicMock(), name="test", config=ApiConfig(), steps=[])

        with patch.object(server, "_run_direct") as mock_run:
            server.start()
            mock_run.assert_called_once()

    def test_run_direct(self, runtime_deps):
        """Test _run_direct runs uvicorn."""
        from appinfra.app.fastapi.runtime.server import Server

        steps = [Step("add_api_route")]
        server = Server(
            MagicMock(),
            name="test",
            config=ApiConfig(host="127.0.0.1", port=9000),
            steps=steps,
        )

        # uvicorn is lazily imported, so mock it in sys.modules
        mock_uvicorn = MagicMock()
        with (
            patch.dict(sys.modules, {"uvicorn": mock_uvicorn}),
            patch("appinfra.app.fastapi.runtime.server.build_app") as build,
        ):
            server._run_direct()

            # Its steps, then the startup callback logging that it listens
            built = build.call_args.args[1]
            assert built[:1] == steps
            assert [s.call for s in built[1:]] == ["startup"]
            mock_uvicorn.run.assert_called_once()
            call_args = mock_uvicorn.run.call_args
            assert call_args[0][0] is build.return_value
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

    @pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan")])
    def test_rejects_a_start_timeout_not_above_0(self, timeout: float):
        from appinfra.app.fastapi.runtime.child import check_config

        with pytest.raises(ConfigError, match="start_timeout"):
            check_config(ApiConfig(start_timeout=timeout))

    def test_rejects_a_telemetry_option_on_a_fastapi_without_telemetry(self):
        """Refused in the parent, before a spawn, as in direct mode."""
        from appinfra.app.fastapi.runtime.child import check_config

        config = ApiConfig(telemetry={"tracing": False})
        with (
            patch("appinfra.app.fastapi.runtime.app.NATIVE_TELEMETRY", False),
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
