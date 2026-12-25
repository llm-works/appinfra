# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime HTTP server instance."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from typing import Any, NoReturn

from ....log import Logger
from ....net.address import reaches_listener
from ....runtime import (
    Chan,
    Config,
    Runtime,
    RuntimeFailedError,
    StoppedError,
    Target,
    Task,
    TaskProcess,
    TaskState,
    this_task,
)
from ....runtime.core.task import _current_stop
from ....service import Config as ServicesConfig
from ....service import NotReadyError, RestartPolicy, Services, ServiceTask
from ..config.api import ApiConfig
from ..config.ipc import IPCConfig
from ..errors import StartError, StartTimeoutError
from .app import Step, build_app
from .child import Uvicorn, check_config
from .inbox import Inbox, KeyOf, Serial
from .ipc import Bound, Run

# Seconds the follower of the runs is given to end once no run follows
FOLLOWER_GRACE = 1.0

# Guard imports for optional dependency
try:
    from fastapi import FastAPI

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    FastAPI = Any  # type: ignore[assignment,misc]


def _refuse_on_a_loop(call: str) -> None:
    """Refuse Server.*call*(), which blocks, in a coroutine on any event loop."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"Server.{call}() would block the event loop; "
            f"run it with asyncio.to_thread(server.{call})"
        )


def _build_uvicorn_log_config(config: ApiConfig) -> dict[str, Any]:
    """Build uvicorn logging configuration dict."""
    uv = config.uvicorn
    access_level = "info" if uv.access_log else "warning"
    return {
        "version": 1,
        "disable_existing_loggers": True,
        "handlers": {},
        "loggers": {
            "uvicorn": {"level": uv.log_level.upper()},
            "uvicorn.access": {"level": access_level.upper()},
            "uvicorn.error": {"level": uv.log_level.upper()},
        },
    }


class Server:
    """A FastAPI server, as ServerBuilder builds it: uvicorn in this process,
    or, given *requests*, in a subprocess restarted as configured.

    Example:
        server = ServerBuilder(lg, "myapi").subprocess.with_ipc().done().build()
        server.start_subprocess()
        for key, request in server.inbox:
            server.inbox.reply(key, handle(request))
    """

    def __init__(
        self,
        lg: Logger,
        name: str,
        config: ApiConfig,
        steps: list[Step],
        requests: Chan[Any] | None = None,
        runtime: Runtime | None = None,
        reply_key: KeyOf | None = None,
    ) -> None:
        """Set up the server. *requests*, made by ipc.requests_chan(), puts it in
        subprocess mode; *runtime* None: it runs one of its own; *reply_key*
        None: the inbox issues a key per request."""
        if not FASTAPI_AVAILABLE:
            raise ImportError(
                "FastAPI is not installed. Install with: pip install appinfra[fastapi]"
            )

        self._name = name
        self._config = config
        self._steps = steps
        self._requests = requests
        self._inbox = (
            None if requests is None else Inbox(lg, requests, reply_key or Serial())
        )
        self._lg = lg
        self._runtime = runtime
        # The runtime start_subprocess() started, when none was given
        self._own_runtime: Runtime | None = None
        # The latest start's Services and its stamp: a stop() reads both at once
        self._services: tuple[Services, int] | None = None
        self._starts = 0  # each start's runs stamp their requests with it
        self._run: ServiceTask | None = None  # the current run, or the last
        self._follower: Task | None = None  # follows the runs once one serves
        # Each run, its start and task id, and the addresses it bound, as it serves
        self._ports: Chan[tuple[Run, Bound]] = Chan(None)
        self._bound: tuple[Run, Bound] = ((0, 0), ())  # the last of them taken
        # Set by stop(): a start still under way stops the runs it made
        self._stop_asked = False
        self._app: FastAPI | None = None

    @property
    def name(self) -> str:
        """Server name."""
        return self._name

    @property
    def config(self) -> ApiConfig:
        """Server configuration."""
        return self._config

    @property
    def port(self) -> int:
        """The port the current run bound, its first socket's where a port-0 host
        binds several addresses; the configured one while none serves."""
        bound = self._addresses()
        return bound[0][1] if bound else self._config.port

    def _addresses(self) -> Bound:
        """The current run's (ip, port) per socket; empty while none has reported."""
        with contextlib.suppress(TimeoutError):
            while True:
                self._bound = self._ports.recv(timeout=0)
        run, (reported, bound) = self._live(), self._bound
        if run is not None and reported == (self._starts, run.id):
            return bound
        return ()

    def is_own_address(self, host: str, port: int) -> bool:
        """Return whether connecting to *host*:*port* reaches this server.

        Raises RuntimeError in a coroutine, as it blocks on name resolution, and
        with port 0 configured while no run has reported the port the OS picked
        (see port): before a run serves, between a crash and its restart, and
        always in in-process mode, where this check does not support port 0.
        """
        _refuse_on_a_loop("is_own_address")
        bound = self._addresses() or ((self._config.host, self._config.port),)
        if bound[0][1] == 0:
            raise RuntimeError(
                "Server.is_own_address(): no serving run has reported the port "
                "the OS picked for port 0: before a run serves, between a crash "
                "and its restart, and always in-process"
            )
        return any(
            reaches_listener(host, port, bind_host=ip, bind_port=p) for ip, p in bound
        )

    @property
    def app(self) -> FastAPI:
        """The app built here; in subprocess mode, not the one serving."""
        if self._app is None:
            self._app = build_app(self._config, self._steps)
        return self._app

    @property
    def is_subprocess_mode(self) -> bool:
        """Check if configured for subprocess mode."""
        return self._requests is not None

    @property
    def subprocess_name(self) -> str:
        """The name of the subprocess's task: it names its errors and logs."""
        return f"uvicorn-{self._name}"

    @property
    def process(self) -> TaskProcess | None:
        """The current run's subprocess; None while none runs. A restart runs a
        new one; one held on to still gives its ended child's detail."""
        run = self._live()
        return None if run is None else run.process

    @property
    def pid(self) -> int | None:
        """The pid of the current run's subprocess, or None while none runs."""
        process = self.process
        return None if process is None else process.detail().pid

    @property
    def is_running(self) -> bool:
        """True while the current run's subprocess is alive."""
        process = self.process
        return process is not None and process.detail().alive

    def _live(self) -> ServiceTask | None:
        """The current run while it is alive."""
        run = self._run
        return run if run is not None and run.alive() else None

    @property
    def inbox(self) -> Inbox | None:
        """The subprocess's requests, by key, across restarts; None without IPC."""
        return self._inbox

    def start(self) -> None:
        """Serve until stopped; in subprocess mode, until no run follows.

        Raises:
            Exception: In subprocess mode, the last run's failure, once no
                restart is left.
            StoppedError: If the calling task is stopped before it serves.
        """
        if not self.is_subprocess_mode:
            self._run_direct()
            return
        self.start_subprocess()
        try:
            # None: a stop() from another thread came in between, and ended
            # the server already
            follower = self._follower
            if follower is not None:
                # A stop() ended it, or a stop of the calling task
                with contextlib.suppress(StoppedError):
                    follower.join(stop=_current_stop())
                    follower.wait()
        except BaseException as e:  # Ctrl-C included; a runtime of its own stops too
            self._stop_after_failure(e)
            raise
        self._clean_up()

    def _validate_subprocess_mode(self) -> None:
        """Validate that subprocess mode can be started."""
        if not self.is_subprocess_mode:
            raise RuntimeError(
                "start_subprocess() requires subprocess mode. "
                "Configure IPC with .subprocess.with_ipc() first."
            )
        follower = self._follower
        # Running, or waiting out a restart's delay
        if self._live() is not None or (follower is not None and follower.alive()):
            raise RuntimeError("Server subprocess is already running")

    def _start_runtime(self) -> Runtime:
        """The runtime given, else one of the server's own."""
        if self._runtime is not None:
            return self._runtime
        if self._own_runtime is None:
            # It has no Scheduler: LOCAL whatever the default
            runtime = Runtime(self._lg, Config(default_target=Target.LOCAL))
            runtime.start()
            self._own_runtime = runtime
        return self._own_runtime

    def _policy(self) -> RestartPolicy | None:
        """The configured restarts; max_restarts 0 is no limit."""
        config = self._config
        if not config.auto_restart:
            return None
        delay = config.restart_delay
        limit = config.max_restarts or None
        return RestartPolicy(
            max_restarts=limit, delay=delay, backoff=1.0, max_delay=delay
        )

    def start_subprocess(self) -> None:
        """Start the subprocess and return once it serves; not in a coroutine.

        Raises:
            ConfigError: For a configuration a subprocess cannot run.
            StartError: If it ended, or was stopped, before it served;
                StartTimeoutError if it did not serve in time. Nothing is
                left running.
            StoppedError: If the calling task is stopped meanwhile.
        """
        _refuse_on_a_loop("start_subprocess")
        self._validate_subprocess_mode()
        check_config(self._config)
        if self._config.ipc is None:
            self._config.ipc = IPCConfig()
        self._stop_asked = False
        try:
            self._supervise(self._start_runtime())
        except BaseException as e:  # Ctrl-C included: nothing is left running
            self._stop_after_failure(e)
            raise
        self._log_started()

    def _stop_after_failure(self, exc: BaseException) -> None:
        """Stop as *exc* propagates, logging a stop that fails. A failed
        runtime of its own replaces an Exception, as Runtime.__exit__ does,
        not an interrupt."""
        try:
            self._clean_up()
        except TimeoutError as e:  # a child that outlived its kill
            self._lg.warning("subprocess did not stop", extra={"exception": e})
        except RuntimeFailedError as e:
            if isinstance(exc, Exception):
                raise
            self._lg.warning("server runtime failed", extra={"exception": e})

    def _clean_up(self) -> None:
        """stop(), but a run being stopped already keeps the time it was given."""
        run = self._run
        if run is not None and (self._stop_asked or run.state is TaskState.STOPPING):
            # stop() would cancel it again, and the earlier deadline wins. Not
            # given the caller's stop: start() would end before the run does
            run.join()
        self.stop()

    def _supervise(self, rt: Runtime) -> None:
        """Start the first run on *rt*, return once it serves, follow the runs."""
        name, timeout = self.subprocess_name, self._config.start_timeout
        services = Services.start(rt, ServicesConfig())
        self._starts += 1
        start = self._starts
        # Set before stop() reads it, read after it is set: a stop() from
        # another thread during the start is seen on one side or both
        self._services = services, start
        if self._stop_asked:
            services.cancel()
        service = Uvicorn(
            name, self._steps, self._config, self._requests, self._ports, start
        )
        run: ServiceTask | None = None
        try:
            run = self._run = services.spawn(service, restart=self._policy())
            run.wait_ready(timeout, stop=_current_stop())
        except (TimeoutError, NotReadyError, RuntimeError) as e:
            if run is not None:  # its requests, from its startup: no follower yet
                self._end_run(start, run)
            self._raise_start_error(e, name)
        if self._stop_asked:  # in its startup: ready all the same, then stopped
            self._end_run(start, run)
            raise StartError(f"{name}: stopped while starting")
        follow = f"{name}-runs"
        self._follower = rt.spawn(
            self._follow, services, start, self._run, name=follow, target=Target.LOCAL
        )

    def _raise_start_error(self, e: Exception, name: str) -> NoReturn:
        """Raise what *e*, from the first run's start, means for the server."""
        # wait_ready()'s, or the run's own: both past start_timeout
        if isinstance(e, TimeoutError) or isinstance(e.__cause__, StartTimeoutError):
            why = f"{name}: not serving after {self._config.start_timeout}s"
            raise StartTimeoutError(why) from None
        if self._stop_asked:
            raise StartError(f"{name}: stopped while starting") from None
        # A run that ended unready carries why as its cause
        cause = e.__cause__ or e
        raise StartError(f"{name}: ended before it served: {cause}") from e

    def _follow(self, services: Services, start: int, run: ServiceTask) -> None:
        """Track the current run until none follows; raise the last's failure."""
        stop = this_task().stop
        try:
            while True:
                self._run = run
                run.join(stop=stop)
                self._end_run(start, run)
                after = services.current(self.subprocess_name, after=run, stop=stop)
                if after is None:
                    self._end_start(start)  # a run it did not see ended too
                    services.cancel()  # no stop() may come before a new start
                    break
                run = after
        except StoppedError:
            return  # stop(), or the runtime's
        if not self._stop_asked:
            run.wait()

    def _end_run(self, start: int, run: ServiceTask) -> None:
        """End the inbox's requests of *run*, of start *start*: it ended."""
        if self._inbox is not None:
            self._inbox._end_run((start, run.id))

    def _end_start(self, start: int) -> None:
        """End the inbox's requests of every run of start *start*: none follows."""
        if self._inbox is not None:
            self._inbox._end_run((start, sys.maxsize))

    def _log_started(self) -> None:
        """Log that the server serves in its subprocess, and where."""
        self._lg.info(
            "server started in subprocess",
            extra={
                "server": self._name,
                "pid": self.pid,
                "host": self._config.host,
                "port": self.port,
            },
        )

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the subprocess, killed past *timeout*, and a runtime of the
        server's own; not in a coroutine.

        Raises:
            TimeoutError: If the subprocess outlived its kill; it is lost, and
                a later stop() has none to stop.
            RuntimeFailedError: If the runtime of the server's own has failed;
                it is ended all the same, and this raised in place of a
                TimeoutError from the same call.
        """
        _refuse_on_a_loop("stop")
        if timeout < 0:
            raise ValueError(f"timeout must not be negative, got {timeout}")
        deadline = time.monotonic() + timeout
        self._stop_asked = True
        started = self._services
        own, self._own_runtime = self._own_runtime, None
        try:
            if started is not None:
                self._lg.debug("stopping server...", extra={"server": self._name})
                self._stop_runs(*started, deadline)
                self._lg.info("server stopped", extra={"server": self._name})
        finally:
            if own is not None:  # it kills a subprocess its stop could not end
                own._end(_left(deadline))  # closed also on an interrupt

    def _stop_runs(self, services: Services, start: int, deadline: float) -> None:
        """End the current run by *deadline*, killed past it, then *services*."""
        run = services.remove(self.subprocess_name, timeout=_left(deadline))
        try:
            if run is not None:
                _end(run, _left(deadline))
        finally:
            self._end_start(start)  # its follower, cancelled, sees no run end
            services.cancel().join(_left(deadline))
            follower = self._follower
            grace = max(_left(deadline), FOLLOWER_GRACE)
            if follower is not None and not follower.join(grace):
                self._lg.warning(
                    "server follower did not stop", extra={"server": self._name}
                )

    def _run_direct(self) -> None:
        """Run uvicorn directly in current process (blocking)."""
        import uvicorn

        app = build_app(self._config, [*self._steps, self._started_step()])

        self._lg.debug(
            "starting server...",
            extra={
                "server": self._name,
                "host": self._config.host,
                "port": self._config.port,
            },
        )

        uvicorn.run(
            app,
            host=self._config.host,
            port=self._config.port,
            **self._config.uvicorn.to_uvicorn_kwargs(),
        )

    def _started_step(self) -> Step:
        """A startup callback logging that the server listens."""
        lg = self._lg
        name = self._name
        host = self._config.host
        port = self._config.port

        async def log_server_started(_app: Any) -> None:
            lg.info(
                "server started",
                extra={"server": name, "host": host, "port": port},
            )

        return Step("startup", (log_server_started, "_server_started"))


def _left(deadline: float) -> float:
    """Seconds to *deadline*; 0 once it has passed."""
    return max(0.0, deadline - time.monotonic())


def _end(task: Task, timeout: float) -> None:
    """Wait for *task*, cancelled already, to end, killed past *timeout*;
    TimeoutError if it outlives that."""
    if not task.join(timeout):
        task.kill().join()  # it ends, or is lost after the runtime's kill_timeout
    if task.lost:
        raise TimeoutError(f"{task.name}: still running after its kill")
