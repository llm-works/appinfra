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
from ....runtime import (
    Chan,
    Config,
    Runtime,
    StoppedError,
    Target,
    Task,
    TaskProcess,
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
from .ipc import Run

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
    """
    Runtime HTTP server instance.

    Supports two modes:
    1. Direct mode: uvicorn.run() in current process (blocking)
    2. Subprocess mode: uvicorn in a process task of an appinfra Runtime, with
       Chan IPC (non-blocking), started again after a crash as configured.

    Mode is determined by whether a requests Chan is given at construction.

    Example (direct mode):
        server = ServerBuilder(lg, "myapi").with_port(8000).build()
        server.start()  # Blocking

    Example (subprocess mode):
        server = ServerBuilder(lg, "myapi").subprocess.with_ipc().done().build()
        server.start_subprocess()  # Non-blocking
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
        """
        Initialize server.

        Args:
            lg: Logger instance
            name: Server name (for logging)
            config: API configuration
            steps: The calls that build the app, as ServerBuilder records them
            requests: The Chan the subprocess's IPC requests arrive
                on (enables subprocess mode), made by ipc.requests_chan():
                room for the requests in flight and their give-ups
            runtime: A started Runtime to run the subprocess on, the
                application's; None: start_subprocess() starts one of its
                own, which stop() stops
            reply_key: Gives the key inbox takes a request under; None:
                the inbox issues one per request

        Raises:
            ImportError: If FastAPI is not installed
        """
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
        # Each run, its start and task id, and the port it bound, as it serves
        self._ports: Chan[tuple[Run, int]] = Chan(None)
        self._port: tuple[Run, int] = ((0, 0), 0)  # the last of them taken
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
        """The port the server listens on.

        In subprocess mode, the port the current run bound, once
        start_subprocess() has returned (with port 0 in the config, the one
        the OS picked); while no run serves, the configured port: 0 for an
        OS-picked one. Otherwise the configured port.
        """
        with contextlib.suppress(TimeoutError):
            while True:
                self._port = self._ports.recv(timeout=0)
        run, (reported, port) = self._live(), self._port
        if run is not None and reported == (self._starts, run.id):
            return port
        return self._config.port

    @property
    def app(self) -> FastAPI:
        """
        Access underlying FastAPI application.

        In subprocess mode, this is the app template (not the running instance).
        The actual running app is inside the subprocess.
        """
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
        """The subprocess of the current run, or None while none runs (before
        start_subprocess(), between a crash and its restart, after stop()).
        A restart runs a new one: read it when needed. Held on to, it still
        gives the ended child's detail, its exit code included."""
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
        """The subprocess's IPC requests, each under the key it is replied to
        by (None without IPC). Every run of the subprocess sends to the same
        one, so it survives a restart; the requests of a run that ended,
        or of the server stopped, have ended."""
        return self._inbox

    def start(self) -> None:
        """
        Start server (blocking).

        In direct mode: calls uvicorn.run() directly.
        In subprocess mode: starts the subprocess and blocks until it will
        not run again: stopped, ended cleanly, or failed with no restart left.

        Raises:
            Exception: In subprocess mode, what the server failed with, once
                it has no restart left.
            StoppedError: If the calling task is stopped before the subprocess
                serves; stopped later, it returns.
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
        except BaseException:  # Ctrl-C included; a runtime of its own stops too
            self._stop_after_failure()
            raise
        self.stop()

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
        """The runtime to run the subprocess on: the one given, else one of
        the server's own, started on first use."""
        if self._runtime is not None:
            return self._runtime
        if self._own_runtime is None:
            # It has no Scheduler: LOCAL whatever the default
            runtime = Runtime(self._lg, Config(default_target=Target.LOCAL))
            runtime.start()
            self._own_runtime = runtime
        return self._own_runtime

    def _policy(self) -> RestartPolicy | None:
        """The configured restarts: a flat delay; ApiConfig's 0 max_restarts
        is no limit."""
        config = self._config
        if not config.auto_restart:
            return None
        delay = config.restart_delay
        limit = config.max_restarts or None
        return RestartPolicy(
            max_restarts=limit, delay=delay, backoff=1.0, max_delay=delay
        )

    def start_subprocess(self) -> None:
        """
        Start the server in its subprocess (non-blocking): returns once it
        serves. A run that fails is started again, as configured; read
        ``port``, ``pid`` and ``process`` for the current run.

        Raises:
            RuntimeError: If not in subprocess mode or already running
            ConfigError: If the configuration cannot run in a subprocess
            StartError: If the subprocess ended before it served, stop() was
                called while it started, or it did not serve in time
                (StartTimeoutError, also a TimeoutError); the server is
                stopped then
            StoppedError: If the calling task is stopped while it started; the
                server is stopped then
            RuntimeError: In a coroutine, before anything starts: run it with
                asyncio.to_thread() there
        """
        _refuse_on_a_loop("start_subprocess")
        self._validate_subprocess_mode()
        check_config(self._config)
        if self._config.ipc is None:
            self._config.ipc = IPCConfig()
        self._stop_asked = False
        try:
            self._supervise(self._start_runtime())
        except BaseException:  # Ctrl-C included: nothing is left running
            self._stop_after_failure()
            raise
        self._log_started()

    def _stop_after_failure(self) -> None:
        """Stop, as another exception propagates: a stop that fails is logged,
        that exception being the one raised."""
        try:
            self.stop()
        except TimeoutError as e:  # a child that outlived its kill
            self._lg.warning("subprocess did not stop", extra={"exception": e})

    def _supervise(self, rt: Runtime) -> None:
        """Start the subprocess's first run on *rt*, under a Services of its
        own; return once it serves, and follow the runs.

        Raises:
            StartError: If it ended before it served, or stop() came first.
            StartTimeoutError: If it did not serve in time.
        """
        name, timeout = self.subprocess_name, self._config.start_timeout
        services = Services.start(rt, ServicesConfig(start_timeout=timeout))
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
        if isinstance(e, TimeoutError):  # the service's StartTimeoutError too
            why = f"{name}: not serving after {self._config.start_timeout}s"
            raise StartTimeoutError(why) from None
        if self._stop_asked:
            raise StartError(f"{name}: stopped while starting") from None
        # A run that ended unready carries why as its cause
        cause = e.__cause__ or e
        raise StartError(f"{name}: ended before it served: {cause}") from e

    def _follow(self, services: Services, start: int, run: ServiceTask) -> None:
        """Keep the current run of start *start* in view, ending each one's
        requests as it ends, until no run follows *run*, then end *services*;
        raise the last one's failure once no restart was left."""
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
        """
        Gracefully stop the server.

        Stops the subprocess and waits up to ``timeout`` for it to exit; one
        still running then is killed, and waited for up to the runtime's
        kill_timeout more, and up to a second more for the server's follower
        of its runs. A runtime of the server's own is stopped too; a given
        one keeps running.

        Args:
            timeout: Seconds to wait for graceful shutdown

        Raises:
            ValueError: If *timeout* is negative, before anything is stopped.
            TimeoutError: If the subprocess outlived its kill. It is lost: a
                later stop() has none to stop.
            RuntimeError: In a coroutine, before anything is stopped: run it
                with asyncio.to_thread() there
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
                own.shutdown(timeout=_left(deadline))

    def _stop_runs(self, services: Services, start: int, deadline: float) -> None:
        """Start no run again, end the current one of start *start* by
        *deadline*, killed past it, then stop *services*.

        Raises:
            TimeoutError: If the run outlived its kill. It is lost: a later
                stop() has none to stop.
        """
        run = services.remove(self.subprocess_name)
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
    """Stop *task*, killed if still running after *timeout* seconds.

    Raises:
        TimeoutError: If it outlived its kill, and is lost.
    """
    if not task.cancel().join(timeout):
        task.kill().join()  # it ends, or is lost after the runtime's kill_timeout
    if task.lost:
        raise TimeoutError(f"{task.name}: still running after its kill")
