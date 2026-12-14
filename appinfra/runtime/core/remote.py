# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A spawn() with a SCHED or ISOLATED target in a process task's child: the
child asks the main runtime, which spawns the task (serve()), and a task of
the child's runtime is its handle there (_RemoteTask).

The request carries two Chans made in the child: the handle sends its cancel
and its kill on one, and the main runtime sends on the other that it lost the
task, and how its call ended."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from ...log import Logger
from ..chan import Chan, ClosedError
from ..chan.chan import _UnsendableError
from ..chan.codec import MAX_CALL
from ..chan.io import IO
from ..chan.link import describe
from ..chan.stop import StopSignal
from ..chan.waiter import Outcome, Waiter, on_io
from .args import _makes_coroutine
from .crossing import Answer, ask, child_endpoint, child_link_ended
from .delivery import Delivery
from .ends import _late, _noop, _snapshot
from .sent import InScope
from .task import (
    Post,
    ProcessDetail,
    Target,
    Task,
    TaskDone,
    TaskKind,
    _Task,
)

# How a task's call ended, to its handle: result, error and whether its stop
# ended it. None in its place: the main runtime lost the task
Ended = tuple[Any, BaseException | None, bool]

# Told a handle ahead of any end: the main runtime has placed its task
ACCEPTED: Final = "accepted"

# What the main runtime tells a handle: ACCEPTED, an end, or None for a loss
Told = Ended | Literal["accepted"] | None

# The asks a child's requests travel as: to spawn a task, to hold one it
# spawns itself in a Scope of the main process (Joined), to let that one go
# once its spawn raised, and to tell how it ended. An ask is handled in
# order, before the link ends: unlike a value on a Chan of the child, which
# is lost if the child ends before the main process reads it
SPAWN = "spawn"
JOIN = "join"
UNJOIN = "unjoin"
JOIN_END = "join_end"

# The stops a handle has sent, the last one never sent: it let its task go
_CANCEL, _KILL, _LET_GO = 1, 2, 3


class _Ends(Chan["Told"]):
    """What the main runtime tells a handle. An end lost on its way here, as
    an error that does not unpickle, is told as a failure."""

    __slots__ = ()

    def _undeliverable(self, error: BaseException) -> None:
        """Tell the handle its task failed: how it ended is not known here."""
        with contextlib.suppress(ClosedError, TimeoutError):
            self.send(_not_told(error), timeout=0)


def _not_told(error: BaseException) -> Ended:
    """The end that says why the task's own could not cross: *error*."""
    why = f"how the task ended could not be sent: {describe(error)}"
    return None, RuntimeError(why), False


@dataclass(frozen=True, slots=True)
class Spawn:
    """A child's request that the main runtime spawn a task.

    *call* is the function and its arguments, as packed() made them; *key* is
    the id of the handle, which the task gets too. The task is cancelled or
    killed as the handle sends _CANCEL or _KILL on *stops*; *owned*, it is
    also cancelled once the child is gone. On *ends* the main runtime sends
    ACCEPTED once it has placed the task, then how its call ended, whenever
    that is, and None before if it lost it. *asker* is the id of the task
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
    stops: Chan[int]
    ends: Chan[Told]


@dataclass(frozen=True, slots=True)
class Join:
    """A child's request that the main runtime hold task *key*, one that runs
    in the child as *kind*, in the Scope of task *asker*. The task is stopped
    as *stops* says. Its end is told on *ends*; with a *done*, by a JOIN_END
    ask, with its outcome (a loss on *ends* too). An UNJOIN ask ends it
    unspawned. *view*, *done*: as a Spawn's."""

    key: int
    name: str | None
    kind: TaskKind
    asker: int
    view: InScope | None
    done: Chan[TaskDone] | None
    stops: Chan[int]
    ends: Chan[Told]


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


class _Fed(Waiter):
    """A receiver that stays on *chan*: rt-io calls *react* with each value,
    and *at_end* once no more comes. Settled under the lock of the Chan, or
    of the link to its home."""

    __slots__ = ("_post", "_react", "_at_end", "_chan")

    stays = True

    def __init__(
        self,
        post: Post,
        react: Callable[[Any], None],
        at_end: Callable[[], None],
        chan: Chan[Any],
    ) -> None:
        super().__init__()
        self._post, self._react, self._at_end = post, react, at_end
        # Held while fed: a proxy no longer held here is released at its home
        self._chan = chan

    def settle(self, outcome: Outcome) -> None:
        """Post a value and stay pending, for the next one; or end."""
        if outcome is Outcome.DONE:
            self._post(functools.partial(self._react, self.value))
            return
        self.outcome = outcome
        if outcome is not Outcome.GONE:  # closed, or its link ended
            self._post(self._at_end)

    def wake(self) -> None:
        """Nothing waits on it."""


