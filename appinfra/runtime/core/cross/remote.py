# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A spawn() with a SCHED or ISOLATED target in a process task's child: the
child asks the main runtime, which spawns the task (serve()), and a task of
the child's runtime is its handle there (RemoteTask).

Both travel as Task frames on the child's link, in order: the handle's stops
(TaskStop); the task's placement (TaskAccepted), and its end, loss and late
end (TaskEnd). Once the link has ended, the main runtime cancels a task the
child owned, and lets any other run on."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from ....log import Logger
from ...chan import Chan, ClosedError
from ...chan.codec import MAX_CALL
from ...chan.io import IO
from ...chan.link import describe
from ...chan.stop import StopSignal
from ...chan.waiter import on_io
from ..args import _makes_coroutine
from ..delivery import Delivery
from ..ends import _noop, in_process_of, not_sent, note_trace, trace_of
from ..sent import InScope
from ..task import ProcessDetail, Target, Task, TaskDone, TaskKind, _Task
from .controls import (
    Answer,
    Crossing,
    TaskAccepted,
    TaskEnd,
    TaskFrame,
    TaskStop,
    ask,
    child_endpoint,
    child_link_ended,
    child_receivers,
    tell,
    unknown,
)

# How a task's call ended, to its handle: result, error and whether its stop
# ended it. None in its place: the main runtime lost the task
Ended = tuple[Any, BaseException | None, bool]

# Told a handle ahead of any end: the main runtime has placed its task
ACCEPTED: Final = "accepted"

# What the main runtime tells a handle: ACCEPTED, an end, or None for a loss
Told = Ended | Literal["accepted"] | None

# The ask a child's request to spawn a task travels as (joined.py has the
# others). An ask is handled in order, before the link ends
SPAWN = "spawn"

# The stops a handle has sent, the last one never sent: it let its task go
_CANCEL, _KILL, _LET_GO = 1, 2, 3


def _not_told(error: BaseException) -> Ended:
    """The end that says why the task's own could not cross: *error*."""
    return None, not_sent(describe(error)), False


@dataclass(frozen=True, slots=True)
class Spawn:
    """A child's request that the main runtime spawn a task.

    *call* is the function and its arguments, as packed() made them; *key* is
    the id of the handle, which the task gets too. *owned*, the task is
    cancelled once the child is gone. *asker* is the id of the task
    that asks, in a Scheduler's worker, if in a Scope of the main process.
    *view* is the Scope made in the child that spawns it, if any: the main
    runtime holds it as that Scope makes its tasks. *done* is spawn()'s, if
    it is a Chan of another process than the child: the main runtime sends
    the TaskDone, a refusal's too, which the child's end then cannot keep
    from it."""

    key: int
    call: bytes
    name: str | None
    target: Target
    derive_lg: str | None
    owned: bool
    asker: int | None
    view: InScope | None
    done: Chan[TaskDone] | None


class Request(Protocol):
    """What a handle needs of the request it was made for: a Spawn, or a
    joined task's Join."""

    @property
    def key(self) -> int:
        """The task's id."""

    @property
    def name(self) -> str | None:
        """The task's name."""


@dataclass(frozen=True, slots=True)
class Packed:
    """In the child: a remote task's call, pickled; *owned*, it stops with
    this process. What _InChildRuntime spawns in place of the function.
    *asker*, *view*, *done*: as Spawn's. *handed* is what encoding it handed
    over: unsent() releases it."""

    call: bytes
    is_async: bool
    owned: bool
    asker: int | None
    view: InScope | None
    done: Chan[TaskDone] | None
    handed: tuple[int, ...]

    def unsent(self) -> None:
        """The call never reaches the main process: release its Chans here."""
        child_endpoint().unsent(self.handed)


def packed(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    owned: bool,
    asker: int | None,
    view: InScope | None,
    done: Chan[TaskDone] | None,
) -> Packed:
    """In the child: *fn* and *args*, encoded for the link: a Chan in them
    crosses to the main process. *owned*, *asker*, *view*, *done*: as
    Packed's.

    Raises:
        TypeError: If they do not pickle, or exceed a frame.
    """
    endpoint = child_endpoint()
    try:
        data, handed = endpoint.encode_handed((fn, args))
    except Exception as e:
        raise _not_pickled(fn, e) from e
    if len(data) > MAX_CALL:
        endpoint.unsent(handed)
        raise _not_pickled(fn, ValueError(f"{len(data)} bytes exceed a frame"))
    return Packed(data, _makes_coroutine(fn), owned, asker, view, done, handed)


