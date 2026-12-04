# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task: the Task handle its caller holds, and the runtime's side of it, the
one call of a function it runs and keeps the outcome of. The kinds of task,
by where the call runs, are in thread.py, loop.py and process.py."""

from __future__ import annotations

import contextlib
import contextvars
import enum
import functools
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine, Generator
from dataclasses import dataclass, field
from types import CodeType, FunctionType, TracebackType
from typing import Any, Protocol, cast, final

from ...log import Logger
from ..chan import Chan
from ..current import _current
from ..errors import StoppedError
from ..stop import StopToken


class Spawner(Protocol):
    """What can spawn tasks, and nothing else: a Runtime, or this_task(),
    whose tasks derive from the calling task's token. Code that only spawns
    takes a Spawner, and gets no way to stop or restart the runtime under
    the tasks it runs on."""

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task; as Runtime.spawn()."""
        ...


class _TokenSpawner(Spawner, Protocol):
    """A Runtime as a task's context holds it: its spawn() also takes the
    token the new task derives from."""

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        token: StopToken | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task, derived from *token*."""
        ...


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Who the task the code runs in is, as this_task() returns it; a
    Spawner too, for the tasks it starts.

    Attributes:
        id: The id the runtime assigned it.
        name: spawn()'s name, None without one.
        lg: Its logger: the runtime's own, shared by every task, or one
            derived from it for this task when spawn() was given derive_lg.
            In a process task's child, a logger of the same name whose
            records the parent's handlers emit.
        token: Its token: stopped when the task is cancelled or the runtime
            stops.
    """

    id: int
    name: str | None
    lg: Logger
    token: StopToken
    # The runtime it spawns on: not one of the fields, set once by
    # _Task.bind() before the launch, in a process task's child too; None
    # in a context made by hand
    _spawner: _TokenSpawner | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task on the runtime this one runs on, as
        Runtime.spawn() does. Its token derives from this task's, whichever
        thread makes the call: when this task ends or is cancelled, the
        spawned task is told to stop. This task does not wait for it to end.

        In a process task's child, the task spawns on a runtime of the
        child's own, made on the first spawn: its tasks run in the child,
        take their ids from the root runtime, and are stopped and waited for
        as the call ends; it starts no process of its own.

        Raises:
            RuntimeError: In a context made by hand, with no runtime; and as
                Runtime.spawn() raises.
        """
        if self._spawner is None:
            raise RuntimeError("no runtime to spawn on: the context was made by hand")
        return self._spawner.spawn(
            fn,
            *args,
            name=name,
            token=self.token,
            done=done,
            process=process,
            derive_lg=derive_lg,
        )


@dataclass(frozen=True, slots=True)
class _Running:
    """The task the code runs in, as its context holds it: who it is, and the
    task itself only weakly. The context is the task's own (_Task._context):
    holding the task, it would make a cycle with it, and what the task keeps,
    its error and the frames on that, would wait for the cyclic GC."""

    context: TaskContext
    task: weakref.ReferenceType[_Task]


def _running() -> _Running | None:
    """The task the caller runs in, as _Task.__init__ set it in its context;
    None outside a task. current.py types the variable by what chan reads."""
    return cast("_Running | None", _current.get(None))


def this_task() -> TaskContext:
    """The task the caller runs in: its id, name, logger and token. Each task
    runs in a context of its own (contextvars), so the answer is the
    caller's task wherever below its function the call is made: on a thread,
    on the loop, or in a process task's child.

    Raises:
        RuntimeError: If called outside a task.
    """
    running = _running()
    if running is None:
        raise RuntimeError("this_task() called outside a task")
    return running.context


def _in_task(t: _Task) -> bool:
    """True if the caller runs in *t*: on its thread, or in work handed its
    context."""
    running = _running()
    return running is not None and running.task() is t


def _past_own_frames(e: BaseException, task: _Task) -> TracebackType | None:
    """*e*'s traceback from its first frame that is not one of *task*'s own
    methods, set on *e* as well; the frames left out are cleared, but for
    the one still running. Those frames hold the task (``self``) and the
    call's arguments: kept with the task's error, directly or through the
    call's frame linking back to them (f_back), they would make a cycle that
    holds the arguments until the cyclic GC runs."""
    own = _own_codes(type(task))
    tb = e.__traceback__
    while tb is not None and tb.tb_frame.f_code in own:
        with contextlib.suppress(RuntimeError):  # still running: _run()
            tb.tb_frame.clear()
        tb = tb.tb_next
    e.__traceback__ = tb
    return tb


@functools.cache
def _own_codes(cls: type[_Task]) -> frozenset[CodeType]:
    """The code of the methods a task of class *cls* runs its call through.
    Told apart by code, not by the frame's ``self``: reading the locals of a
    running frame (f_locals) keeps a copy of them in it, before 3.13."""
    return frozenset(
        f.__code__
        for k in cls.__mro__
        if issubclass(k, _Task)
        for f in vars(k).values()
        if isinstance(f, FunctionType)
    )


@dataclass(frozen=True)
class TaskDone:
    """How a task ended, as spawn() sends it on *done*, once per task: what
    its call returned, or *error*, the way wait() would raise it: what the
    call raised, or StoppedError when its stop ended it without a result.
    *name* is spawn()'s, if one was given."""

    task_id: int
    name: str | None
    result: Any
    error: BaseException | None