class RemoteTasks:
    """What a runtime's remote tasks share."""

    __slots__ = ("lg", "io", "on_end", "lose", "joined")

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
        # The joined tasks' handles, by id, until each ends: a lost one too,
        # which its late end, asked for, still reaches. On rt-io
        self.joined: dict[int, _JoinedTask] = {}

    def task(
        self,
        task_id: int,
        stop: StopSignal,
        name: str | None,
        call: Packed,
        target: Target,
        derive_lg: str | None,
    ) -> _RemoteTask:
        """The handle of the task that makes *call*."""
        stops: Chan[int] = Chan(None)  # unbounded: a stop never waits
        options = (name, target, derive_lg, call.owned, call.asker, call.view)
        request = Spawn(task_id, call.call, *options, call.done, stops, _Ends(None))
        if target is Target.ISOLATED:
            kind = TaskKind.PROCESS
        else:
            kind = TaskKind.LOOP if call.is_async else TaskKind.THREAD
        return _RemoteTask(self, stop, request, kind, call)


class _Handle(_Task):
    """The handle of a task in another process: its cancel and kill go out on
    the *stops* of the *request* it was made for, and it ends as it is told
    (_told()): by the request's *ends*, or by the asks a joined task's child
    sends."""

    __slots__ = ("_shared", "_stops", "_ends", "_done", "_sent", "kind")

    def __init__(
        self,
        shared: RemoteTasks,
        stop: StopSignal,
        request: Spawn | Join,
        kind: TaskKind,
    ) -> None:
        """The handle of *request*'s task, which runs as *kind*; see _Task for
        *stop*."""
        super().__init__(
            shared.lg, shared.on_end, request.key, request.name, _noop, (), stop
        )
        self._shared = shared
        self._stops, self._ends = request.stops, request.ends
        self.kind = kind
        self._done = threading.Event()  # set once the handle has ended
        self._sent = 0  # the hardest stop sent: _CANCEL, _KILL or _LET_GO

    def cancel(self) -> None:
        """Have the task's process cancel it, and set the stop."""
        if self._sent < _CANCEL:
            self._sent = _CANCEL
            self._stops._offer(_CANCEL)
        self.stop.set()

    def hard_stop(self) -> None:
        """Have the task's process kill it, and set the stop."""
        try:
            self.cancel()
        finally:
            if self._sent < _KILL:
                self._sent = _KILL
                self._stops._offer(_KILL)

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


class _RemoteTask(_Handle):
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

    def launch(self) -> None:
        """Send the request, unless the stop is set. Under the runtime's lock,
        or outside it as discard(): nothing here ends the task."""
        self._take_call()
        io, request, call = self._shared.io, self._request, self._call
        assert call is not None, "a task is launched once"
        # Sent or not, the handle keeps none of the call, as _take_call()
        self._request, self._call = dataclasses.replace(request, call=b""), None
        if self.stop.is_set():
            call.unsent()
            io.call_soon(self._let_go)
            return
        request.ends._feed(_Fed(io.call_soon, self._told, _noop, request.ends))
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


class _JoinedTask(_Handle):
    """In the main process: the handle of a task a child spawned itself, in a
    Scope here (Joined). It ends as that task does, or with the child; its
    outcome is told only on a done it was given, never by the handle."""

    __slots__ = ("_unfeed",)

    # Whatever it holds: told (None, None, stopped), or with a done the
    # outcome, kept only to be sent on that done
    tells_outcome = False

    def __init__(self, shared: RemoteTasks, stop: StopSignal, request: Join) -> None:
        """The handle of the task *request* asks to hold."""
        super().__init__(shared, stop, request, request.kind)

    def launch(self) -> None:
        """Follow the task's end. Under the runtime's lock, as _RemoteTask's."""
        self._take_call()
        io, ends = self._shared.io, self._ends
        self._shared.joined[self.id] = self
        self._unfeed: Callable[[], None] = _noop
        try:
            fed = _Fed(io.call_soon, self._told, self._let_go, ends)
            self._unfeed = ends._feed(fed)
        except ClosedError:  # the child is gone already
            io.call_soon(self._let_go)

    def _complete(self) -> None:
        self._unfeed()
        self._shared.joined.pop(self.id, None)
        super()._complete()

    @on_io
    def unspawned(self) -> None:
        """rt-io: its spawn in the child raised: there is no task, so the
        handle ends, as one told so, sending nothing on its done."""
        self.done_chan = None
        self._told((None, None, False))


def _noop_answer(answer: Answer | None) -> None:
    """An ask no answer changes anything for."""


