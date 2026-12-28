# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task: the Task handle its caller holds, and the runtime's side of it, the
one call of a function it runs and keeps the outcome of. The kinds of task,
by where the call runs, are in thread.py, loop.py and process.py."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import functools
import threading
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine, Generator, Iterator
from dataclasses import dataclass, field
from types import CodeType, FunctionType, TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    Protocol,
    Self,
    TypeVarTuple,
    cast,
    final,
    overload,
    runtime_checkable,
)

from typing_extensions import TypeVar

from ...log import Logger
from ..chan import Chan, ClosedError, Promise
from ..chan.deadline import check_valid
from ..chan.stop import StopSignal
from ..chan.waiter import StopLike
from ..errors import StoppedError
from . import calls
from .cancel.node import Branch, Member, was_reached
from .cancel.reach import Reach
from .cancel.refusal import Cancelled, cancel_of, is_to_reach
from .cancel.timeout import TimeoutContext, TimeoutPolicy
from .kind import TaskKind

if TYPE_CHECKING:  # A cycle: a Scope holds tasks
    from ..scope import Scope

# TaskContext.call()'s result, and its function's arguments
T = TypeVar("T")
Ts = TypeVarTuple("Ts")
# What a spawn returns: a Task, or one of its scope's task_type
H = TypeVar("H", bound="Task", default="Task")


class Target(enum.StrEnum):
    """Where spawn() runs a task."""

    LOCAL = "local"  # the caller's process: on its loop, or a thread
    SCHED = "sched"  # a worker of a Scheduler: the runtime's spawner, or the caller's
    ISOLATED = "isolated"  # a process of its own


class Spawner(Protocol):
    """What can spawn tasks, and nothing else: a Runtime, this_task(), a
    Scheduler, a Pool or an After. It says where and when a task runs;
    *scope*, whose it is."""

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """Call *fn*(*args*) as a task; as Runtime.spawn()."""
        ...


# What a task is bound to: the Scope it is in, or in none, what spawned it
Binding = Spawner | Branch[Any]


class Shutdown(Protocol):
    """What can be stopped and waited for: a Task, a Scope or a Runtime."""

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Tell it to stop, and kill what has not ended by *timeout*; returns at once."""
        ...

    def kill(self) -> Self:
        """The hard stop, now; returns at once."""
        ...

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for it to end; False if it has not."""
        ...


@runtime_checkable
class SpawnsFor(Spawner, Protocol):
    """A Spawner that makes the task itself, and takes its id: the runtimes
    and a Scheduler."""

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
        """spawn(), for a task bound to *binding*, with the id *task_id*."""
        ...


def _spawn_in(scope: Branch[H] | None, on: SpawnsFor, call: tuple[Any, ...]) -> H:
    """Have *on* spawn *call*, _spawn_for()'s arguments past its binding, in
    *scope*, or in none; TypeError for a *scope* that is no Scope."""
    if scope is None:
        return cast(H, on._spawn_for(on, *call))
    return _checked_scope(scope)._spawn_on(on, call)


def _checked_scope(scope: Branch[H]) -> Branch[H]:
    """*scope*, given as a scope=; TypeError if it is no Scope."""
    if not isinstance(scope, Branch):
        raise TypeError(f"scope must be a Scope, not {scope!r}")
    return scope


def _checked_spawner(on: Spawner) -> Spawner:
    """*on*, for a gate or a Group to spawn through; TypeError for a Scope."""
    if isinstance(on, Branch):
        raise TypeError(
            "a Scope says whose a task is, not where it runs: give the spawner "
            "to go through, and the Scope as scope= of the spawn"
        )
    return on


# Has rt-io call a function, without waiting: IO.call_soon
Post = Callable[[Callable[[], None]], None]