class TaskKind(enum.Enum):
    """What a task runs as, fixed when it is spawned: a coroutine on the
    runtime's loop, a call on a thread of its own, or a call in a child
    process (spawn(process=True))."""

    LOOP = "loop"
    THREAD = "thread"
    PROCESS = "process"


@dataclass(frozen=True, slots=True)
class ProcessDetail:
    """A process task's child as last seen: its pid (None until it has
    started), its exit code (None while it runs; negative, the signal's
    number, for one a signal ended) and whether it is alive."""

    pid: int | None
    exitcode: int | None
    alive: bool


class _TaskOps(Protocol):
    """What a Task needs of the runtime that runs it: its waits, detach and
    stop, which take the runtime's lock and table of tasks. A protocol, so
    this module need not import the runtime, which imports it."""

    def _wait(self, t: _Task, timeout: float | None) -> Any: ...

    def _await(self, t: _Task) -> Coroutine[Any, Any, Any]: ...

    def _join(self, t: _Task, timeout: float | None) -> bool: ...

    def _ajoin(self, t: _Task, timeout: float | None) -> Coroutine[Any, Any, bool]: ...

    def _when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]: ...

    def _detach(self, t: _Task) -> None: ...

    def _stop(self, t: _Task, timeout: float) -> None: ...


