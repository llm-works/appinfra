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
from typing import Any, Protocol

from ....log import Logger
from ...chan import Chan, ClosedError
from ...chan.codec import MAX_CALL
from ...chan.link import Handing
from ...chan.stop import StopSignal
from ...chan.waiter import on_io
from ..callables import _makes_coroutine
from ..delivery import Delivery
from ..kind import TaskKind
from ..sent import InScope
from ..task import ProcessDetail, Target, Task, TaskDone
from .controls import (
    Answer,
    Crossing,
    ask,
    child_endpoint,
    child_link_ended,
    child_receivers,
    tell,
)
from .frames import TaskAccepted, TaskEnd, TaskFrame, TaskStop, unknown
from .handle import ACCEPTED, LET_GO, Handle, Handles
from .runner import Runner

# The ask a child's request to spawn a task travels as (joined.py has JOIN).
# An ask is handled in order, before the link ends
SPAWN = "spawn"


@dataclass(frozen=True, slots=True)
class Spawn:
    """A child's request that the main runtime spawn a task.

    *call* is the function and its arguments, as packed() made them; *key* is
    the id of the handle, which the task gets too. *owned*, the task is
    cancelled once the child is gone. *asker* is the id of the task
    that asks, in a Scheduler's worker, if in a Scope of the main process.
    *view* is the Scope made in the child that it is in, if any: the main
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
    handed: Handing
    # Set once unsent() has released *handed*: the launch and the spawn that
    # fails with it may both call it
    _released: list[bool] = dataclasses.field(
        default_factory=lambda: [False], repr=False, compare=False
    )

    def unsent(self) -> None:
        """The call never reaches the main process: release its Chans here,
        once however often called."""
        if not self._released[0]:
            self._released[0] = True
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


def kind_for(target: Target, is_async: bool) -> TaskKind:
    """What a task with *target* runs as, its function async if *is_async*."""
    if target is Target.ISOLATED:
        return TaskKind.PROCESS
    return TaskKind.LOOP if is_async else TaskKind.THREAD


class ChildHandle(Handle):
    """In a process task's child: the handle of a task the main runtime has,
    whose frames come and go on the child's link."""

    __slots__ = ()

    # Placed once the main runtime says so
    accepted_at_spawn = False

    def _send_stop(self, frame: TaskStop) -> None:
        """Send the main runtime *frame*; dropped once the link has ended."""
        with contextlib.suppress(ClosedError):
            tell(frame)

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the main runtime placed the task, or told how it ended or
        that it lost it."""
        if isinstance(frame, TaskAccepted):
            self._told(ACCEPTED)
        elif isinstance(frame, TaskEnd):
            self._told_end(frame, child_endpoint())
        else:
            raise unknown(frame)

    def link_ended(self) -> None:
        """Nothing: the child's runtime stops, and lets the handle go."""

    def _complete(self) -> None:
        child_receivers().remove(self.id)
        super()._complete()

    def stop_with_runtime(self) -> None:
        """The child's runtime stops: cancel the task. Once the link has ended
        no end can come: the main runtime cancels it, and it is let go."""
        self.cancel()
        if child_link_ended():
            self._leave()

    def _leave(self) -> None:
        """Let the task go, sending it no stop any more."""
        self._sent = LET_GO
        self.stop.set()
        self._shared.io.call_soon(self._let_go)

    def process_detail(self) -> ProcessDetail:
        """Of an ISOLATED task: its child is the main runtime's, with no pid here."""
        if self.kind is not TaskKind.PROCESS:
            return super().process_detail()
        return ProcessDetail(pid=None, exitcode=None, alive=self.is_running())