@dataclass(frozen=True, slots=True)
class TaskContext:
    """The task the code runs in, as this_task() returns it; a Spawner too.

    Attributes:
        id: The id of its Task: in a Scheduler's job, that of the job's Task.
        name: spawn()'s name, None without one.
        lg: The runtime's logger, or one derived with spawn()'s derive_lg.
        stop: Set when the task is cancelled or the runtime shuts down.
    """

    id: int
    name: str | None
    lg: Logger
    stop: StopSignal
    # What it spawns through, its runtime or its Scope, and the runtime's rt-io:
    # not fields, set once by _Task.bind() before the launch, in a process
    # task's child too; None in a context made by hand. id too is set late,
    # for a Scheduler's job only, by _Task.known_as(), also before the launch
    _binding: Binding | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _post: Post | None = field(default=None, init=False, repr=False, compare=False)
    # The task itself, weakly: for a Scope it owns; None in one made by hand
    _task: weakref.ReferenceType[_Task] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """Call *fn*(*args*) as a task on this task's runtime, as Runtime.spawn().

        The new task is a peer: this task's end or stop does not stop it. It
        is in *scope*, or if None in the Scope this task is in, if any. In a
        process task's child a LOCAL task runs there and stops with the process
        task; a SCHED or ISOLATED one is spawned by the main runtime, and runs
        on once the child ends unless it is in a Scope made there.

        Raises:
            RuntimeError: In a context made by hand; and as Runtime.spawn().
            TypeError: In a process task's child, for a SCHED or ISOLATED
                task whose function or arguments do not pickle.
            ValueError: For SCHED with no Scheduler to place it: the runtime
                has no spawner, and this is not a Scheduler's worker.
        """
        on = self._binding
        if on is None:
            raise RuntimeError("no runtime to spawn on: the context was made by hand")
        if isinstance(on, Branch):  # its scope: that one's runtime spawns
            if scope is None:
                scope = cast("Scope[H]", on)
            on = cast(Spawner, on._on)
        return on.spawn(
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
            scope=scope,
        )

    @overload
    def call(
        self,
        fn: Callable[[*Ts], Coroutine[Any, Any, T]],
        *args: *Ts,
        uninterrupted: bool = False,
    ) -> Coroutine[Any, Any, T]: ...

    @overload
    def call(
        self, fn: Callable[[*Ts], T], *args: *Ts, uninterrupted: bool = False
    ) -> Coroutine[Any, Any, T]: ...

    def call(
        self, fn: Callable[[*Ts], Any], *args: *Ts, uninterrupted: bool = False
    ) -> Coroutine[Any, Any, Any]:
        """Call *fn*(*args*) as part of this task: awaited from its loop, it
        gives what *fn* returns.

        An async *fn* is awaited here; with *uninterrupted*, or marked
        @uninterrupted, it runs to its end through a cancel. A sync *fn* runs
        on a thread, where this_task() and its stop are this task's, and runs
        to its end through a cancel. A stop that came meanwhile is raised at
        this task's next await, after *fn*'s outcome is returned; any other
        cancel, asyncio.timeout()'s say, is raised by the call once *fn* has
        ended, a stop that came too or not.

        Raises:
            TypeError: If *fn* is an async generator function.
        """
        return calls.call(self.id, fn, args, uninterrupted)


@dataclass(frozen=True, slots=True)
class _Running:
    """The running task, as its context holds it: who it is, and the task weakly."""

    context: TaskContext
    task: weakref.ReferenceType[_Task]


# Set in the task's own context (_Task.__init__)
_current: contextvars.ContextVar[_Running] = contextvars.ContextVar(
    "appinfra_runtime_task"
)


def _running() -> _Running | None:
    """The task the caller runs in; None outside a task."""
    return _current.get(None)


def _current_stop() -> StopSignal | None:
    """The stop of the task the caller runs in; None outside a task."""
    running = _running()
    return None if running is None else running.context.stop


def this_task() -> TaskContext:
    """The task the caller runs in: its id, name, logger and stop.

    Raises:
        RuntimeError: If called outside a task.
    """
    running = _running()
    if running is None:
        raise RuntimeError("this_task() called outside a task")
    return running.context


def _in_task(t: _Task) -> bool:
    """True if the caller runs in *t*: on its thread, or in work handed its context."""
    running = _running()
    return running is not None and running.task() is t


# Read and set past the error's class: a frozen dataclass refuses to have it set
_traceback = BaseException.__dict__["__traceback__"]


def _past_own_frames(e: BaseException, task: _Task) -> TracebackType | None:
    """*e*'s traceback past *task*'s own frames, which are cleared; set on *e* too."""
    own = _own_codes(type(task))
    tb: TracebackType | None = _traceback.__get__(e)
    while tb is not None and tb.tb_frame.f_code in own:
        with contextlib.suppress(RuntimeError):  # still running: _run()
            tb.tb_frame.clear()
        tb = tb.tb_next
    _traceback.__set__(e, tb)
    return tb


@functools.cache
def _own_codes(cls: type[_Task]) -> frozenset[CodeType]:
    """The code of the methods a task of class *cls* runs its call through."""
    return frozenset(
        f.__code__
        for k in cls.__mro__
        if issubclass(k, _Task)
        for f in vars(k).values()
        if isinstance(f, FunctionType)
    )