@final
class Task:
    """A task, as spawn() returns it: what its caller waits on and cancels it
    with. The task itself is the runtime's, which may run it anywhere; this
    handle is all of it the caller sees. Waited for with ``wait()`` in
    blocking code and ``await task`` in a coroutine, as often as wanted; it
    keeps the outcome as long as it is held. Not to be subclassed."""

    __slots__ = ("_rt", "_t")
    _rt: _TaskOps
    _t: _Task

    def __init__(self) -> None:
        """Refused: a Task comes from Runtime.spawn(), as re.Match from a
        pattern.

        Raises:
            TypeError: Always.
        """
        raise TypeError("a Task comes from Runtime.spawn()")

    @classmethod
    def _of(cls, rt: _TaskOps, t: _Task) -> Task:
        """The handle to *t*, run by *rt*; for Runtime.spawn()."""
        task = object.__new__(cls)
        task._rt = rt
        task._t = t
        return task

    @property
    def id(self) -> int:
        """The id the runtime assigned, never reused; a TaskDone carries it."""
        return self._t.id

    @property
    def name(self) -> str | None:
        """spawn()'s name, if one was given; a TaskDone carries it."""
        return self._t.name

    def wait(self, timeout: float | None = None) -> Any:
        """Wait up to *timeout* seconds for the task to end. A *timeout* of 0
        waits for nothing, and is allowed on the runtime's loop.

        Returns:
            What the task's function returned.

        Raises:
            RuntimeError: If the task is detached, or the wait would block the
                runtime's loop or the task's own thread.
            TimeoutError: If the task is still running after *timeout*.
            StoppedError: If the task was stopped before it returned: its call
                was skipped, cancelled, or ended by a wait the stop ended. A
                function that sees the stop and returns gives its result.
            BaseException: Whatever the task's function raised.
        """
        return self._rt._wait(self._t, timeout)

    def __await__(self) -> Generator[Any, None, Any]:
        """``await task``: wait(), on any event loop, which runs meanwhile.
        Bounded with ``asyncio.wait_for(task, timeout)``; cancelled, it
        leaves nothing behind. Raises as wait(), except RuntimeError for
        blocking: the loop runs on."""
        return self._rt._await(self._t).__await__()

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the task to end, whatever its
        outcome: that is wait()'s to give. A detached task is joined as any.
        A *timeout* of 0 answers at once, and is allowed on the runtime's
        loop.

        Returns:
            True once the task has ended, False if it is still running after
            *timeout*.

        Raises:
            RuntimeError: If the wait would block the runtime's loop or the
                task's own thread.
        """
        return self._rt._join(self._t, timeout)

    async def ajoin(self, timeout: float | None = None) -> bool:
        """join(), on any event loop, which runs meanwhile. With a *timeout*
        of 0 it answers at once. Cancelled, it leaves nothing behind.

        Raises:
            RuntimeError: If the task awaits its own end.
        """
        return await self._rt._ajoin(self._t, timeout)

    def cancel(self) -> Task:
        """Stop the task's token and, on the loop, cancel it; returns at once.
        A task on a thread sees its token and returns.

        Returns:
            The task, to wait for what was cancelled: ``task.cancel().join(5)``.
        """
        self._t.cancel()
        return self

    def kill(self) -> Task:
        """The hard stop, for a function that did not comply with its stop:
        stop the task's token and end its call; returns at once. A process is
        sent SIGKILL. An async function is interrupted where it awaits, also
        one that is @uninterrupted or handling a cancel. A function on a
        thread has TaskKilled raised in it: at once in Python code, and when
        the call returns if it is inside a blocking one. A function that
        intercepts this as well keeps running. Nothing on an ended task.

        Returns:
            The task, to wait for its end: ``task.kill().join(5)``.
        """
        self._t.hard_stop()
        return self

    def stop(self, timeout: float) -> None:
        """cancel(), and for a process task, an end within *timeout* seconds:
        a child still running then gets SIGTERM, and SIGKILL a grace later.
        A task on the loop or a thread cannot be forced: its token is all a
        stop has. Returns at once.

        Raises:
            ValueError: If *timeout* is negative.
        """
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        self._rt._stop(self._t, timeout)

    def alive(self) -> bool:
        """True while the task has not ended."""
        return not self._t.ended

    @property
    def kind(self) -> TaskKind:
        """What the task runs as: on the loop, on a thread, or in a process."""
        return self._t.kind

    @property
    def process(self) -> TaskProcess | None:
        """The child process of a task spawned with process=True: its detail,
        and the signals that end it; None for a task on the loop or a thread."""
        if self._t.kind is not TaskKind.PROCESS:
            return None
        return TaskProcess._of(self._t)

    def detach(self) -> None:
        """Give up waiting for the task: its failure is logged, as nobody
        else sees it; now, if it has ended already."""
        self._rt._detach(self._t)

    def _when_ended(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call *fn* once the task has ended; at once, on the caller's
        thread, if it has ended already. For the runtime's own, which acts
        on an end where it happens (an await's wake): user code waits with
        join(), or takes the end from a done Chan.

        *fn* runs on the thread the task ends on: its own, the loop's, or
        the runtime's I/O thread for a process task; before join(), wait()
        and alive() report the end, and before it is sent on a done Chan. It
        must be short, and neither block nor raise: an
        error it raises as the task ends is logged, and the functions
        registered after it and that send still follow.

        Returns:
            A function that unregisters *fn*. It does nothing once *fn* was
            called, and calling it twice is harmless.
        """
        return self._rt._when_ended(self._t, fn)

    def __repr__(self) -> str:
        """``<Task 7 running>``, or ``<Task 7 db running>`` with its name."""
        who = self.id if self.name is None else f"{self.id} {self.name}"
        return f"<Task {who} {'running' if self.alive() else 'ended'}>"