def _not_pickled(fn: Callable[..., Any], error: Exception) -> TypeError:
    """What spawn() raises for a call of *fn* that pickling failed for with *error*."""
    return TypeError(
        "the function and arguments of a task spawned by the main runtime are "
        f"pickled: {fn!r} or its arguments cannot be: {error}"
    )


class RemoteTasks:
    """What a runtime's remote tasks share."""

    __slots__ = ("lg", "io", "on_end", "lose")

    def __init__(
        self,
        lg: Logger,
        io: IO,
        on_end: Callable[[_Task], None],
        lose: Callable[[_Task], None],
    ) -> None:
        """*on_end* and *lose* are the runtime's: a task's end, and the loss
        of one."""
        self.lg, self.io, self.on_end, self.lose = lg, io, on_end, lose

    def task(
        self,
        task_id: int,
        stop: StopSignal,
        name: str | None,
        call: Packed,
        target: Target,
        derive_lg: str | None,
    ) -> RemoteTask:
        """The handle of the task that makes *call*."""
        options = (name, target, derive_lg, call.owned, call.asker, call.view)
        request = Spawn(task_id, call.call, *options, call.done)
        if target is Target.ISOLATED:
            kind = TaskKind.PROCESS
        else:
            kind = TaskKind.LOOP if call.is_async else TaskKind.THREAD
        return RemoteTask(self, stop, request, kind, call)