def _ask_end(lg: Logger, task_id: int, told: Told, trace: str | None) -> None:
    """In the child: tell the main runtime how joined task *task_id* ended,
    as an ask, with its error's *trace*. An end that cannot be encoded is
    logged, and told as a failure that says so; nothing once the link has
    ended."""
    endpoint = child_endpoint()
    try:
        data, handed = endpoint.encode_handed(told)
    except Exception as e:
        lg.warning(
            "task end cannot be sent to the process that asked for it",
            extra={"task_id": task_id, "exception": e},
        )
        data, handed, trace = *endpoint.encode_handed(_not_told(e)), None
    try:
        ask(JOIN_END, (task_id, data, trace), _noop_answer)
    except ClosedError:
        endpoint.unsent(handed)


def joined_end(
    lg: Logger, process: AskingProcess, task_id: int, data: bytes, trace: str | None
) -> Told:
    """In the main process: how joined task *task_id* ended, as its child told
    it with *data*, its error noted with *trace*, as a remote task's is; one
    that does not decode here is logged, and told as a failure that says so."""
    try:
        told: Told = process.decoded(data)
    except Exception as e:
        lg.warning(
            "task end cannot be decoded",
            extra={"task_id": task_id, "exception": e},
        )
        return _not_told(e)
    if trace is not None and isinstance(told, tuple) and told[1] is not None:
        _note_trace(lg, task_id, told[1], trace)
    return told


class Joined:
    """In the child: a task it spawns itself, in a Scope of the main process,
    whose handle there stops it and ends with it (_JoinedTask)."""

    __slots__ = (
        "_lg",
        "_key",
        "_stops",
        "_ends",
        "_sends_outcome",
        "_done_chan",
        "_guard",
        "_refused",
        "_ended",
        "_kept",
    )

    def __init__(
        self,
        lg: Logger,
        key: int,
        name: str | None,
        kind: TaskKind,
        asker: int,
        view: InScope | None,
        done: Chan[TaskDone] | None,
    ) -> None:
        """Have the main runtime hold task *key*, to be spawned by task *asker*
        once this returns, in the Scope of that one; *view*, *done*: as
        Join's. Never waits."""
        self._lg, self._key = lg, key
        self._stops: Chan[int] = Chan(None)
        self._ends = _Ends(None)
        self._sends_outcome = done is not None  # for the TaskDone sent there
        # Refused there, the end, and a lost task's late end after it, are sent
        # on done from here: by whichever of the refusal and the end comes
        # second, under the guard, which keeps them in order
        self._done_chan, self._guard = done, threading.Lock()
        self._refused = self._ended = False
        self._kept: list[TaskDone] = []
        request = Join(key, name, kind, asker, view, done, self._stops, self._ends)
        endpoint = child_endpoint()
        data, handed = endpoint.encode_handed(request)
        try:
            ask(JOIN, data, self._answered)
        except ClosedError:  # the link ended: the task stops with the child
            endpoint.unsent(handed)

    @on_io
    def _answered(self, answer: Answer | None) -> None:
        """rt-io: refused, as by a runtime that stops: the task is to stop."""
        if answer is not None and answer.error is not None:
            self._lg.warning(
                "task stopped: its scope cannot hold it",
                extra={"task_id": self._key, "error": answer.error},
            )
            self._stops._offer(_CANCEL)
            with self._guard:
                self._refused = True
                self._send_kept()

    def follow(self, io: IO, task: Task) -> None:
        """*task* was spawned: stop it as its handle asks, and tell its end."""
        stop = functools.partial(_stop, task)
        unfeed = self._stops._feed(_Fed(io.call_soon, stop, _noop, self._stops))
        task._when_returned(functools.partial(self._returned, task))
        task._on_end(functools.partial(_ended, self._lg, task, self._ends, unfeed))
        if self._done_chan is not None:
            task._on_end(self._ended_here)

    def _ended_here(self, end: TaskDone) -> None:
        """The task ended, or is lost, on any thread: its end goes on done from
        here only if the main runtime refused to hold it."""
        with self._guard:
            self._ended = True
            self._kept.insert(0, end)  # ahead of a late end, if that came first
            self._send_kept()

    def _returned_late(self, late: TaskDone) -> None:
        """A lost task's call ended, on any thread: its late end goes on done
        from here, after its end, only if the main runtime refused to hold it."""
        with self._guard:
            self._kept.append(late)
            self._send_kept()

    def _send_kept(self) -> None:
        """Under the guard, once refused and ended: send the ends kept, in
        order, never waiting; dropped once the link has ended."""
        assert self._done_chan is not None  # only a Joined with a done sends
        if not (self._refused and self._ended):
            return
        for end in self._kept:
            with contextlib.suppress(ClosedError):
                self._done_chan._offer(_snapshot(end))
        self._kept.clear()

    def _returned(self, task: Task) -> None:
        """The task's call ended, on any thread, lost before or not: its
        outcome is told as it is, the error unannotated, as this process's
        own; without a done, only whether it was stopped."""
        t = task._t
        if self._sends_outcome:  # for the TaskDone the main runtime sends
            if t.lost:  # before Ending._send_late() clears the outcome
                self._returned_late(_late(t))
                _ask_end(self._lg, t.id, None, None)  # as _returned(): the loss first
            error = t.exception
            trace = None if error is None else _trace_of(error)
            _ask_end(self._lg, t.id, (t.result, error, t.stopped), trace)
            return
        if t.lost:
            _tell(self._lg, self._ends, t.id, None)
        _tell(self._lg, self._ends, t.id, (None, None, t.stopped))

    def unspawned(self) -> None:
        """The task was not spawned after all: end its handle, which sends no
        end on a done. Asked, not told on the request's ends: an ask reaches
        the main runtime even if this process ends at once."""
        with contextlib.suppress(ClosedError):  # the link ended: it ends too
            ask(UNJOIN, self._key, _noop_answer)


