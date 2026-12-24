# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop, on threads of their own, or in
child processes."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import itertools
import multiprocessing as mp

# Imported now, not at the first process start: on import it registers
# multiprocessing's exit hook, which joins every child process. Registered
# before a runtime's own hook, it runs after it, once the runtime has stopped
# its children; registered later, it would wait on children nothing stopped
import multiprocessing.util  # noqa: F401
import pickle
import signal
from collections.abc import Callable, Iterator
from multiprocessing.context import BaseContext
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeGuard, final

from ...log import Logger
from ..chan import Chan, fork
from ..chan.broker import MAIN
from ..chan.io import IO
from ..chan.link import describe
from ..chan.peers import Peers
from ..chan.stop import StopSignal
from ..chan.waiter import check_off_io, on_io
from ..config import DEFAULT_CONFIG, Config
from ..errors import NotRunningError, RuntimeFailedError
from ..scope import MadeElsewhere, Scope
from .args import _task_target
from .base import _Runtime
from .callables import _makes_coroutine
from .cancel.node import was_reached
from .cancel.reach import Reach
from .child import _ChildRuntime, sched_refused
from .cross import (
    JOIN,
    SPAWN,
    TOLD,
    Added,
    Adding,
    Answer,
    Ask,
    Crossing,
    Handles,
    Join,
    JoinedTask,
    kind_for,
    serve,
)
from .kind import TaskKind
from .process import _ProcessTask
from .sent import InScope
from .task import Binding, SpawnsFor, Target, Task, TaskDone, _Task

if TYPE_CHECKING:  # A cycle: a Scheduler is made on a Runtime, which may have one
    from ..scheduler import Scheduler


