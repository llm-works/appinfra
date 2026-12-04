# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs services, each as one appinfra.runtime task, in dependency order."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import copy
import functools
import time
import weakref
from collections.abc import Callable
from multiprocessing.context import BaseContext
from types import TracebackType
from typing import Any

from ..log import Logger
from ..log.mp import LogQueueListener
from ..runtime import (
    Chan,
    NotRunningError,
    StoppedError,
    StopToken,
    Task,
    TaskKind,
    TaskStopError,
    this_task,
)
from ..runtime import Config as TasksConfig
from ..runtime import Runtime as Tasks
from ..runtime.config import DEFAULT_CONFIG
from ..runtime.core.base import KILL_SETTLE
from ..runtime.core.uninterrupted import is_uninterrupted
from .base import _SPAWNER, AsyncService, Service
from .errors import CycleError, DependencyNotRunningError, HealthTimeoutError
from .main import isolated_main, relay, run_loop, run_thread
from .runner import UP, Condition, Runner
from .state import State, StateHook

# States of a service whose run is under way
_LIVE = (State.STARTING, State.RUNNING, State.IDLE)


class Runtime:
    """Runs services, each as one task: on a thread, the event loop or a process.

    A service waits for its ``depends_on`` to be RUNNING before its setup().
    shutdown() stops services in reverse start order.

    Example:
        with Runtime(lg) as rt:
            api = rt.spawn(Api(lg))            # Api.depends_on == ["database"]
            rt.spawn(Indexer(lg), isolate=True)
            rt.spawn(Database(lg, cfg))        # api starts once this runs
            rt.ready(api)
    """

    def __init__(
        self, lg: Logger, name: str = "runtime", config: TasksConfig = DEFAULT_CONFIG
    ) -> None:
        """A runtime not yet started, its tasks configured by *config*."""
        self._lg = lg
        self.name = name
        self._tasks = Tasks(lg, config)
        self._root = StopToken()
        self._cond = Condition()  # guards everything below
        self._services: dict[str, Runner] = {}
        # Started and not left, in start order: a dict for O(1) removal
        self._order: dict[Runner, None] = {}
        self._listeners: dict[Runner, LogQueueListener] = {}
        # An isolated service's relay, the task its hooks run under
        self._relays: dict[Runner, Task] = {}
        # A lost service's task: not spawned again while its thread runs
        self._lost: weakref.WeakKeyDictionary[Service, Task] = (
            weakref.WeakKeyDictionary()
        )
        self._children = _Children(self)
        # What its services' tasks are spawned in, and copy: the handle their
        # runs spawn children through, set once (Service.spawn())
        self._context = contextvars.copy_context()
        self._context.run(_SPAWNER.set, self._children)
        self._started_runtime = False
        self._closing = False

    @property
    def process_context(self) -> BaseContext:
        """The multiprocessing context an isolated service's process starts in."""
        return self._tasks.process_context

    @property
    def services(self) -> dict[str, Runner]:
        """The services in the runtime by name, waiting ones included."""
        with self._cond:
            return dict(self._services)

    def start(self) -> None:
        """Start the runtime's tasks; RuntimeError if started already."""
        if self._started_runtime:
            raise RuntimeError(f"runtime '{self.name}' was started already")
        self._tasks.start()
        self._started_runtime = True
        atexit.register(self._atexit_stop)  # so that teardown() runs

    def spawn(self, service: Service, *, isolate: bool = False) -> Runner:
        """Start *service*'s task, which runs it once its dependencies run.

        *isolate* runs it in a process of its own.

        Raises:
            NotRunningError: If the runtime is not running; a RuntimeError.
            ValueError: If a service of the same name is in the runtime.
            CycleError: If its dependencies lead back to it.
        """
        return self._spawn(service, isolate, None, None)

    def ready(self, *runners: Runner, timeout: float = 30.0) -> None:
        """Wait until every one of *runners* is healthy, *timeout* seconds in all.

        Raises:
            DependencyNotRunningError: If one still waits for a dependency.
            SetupError: If one's setup() failed.
            RunError: If one's run raised, or it was stopped, while starting.
            HealthTimeoutError: If one is not healthy in time.
        """
        deadline = time.monotonic() + timeout
        for runner in runners:
            self._check_own(runner)
            left = max(0.0, deadline - time.monotonic())
            if not runner._wait(functools.partial(_came_up_or_left, runner), left):
                waiting = runner._waiting_on  # once: its waiter rewrites it
                if waiting is not None:
                    raise DependencyNotRunningError(runner.name, waiting)
                raise HealthTimeoutError(runner.name, timeout)
            if runner.state not in UP:
                raise runner._startup_error()

    def stop_service(self, runner: Runner, timeout: float = 5.0) -> None:
        """Stop one service and its children; wait up to *timeout* until it has left.

        An isolated service's process still running then is killed. A service
        on a thread still running then is left to itself: it ends LOST, which
        is logged, and so does each of its children on a thread.

        Raises:
            TimeoutError: If it has not left in time: LOST if on a thread,
                else STOPPING until it leaves.
        """
        _check_timeout(timeout)
        self._check_own(runner)
        self._halt(runner, timeout)
        if self._runs_on(runner):  # its own hook: the stop it asked follows this
            return
        span = timeout + self._forcing(runner)
        if runner._wait(runner._left, span):
            return
        # Not lost and ended: it left as it was given up on
        if self._lose_tree(runner) or not runner._ended:
            raise TimeoutError(f"service '{runner.name}' did not stop in {timeout}s")

    def _runs_on(self, runner: Runner) -> bool:
        """True if the caller runs in *runner*'s own task, or in its relay."""
        try:
            current = this_task().id
        except RuntimeError:  # not in a task at all
            return False
        tasks = (runner._task, self._relays.get(runner))
        return any(task is not None and task.id == current for task in tasks)

    def _forcing(self, runner: Runner) -> float:
        """Seconds past a stop's timeout to wait for a killed process in the tree."""
        tree = [runner]
        while tree:
            each = tree.pop()
            task = each._task
            if task is not None and task.process is not None:
                return KILL_SETTLE
            tree.extend(each.children)
        return 0.0

    def _stop_task(self, task: Task, timeout: float) -> None:
        """Tell *task* to stop, without waiting; a process is killed after *timeout*."""
        task.cancel()
        if task.process is not None:
            task._kill_after(timeout)

    def _lose_tree(self, runner: Runner) -> bool:
        """Declare lost *runner* and each service under it whose thread is
        still running: nothing ends a thread. True if *runner* itself is."""
        children, task = runner.children, runner._task
        try:
            return self._lose(runner, task)
        finally:  # after it: a parent ends by itself once its children are lost
            for child in children:
                self._lose_tree(child)

    def _lose(self, runner: Runner, task: Task | None) -> bool:
        """Declare *runner* lost if *task*, its own, is a thread still running
        and it has not left; True if so."""
        if task is None or task.kind is not TaskKind.THREAD:
            return False
        if not (task.lost or task.alive()):
            return False
        if not self._leave(runner, State.LOST):
            # It left by itself meanwhile, or another stop lost it
            return runner.state == State.LOST
        task._abandon()
        self._lg.warning("service lost", extra={"service": runner.name})
        return True

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop every service, last started first, then shut the runtime down.

        Each service is given up to *timeout* seconds, as by stop_service().

        Raises:
            TaskStopError: Naming the tasks their hard stop did not end.
            RuntimeError: In a coroutine, before anything is stopped:
                ashutdown() is for there.
        """
        if _on_a_loop():
            raise RuntimeError(
                "Runtime.shutdown() would block the event loop; await ashutdown()"
            )
        _check_timeout(timeout)
        with self._cond:
            if not self._started_runtime or self._closing:
                return
            self._closing = True
            waiting = [r for r in self._services.values() if r not in self._order]
            started = list(self._order)
        atexit.unregister(self._atexit_stop)
        for runner in [*waiting, *reversed(started)]:
            self._stop_one(runner, timeout)
        self._root.stop()
        try:
            self._tasks.shutdown(timeout)
        finally:
            for runner in self.services.values():  # left behind: result() answers
                self._lose_tree(runner)
                runner._abandoned = True
                runner._notify()

    async def ashutdown(self, timeout: float = 5.0) -> None:
        """shutdown(), on any event loop, which runs meanwhile."""
        await asyncio.to_thread(self.shutdown, timeout)

    def __enter__(self) -> Runtime:
        self.start()
        return self

    async def __aenter__(self) -> Runtime:
        """Start the runtime."""
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """As __exit__(), in a coroutine: the event loop runs meanwhile."""
        await asyncio.to_thread(self.__exit__, exc_type, exc, tb)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the runtime; left by an error, a task its hard stop did not end
        is logged instead of raised for."""
        if exc is None:
            self.shutdown()
            return
        try:
            self.shutdown()
        except TaskStopError as e:
            self._lg.warning("tasks did not stop", extra={"exception": e})

    def _atexit_stop(self) -> None:
        """At interpreter exit: stop a runtime nothing stopped."""
        try:
            self.shutdown()
        except Exception as e:
            self._lg.warning("runtime stop at exit failed", extra={"exception": e})

    def _stop_one(self, runner: Runner, timeout: float) -> None:
        """shutdown()'s stop of one service: one not ending in time is logged."""
        if runner._ended:
            return
        try:
            self.stop_service(runner, timeout)
        except TimeoutError:
            if runner.state == State.LOST:  # logged as lost
                return
            self._lg.warning(
                "service did not stop in time",
                extra={"service": runner.name, "timeout": timeout},
            )

    def _check_own(self, runner: Runner) -> None:
        """Raise ValueError if *runner* is not of this runtime."""
        if runner._runtime is not self:
            raise ValueError(
                f"{runner.name!r} is not a service of runtime {self.name!r}"
            )

    # -- spawning ----------------------------------------------------------------------

    def _spawn(
        self,
        service: Service,
        isolate: bool,
        parent: Service | None,
        caller: StopToken | None,
        hooks: tuple[StateHook, ...] = (),
    ) -> Runner:
        """spawn(), as a child of *parent*'s run if given, with *hooks* set."""
        runner = Runner(service)
        for hook in hooks:
            runner.on_state_change(hook)
        return self._run(runner, isolate, parent, caller)

    def _run(
        self,
        runner: Runner,
        isolate: bool,
        parent: Service | None,
        caller: StopToken | None,
    ) -> Runner:
        """Admit *runner*, made and hooked by the caller, and start its task."""
        with self._cond:
            self._admit(runner, parent, caller)
            try:
                self._launch(runner, isolate)
            except BaseException:  # its task never started: it never was here
                self._unadmit(runner)
                raise
        return runner

    def _admit(
        self, runner: Runner, parent: Service | None, caller: StopToken | None
    ) -> None:
        """Take *runner* into the runtime; raises as spawn() and Service.spawn()."""
        if not self._started_runtime or self._closing:
            raise NotRunningError(f"runtime '{self.name}' is not running")
        up = None if parent is None else self._parent_of(parent, caller)
        service = runner.service
        if isinstance(service, AsyncService) and is_uninterrupted(service.run):
            raise TypeError(
                f"service '{service.name}': run() is @uninterrupted, which an "
                "async service's run cannot be: its stop cancels it"
            )
        if runner.name in self._services:
            raise ValueError(f"service '{service.name}' is in the runtime already")
        lost = self._lost.get(service)
        if lost is not None and lost.alive():
            # Two runs of one object would share its token and its state
            raise ValueError(f"service '{service.name}' was lost, and still runs")
        cycle = _cycle(service, self._services)
        if cycle is not None:
            raise CycleError(cycle)
        token = self._root if up is None else up.service.stopping
        runner._token = service.stopping = token.child()
        runner._runtime = self
        runner._cond = self._cond
        runner._parent = up
        if up is not None:
            if up._children is None:
                up._children = []
            up._children.append(runner)
        self._services[runner.name] = runner  # the name read once, by Runner

    def _unadmit(self, runner: Runner) -> None:
        """Undo _admit() for *runner*, whose task did not start; lock held."""
        del self._services[runner.name]
        parent = runner._parent
        if parent is not None and parent._children is not None:
            parent._children.remove(runner)
        _token_of(runner).detach()
        runner._runtime = None
        runner._parent = None

    def _parent_of(self, parent: Service, caller: StopToken | None) -> Runner:
        """The runner of *parent*, checked to be running and not told to stop."""
        if caller is not None and caller.is_set():
            raise StoppedError()
        runner = self._services.get(parent.name)
        if runner is None or runner.service is not parent:
            raise RuntimeError(
                f"service '{parent.name}' is not in runtime '{self.name}'"
            )
        if parent.stopping.is_set():
            raise StoppedError()
        if runner.state not in _LIVE:
            raise RuntimeError(
                f"service '{parent.name}' spawns children only while its run "
                "is under way, not in setup()"
            )
        return runner

    def _launch(self, runner: Runner, isolate: bool) -> None:
        """Start *runner*'s task: on the loop, on a thread, or as a process."""
        service, name = runner.service, runner.name
        if isolate:
            launch = self._process_launcher(runner)
            self._relays[runner] = self._tasks.spawn(
                relay, self, runner, launch, name=name, token=self._root
            )
        else:
            # Under the lock (_spawn()): the context is entered by one at a time
            run = run_loop if isinstance(service, AsyncService) else run_thread
            runner._task = self._context.run(
                self._tasks.spawn, run, self, runner, name=name, token=self._root
            )

    def _process_launcher(self, runner: Runner) -> Any:
        """What starts an isolated service's process, given its report channel."""

        def launch(reports: Chan[Any]) -> None:
            """Start the process, its records forwarded, *reports* its link."""
            service = runner.service
            clone = copy.copy(service)  # a logger does not pickle; the child makes one
            if hasattr(clone, "_lg"):
                clone._lg = None  # type: ignore[assignment]
            config = self._forward_logs(runner)
            # Under the root: a task whose token is stopped as it starts may
            # never run, and so never report its end. A stop reaches the
            # process through its task (_halt()), or here if it came first
            task = self._tasks.spawn(
                isolated_main,
                clone,
                reports,
                config,
                name=runner.name,
                token=self._root,
                process=True,
                done=reports,
            )
            runner._task = task
            if service.stopping.is_set():
                self._stop_task(task, self._tasks.config.stop_timeout)

        return launch

    def _forward_logs(self, runner: Runner) -> dict[str, Any]:
        """Forward an isolated service's log records here; return its queue config."""
        queue = self.process_context.Queue()
        listener = LogQueueListener(queue, runner.service.lg)
        listener.start()
        with self._cond:
            self._listeners[runner] = listener
        return runner.service.lg.queue_config(queue)

    # -- what a service's task calls ----------------------------------------------------

    def _await_deps(self, runner: Runner) -> bool:
        """Wait until *runner*'s dependencies are RUNNING; False if stopped first."""
        if not runner.service.depends_on:  # nothing to wait for, nor to wake
            return self._may_start(runner)
        wake = _token_of(runner)._on_stop(self._changed)
        try:
            with self._cond:
                self._cond.wait_for(lambda: self._deps_ready(runner) is not None)
                return bool(self._deps_ready(runner))
        finally:
            wake()

    async def _await_deps_on_loop(self, runner: Runner) -> bool:
        """_await_deps(), awaited on the event loop."""
        if not runner.service.depends_on:
            return self._may_start(runner)
        verdict: bool | None = None

        def decided() -> bool:
            # Under the lock: the verdict is kept as read here, once, as the
            # blocking wait reads it under the hold its wait returns with
            nonlocal verdict
            verdict = self._deps_ready(runner)
            return verdict is not None

        wake = _token_of(runner)._on_stop(self._changed)
        try:
            await self._cond.await_for(decided)
            return bool(verdict)
        finally:
            wake()

    def _may_start(self, runner: Runner) -> bool:
        """True unless *runner* was stopped, or the runtime began to stop."""
        return not (_token_of(runner).is_set() or self._closing)

    def _deps_ready(self, runner: Runner) -> bool | None:
        """True once *runner*'s dependencies run, False if it may not start, or None."""
        if not self._may_start(runner):
            return False
        runner._waiting_on = next(
            (d for d in runner.service.depends_on if not self._runs(d)), None
        )
        return True if runner._waiting_on is None else None

    def _runs(self, name: str) -> bool:
        """True if the service *name* is in the runtime and RUNNING."""
        runner = self._services.get(name)
        return runner is not None and runner.state == State.RUNNING

    def _started(self, runner: Runner) -> None:
        """Record *runner* in start order, as it begins its setup."""
        with self._cond:
            self._order[runner] = None

    def _changed(self) -> None:
        """A service moved: wake the dependency waits."""
        with self._cond:
            self._cond.notify_all()

    def _fail(
        self, runner: Runner, error: BaseException, failing: Callable[[], None]
    ) -> None:
        """Fail *runner*'s run with *error*, unless it is ending or has ended;
        *failing* is called before the run is stopped."""
        token = _token_of(runner)
        with self._cond:
            if runner._ended or token.is_set():
                return
            if runner._err is None:
                runner._err = error
        failing()
        token.stop()
        task = runner._task
        if task is not None:
            self._stop_task(task, self._tasks.config.stop_timeout)

    def _halt(self, runner: Runner, timeout: float) -> None:
        """Tell *runner* and its children to stop; a process has *timeout* to end."""
        pending = [runner]
        while pending:
            each = pending.pop()
            each._stop_asked = True
            first = each._move_if(_LIVE, State.STOPPING)
            _token_of(each).stop()
            task = each._task
            if task is not None and (first or task.process is not None):
                self._stop_task(task, timeout)
            pending.extend(each.children)

    def _halt_children(self, runner: Runner) -> tuple[Runner, ...]:
        """Tell *runner*'s children to stop, and return them."""
        children = runner.children
        for child in children:
            self._halt(child, self._tasks.config.stop_timeout)
        return children

    def _leave(self, runner: Runner, state: State) -> bool:
        """Remove *runner* from the runtime in its final *state*; then run its
        hooks. One that has left is not lost: LOST is then ignored, and False
        returned."""
        with self._cond:
            if state == State.LOST and runner._ended:
                return False
            if self._services.get(runner.name) is runner:
                del self._services[runner.name]
            self._order.pop(runner, None)
            parent = runner._parent
            if parent is not None and runner in (parent._children or ()):
                parent._children.remove(runner)  # type: ignore[union-attr]
            # Its run has ended: no stop needs to reach it, and a token left
            # in the tree would stay until the runtime stops
            _token_of(runner).detach()
            listener = self._listeners.pop(runner, None)
            self._relays.pop(runner, None)
            if state == State.LOST and runner._task is not None:
                # With its name freed: no spawn finds one without the other
                self._lost[runner.service] = runner._task
            runner._task = None
            old = runner._set(state, final=True)
            self._cond.notify_all()
        if listener is not None:
            listener.stop()
        if state != old:
            runner._tell(old, state)
        return True