class TaskStopError(Exception):
    """Tasks still running after their hard stop, as Runtime.flush() found
    them: *tasks* holds them, and the message names each by id and name."""

    def __init__(self, tasks: tuple[Task, ...]) -> None:
        super().__init__(tasks)
        self.tasks = tasks

    def __str__(self) -> str:
        """``2 tasks did not stop: 7 db, 9``."""
        names = ", ".join(
            str(t.id) if t.name is None else f"{t.id} {t.name}" for t in self.tasks
        )
        noun = "task" if len(self.tasks) == 1 else "tasks"
        return f"{len(self.tasks)} {noun} did not stop: {names}"


@final
class TaskProcess:
    """A process task's child, as Task.process gives it: what it is, and the
    signals that end it. A signal sent before the child has started reaches
    it once it has. Not to be subclassed."""

    __slots__ = ("_t",)
    _t: _Task

    def __init__(self) -> None:
        """Refused: a TaskProcess comes from Task.process.

        Raises:
            TypeError: Always.
        """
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

    @property
    def grace(self) -> float:
        """Seconds past a stop's timeout that forcing the child can take:
        SIGTERM, SIGKILL a grace later, and a grace more for the reap. A stop
        with *timeout* has run its course *timeout* + grace seconds on."""
        return self._t.grace()

    def terminate(self) -> None:
        """Send the child SIGTERM, now or once it has started; returns at once."""
        self._t.terminate()

    def kill(self) -> None:
        """Send the child SIGKILL, now or once it has started; returns at once."""
        self._t.kill()


def _label(task_id: int, name: str | None) -> str:
    """The name of a task's thread or asyncio task: prefixed, so a thread dump
    shows whose it is, and carrying the id the runtime's log records carry."""
    label = f"appinfra-rt-{task_id}"
    return label if name is None else f"{label}-{name}"


