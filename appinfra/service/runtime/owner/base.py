# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every part of the Owner shares: the state of the runtime's services,
the spawning of a step, and the bookkeeping of services leaving. Each part
(admission, lifecycle, health, restarts, stopping) is a class over this one;
the calls one makes on another are declared here."""

from __future__ import annotations

import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ....log import Logger
from ....log.mp import LogQueueListener
from ....runtime import Chan, StopToken, Task
from ....runtime import Runtime as Tasks
from ...base import Service, _ChildSpawner
from ...errors import DependencyFailedError, RunError
from ...state import State
from ..deps import Dependencies
from ..runner import Runner
from .common import UP, _end_token, _reply, _startup_error


@dataclass(slots=True)
class _Child:
    """What the parent keeps for an isolated service's run."""

    healthy: Any  # a multiprocessing Event the child sets
    listener: LogQueueListener  # forwards the child's log records


@dataclass(slots=True)
class _Drain:
    """A parent's children being stopped before it goes on (then): one at a
    time, last started first, given *timeout* seconds each, when the runtime
    stops it; all at once (timeout None) when its run ends otherwise."""

    then: Callable[[], None]
    timeout: float | None
    current: Runner | None = None  # the child stopping, one at a time
    deadline: Task | None = None  # given up on current when it ends
    due: float = 0.0  # when deadline ends (time.monotonic())
    walking: bool = False  # in _drain_next()'s loop: a nested call returns


@dataclass(slots=True)
class _Shutdown:
    """stop() under way: the services left, last started first."""

    queue: list[Runner]
    timeout: float
    reply: Chan[Any]
    current: Runner | None = None
    deadline: Task | None = None
    walking: bool = field(default=False)