class AskingProcess(Protocol):
    """The process task whose child asked: what serve() needs of it."""

    def decoded(self, data: bytes) -> Any:
        """What the child encoded as *data* for its link."""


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
    *data* through *spawn*; follow the request's stops, and tell how the task
    ended. A refusal is told too, and sent on the request's done through
    *delivery*: from here on, nothing raises."""
    request: Spawn = process.decoded(data)
    name, done = request.name, request.done
    options = (name, done, request.target, request.derive_lg, request.key)
    try:
        fn, args = _call_of(lg, process, request)
        task = spawn(request.asker, request.view, fn, args, *options)
    except Exception as e:
        _tell(lg, request.ends, request.key, (None, e, False))
        if done is not None:  # the child's handle handed it over
            delivery.send_on(done, TaskDone(request.key, name, None, e))
        return
    stop = functools.partial(_stop, task)
    gone = functools.partial(_stop, task, _CANCEL) if request.owned else _noop
    try:
        unfeed = request.stops._feed(_Fed(io.call_soon, stop, gone, request.stops))
    except ClosedError:  # the child is gone already
        unfeed = _noop
        gone()
    # Told first, at once unless the task waits for a worker of a Scheduler
    task._t.when_accepted(functools.partial(_accepted, lg, request.ends, task.id))
    # Before its end is told: the return of one lost is never missed
    task._when_returned(functools.partial(_returned, lg, task, request.ends))
    task._on_end(functools.partial(_ended, lg, task, request.ends, unfeed))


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


def _tell(lg: Logger, ends: Chan[Told], task_id: int, told: Told) -> None:
    """Send *told* to the handle of task *task_id*, never waiting; an end
    that does not pickle is logged, and told as a failure that says so.
    Dropped once the child is gone."""
    try:
        ends._offer(told)
    except _UnsendableError as e:
        lg.warning(
            "task end cannot be sent to the process that asked for it",
            extra={"task_id": task_id, "exception": e.error},
        )
        ends._offer(_not_told(e.error))


def _accepted(
    lg: Logger, ends: Chan[Told], task_id: int, error: BaseException | None
) -> None:
    """The task is placed, on any thread: tell its handle. One that ended
    before (*error*) is told its end, and nothing here."""
    if error is None:
        _tell(lg, ends, task_id, ACCEPTED)


def _ended(
    lg: Logger,
    task: Task,
    ends: Chan[Told],
    unfeed: Callable[[], None],
    end: TaskDone,
) -> None:
    """The task ended, or is lost, on any thread: no stop reaches it any more,
    and its handle is told of a loss."""
    unfeed()
    if task.lost:
        _tell(lg, ends, task.id, None)


def _returned(lg: Logger, task: Task, ends: Chan[Told]) -> None:
    """The task's call ended, on any thread, lost before or not: tell its
    handle how."""
    t = task._t
    if t.lost:  # set before this runs; its report, on another thread, may not
        # have been sent yet: the handle hears of the loss first
        _tell(lg, ends, t.id, None)
    error = t.exception
    if error is not None:
        _note_trace(lg, t.id, error, _trace_of(error))
    _tell(lg, ends, t.id, (t.result, error, t.stopped))


def _trace_of(error: BaseException) -> str:
    """*error*'s traceback, formatted: what a pickled copy of it has not."""
    return "".join(traceback.format_exception(error))


def _note_trace(lg: Logger, task_id: int, error: BaseException, trace: str) -> None:
    """Add *trace*, from the process task *task_id* ran in, to *error* as a note."""
    try:
        error.add_note(f"Traceback in the process of task {task_id}:\n{trace}")
    except TypeError as e:  # its __notes__ is not a list: sent without
        lg.warning(
            "task traceback cannot be attached to its error",
            extra={"task_id": task_id, "exception": e},
        )