class _Handle(_Task):
    """The handle of a task in another process: its cancel and kill go to
    that process (_send_stop()), and it ends as it is told (_told())."""

    __slots__ = ("_shared", "_done", "_sent", "kind")

    def __init__(
        self,
        shared: RemoteTasks,
        stop: StopSignal,
        request: Request,
        kind: TaskKind,
    ) -> None:
        """The handle of *request*'s task, which runs as *kind*; see _Task for
        *stop*."""
        super().__init__(
            shared.lg, shared.on_end, request.key, request.name, _noop, (), stop
        )
        self._shared = shared
        self.kind = kind
        self._done = threading.Event()  # set once the handle has ended
        self._sent = 0  # the hardest stop sent: _CANCEL, _KILL or _LET_GO

    def _send_stop(self, level: int) -> None:
        """Send the task's process a stop of *level*, _CANCEL or _KILL; never
        waits."""
        raise NotImplementedError

    def cancel(self) -> None:
        """Have the task's process cancel it, and set the stop."""
        if self._sent < _CANCEL:
            self._sent = _CANCEL
            self._send_stop(_CANCEL)
        self.stop.set()

    def hard_stop(self) -> None:
        """Have the task's process kill it, and set the stop."""
        try:
            self.cancel()
        finally:
            if self._sent < _KILL:
                self._sent = _KILL
                self._send_stop(_KILL)

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the handle to end; False if it has not."""
        return self._done.wait(timeout)

    def is_running(self) -> bool:
        """True until the handle has ended."""
        return not self._done.is_set()

    @on_io
    def _told(self, told: Told) -> None:
        """rt-io: the task's process lost it, its call still running, or its
        call ended; for one lost, the late end, which frees what it held.
        Ahead of those, that it was placed."""
        if told == ACCEPTED:
            self.accept()
            return
        if self._done.is_set():
            return
        if told is None:
            self._shared.lose(self)
            return
        self.result, error, self.stopped = told
        if error is not None and not self.stopped:
            self.exception, self.exception_tb = error, error.__traceback__
        self._complete()

    @on_io
    def _let_go(self) -> None:
        """rt-io: end the handle as stopped, whatever the task does."""
        if not self._done.is_set():
            self.stopped = True
            self._complete()

    @on_io
    def _complete(self) -> None:
        """rt-io: end the handle, once; ended even if reporting the end raises."""
        try:
            self._end()
        finally:
            self._done.set()


class RemoteTask(_Handle):
    """In a process task's child: the handle of a task the main runtime spawns.
    One not owned is let go as its process stops: it ends here as stopped, and
    the task runs on."""

    __slots__ = ("_request", "_call")

    # Placed once the main runtime says so
    accepted_at_spawn = False

    def __init__(
        self,
        shared: RemoteTasks,
        stop: StopSignal,
        request: Spawn,
        kind: TaskKind,
        call: Packed,
    ) -> None:
        """The handle of *request*, not yet sent, whose task makes *call*; the
        rest as _Handle's."""
        super().__init__(shared, stop, request, kind)
        self._request = request
        self._call: Packed | None = call  # until launch() takes it

    def _send_stop(self, level: int) -> None:
        """Send the main runtime a TaskStop; dropped once the link has ended."""
        with contextlib.suppress(ClosedError):
            tell(TaskStop(self.id, level))

    def launch(self) -> None:
        """Send the request, unless the stop is set. Under the runtime's lock,
        or outside it as discard(): nothing here ends the task."""
        self._take_call()
        io, request, call = self._shared.io, self._request, self._call
        assert call is not None, "a task is launched once"
        # Sent or not, the handle keeps none of the call, as _take_call()
        self._request, self._call = dataclasses.replace(request, call=b""), None
        # Before the ask: what the main runtime tells of the task reaches it
        if self.stop.is_set() or not child_receivers().add(self.id, self):
            call.unsent()
            io.call_soon(self._let_go)
            return
        endpoint = child_endpoint()
        data, handed = endpoint.encode_handed(request)
        # Before the ask: its end, on rt-io, may come before this returns
        self._hand_done(request.done is not None)
        try:
            ask(SPAWN, data, self._answered)
        except ClosedError:  # the link ended: what was handed for it may be
            # held again since its home dropped what it held
            self._hand_done(False)
            endpoint.unsent(handed)
            call.unsent()
            io.call_soon(self._let_go)

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the main runtime placed the task, or told how it ended or
        that it lost it. An end that does not decode here is told as a failure:
        how the task ended is not known here."""
        if isinstance(frame, TaskAccepted):
            self._told(ACCEPTED)
        elif isinstance(frame, TaskEnd):
            try:
                told: Told = child_endpoint().decode(frame.data)
            except Exception as e:
                told = _not_told(e)
            self._told(told)
        else:
            raise unknown(frame)

    def link_ended(self) -> None:
        """Nothing: the child's runtime stops, and lets the handle go."""

    def _complete(self) -> None:
        child_receivers().remove(self.id)
        super()._complete()

    def _hand_done(self, handed: bool) -> None:
        """The main runtime sends the end on the request's done if *handed*,
        this handle if not."""
        if self._request.done is not None:
            self.done_by = "main" if handed else None
            self.done_chan = None if handed else self._request.done

    def stop_with_runtime(self) -> None:
        """The child's runtime stops: cancel a task something here owns, and
        let any other go. Once the link has ended, no end can come for an
        owned one either: the main runtime cancels it, and it is let go."""
        if self._request.owned:
            self.cancel()
            if not child_link_ended():
                return
        self._sent = _LET_GO
        self.stop.set()
        self._shared.io.call_soon(self._let_go)

    def process_detail(self) -> ProcessDetail:
        """Of an ISOLATED task: its child is the main runtime's, with no pid here."""
        if self.kind is not TaskKind.PROCESS:
            return super().process_detail()
        return ProcessDetail(pid=None, exitcode=None, alive=self.is_running())

    @on_io
    def _answered(self, answer: Answer | None) -> None:
        """rt-io: the main runtime took the request, refused it with why, or
        the link ended first."""
        if answer is None:
            self._let_go()
        elif answer.error is not None and not self._done.is_set():
            self._hand_done(False)  # not served there: no end is sent there
            self.exception = RuntimeError(answer.error)
            self._complete()


class AskingProcess(Protocol):
    """The process task whose child asked: what serve() needs of it."""

    def decoded(self, data: bytes) -> Any:
        """What the child encoded as *data* for its link."""

    @property
    def crossing(self) -> Crossing:
        """The run of the child: its link."""