class Base(ABC):
    """The state of a service Runtime, which the task serve() runs on alone
    reads and writes."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        tasks: Tasks,
        root: StopToken,
        inbox: Chan[Any],
        spawner: _ChildSpawner,
    ) -> None:
        """The owner of runtime *name*'s services: their steps run on *tasks*,
        under *root*, and end in *inbox*, which serve() reads; every service
        admitted spawns its children through *spawner*, one for all."""
        self._lg = lg
        self._name = name
        self._tasks = tasks
        self._root = root
        self._inbox = inbox
        self._spawner = spawner
        self._draining: dict[Runner, _Drain] = {}  # parents waiting on children
        self._overdue: set[Runner] = set()  # not stopped in time (_give_up())
        self._held: set[Runner] = set()  # parents settling after them
        self._closing = False  # stop() reached: nothing new starts
        # Every service, by name: the waiting in spawn order, then the started
        # in start order (_begin() moves each to the end as it first starts)
        self._runners: dict[str, Runner] = {}
        self._deps = Dependencies(self._runners)
        self._isolated: set[Runner] = set()
        self._children: dict[Runner, _Child] = {}
        self._init_waits()
        self._health: dict[str, int] = {}  # health task ids, by service
        self._tearing: dict[str, int] = {}  # teardown task ids, by service
        self._backoffs: dict[str, Task] = {}  # waiting out a restart's backoff
        self._restarting: set[str] = set()
        self._shutdown: _Shutdown | None = None
        self._task_id: int | None = None  # serve()'s, once it runs

    def _init_waits(self) -> None:
        """The requests waiting on a service, and what they will be told."""
        self._ready: dict[Runner, list[Chan[Any]]] = {}  # ready() waiting
        # Closed as the service leaves; made by the first result() asked of
        # it, which every later one shares: a wait given up leaves nothing
        self._ends: dict[Runner, Chan[None]] = {}
        self._stops: dict[Runner, list[Chan[Any]]] = {}  # stops waiting
        self._stop_asked: set[Runner] = set()  # stopped during setup
        self._expired: set[Runner] = set()  # a ready() gave up during setup
        # Why a service did not start, for a ready() not waiting yet. Weak: a
        # runner no one holds is never ready()'d
        self._failures: weakref.WeakKeyDictionary[Runner, BaseException] = (
            weakref.WeakKeyDictionary()
        )

    # -- steps -----------------------------------------------------------------------

    def _step(
        self,
        runner: Runner,
        step: str,
        fn: Callable[..., Any],
        *args: Any,
        token: StopToken | None = None,
        process: bool = False,
    ) -> Task:
        """Spawn *fn*(*args*) as *runner*'s *step*; its end reaches the inbox."""
        return self._tasks.spawn(
            fn,
            *args,
            name=f"{runner.name}/{step}",
            token=self._root if token is None else token,
            done=self._inbox,
            process=process,
        )

    # -- bookkeeping -----------------------------------------------------------------

    def _start_waiters(self, name: str) -> None:
        """Start the services waiting on *name* whose dependencies all run."""
        if self._closing:
            return
        for waiter in self._deps.released(name):
            self._begin(self._runners[waiter])

    def _watch_dependencies(self, service: Service) -> None:
        """Check the health of the dependencies a new waiter waits on."""
        for dep in service.depends_on:
            runner = self._runners.get(dep)
            if runner is not None:
                self._watch(runner)

    def _fail(self, runner: Runner, error: BaseException) -> None:
        """*runner* will not run: tell the ready() calls waiting, or keep
        *error* for the next one. A runner without an error of its own (a
        failed dependency, a refusal) takes *error*, its result() raises."""
        if runner._error is None:
            runner._error = error
        waiting = self._ready.pop(runner, None)
        if waiting is None:
            self._failures[runner] = error
        for reply in waiting or ():
            _reply(reply, error)

    def _refuse(self, runner: Runner) -> None:
        """A waiting service will not start, as it is stopped first."""
        self._fail(runner, RunError(runner.name, "the runtime stopped first"))
        runner._move(State.FAILED)  # CREATED -> FAILED
        stops = self._stops.pop(runner, ())
        self._forget(runner)
        for reply in stops:  # once gone, as in _ended()
            _reply(reply, None)

    def _forget(self, runner: Runner) -> None:
        """Take *runner* out of the runtime; the services still waiting on it
        fail, as it will not run for them, and leave in turn.

        A worklist, not recursion: a chain of waiters is as long as it is. A
        waiter can be reached twice, through two of its dependencies; once
        gone, it is skipped."""
        work = [runner]
        while work:
            left = work.pop()
            if self._runners.get(left.name) is not left:
                continue
            for waiter in self._drop(left):
                if self._runners.get(waiter.name) is waiter and waiter not in work:
                    self._fail(waiter, DependencyFailedError(waiter.name, left.name))
                    waiter._move(State.FAILED)  # never started: CREATED -> FAILED
                    work.append(waiter)

    def _drop(self, runner: Runner) -> list[Runner]:
        """Take *runner* out of the runtime and answer its ready() calls;
        return the services that were waiting on it. Its token ends here too:
        one that left without a run (refused, failed setup, a dependency gone)
        never had it ended, and ending it again is a no-op."""
        name = runner.name
        waiting = [self._runners[w] for w in self._deps.drop(name)]
        _end_token(runner)
        del self._runners[name]
        self._restarting.discard(name)
        self._expired.discard(runner)
        self._isolated.discard(runner)
        self._stop_asked.discard(runner)
        self._overdue.discard(runner)
        self._held.discard(runner)
        if runner in self._ready:
            outcome = None if runner.state in UP else _startup_error(runner)
            for reply in self._ready.pop(runner):
                _reply(reply, outcome)
        parent = runner._parent
        if parent is not None:
            # A drain the parent waits on may go on from here
            assert parent._children is not None, "admitted into it (_on_spawn())"
            parent._children.remove(runner)
            self._child_left(parent, runner)
            if runner.state == State.FAILED:
                self._child_failed(parent, runner)
        # Last: a result() woken here reads the runtime with it gone, out of
        # its parent's children too, as a stop's caller does (_ended())
        left = self._ends.pop(runner, None)
        if left is not None:
            left.close()
        return waiting

    # -- the calls one part makes on another ------------------------------------------

    @abstractmethod
    def _token_for(self, runner: Runner) -> StopToken:
        """A new token for *runner*'s next start (admission)."""

    @abstractmethod
    def _begin(self, runner: Runner) -> None:
        """Start *runner* (lifecycle)."""

    @abstractmethod
    def _let_go(self, runner: Runner) -> None:
        """*runner* will not run again (lifecycle)."""

    @abstractmethod
    def _tear(self, runner: Runner) -> None:
        """Tear *runner*'s service down (lifecycle)."""

    @abstractmethod
    def _settle(self, runner: Runner) -> None:
        """Settle *runner*'s state once run and torn down (lifecycle)."""

    @abstractmethod
    def _watch(self, runner: Runner) -> None:
        """Check *runner*'s health while it starts (health)."""

    @abstractmethod
    def _retry(self, runner: Runner) -> None:
        """Arm *runner*'s next restart attempt, or let it go (restarts)."""

    @abstractmethod
    def _end_run(self, runner: Runner, timeout: float) -> None:
        """Stop *runner*'s run (stopping)."""

    @abstractmethod
    def _children_first(
        self, runner: Runner, then: Callable[[], None], timeout: float | None = None
    ) -> bool:
        """Stop *runner*'s children before *then* (stopping)."""

    @abstractmethod
    def _child_left(self, parent: Runner, child: Runner) -> None:
        """*child* of *parent* left the runtime (stopping)."""

    @abstractmethod
    def _child_failed(self, parent: Runner, child: Runner) -> None:
        """*child* of *parent* left FAILED, for good (stopping)."""

    @abstractmethod
    def _shutdown_settled(self, runner: Runner) -> None:
        """*runner* settled: stop() goes on (stopping)."""