@dataclass(frozen=True)
class TaskDone:
    """How a task ended, as spawn() sends it on *done*, once per task.

    *result* is what its call returned; *error*, what wait() would raise: what
    the call raised, or StoppedError when its stop ended it without a result.
    A lost task's has a TaskLostError; if its call ends after all, *done* gets
    a second one, with how, and *overdue* set: the seconds since the loss.
    *cancelled*: a cancel or a kill reached the task before it ended, or its
    Scheduler stopped or failed, whatever its outcome: it may have returned or
    raised all the same.
    """

    task_id: int
    name: str | None
    result: Any
    error: BaseException | None
    overdue: float | None = None
    cancelled: bool = False


class TaskState(enum.Enum):
    """Where a task is, as the handle read in this process knows it: not
    placed yet, running, stopping (its stop is set: told to stop, or ending),
    or how it ended; ENDED for one whose outcome this handle is not told."""

    PENDING = "pending"
    RUNNING = "running"
    STOPPING = "stopping"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STOPPED = "stopped"
    LOST = "lost"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class ProcessDetail:
    """A process task's child as last seen: its pid (None until it has
    started), its exit code (None while it runs; negative, the signal's
    number, for one a signal ended) and whether it is alive."""

    pid: int | None
    exitcode: int | None
    alive: bool


class _TaskOps(Protocol):
    """What a Task needs of the runtime that runs it: its waits and detach."""

    def _wait(self, t: _Task, timeout: float | None) -> Any: ...

    def _await(self, t: _Task) -> Coroutine[Any, Any, Any]: ...

    def _join(self, t: _Task, timeout: float | None, stop: StopLike | None) -> bool: ...

    def _ajoin(self, t: _Task, timeout: float | None) -> Coroutine[Any, Any, bool]: ...

    def _when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]: ...

    def _when_returned(self, t: _Task, fn: Callable[[], None]) -> None: ...

    def _refuse(self, t: _Task, error: Exception) -> None: ...

    def _wake_when_ended(
        self, t: _Task, wake: Callable[[], None]
    ) -> Callable[[], None]: ...

    def _tell_end(
        self, t: _Task, fn: Callable[[TaskDone], None]
    ) -> Callable[[], None]: ...

    def _detach(self, t: _Task) -> None: ...

    def _new_cancel(self, timeout: float | TimeoutPolicy | None) -> Reach: ...

    def _cancel_below(self, t: _Task, cancel: Reach | TimeoutContext) -> None: ...

    def _kill_below(self, t: _Task) -> None: ...