class SpawnFor(Protocol):
    """Spawns what the asking process task's child asks for, with the rest as
    _spawn_for()'s; *asker*, *view* as Spawn's."""

    def __call__(
        self,
        asker: int | None,
        view: InScope | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task: ...


@on_io
def serve(
    lg: Logger,
    io: IO,
    delivery: Delivery,
    spawn: SpawnFor,
    process: AskingProcess,
    data: bytes,
) -> None:
    """rt-io, in the main process: spawn what *process*'s child requested with
    *data* through *spawn*; stop it as the child's handle asks, and tell how
    it ended. A refusal is told too, and sent on the request's done through
    *delivery*: from here on, nothing raises."""
    request: Spawn = process.decoded(data)
    crossing = process.crossing
    name, done = request.name, request.done
    options = (name, done, request.target, request.derive_lg, request.key)
    try:
        fn, args = _call_of(lg, process, request)
        task = spawn(request.asker, request.view, fn, args, *options)
    except Exception as e:
        _tell(lg, crossing, request.key, (None, e, False))
        if done is not None:  # the child's handle handed it over
            delivery.send_on(done, TaskDone(request.key, name, None, e))
        return
    served = _Served(io, task, request.owned)
    if not crossing.receivers.add(task.id, served):  # the child is gone already
        served.link_ended()
    # Told first, at once unless the task waits for a worker of a Scheduler
    task._t.when_accepted(functools.partial(_accepted, crossing, task.id))
    # Before its end is told: the return of one lost is never missed
    task._when_returned(functools.partial(_returned, lg, task, crossing))
    task._on_end(functools.partial(_ended, lg, task, crossing))


class _Served:
    """In the main process: what the asking child's frames about a task it
    asked for reach. *owned*, the task is cancelled once the child is gone."""

    __slots__ = ("_io", "_task", "_owned")

    def __init__(self, io: IO, task: Task, owned: bool) -> None:
        self._io, self._task, self._owned = io, task, owned

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the child's handle asked a stop."""
        if not isinstance(frame, TaskStop):
            raise unknown(frame)
        _stop(self._task, frame.level)

    def link_ended(self) -> None:
        """The child is gone: cancel the task if it owned it, posted, so that
        what the cancel raises stops no other's."""
        if self._owned:
            self._io.call_soon(functools.partial(_stop, self._task, _CANCEL))


def _call_of(
    lg: Logger, process: AskingProcess, request: Spawn
) -> tuple[Callable[..., Any], tuple[Any, ...]]:
    """The function and arguments *request* carries, decoded now, as any value
    sent over the link: later, a Chan of this process in them may be released
    by the child, or the child be gone. One that does not decode is logged."""
    try:
        fn, args = process.decoded(request.call)
    except Exception as e:
        lg.warning(
            "task asked for by a process task cannot be decoded",
            extra={"task_id": request.key, "exception": e},
        )
        raise
    return fn, args


@on_io
def _stop(task: Task, level: int) -> None:
    """rt-io: stop *task* as its handle asked: a cancel, or a kill."""
    if level >= _KILL:
        task.kill()
    else:
        task.cancel()


def _tell(lg: Logger, crossing: Crossing, task_id: int, told: Told) -> None:
    """Send *told* to the handle of task *task_id*, never waiting; an end
    that does not pickle is logged, and told as a failure that says so.
    Dropped once the child is gone."""
    endpoint = crossing.endpoint
    try:
        data, _ = endpoint.encode_handed(told)
    except Exception as e:
        lg.warning(
            "task end cannot be sent to the process that asked for it",
            extra={"task_id": task_id, "exception": e},
        )
        data, _ = endpoint.encode_handed(_not_told(e))
    endpoint.send_control(TaskEnd(task_id, data, None))


def _accepted(crossing: Crossing, task_id: int, error: BaseException | None) -> None:
    """The task is placed, on any thread: tell its handle. One that ended
    before (*error*) is told its end, and nothing here."""
    if error is None:
        crossing.endpoint.send_control(TaskAccepted(task_id))


def _ended(lg: Logger, task: Task, crossing: Crossing, end: TaskDone) -> None:
    """The task ended, or is lost, on any thread: no stop reaches it any more,
    and its handle is told of a loss."""
    crossing.receivers.remove(task.id)
    if task.lost:
        _tell(lg, crossing, task.id, None)


def _returned(lg: Logger, task: Task, crossing: Crossing) -> None:
    """The task's call ended, on any thread, lost before or not: tell its
    handle how."""
    t = task._t
    if t.lost:  # set before this runs; its report, on another thread, may not
        # have been sent yet: the handle hears of the loss first
        _tell(lg, crossing, t.id, None)
    error = t.exception
    if error is not None:
        note_trace(lg, error, in_process_of(t.id), trace_of(error))
    _tell(lg, crossing, t.id, (t.result, error, t.stopped))