@final
class Runtime(_Runtime):
    """Runs tasks: spawn() calls a function once and returns its Task. An
    async function runs on the runtime's event loop, any other on a thread
    of its own, either in a process of its own with ``target=Target.ISOLATED``.

    Inside a task, ``this_task()`` gives its id, name, stop and logger.
    cancel(timeout) stops every task but the spawner and its workers as
    Task.cancel() does, kill() hard-stops them all, and join() waits for their
    end and closes the runtime, the spawner first; the ``with`` block's end is
    cancel().join().

    Example:
        with Runtime(lg) as rt:
            server = rt.spawn(serve, port)   # async def serve(port): ...
            rt.spawn(consume, q).detach()    # def consume(q): ...
            server.cancel()
            with contextlib.suppress(StoppedError):
                server.wait(timeout=5.0)
    """

    _ROOT = True

    def __init__(
        self,
        lg: Logger,
        config: Config = DEFAULT_CONFIG,
        *,
        spawner: Callable[[Runtime], Scheduler] | None = None,
    ) -> None:
        """A runtime not yet started, configured by *config*.

        *spawner* makes the runtime's spawner: the Scheduler, on the runtime
        it is called with, that places what is spawned SCHED, in every
        process of the runtime; start() calls it.

        Raises:
            ValueError: If the config's default_target is SCHED, and there
                is no spawner.
        """
        if config.default_target is Target.SCHED and spawner is None:
            raise ValueError("default_target SCHED needs the runtime's spawner")
        super().__init__(lg, config)
        self._make_spawner = spawner
        self._spawner: Scheduler | None = None  # set by start()
        # True from start() until the spawner is set, and for good if making it
        # fails: SCHED is refused meanwhile (_placer checks _closing too)
        self._making = False
        # What a process task's child may ask this runtime, by op: each gets
        # the process task whose child asks, and the value it sent
        self._asked: dict[str, Callable[[_ProcessTask, Any], Any]] = {
            SPAWN: self._ask_spawn,
            JOIN: self._ask_join,
            # Its answer comes after all sent to that child before it
            TOLD: lambda process, _: None,
        }
        self._handles: Handles | None = None  # set by start()
        # The links of its processes, the children's to each other brokered
        # here; set by start()
        self._peers: Peers | None = None
        # Numbers each child process, for the block of its tasks' ids (ids.py)
        self._blocks = itertools.count(1)

    def start(self) -> None:
        """Start the runtime, and make its spawner; it is ended, cancel().join(),
        if that fails.

        Raises:
            RuntimeError: If it was started already, or in a process forked
                while one ran; with a spawner, on an event loop, where
                ``async with`` starts it.
            TypeError: If the spawner function made anything but a Scheduler.
            ValueError: If it made one of another runtime, or in a Scope.
            RuntimeFailedError: If the runtime failed meanwhile; it replaces
                the error, not an interrupt.
        """
        if self._make_spawner is not None:
            _check_may_roll_back()
        self._start()
        try:
            self._set_spawner()
        except BaseException as e:
            self._end_after(e)
            raise

    def _start(self) -> None:
        """start(), without the spawner."""
        fork.check()
        if self._started_runtime:
            raise RuntimeError("runtime was started already")
        io = IO(self._lg)
        io.start()
        if not io.at_end(functools.partial(self._io_ended, io)):
            self._io_ended(io)  # ended already
        self._io = io
        self._peers = Peers(self._lg, io, MAIN)
        self._handles = Handles(self._lg, io, self._end_hook, self._tree.lose)
        # Before spawns are taken: one with SCHED is refused until the spawner is set
        self._making = self._make_spawner is not None
        self._started_runtime = True
        fork.began(self)
        # Its threads are daemons, ended unwound at exit: a runtime left running
        # is stopped first, so its tasks see their stops
        atexit.register(self._atexit_stop)

    def _set_spawner(self) -> None:
        """Make the spawner, if there is to be one."""
        if self._make_spawner is None:
            return
        # _making, set by _start(), refuses a SCHED spawn until it is set; on a
        # failure, for good, as the runtime is ended
        self._take_spawner(self._checked(self._make_spawner(self)))
        self._making = False

    def _take_spawner(self, made: Scheduler) -> None:
        """Take *made* as the spawner: its task, and the workers it has started
        by now, are ended last."""
        with self._lock:  # _ends_last() then says so of each worker started later
            self._spawner = made
            self._tree.keep_last(lambda t: t is made._t or t.binding() is made)

    def _ends_last(self, binding: Binding) -> bool:
        """_Runtime._ends_last(): a worker of its spawner is."""
        return self._spawner is not None and binding is self._spawner

    def _checked(self, made: object) -> Scheduler:
        """*made*, what the spawner function returned, if it is a Scheduler of
        this runtime, in no Scope."""
        # A Scheduler alone places a task: a Pool only passes it on
        if not _is_scheduler(made):
            raise TypeError(f"spawner must return a Scheduler, not {made!r}")
        if made._rt is not self:
            raise ValueError("spawner returned a Scheduler of another runtime")
        if made._t.held_by is not None:  # the Scope would stop it before its jobs
            raise ValueError("spawner returned a Scheduler in a Scope")
        return made

    @property
    def spawner(self) -> Scheduler | None:
        """The Scheduler the spawner function made; None without one."""
        return self._spawner

    def _atexit_stop(self) -> None:
        """At interpreter exit: cancel and join a runtime nothing joined."""
        try:
            self._end()
        except Exception as e:
            self._lg.warning("runtime end at exit failed", extra={"exception": e})

    @property
    def process_context(self) -> BaseContext:
        """The multiprocessing context a process task's child starts in; a queue,
        event or value shared with a child is made from it."""
        return mp.get_context(self._config.process.method)

    def _spawn_for(
        self,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """_Runtime._spawn_for(), or the runtime's spawner's if it is to place
        the task; *target* None is the config's default_target."""
        target = _task_target(target, self._config.default_target)
        placer = self._placer(target)
        call = (binding, fn, args, name, done, target, derive_lg, task_id)
        if placer is None:
            if target is Target.ISOLATED and isinstance(binding, Scope):
                binding._in_scope()  # refused here, not as its child starts
            return super()._spawn_for(*call)
        return placer._spawn_for(*call)

    def _placer(self, target: Target) -> Scheduler | None:
        """The runtime's spawner for a SCHED task, None for any other: a
        SCHED one never runs here. ValueError without a spawner function,
        RuntimeError while the spawner is made, NotRunningError without it."""
        if target is not Target.SCHED:
            return None
        if self._make_spawner is None:
            raise sched_refused()
        with self._lock:
            # Failed: its spawner would refuse with an error of its own
            if self._failure is not None:
                raise self._not_running()
        spawner = self._spawner
        if spawner is not None:
            return spawner
        if self._making and not self._closing:
            raise RuntimeError(
                "the runtime's spawner is still being made: "
                "spawn with Target.LOCAL or ISOLATED"
            )
        # Not started, or ended as making it failed
        with self._lock:
            raise self._not_running()

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        target: Target,
        derive_lg: str | None,
        binding: Binding,
    ) -> _Task:
        """The task that calls *fn*: in a process if ISOLATED, else as _Runtime's."""
        if target is not Target.ISOLATED:
            call = (task_id, name, fn, args, stop, target, derive_lg)
            return super()._task_for(*call, binding)
        assert self._io is not None  # started: spawn() checked it
        child = _ChildRuntime(self._config, next(self._blocks), self._sched(binding))
        assert self._peers is not None  # made with rt-io
        return _ProcessTask(
            self._lg,
            self._io,
            self._relay,
            self._peers,
            self._answer_ask,
            child,
            self._config.process,
            self._end_hook,
            task_id,
            name,
            fn,
            args,
            stop,
            derive_lg,
        )

    @on_io
    def _answer_ask(self, process: _ProcessTask, ask: Ask) -> Answer:
        """rt-io: the Answer to the *ask* of *process*'s child: the value, or
        why there is none."""
        handler = self._asked.get(ask.op)
        if handler is None:
            return Answer(ask.seq, error=f"the runtime serves no ask {ask.op!r}")
        try:
            value = handler(process, pickle.loads(ask.payload))
            return Answer(ask.seq, payload=pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        except Exception as e:
            return Answer(ask.seq, error=describe(e))

    def _ask_spawn(self, process: _ProcessTask, data: bytes) -> None:
        """A child's Ask "spawn": spawn the task it requests, as remote.serve()."""
        spawn = functools.partial(self._spawn_asked, process)
        serve(self._lg, self._delivery, spawn, process, data)

    @on_io
    def _spawn_asked(
        self,
        process: _ProcessTask,
        asker: int | None,
        view: InScope | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """rt-io: spawn what *process*'s child asks for, in the Scope its task
        *asker* is in, or *process*; through the one made there, *view*, if
        not None."""
        on = self._places(process.binding(), target)
        scope = self._scope_asked(process, asker, process.binding(), view)
        nested = self._is_nested(process)

        def spawn(_: str | None) -> Task:
            # Not a default of *scope*'s: the child gave it its scopes' name
            by = on if scope is None else scope
            call = (by, fn, args, name, done, target, derive_lg, task_id)
            if _is_scheduler(on):
                return on._spawn_for(*call, nested=nested)
            return on._spawn_for(*call)

        if scope is None:
            task = spawn(name)
        else:
            assert task_id is not None  # a child's request has one
            placed = _task_target(target, self._config.default_target)
            kind = kind_for(placed, _makes_coroutine(fn))
            hold = functools.partial(scope._hold, spawn, name)
            task = self._hold_telling(
                process, scope, hold, task_id=task_id, asker=asker, name=name, kind=kind
            )
        if isinstance(task._t, _ProcessTask):
            task._t.nested = nested  # its child's asks come on rt-io: after this
        return task

    @on_io
    def _hold_telling(
        self,
        process: _ProcessTask,
        scope: Scope,
        hold: Callable[[], Task],
        *,
        task_id: int,
        asker: int | None,
        name: str | None,
        kind: TaskKind,
    ) -> Task:
        """rt-io: the task *hold*() gives, *task_id*, one of *scope* that task
        *asker*, or *process* if None, spawned in *process*'s child. The other
        children with a Scope that *scope* is, or is in, are told of it first."""
        crossings = _made_in(scope, but=process.crossing)
        if not crossings:
            return hold()
        by = process.id if asker is None else asker
        # Before its launch: a job placed in the child of such a Scope is held
        # there as it starts, at the latest once that child has asked TOLD
        view = scope._in_scope()
        added = Added(task_id, by, name, kind, view.task_type, view.owner)
        adding = Adding(self._lg, crossings, added)
        try:
            task = hold()
        except BaseException:
            adding.unspawned()
            raise
        adding.follow(task)
        return task

    def _is_nested(self, process: _ProcessTask) -> bool:
        """True if *process*'s child asks for one of a Scheduler's jobs, for
        another of its own: itself, or through a process task the job spawned."""
        if self._spawner is None:
            return _is_scheduler(process.binding())
        # With a spawner of the runtime's, that one's jobs alone
        return process.nested or process.binding() is self._spawner

    def _places(self, starter: Binding | None, target: Target | None) -> SpawnsFor:
        """What spawns a task with *target* that a child asks for whose process
        task spawns through *starter*: a Scheduler, or this runtime."""
        on = starter if isinstance(starter, SpawnsFor) else self
        # With a spawner of the runtime's, a Scheduler places its own alone
        routed = self._spawner is not None and _is_scheduler(on)
        if on is not self and not routed:
            return on
        placer = self._placer(_task_target(target, self._config.default_target))
        return self if placer is None else placer

    def _sched(self, starter: Binding) -> bool:
        """True if a SCHED task that a child asks for, whose process task spawns
        through *starter*, has a Scheduler to place it, as _places() finds one:
        the runtime's spawner, or the Scheduler whose worker the child is."""
        return self._make_spawner is not None or _is_scheduler(starter)

    def _scope_of(self, asker: int | None, starter: Binding | None) -> Scope | None:
        """The Scope of task *asker*; if None, the one *starter* is, if any."""
        if asker is None:
            return starter if isinstance(starter, Scope) else None
        with self._lock:
            t = self._tree.get(asker)
        scope = None if t is None else t.binding()
        if not isinstance(scope, Scope):
            raise RuntimeError(f"task {asker} has ended: its scope takes no more of it")
        return scope

    def _scope_asked(
        self,
        process: _ProcessTask,
        asker: int | None,
        starter: Binding | None,
        view: InScope | None,
    ) -> Scope | None:
        """The Scope for what *process*'s child asks for: _scope_of()'s, or the
        one made there in it, *view*, if not None."""
        scope = self._scope_of(asker, starter)
        if view is None:
            return scope
        with self._lock:
            owner = None if view.owner is None else self._tree.get(view.owner)
        return _Mirror(self if scope is None else scope, view, process, owner)

    def _ask_join(self, process: _ProcessTask, data: bytes) -> None:
        """A child's Ask "join": hold the task it spawns itself, as Joined, in
        the Scope of the task that spawns it, or in none. Refused there, one
        with a done is held outside any Scope still: its handle alone sends on
        that done."""
        request: Join = process.decoded(data)
        shared = self._handles
        assert shared is not None  # a child asks: started

        def make(_: Any, task_id: int, stop: StopSignal) -> _Task:
            return JoinedTask(shared, process.crossing, stop, request)

        try:
            scope = self._scope_asked(process, request.asker, None, request.view)

            def admit(_: str | None) -> Task:
                by = self if scope is None else scope
                return self._admit(make, request.key, request.done, by)

            if scope is None:
                admit(None)
            else:
                self._hold_telling(
                    process,
                    scope,
                    functools.partial(scope._hold, admit, request.name, spawned=True),
                    task_id=request.key,
                    asker=request.asker,
                    name=request.name,
                    kind=request.kind,
                )
        except Exception:
            if request.done is not None:
                self._hold_refused(make, request)
            raise

    def _hold_refused(
        self, make: Callable[[Any, int, StopSignal], _Task], request: Join
    ) -> None:
        """The handle of a joined task its Scope refused, which tells its done:
        in no Scope; none once the runtime stops, as no handle is made then."""
        # A runtime that stops makes no handle: that done is never told. The
        # child does not send it instead: the main process is its one sender
        with contextlib.suppress(NotRunningError):
            self._admit(make, request.key, request.done, self)

    def _on_close(self) -> None:
        """join() has begun to close the runtime: unregister the end at exit."""
        atexit.unregister(self._atexit_stop)

    def _stop_io(self, timeout: float) -> bool:
        """Stop rt-io, waiting *timeout* seconds at most; False if it is still
        running."""
        return self._io is None or self._io.stop(timeout)

    def _io_ended(self, io: IO) -> None:
        """rt-io, as it ends: fail the runtime if it died."""
        if io.died is not None:
            self._fail(io.name, io.died)

    def __enter__(self) -> Runtime:
        """Start the runtime."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Cancel the runtime and join it."""
        self._end_after(exc)

    async def __aenter__(self) -> Runtime:
        """Start the runtime; the event loop runs while one that fails is ended."""
        self._start()
        try:
            self._set_spawner()
        except BaseException as e:
            await self._aend_after(e)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """As __exit__(), in a coroutine: the event loop runs meanwhile."""
        await self._aend_after(exc)

    def _end_after(self, exc: BaseException | None) -> None:
        """_end(), with *exc* in flight. A failed runtime's RuntimeFailedError
        replaces an Exception, most likely its consequence, but not an
        interrupt: that goes on, the failure logged as it came."""
        try:
            self._end(announce=_second_interrupt_kills(exc))
        except RuntimeFailedError:
            if exc is None or isinstance(exc, Exception):
                raise

    async def _aend_after(self, exc: BaseException | None) -> None:
        """_end_after(), in a coroutine: the event loop runs meanwhile."""
        try:
            await self._aend()
        except RuntimeFailedError:
            if exc is None or isinstance(exc, Exception):
                raise


def _second_interrupt_kills(exc: BaseException | None) -> bool:
    """True if *exc* is an interrupt and a second one would reach the stop:
    SIGINT has Python's own handler, not a program's, which may ignore it."""
    return (
        isinstance(exc, KeyboardInterrupt)
        and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    )


def _check_may_roll_back() -> None:
    """Refuse a start() whose rollback, cancel().join(), would block an event
    loop or a runtime's I/O thread."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            "Runtime.start() with a spawner would block the event loop; use async with"
        )
    check_off_io("Runtime.start() with a spawner")


class _Mirror(MadeElsewhere):
    """A Scope made in a child, here: what a task spawned in it there is held
    in, and what that task spawns."""

    def __init__(
        self,
        outer: Runtime | Scope,
        view: InScope,
        process: _ProcessTask,
        owner: _Task | None,
    ) -> None:
        """*view* of the Scope, made in the child of *process*; in *outer*, the
        Scope its asker is in or this runtime. *owner*: the task of
        InScope.owner, None if this runtime has none of its id. TypeError if
        its class cannot be imported here."""
        made = view.task_type.get()
        super().__init__(outer, owner, name=view.name, task_type=made)
        self.maker, self.crossing = process.id, process.crossing
        self._process = process
        self._orders = view.orders
        # As the child has it: with no name, none of the scopes around it here
        # has one for it either, as *outer* may be a scope it is not in there
        makers = dict.fromkeys(mirror.maker for mirror in _mirrors(self))
        self._view = view._replace(made_in=tuple(makers))

    def _passes_on(self) -> bool:
        """Branch._passes_on(): as long as the child runs."""
        return self._orders and not self._process.ended

    def _pass_on(self, cancel: Reach) -> None:
        """Branch._pass_on(): the child tells the tasks, while the task that
        takes the cancel there runs; what it leaves is told here."""
        by = self._reached()
        tell = functools.partial(self._cancel_all, cancel)
        if (tree := self._tree()) is not None and by is not None:
            tree.once_ended(by, tell)
        else:
            tell()

    def _told_there(self) -> bool:
        """Branch._told_there()."""
        return self._passes_on() and self._reached() is not None

    def _reached(self) -> _Task | None:
        """The task that took the cancel to the child, None if none did: the
        owner, or if that has ended, or this runtime was never told of it, the
        process task. A worker's is never reached, as only its jobs are."""
        owner = self._owner_task()
        by = self._process if owner is None else owner
        return by if was_reached(by) else None


def _mirrors(scope: Scope | None) -> Iterator[_Mirror]:
    """*scope* and those it is in, innermost first, that a child made."""
    while scope is not None:
        if isinstance(scope, _Mirror):
            yield scope
        scope = scope._outer()


def _made_in(scope: Scope, but: Crossing) -> list[Crossing]:
    """The runs of the children that made *scope* or one it is in, each once,
    innermost first, except *but*'s: that child holds what it asks for itself."""
    found = dict.fromkeys(mirror.crossing for mirror in _mirrors(scope))
    found.pop(but, None)
    return list(found)


def _is_scheduler(spawner: object) -> TypeGuard[Scheduler]:
    """True if *spawner* is a Scheduler."""
    from ..scheduler import Scheduler  # a cycle, as above

    return isinstance(spawner, Scheduler)


def process_context() -> BaseContext:
    """The multiprocessing context of the default start method, forkserver.

    For what is shared with a child before any Runtime exists: a queue, event
    or value made from it works in a child of either start method a runtime
    may use.
    """
    return mp.get_context(DEFAULT_CONFIG.process.method)