class Task:
    """A task, as spawn() returns it: what its caller waits on and cancels it with.

    Waited for with ``wait()`` in blocking code and ``await task`` in a
    coroutine, as often as wanted; it keeps the outcome as long as it is held.
    Two handles of one task are equal. Subclassed by what is a task and more:
    a Scheduler, or the task_type of a Scope, whose tasks are of it.
    """

    __slots__ = ("_rt", "_t")
    _rt: _TaskOps
    _t: _Task

    def __init__(self) -> None:
        """Refused with TypeError: a Task comes from Runtime.spawn()."""
        raise TypeError("a Task comes from Runtime.spawn()")

    @classmethod
    def _of(cls, rt: _TaskOps, t: _Task) -> Task:
        """The handle to *t*, run by *rt*; for Runtime.spawn()."""
        task = object.__new__(cls)
        task._rt = rt
        task._t = t
        return task

    def _become(self, task: Task) -> None:
        """Be *task*: a handle of it, whatever else this object holds."""
        self._rt, self._t = task._rt, task._t

    def __eq__(self, other: object) -> bool:
        """True for a handle of the same task."""
        return isinstance(other, Task) and other._t is self._t

    def __hash__(self) -> int:
        """Equal for the handles of one task."""
        return hash(id(self._t))

    @property
    def id(self) -> int:
        """The id the runtime assigned, never reused; a TaskDone carries it."""
        return self._t.id

    @property
    def name(self) -> str | None:
        """spawn()'s name, if one was given; a TaskDone carries it."""
        return self._t.name

    def wait(self, timeout: float | None = None) -> Any:
        """Wait up to *timeout* seconds for the task to end, and return what
        its function returned. A *timeout* of 0 waits for nothing.

        Raises:
            RuntimeError: If the task is detached or its outcome is not told in
                this process, or the wait would block an event loop (await the
                task there) or the task's own thread.
            TimeoutError: If the task is still running after *timeout*.
            StoppedError: If the task was stopped before it returned.
            TaskLostError: If the task is lost: see lost.
            BaseException: Whatever the task's function raised.
        """
        check_valid(timeout)
        return self._rt._wait(self._t, timeout)

    def __await__(self) -> Generator[Any, None, Any]:
        """``await task``: wait(), on any event loop, which runs meanwhile.

        Bounded with ``asyncio.wait_for(task, timeout)``. Raises as wait(),
        except its RuntimeError for blocking.
        """
        return self._rt._await(self._t).__await__()

    def join(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> bool:
        """Wait up to *timeout* seconds for the task to end, whatever its outcome.

        Works on a detached task too. Returns True once the task has ended,
        False if it is still running.

        Raises:
            RuntimeError: If the wait would block an event loop (ajoin() is
                for there) or the task's own thread.
            StoppedError: If *stop* is set while waiting; the task runs on.
                A *timeout* of 0 waits for nothing, so never raises it.
        """
        check_valid(timeout)
        return self._rt._join(self._t, timeout, stop)

    async def ajoin(self, timeout: float | None = None) -> bool:
        """join(), on any event loop, which runs meanwhile.

        Raises:
            RuntimeError: If the task awaits its own end.
        """
        check_valid(timeout)
        return await self._rt._ajoin(self._t, timeout)

    def wait_accepted(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """Wait up to *timeout* seconds until the task is placed where it runs.

        A task of the runtime is placed as it is spawned. A Scheduler's is
        once a worker has it, and one a process task's child asked the main
        runtime for, once that has placed it; one spawned through a Pool or
        an After, not before it passes the gate. A *timeout* of 0 waits for
        nothing.

        Raises:
            TimeoutError: If the task is not placed after *timeout*.
            StoppedError: If the task was stopped before it was placed, or
                *stop* is set while waiting.
            TaskLostError: If the task was lost before it was placed.
            RuntimeError: If the wait would block an event loop: ``await
                task.accepted`` is for there.
            BaseException: What the task failed with, if it never was placed.
        """
        check_valid(timeout)
        if self._t.is_accepted():
            return
        # Before anything is registered: neither refusal leaves a callback
        if timeout == 0:
            raise TimeoutError(f"task {self._t.id} is not placed yet")
        if asyncio._get_running_loop() is not None:
            raise RuntimeError(
                "wait_accepted() may block the event loop; await task.accepted, "
                "or pass timeout=0"
            )
        accepted, forget = self._accepting()
        try:
            accepted.wait(timeout, stop=stop)
        finally:
            forget()

    @property
    def accepted(self) -> _Accepted:
        """Awaited, ``await task.accepted``: wait_accepted(), on any event loop."""
        return _Accepted(self)

    @contextlib.contextmanager
    def ended(self) -> Iterator[Promise[TaskDone]]:
        """A Promise of the task's end, settled with the TaskDone a done
        channel gets, the first one for a lost task; for a select of the end
        with other waits. One the task has not ended by the block's end fails
        with ClosedError then.

        Example:
            with task.ended() as end:
                index, got = select(ChanRecv(reply), ChanRecv(end))
        """
        end: Promise[TaskDone] = Promise()
        forget = self._on_end(end.settle)
        try:
            yield end
        finally:
            forget()
            # Kept if settled: a wait past the block raises, never hangs
            end.fail(ClosedError("the task's end is not told past its block"))

    def _accepting(self) -> tuple[Promise[None], Callable[[], None]]:
        """What settles as the task is placed, and fails if it ends before;
        with what unregisters it, for a wait that gives up."""
        accepted: Promise[None] = Promise()
        settle = functools.partial(_settle_accepted, accepted)
        return accepted, self._t.when_accepted(settle)

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Set the task's stop and, on the loop, cancel it; returns at once.

        One still running *timeout* seconds later is killed: a policy, seconds
        as Reduced, or None for the config's stop_timeout; math.inf never
        kills. The tasks of the scopes it owns are cancelled too, each with
        the time the policy gives it, also once it has ended. A task on a
        thread sees its stop and returns; one pending for a slot ends without
        its call. Returns the task: ``task.cancel().join()``.
        """
        self._rt._cancel_below(self._t, self._rt._new_cancel(timeout))
        return self

    def _cancel_as(self, cancel: Reach | TimeoutContext) -> None:
        """cancel(), for one under way already: it reaches the task as it
        reached the task's scope, or as its context, from another process."""
        self._rt._cancel_below(self._t, cancel)

    def kill(self) -> Self:
        """The hard stop: set the task's stop and end its call; returns at once.

        A process is sent SIGKILL, and an async function is interrupted where
        it awaits. One still running kill_timeout later is declared lost (see
        lost); a function on a thread, which nothing interrupts, at once. The
        tasks of the scopes it owns are killed too. Returns the task.
        """
        self._rt._kill_below(self._t)
        return self

    def alive(self) -> bool:
        """True while the task has not ended."""
        return not self._t.ended

    @property
    def lost(self) -> bool:
        """True for a task still running after its hard stop, by a kill or a
        cancel past its timeout: it has ended for the runtime, with a
        TaskLostError, and its call is left running."""
        return self._t.lost

    @property
    def state(self) -> TaskState:
        """Where the task is, from this handle: a stop set through another
        process's handle of it shows here only as its end."""
        t = self._t
        # Ended first: lost and the outcome are set before it (Ending.lose(),
        # Ending._end_after_hooks()). Lost is final once ended; a lost task's
        # outcome is not (Ending._send_late() clears it), so lost is read first
        if t.ended:
            if t.lost:
                return TaskState.LOST
            if t.stopped:
                return TaskState.STOPPED
            if not t.tells_outcome:
                return TaskState.ENDED
            if t.exception is not None:
                return TaskState.FAILED
            return TaskState.SUCCEEDED
        if t.lost:  # its end hooks still run
            return TaskState.LOST
        # Before the stop: _end() sets the stop, then settles the acceptance
        accepted = t.acceptance
        if t.stop.is_set():
            return TaskState.STOPPING
        if accepted is None:
            return TaskState.PENDING
        return TaskState.RUNNING

    @property
    def kind(self) -> TaskKind:
        """What the task runs as: on the loop, on a thread, or in a process."""
        return self._t.kind

    @property
    def process(self) -> TaskProcess | None:
        """The child of a task spawned as Target.ISOLATED; None for any other."""
        if self._t.kind is not TaskKind.PROCESS:
            return None
        return TaskProcess._of(self._t)

    def detach(self) -> None:
        """Give up waiting for the task: its failure is logged instead, unless
        it has a done channel: its end goes there, and nowhere once that
        channel is closed."""
        self._rt._detach(self._t)

    def _on_end(self, fn: Callable[[TaskDone], None]) -> Callable[[], None]:
        """Call *fn*, which must not block, with the task's end once it is
        marked ended, or at once if it has; returns its unregister. *fn* runs
        on the thread the task ends on, rt-io for a process task: the
        runtime's own, never a caller's function. A lost task has ended: *fn*
        gets its TaskLostError. An exception it raises is logged."""
        return self._rt._tell_end(self._t, fn)

    def _when_ended(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call *fn*, which must not block or raise, as the task ends, before its
        waits see the end, or at once if it has ended; returns its unregister."""
        return self._rt._when_ended(self._t, fn)

    def _when_returned(self, fn: Callable[[], None]) -> None:
        """Call *fn*, which must not block or raise, once the task's call has
        ended: as it ends, before its waits see the end, but for a lost task
        only when its function returns after all. At once if it has. The
        latest registered is called first."""
        self._rt._when_returned(self._t, fn)

    def _refuse(self, error: Exception) -> None:
        """For a gate: end the task with *error*, without its call; never raises."""
        self._rt._refuse(self._t, error)

    def _once_ended(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call *fn*, which must not block or raise, once the task is marked
        ended, as its waits are woken, or at once if it has ended; returns its
        unregister."""
        return self._rt._wake_when_ended(self._t, fn)

    def _failed(self) -> bool:
        """True if the task raised; answered from an end hook, before wait() can."""
        return self._t.exception is not None

    def __repr__(self) -> str:
        """``<Task 7 running>``, or ``<Task 7 db running>`` with its name."""
        who = self.id if self.name is None else f"{self.id} {self.name}"
        return f"<Task {who} {'running' if self.alive() else 'ended'}>"


def _spawned_as(task_type: type[Task], spawn: Callable[[], Task]) -> Task:
    """The task *spawn* spawns, as an object of *task_type*."""
    if task_type is Task:
        return spawn()
    # Made before the spawn: a class that cannot be made spawns nothing
    task = object.__new__(task_type)
    task._become(spawn())
    return task


@final
class TaskProcess:
    """A process task's child, as Task.process gives it. Not to be subclassed."""

    __slots__ = ("_t",)
    _t: _Task

    def __init__(self) -> None:
        """Refused with TypeError: a TaskProcess comes from Task.process."""
        raise TypeError("a TaskProcess comes from Task.process")

    @classmethod
    def _of(cls, t: _Task) -> TaskProcess:
        """The process of the process task *t*; for Task.process."""
        process = object.__new__(cls)
        process._t = t
        return process

    def detail(self) -> ProcessDetail:
        """The child as it is now, or as it ended: read anew on each call."""
        return self._t.process_detail()


class _Accepted:
    """``await task.accepted``: awaited until the task is placed."""

    __slots__ = ("_task",)

    def __init__(self, task: Task) -> None:
        self._task = task

    def __await__(self) -> Generator[Any, None, None]:
        return self._until_accepted().__await__()

    async def _until_accepted(self) -> None:
        """Return once the task is placed; raise as Task.wait_accepted()."""
        if self._task._t.is_accepted():
            return
        accepted, forget = self._task._accepting()
        try:
            await accepted
        finally:
            forget()


def _settle_accepted(accepted: Promise[None], error: BaseException | None) -> None:
    """Settle *accepted* for a task placed, or fail it with why it never was."""
    if error is None:
        accepted.settle(None)
    else:
        accepted.fail(error)


# Guards every task's acceptance: taken for a moment, never across a call
_ACCEPTING = threading.Lock()

# Guards the start of a call, which its runner or a kill claims once
# (_Task._start_call(), call_off()): taken for a moment, never across a call
_STARTING = threading.Lock()


def _no_call(*_: Any) -> None:
    """Where a task's function was, once its call is never to begin."""


def _label(task_id: int, name: str | None) -> str:
    """The name of a task's thread or asyncio task, carrying its id and name."""
    label = f"appinfra-rt-{task_id}"
    return label if name is None else f"{label}-{name}"


class _Task(Member, ABC):
    """One call of a function, run once, in a copy of the spawner's contextvars.
    Its stop is set when the call ends. Which errors end the call as a stop, not
    a failure, _raised() says. Where it is held, and what has cancelled it, is
    Member's."""

    # Slots, not an instance dict: a runtime holds one of these per task
    __slots__ = (
        "id",
        "name",
        "stop",
        "_lg",
        "_on_end",
        "_fn",
        "_args",
        "_context",
        "result",
        "exception",
        "exception_tb",
        "stopped",
        "refused_for",
        "ended_cancelled",
        "ended",
        "lost",
        "lost_at",
        "late_due",
        "returned",
        "detached",
        "wakes",
        "on_returned",
        "acceptance",
        "on_accepted",
        "done_chan",
        "done_by",
        "__weakref__",  # its context's _Running holds it weakly
    )

    # What a stop ends a call with, on this kind of task
    stop_signals: tuple[type[BaseException], ...] = (StoppedError,)

    # What this kind of task runs as; each kind sets its own
    kind: TaskKind

    # Whether this kind of task is placed where it runs as it is spawned; a
    # kind placed later says so, and accept() says when
    accepted_at_spawn: ClassVar[bool] = True

    # Whether its runner starts the call through _start_call(), so that a
    # kill before then calls it off (call_off())
    claims_start: ClassVar[bool] = False

    # Whether its end comes with what the call returned or raised; a kind
    # told only that it ended, whether it was stopped and whether a cancel
    # had reached it, says not
    tells_outcome: ClassVar[bool] = True

    # Whether it is placed where it runs: None while it is not, then True,
    # or the error it ended with before. Under _ACCEPTING
    acceptance: Literal[True] | BaseException | None
    # What is called once that is decided, with None or that error
    on_accepted: list[Callable[[BaseException | None], None]] | None

    # TaskDone.cancelled: settled as it is marked ended, or True before, as it
    # is lost, a cancel still to reach it ended its call, or the process it
    # runs in told so
    ended_cancelled: bool
    # What was cancelled, if a spawn refused for that ended its call
    refused_for: Cancelled | None

    # When it was lost, in monotonic seconds; set only then
    lost_at: float

    done_chan: Chan[TaskDone] | None  # spawn()'s done Chan

    # The function it calls: None once its call has begun, _no_call once it
    # never will
    _fn: Callable[..., Any] | None

    def __init__(
        self,
        lg: Logger,
        on_end: Callable[[_Task], None],
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
    ) -> None:
        """Initialize task; *on_end* is called once the call has ended."""
        self.id, self.name, self.stop, self._lg = task_id, name, stop, lg
        # Held until the call takes them: _start_call(), or _take_call()
        self._on_end, self._fn, self._args = on_end, fn, args
        # The context the call runs in, with the task current in it
        self._context = contextvars.copy_context()
        running = _Running(TaskContext(task_id, name, lg, stop), weakref.ref(self))
        self._context.run(_current.set, running)
        # The outcome
        self.result: Any = None
        self.exception: BaseException | None = None
        # The exception's own traceback: each wait raises it from there
        self.exception_tb: TracebackType | None = None
        self.stopped, self.ended_cancelled, self.refused_for = False, False, None
        # The runtime's
        self.ended = False  # the task has ended: its call has, or it is lost
        self.lost = self.late_due = False  # past its hard stop; see Ending._send_late()
        self.returned = False  # the call itself has ended, lost or not
        self.detached = False  # nobody waits: a failure is logged or sent
        # What is called as the task ends: its end hooks, before it is marked
        # ended, and the wakes of the awaits waiting for it, after; created
        # by the first, as most tasks have none
        self.wakes: list[Callable[[], None]] | None = None
        # What is called once the call itself has ended: a lost task keeps
        # its slot in what limits how many run, until then
        self.on_returned: list[Callable[[], None]] | None = None
        self.acceptance, self.on_accepted = self.accepted_at_spawn or None, None
        # Who sends the end instead: the loop (done_chan was full), or the main process
        self.done_by: Literal["loop", "main"] | None = None
        self.done_chan = None
        super().__init__()  # the tree's

    def _take_call(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        """The function and its arguments, no longer held here."""
        fn, args = self._fn, self._args
        assert fn is not None, "a task's function is called once"
        self._fn, self._args = None, ()
        return fn, args

    def _start_call(self) -> tuple[Callable[..., Any], tuple[Any, ...]] | None:
        """The runner starts the call: its function and arguments, taken from
        here. None if its stop came first: the call never begins, and the
        task has ended as stopped, here or by a kill."""
        # Nothing under the lock allocates, frees or calls Python code, where a
        # GC pass runs: a finalizer that starts or kills a task there
        # deadlocks every task start in the process. A stop set past this
        # read is one that came just after the start
        stopped = self.stop.is_set()
        with _STARTING:
            fn, args = self._fn, self._args
            begins = fn is not _no_call and not stopped
            if begins:
                self._fn, self._args = None, ()
            else:
                self._fn, self._args = _no_call, ()
        if begins:
            assert fn is not None, "a task's function is called once"
            return fn, args
        if fn is not _no_call:  # not a kill's: end it here
            self._called_off()
        return None

    def call_off(self) -> bool:
        """A kill, its stop set: end the task as stopped if its call has not
        begun, which then never does. False if it has begun, or this kind's
        runner does not claim its start."""
        if not self.claims_start:
            return False
        with _STARTING:
            fn, args = self._fn, self._args  # freed past the lock
            if fn is None:
                return False
            self._fn, self._args = _no_call, ()
        del args
        if fn is not _no_call:  # before its runner: the kill ends it
            self._called_off()
        return True

    def _never_called(self) -> bool:
        """Claim that the call never begins, for a caller that then ends the
        task: False if a kill or the runner ended it first."""
        with _STARTING:
            fn, args = self._fn, self._args  # freed past the lock
            if fn is _no_call:
                return False
            self._fn, self._args = _no_call, ()
        del fn, args
        return True

    def _called_off(self) -> None:
        """Its stop came before its call: end the task as stopped."""
        self.stopped = True
        self._end()

    def bind(self, binding: Binding, post: Post) -> None:
        """Make *binding*, its scope if it is in one, what this_task().spawn()
        spawns through, and *post* the call_soon of the runtime's rt-io;
        before the launch."""
        running = self._context.run(_running)
        assert running is not None, "set in __init__"
        object.__setattr__(running.context, "_binding", binding)
        object.__setattr__(running.context, "_post", post)
        object.__setattr__(running.context, "_task", weakref.ref(self))

    def known_as(self, task_id: int) -> None:
        """Make *task_id* the id this_task() gives in the task, not the one
        its runtime holds it by; before the launch."""
        running = self._context.run(_running)
        assert running is not None, "set in __init__"
        object.__setattr__(running.context, "id", task_id)

    def known_id(self) -> int:
        """Member.known_id(): what known_as() set."""
        running = self._context.get(_current)
        assert running is not None, "set in __init__"
        return running.context.id

    def binding(self) -> Binding | None:
        """What this_task().spawn() spawns through in the task: what bind() set;
        from any thread, the task's call running in its context or not."""
        # Read, not entered: a thread may be running in the context
        running = self._context.get(_current)
        assert running is not None, "set in __init__"
        return running.context._binding

    def post(self, fn: Callable[[], None]) -> None:
        """Have rt-io call *fn*, without waiting; after bind()."""
        running = self._context.get(_current)
        assert running is not None, "set in __init__"
        post = running.context._post
        assert post is not None, "set by bind()"
        post(fn)

    def stop_with_runtime(self) -> None:
        """The runtime the task is on stops every task: cancel this one."""
        self.cancel()

    @abstractmethod
    def launch(self) -> None:
        """Start the call; called once, by the runtime."""

    def discard(self) -> None:
        """In place of launch(), for a task never launched whose stop is set:
        end it as stopped, without its call; not under the runtime's lock.
        Here, launch(), which must end a task whose stop is set that way; a
        kind whose launch starts a thread overrides it."""
        self.launch()

    def end_unlaunched(self, error: Exception) -> None:
        """End the task, its call claimed by _never_called(), with *error*."""
        # A kind whose join() waits for more than this overrides it
        self._raised(error)
        self._end()

    @abstractmethod
    def cancel(self) -> None:
        """Set the task's stop and, on the loop, cancel it; returns at once."""

    @abstractmethod
    def hard_stop(self) -> None:
        """Task.kill(): set the task's stop and end its call; returns at once."""

    def lost_at_kill(self) -> bool:
        """Whether one still running after hard_stop() is lost at once: a
        thread, which nothing ends; else once its kill_timeout has passed."""
        return self.kind is TaskKind.THREAD

    def cancelled_so_far(self) -> bool:
        """Whether a cancel or kill has reached the task, here or where it
        runs. Not for one that has ended: ended_cancelled says so then."""
        return self.ended_cancelled or was_reached(self)

    @abstractmethod
    def join(self, timeout: float | None = None) -> bool:
        """Block up to *timeout* seconds for the call to end; False if it has not."""

    @abstractmethod
    def is_running(self) -> bool:
        """True while the call has not ended."""

    def process_detail(self) -> ProcessDetail:
        """The child of a process task, which overrides this; TypeError otherwise."""
        raise TypeError(f"task {self.id} runs as {self.kind.value}, not a process")

    def _raised(self, e: BaseException) -> None:
        """Record how the call ended on *e*: a stop if it is a stop signal and
        the task's stop is set, or about to be, or the refusal of a spawn for a
        cancel that is to reach the task; a failure otherwise."""
        try:
            cancelled = cancel_of(e)
            if cancelled is not None and is_to_reach(cancelled, self):
                self.stopped = self.ended_cancelled = True
                self.refused_for = cancelled
            elif isinstance(e, self.stop_signals) and (
                self.stop.is_set() or was_reached(self)
            ):
                self.stopped = True
            elif isinstance(e, StopIteration):
                _past_own_frames(e, self)
                error = RuntimeError(f"task {self.id} raised StopIteration")
                error.__cause__ = e
                self.exception = error
            else:
                self.exception = e
                self.exception_tb = _past_own_frames(e, self)
        except Exception:  # code of *e*'s class raised: the task ends all the same
            self.exception, self.exception_tb = e, _past_own_frames(e, self)

    def accept(self) -> None:
        """The task is placed where it runs; from any thread, and never waits."""
        self._decide(True)

    def never_accepted(self, error: BaseException) -> None:
        """The task has ended for the runtime with *error*: one not placed by
        then never is. Nothing for one placed, or ended, already."""
        self._decide(error)

    def is_accepted(self) -> bool:
        """True once the task is placed; raise why, if it ended before it was."""
        with _ACCEPTING:
            decided = self.acceptance
        if isinstance(decided, BaseException):
            raise decided
        return decided is True

    def when_accepted(
        self, fn: Callable[[BaseException | None], None]
    ) -> Callable[[], None]:
        """Call *fn* once the task is placed, with None, or has ended before,
        with why; at once if either has happened. *fn* must not wait; an
        exception it raises once registered is logged. Returns what
        unregisters it."""
        forget = functools.partial(self._forget_accepted, fn)
        with _ACCEPTING:
            decided = self.acceptance
            if decided is None:
                # In place: _decide() takes the list and leaves None, under
                # this lock, so none that is being called is appended to
                if self.on_accepted is None:
                    self.on_accepted = []
                self.on_accepted.append(fn)
                return forget
        fn(decided if isinstance(decided, BaseException) else None)
        return forget

    def _forget_accepted(self, fn: Callable[[BaseException | None], None]) -> None:
        """Unregister *fn* from the acceptance, if it is still registered."""
        with _ACCEPTING:
            if self.on_accepted is not None and fn in self.on_accepted:
                self.on_accepted.remove(fn)

    def _decide(self, how: Literal[True] | BaseException) -> None:
        """Settle the acceptance as *how*, once, and tell who waits for it."""
        with _ACCEPTING:
            if self.acceptance is not None:
                return
            self.acceptance, told = how, self.on_accepted
            self.on_accepted = None
        error = how if isinstance(how, BaseException) else None
        for fn in told or ():
            # One that raises keeps neither the next from being told nor the
            # task's end, which follows this, from being reported
            try:
                fn(error)
            except Exception as e:
                self._lg.warning(
                    "task acceptance hook failed",
                    extra={"task_id": self.id, "task_name": self.name, "exception": e},
                )

    def _why_unaccepted(self) -> BaseException:
        """Why the task, ended, was never placed: its error, or its stop."""
        if self.exception is not None:
            return self.exception
        return StoppedError(f"task {self.id} was stopped before it was placed")

    def _end(self) -> None:
        """Once the call has ended: set its stop, and report the end."""
        self.stop.set()
        if self.acceptance is None:
            self._decide(self._why_unaccepted())
        self._on_end(self)