class RemoteTask(ChildHandle):
    """In a process task's child: the handle of a task the main runtime spawns.
    One not owned is let go as its process stops: it ends here as stopped, and
    the task runs on."""

    __slots__ = ("_request", "_call", "_asked", "_answer")

    @classmethod
    def of(
        cls,
        shared: Handles,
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
        return cls(shared, stop, request, kind_for(target, call.is_async), call)

    def __init__(
        self,
        shared: Handles,
        stop: StopSignal,
        request: Spawn,
        kind: TaskKind,
        call: Packed,
    ) -> None:
        """The handle of *request*, not yet sent, whose task makes *call*; the
        rest as Handle's."""
        super().__init__(shared, stop, request.key, request.name, kind)
        self._request = request
        self._call: Packed | None = call  # until launch() takes it
        self._asked = False  # the request is sent: an answer comes
        self._answer = threading.Event()

    def launch(self) -> None:
        """Send the request, unless the stop is set. Under the runtime's lock,
        or outside it as discard(): nothing here ends the task."""
        self._take_call()
        request, call = self._request, self._call
        assert call is not None, "a task is launched once"
        # Sent or not, the handle keeps none of the call, as _take_call()
        self._request, self._call = dataclasses.replace(request, call=b""), None
        if self.stop.is_set():
            self._unsent(call, Handing())
            return
        # Before anything is kept for it: one past a frame raises, the call
        # released here, as a gate's launch raises to no spawn()
        try:
            data, handed = child_endpoint().encode_handed(request)
        except BaseException:
            call.unsent()
            raise
        # Before the ask: what the main runtime tells of the task reaches it
        if not child_receivers().add(self.id, self):
            self._unsent(call, handed)
            return
        # Before the ask: its end, on rt-io, may come before this returns
        self._hand_done(request.done is not None)
        self._ask(data, call, handed)

    def end_unlaunched(self, error: Exception) -> None:
        """_Task.end_unlaunched(): on rt-io, as every end of the handle; a call
        launch() did not take lets go of its Chans."""
        call, self._call = self._call, None
        if call is not None:
            self._request = dataclasses.replace(self._request, call=b"")
            call.unsent()
        self._shared.io.call_soon(functools.partial(self._failed, error))

    @on_io
    def _failed(self, error: Exception) -> None:
        """rt-io: end the handle with *error*, unless it has ended."""
        if not self._done.is_set():
            self.exception = error
            self._complete()

    def _ask(self, data: bytes, call: Packed, handed: Handing) -> None:
        """Ask the main runtime to spawn the task of *data*: the Chans *call*
        and the request hand over go with it, or are released."""
        self._asked = True  # before the ask: its answer may come first
        try:
            ask(SPAWN, data, self._answered, call.handed + handed)
        except ClosedError:  # the link ended: what was handed for it may be
            # held again since its home dropped what it held
            self._hand_done(False)
            self._unsent(call, handed)

    def _unsent(self, call: Packed, handed: Handing) -> None:
        """The request is never sent: release what it and *call* handed over,
        and let the handle go."""
        child_endpoint().unsent(handed)
        call.unsent()
        self._answer.set()
        self._shared.io.call_soon(self._let_go)

    def held(self) -> None:
        """Wait, off rt-io, until the main runtime has answered the request
        launch() sent, or the link has ended; at once if none was sent."""
        if self._asked and not self._shared.io.on_thread():
            self._answer.wait()

    def _hand_done(self, handed: bool) -> None:
        """The main runtime sends the end on the request's done if *handed*,
        this handle if not."""
        if self._request.done is not None:
            self.done_by = "main" if handed else None
            self.done_chan = None if handed else self._request.done

    def stop_with_runtime(self) -> None:
        """The child's runtime stops: cancel a task something here owns, and
        let any other go."""
        if self._request.owned:
            super().stop_with_runtime()
        else:
            self._leave()

    @on_io
    def _answered(self, answer: Answer | None) -> None:
        """rt-io: the main runtime took the request, refused it with why, or
        the link ended first."""
        try:
            if answer is None:
                self._let_go()
            elif answer.error is not None and not self._done.is_set():
                self._hand_done(False)  # not served there: no end is sent there
                self._failed(RuntimeError(answer.error))
        finally:
            self._answer.set()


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
    delivery: Delivery,
    spawn: SpawnFor,
    process: AskingProcess,
    data: bytes,
) -> None:
    """rt-io, in the main process: spawn what *process*'s child requested with
    *data* through *spawn*, and run it for the child's handle (Runner). A
    refusal is told too, and sent on the request's done through *delivery*:
    from here on, nothing raises."""
    request: Spawn = process.decoded(data)
    crossing = process.crossing
    runner = Runner(lg, request.key, crossing.side, outcome=True, owned=request.owned)
    name, done = request.name, request.done
    options = (name, done, request.target, request.derive_lg, request.key)
    try:
        fn, args = _call_of(lg, process, request)
        task = spawn(request.asker, request.view, fn, args, *options)
    except Exception as e:
        runner.refused(e)
        if done is not None:  # the child's handle handed it over
            delivery.send_on(done, TaskDone(request.key, name, None, e))
        return
    if not runner.register():  # the child is gone already
        runner.link_ended()
    follow_placed(runner, crossing, task)


def follow_placed(runner: Runner, crossing: Crossing, task: Task) -> None:
    """Have *runner* run *task* for the child's handle of it (ChildHandle),
    over *crossing*, told of its placement too."""
    # Told first, at once unless the task waits for a worker of a Scheduler
    task._t.when_accepted(functools.partial(_accepted, crossing, task.id))
    runner.follow(task)


def _accepted(crossing: Crossing, task_id: int, error: BaseException | None) -> None:
    """The task is placed, on any thread: tell its handle. One that ended
    before (*error*) is told its end, and nothing here."""
    if error is None:
        crossing.send(TaskAccepted(task_id))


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