class _Children:
    """What a service's run spawns its children through (Service.spawn())."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime

    def spawn(self, parent: Service, child: Service, isolate: bool) -> Runner:
        """Spawn *child* under *parent*'s run; RuntimeError on the event loop."""
        if _on_a_loop():
            raise RuntimeError(
                f"service '{parent.name}' called spawn() on the event loop, "
                "which its wait would block: await aspawn() there"
            )
        caller = this_task().token
        return self._runtime._spawn(child, isolate, parent, caller)

    async def aspawn(self, parent: Service, child: Service, isolate: bool) -> Runner:
        """spawn() from the event loop."""
        caller = this_task().token
        return await asyncio.to_thread(
            self._runtime._spawn, child, isolate, parent, caller
        )


def _token_of(runner: Runner) -> StopToken:
    """*runner*'s own token, set at its admission."""
    token = runner._token
    assert token is not None, "an admitted runner has its token"
    return token


def _came_up_or_left(runner: Runner) -> bool:
    """True once *runner* has come up, or will not: what ready() waits for."""
    return runner.state in UP or runner._ended or runner._abandoned


def _cycle(service: Service, services: dict[str, Runner]) -> list[str] | None:
    """The names on a dependency cycle through *service*; None if there is none."""
    stack = [(dep, [service.name, dep]) for dep in service.depends_on]
    seen: set[str] = set()
    while stack:
        name, path = stack.pop()
        if name == service.name:
            return path[:-1]
        if name in seen or name not in services:
            continue
        seen.add(name)
        deps = services[name].service.depends_on
        stack.extend((dep, [*path, dep]) for dep in deps)
    return None


def _on_a_loop() -> bool:
    """True if the caller runs on an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _check_timeout(timeout: float) -> None:
    """Raise ValueError if *timeout* is negative."""
    if timeout < 0:
        raise ValueError(f"timeout must not be negative: {timeout}")