class _Task(ABC):
    """One call of a function, run once.

    Its token derives from the token of the task that spawned it, or from the
    runtime's; it stops when the call ends, and leaves its parent's tree then.
    A failure ends this task only. A task is not restarted.

    A task ended by its stop has no result. Its call was skipped, or ended
    with the stop's own signal (*stop_signals*) while its token was stopped;
    the same signal raised while the token runs is a failure. A function that
    sees the stop and returns ends with its result.

    It runs in a copy of the spawner's contextvars, taken as it is made, as
    asyncio's create_task() and to_thread() do: it sees the spawner's values,
    and what it sets stays its own.

    The runtime uses what has no underscore. It sets *ended*, *detached*,
    *wakes* and *done_chan* under its lock; the task sets the outcome before
    it reports its end.
    """

    # Slots, not an instance dict: a runtime holds one of these per task
    __slots__ = (
        "id",
        "name",
        "token",
        "_on_end",
        "_fn",
        "_args",
        "_context",
        "result",
        "exception",
        "exception_tb",
        "stopped",
        "ended",
        "detached",
        "wakes",
        "done_chan",
        "__weakref__",  # its context's _Running holds it weakly
    )

    # What a stop ends a call with, on this kind of task
    stop_signals: tuple[type[BaseException], ...] = (StoppedError,)

    # Whether terminate() and kill() can end a call this kind of task runs: a
    # thread and the loop cannot be killed, a process can
    killable = False

    # What this kind of task runs as; each kind sets its own
    kind: TaskKind

    def __init__(
        self,
        lg: Logger,
        on_end: Callable[[_Task], None],
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        token: StopToken,
    ) -> None:
        """Initialize task, on the spawner's thread.

        Args:
            lg: The task's logger, as this_task() returns it in the call.
            on_end: The runtime's report of the end, once the call has ended.
            task_id: The id the runtime assigned.
            name: spawn()'s name, if one was given.
            fn: The function to call.
            args: Its arguments.
            token: The task's token, derived from its parent's.
        """
        self.id = task_id
        self.name = name
        self.token = token
        self._on_end = on_end
        # Until the call takes them (_take_call())
        self._fn: Callable[..., Any] | None = fn
        self._args = args
        # The context the call runs in, with the task current in it
        self._context = contextvars.copy_context()
        context = TaskContext(task_id, name, lg, token)
        self._context.run(_current.set, _Running(context, weakref.ref(self)))
        # The outcome
        self.result: Any = None
        self.exception: BaseException | None = None
        # The exception's own traceback: each wait raises it from there
        self.exception_tb: TracebackType | None = None
        self.stopped = False
        # The runtime's
        self.ended = False  # the call has ended
        self.detached = False  # nobody waits: a failure is logged or sent
        # What is called as the task ends: its end hooks, before it is marked
        # ended, and the wakes of the awaits waiting for it, after; created
        # by the first, as most tasks have none
        self.wakes: list[Callable[[], None]] | None = None
        # spawn()'s done Chan
        self.done_chan: Chan[TaskDone] | None = None

    def _take_call(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        """The function and its arguments, no longer held here: the call's
        frame holds them while it runs, and a parked task keeps no copy."""
        fn, args = self._fn, self._args
        assert fn is not None, "a task's function is called once"
        self._fn, self._args = None, ()
        return fn, args

    def bind(self, runtime: _TokenSpawner) -> None:
        """Make *runtime* the one this_task().spawn() spawns on in the call;
        by the runtime that made the task, before its launch. Set in place,
        frozen as the context is: nothing has seen it yet, and _spawner is
        not one of its fields."""
        running = self._context.run(_running)
        assert running is not None, "set in __init__"
        object.__setattr__(running.context, "_spawner", runtime)

    @abstractmethod
    def launch(self) -> None:
        """Start the call; called once, by the runtime."""

    @abstractmethod
    def cancel(self) -> None:
        """Stop the task's token and, on the loop, cancel it; returns at once."""

    @abstractmethod
    def hard_stop(self) -> None:
        """Task.kill(): stop the task's token and end its call, as this kind
        of task can; returns at once."""

    @abstractmethod
    def join(self, timeout: float | None = None) -> bool:
        """Block up to *timeout* seconds for the call to end.

        Returns:
            False if it is still running after *timeout*.
        """

    @abstractmethod
    def is_running(self) -> bool:
        """True while the call has not ended."""

    def terminate(self) -> None:
        """Ask a call that outlived the runtime's stop to end now, if this kind
        of task is killable; returns at once."""

    def kill(self) -> None:
        """End a call that outlived terminate(), if this kind of task is
        killable; returns at once."""

    def process_detail(self) -> ProcessDetail:
        """The child of a process task, which overrides this; reached through
        Task.process, which only a process task has.

        Raises:
            TypeError: For a task of another kind.
        """
        raise TypeError(f"task {self.id} runs as {self.kind.value}, not a process")

    def grace(self) -> float:
        """The forcing grace of a process task, which overrides this.

        Raises:
            TypeError: For a task of another kind.
        """
        raise TypeError(f"task {self.id} runs as {self.kind.value}, not a process")

    def _raised(self, e: BaseException) -> None:
        """Record how the call ended on *e*: a stop if it is the stop's own
        signal and the token is stopped, a failure otherwise. StopIteration
        becomes a RuntimeError caused by it, as a coroutine's does (PEP 479):
        wait() and await raise the same, from either kind of task. The
        traceback kept leaves out the task's own frames (_past_own_frames())."""
        if isinstance(e, self.stop_signals) and self.token.is_set():
            self.stopped = True
        elif isinstance(e, StopIteration):
            _past_own_frames(e, self)
            error = RuntimeError(f"task {self.id} raised StopIteration")
            error.__cause__ = e
            self.exception = error
        else:
            self.exception = e
            self.exception_tb = _past_own_frames(e, self)

    def _end(self) -> None:
        """Once the call has ended: stop the token, so work derived from it is
        told to stop, leave the parent's tree, and report the end."""
        self.token.stop()
        self.token.detach()
        self._on_end(self)
