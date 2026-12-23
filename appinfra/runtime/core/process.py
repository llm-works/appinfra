# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task whose call runs in a process of its own."""

from __future__ import annotations

import contextlib
import functools
import multiprocessing as mp
import os
import pickle
import signal
import sys
import threading
from collections.abc import Callable
from multiprocessing.context import ForkServerContext, SpawnContext
from multiprocessing.process import BaseProcess
from typing import Any, Final, Protocol, cast

from ...log import Logger, LoggerFactory
from ...log.mp.carry import Carried
from ..chan.codec import MAX_PAYLOAD
from ..chan.errors import ClosedError
from ..chan.io import IO
from ..chan.link import describe
from ..chan.peers import Peers
from ..chan.stop import StopSignal
from ..chan.waiter import on_io
from ..config import ProcessConfig
from ..errors import ProcessExitError, StoppedError
from ..relay import Relay
from ..scope import Scope
from .callables import _makes_coroutine
from .calls import Home, _home
from .cancel.timeout import TimeoutContext
from .child import Asker, _asking_as
from .cross import (
    Answer,
    Ask,
    Crossing,
    Linked,
    Report,
    at_child_stop,
    child_io,
    child_lg,
    open_child,
    read_sent,
    report_child,
    unknown,
)
from .ends import bounded, in_process_of, not_sent, note_trace, trace_of
from .kind import TaskKind
from .sent import PLAIN, InScope
from .task import (
    ProcessDetail,
    Spawner,
    Task,
    _label,
    _Task,
    this_task,
)
from .thread import _ThreadTask


class _ChildSpawner(Spawner, Protocol):
    """What a process task's child spawns on, pickled to it."""

    @property
    def block(self) -> int:
        """The child's number among its runtime's processes (Peers')."""
        ...

    def open(
        self, lg: Logger, io: IO, stop: StopSignal, scope: InScope, call: int
    ) -> None:
        """In the child, before the call: its logger, rt-io and stop; the
        Scope the process task is in, and the id of its call, the task's."""
        ...

    def spawn_own(
        self,
        task_id: int,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None,
        derive_lg: str | None,
    ) -> Task:
        """spawn() the child's own call as a task that keeps *task_id*."""
        ...

    def cancel_tasks(self, ctx: TimeoutContext | None) -> None:
        """Cancel every task spawned in the child, as beneath *ctx*; the
        process task was stopped."""
        ...

    def stop(self) -> None:
        """At the end of the call: stop the tasks it spawned, and wait."""
        ...


# The package whose modules the fork server imports before it forks a child
_PRELOADED: Final = __package__.split(".")[0]


class _ProcessTask(_Task):
    """Calls a function in a child process: the function and its arguments are
    pickled, and the outcome comes back pickled. A hard stop sends the child
    SIGKILL. A child that exits without an outcome fails the task with
    ProcessExitError, unless it was stopped."""

    __slots__ = (
        "_io",
        "_relay",
        "_peers",
        "_answer",
        "_spawner",
        "_config",
        "_derive_lg",
        "_process",
        "_lock",
        "_killed",
        "_ended",
        "_reported",
        "_starter",
        "_done",
        "_crossing",
        "_told",
        "_link_ended",
        "_exited",
        "_settled",
        "_log_ended",
        "nested",
    )

    kind = TaskKind.PROCESS
    claims_start = True

    def __init__(
        self,
        lg: Logger,
        io: IO,
        relay: Relay,
        peers: Peers,
        answer: Callable[[_ProcessTask, Ask], Answer],
        spawner: _ChildSpawner,
        config: ProcessConfig,
        on_end: Callable[[_Task], None],
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        derive_lg: str | None,
    ) -> None:
        """Initialize task; see _Task. *peers*: the runtime's links."""
        super().__init__(lg, on_end, task_id, name, fn, args, stop)
        self._io, self._relay, self._peers = io, relay, peers
        self._answer = answer
        self._spawner = spawner
        self._config = config
        self._derive_lg = derive_lg
        # The child, once started. Under _lock: hard_stop() records itself in
        # _killed and signals the child, so a kill between the child's start
        # and its publication is not lost; and _release() closes it, never in
        # the middle of a signal
        self._process: BaseProcess | None = None
        self._lock = threading.Lock()
        self._killed = False
        # The reaped child, as it ended: a closed Process answers nothing
        self._ended: ProcessDetail | None = None
        # The child's Report, pickled, once its frame arrived; set on rt-io,
        # read once the link has ended
        self._reported: bytes | None = None
        # The thread that starts the child, once launched; ends with the start
        self._starter: threading.Thread | None = None
        self._done = threading.Event()  # set once the task has ended
        # The run's crossing, once made; and, under _lock, whether the child
        # has been sent its Stop, or has ended and gets none
        self._crossing: Crossing | None = None
        self._told = False
        # rt-io's: the link ended; the child exited; reaped, outcome recorded; log
        # read to the end; nested: a Scheduler's job asked for it, maybe indirectly
        self._link_ended = self._exited = self._settled = False
        self._log_ended = self.nested = False

    def launch(self) -> None:
        """Start the thread that starts the child."""
        self._starter = threading.Thread(
            target=self._context.run,
            args=(self._start,),
            name=_label(self.id, self.name),
            daemon=True,
        )
        self._starter.start()

    def discard(self) -> None:
        """_Task.discard(): end here, with neither starter nor child."""
        call = self._start_call()  # its stop is set: it ends, without its call
        assert call is None, "discard() is for a task whose stop is set"

    def _called_off(self) -> None:
        """_Task._called_off(): ended as stopped, with neither child nor link."""
        self.stopped = True
        self._complete()

    def cancel(self) -> None:
        """Set the task's stop and tell the child, which cancels its own tasks."""
        self.stop.set()
        self._tell_child()

    def _tell_child(self) -> None:
        """Send the child its Stop, with the cancel that reached the task,
        once, if it has started and not ended."""
        with self._lock:
            crossing = None if self._told else self._crossing
            self._told = self._told or crossing is not None
        if crossing is not None:
            crossing.stop_child(self.cancel_to_send())

    def _child_gone(self) -> None:
        """The child has ended, or never started: it is sent no Stop."""
        with self._lock:
            self._told = True

    def hard_stop(self) -> None:
        """Set the task's stop and send the child SIGKILL, now or once it starts."""
        try:
            self.cancel()
        finally:  # whatever the stop raises: Ctrl-C
            with self._lock:
                self._killed = True
                _kill(self._process, self._config.own_process_group)

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the task to end; False if it has not."""
        return self._done.wait(timeout)

    def is_running(self) -> bool:
        """True from the launch until the task has ended."""
        return self._starter is not None and not self._done.is_set()

    @on_io
    def control(self, frame: object) -> None:
        """rt-io: handle the child's control frame: its Report, an Ask, or a
        Task frame, for its task's handle here (a task of the child's own) or
        runner (one it asked for); TypeError, which rt-io logs, for any other."""
        if isinstance(frame, Report):
            self._reported = frame.payload
        elif isinstance(frame, Ask):
            self.crossing.send(self._answer(self, frame))
        elif not self.crossing.receivers.control(frame):
            raise unknown(frame)

    @property
    def crossing(self) -> Crossing:
        """The run's crossing: made before the child started."""
        crossing = self._crossing
        assert crossing is not None  # the child sent or asked: it started
        return crossing

    @on_io
    def decoded(self, data: bytes) -> Any:
        """rt-io: what the child encoded as *data* for its link, its Chans as
        proxies, and those of this process as themselves."""
        return self.crossing.endpoint.decode(data)

    @on_io
    def link_ended(self) -> None:
        """rt-io: the link to the child ended, every frame it sent handled: the
        handles of its own tasks end with it, and an owned task it asked for
        is cancelled."""
        self._link_ended = True
        if self._crossing is not None:
            self._crossing.receivers.link_ended()
        self._maybe_settle()

    def _start(self) -> None:
        """The starting thread: start the child, unless the stop was set first."""
        # Outside the try: its stop came first, and it has ended, once
        call = self._start_call()
        if call is None:
            return
        try:
            self._start_child(*call)
            return  # rt-io ends the task
        except BaseException as e:
            self._raised(e)
        self._complete()

    def _start_child(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        """Start the child calling *fn*(*args*) and have rt-io watch it."""
        crossing = self._crossing = Crossing(
            self._lg,
            self._io,
            self._relay,
            self,
            self._config.log_buffer,
            self._peers,
            self._spawner.block,
        )
        if self.stop.is_set():  # set since _start() looked: cancel() saw no crossing
            self._tell_child()
        process = self._process_for(crossing, fn, args)
        try:
            # Before the child starts: a relay that cannot read its log fails
            # the start, with no child left running
            crossing.watch_log(functools.partial(self._io.call_soon, self._log_end))
            with crossing.starting():  # the arguments are pickled here
                process.start()
        except BaseException:
            self._child_gone()
            crossing.close()  # no child: its end goes, and the link ends
            raise
        crossing.handed()
        self._publish(process)
        extra = {"pid": process.pid, "task_id": self.id, "task_name": self.name}
        self._lg.debug("child started", extra=extra)
        try:
            self._io.watch(process.sentinel, self._child_exited, self._io_ended)
        except ClosedError:  # the runtime's stop has ended rt-io
            self._io_ended()

    def _process_for(
        self, crossing: Crossing, fn: Callable[..., Any], args: tuple[Any, ...]
    ) -> BaseProcess:
        """The child, not started, that runs *fn*(*args*) over *crossing*'s link."""
        # One of the methods ProcessConfig accepts, which both start children
        ctx = cast(
            "ForkServerContext | SpawnContext", mp.get_context(self._config.method)
        )
        if self._config.method == "forkserver":
            _preload(ctx)
        carried = (crossing.carried(), self._derive_lg)
        scope = self.binding()
        # Checked as the task was spawned, and made once
        in_scope = scope._in_scope() if isinstance(scope, Scope) else None
        call = (self.id, self.name, in_scope, fn, args)
        own_group = self._config.own_process_group
        return ctx.Process(
            target=_child,
            args=(call, carried, crossing.linked, self._spawner, own_group),
            name=_label(self.id, self.name),
        )

    @on_io
    def _child_exited(self) -> None:
        """rt-io: the child's sentinel is readable: it has exited."""
        self._exited = True
        self._maybe_settle()

    @on_io
    def _log_end(self) -> None:
        """rt-io: the child's log socket has ended, every record on it handled."""
        self._log_ended = True
        self._maybe_complete()

    @on_io
    def _maybe_settle(self) -> None:
        """rt-io: once the child has exited and its link has ended, reap it and
        record its outcome."""
        if not (self._link_ended and self._exited):
            return
        crossing, process = self._crossing, self._process
        assert crossing is not None and process is not None  # set at the start
        self._child_gone()
        crossing.close()  # the link ended: closes this side
        # Its sentinel readable, the child has exited: the reap is at hand
        process.join()
        exitcode = process.exitcode
        self._release(process)
        self._record(exitcode)
        self._settled = True
        self._maybe_complete()

    @on_io
    def _maybe_complete(self) -> None:
        """rt-io: end the task once its child is reaped, its outcome recorded,
        and its records handled; unless rt-io's end has ended it."""
        if self._settled and self._log_ended and not self._done.is_set():
            self._complete()

    def _io_ended(self) -> None:
        """rt-io ended with the child still watched: end the task as it stands."""
        self._child_gone()
        process = self._process
        exitcode = None
        if process is not None:
            process.join(0)
            exitcode = process.exitcode
            if exitcode is not None:
                self._release(process)
        self._record(exitcode)
        self._complete()

    def _record(self, exitcode: int | None) -> None:
        """Record the child's outcome, or how it ended without one."""
        try:
            self.result = self._outcome(exitcode)
        except BaseException as e:
            self._raised(e)

    def _complete(self) -> None:
        """End the task, once; it has ended even if reporting the end raises."""
        try:
            self._end()
        finally:
            self._done.set()

    def _outcome(self, exitcode: int | None) -> Any:
        """The child's reported result, with its error or stop recorded here;
        raises StoppedError or ProcessExitError if it reported nothing."""
        payload = self._reported
        if payload is None:
            if self.stop.is_set():
                raise StoppedError()
            raise ProcessExitError(self.id, exitcode)
        # The child's report is the outcome, recorded as reported: raised, it
        # would be read against this task's stop (_raised()), which can
        # differ from the child's
        result, error, stopped = self._decode(payload)
        if stopped:
            self.stopped = True
        elif error is not None:
            self.exception, self.exception_tb = error, error.__traceback__
        return result

    def _decode(self, payload: bytes) -> tuple[Any, BaseException | None, bool]:
        """The child's report: its result, its error, and whether it was stopped."""
        try:
            report: tuple[Any, BaseException | None, bool] = pickle.loads(payload)
        except Exception as e:
            raise RuntimeError(
                f"task {self.id}'s outcome could not be unpickled here: {e!r}"
            ) from e
        return report

    def _publish(self, process: BaseProcess) -> None:
        """Make *process* the one hard_stop() reaches; kill it if one came already."""
        with self._lock:
            self._process = process
            if self._killed:
                _kill(process, self._config.own_process_group)

    def _release(self, process: BaseProcess) -> None:
        """Forget the reaped *process* and close it, keeping its detail as it ended."""
        with self._lock:
            self._ended = ProcessDetail(process.pid, process.exitcode, alive=False)
            self._process = None
            # Under the lock signals take: a close clears the handle before it
            # marks itself closed, so a signal across it raises AttributeError
            process.close()

    def process_detail(self) -> ProcessDetail:
        """The child as it is now, or as it ended; no pid before it has started."""
        with self._lock:
            if self._ended is not None:
                return self._ended
            process = self._process
            if process is None:
                return ProcessDetail(pid=None, exitcode=None, alive=False)
            # One poll of the child: a second could see it end after the first
            # did not. Published only once started, so no exit code means alive
            exitcode = process.exitcode
            return ProcessDetail(process.pid, exitcode, alive=exitcode is None)


def _kill(process: BaseProcess | None, own_group: bool) -> None:
    """Send *process* SIGKILL, if it is running, with *own_group* its whole
    process group: what it started too; nothing for no process."""
    if process is None:
        return
    with contextlib.suppress(ValueError):
        if not process.is_alive():
            return
        if own_group and _leads_its_group(process):
            # Its group's id is its pid, not reused while it is unreaped
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)  # type: ignore[arg-type]
                return
        process.kill()


def _leads_its_group(process: BaseProcess) -> bool:
    """True if *process*, a child started here, leads a process group of its
    own: not yet before its setpgrp(), when it has started nothing."""
    # A signal to group 1 or 0 would reach every process the user may signal,
    # or this one's group: only a real child's pid, checked, is a group to kill
    pid = process.pid
    if not isinstance(process, BaseProcess) or type(pid) is not int or pid <= 1:
        return False
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False


@functools.cache
def _preload(ctx: Any) -> None:
    """Have the fork server preload the main module and every module of
    _PRELOADED this process has imported; once per process."""
    root = _PRELOADED
    # A copy: another thread importing would change the dict mid-iteration
    names = tuple(sys.modules)
    imported = sorted(m for m in names if m == root or m.startswith(f"{root}."))
    ctx.set_forkserver_preload(["__main__", *imported])


def _child(
    call: tuple[int, str | None, InScope | None, Callable[..., Any], tuple[Any, ...]],
    lg_carry: tuple[Carried, str | None],
    linked: Linked,
    spawner: _ChildSpawner,
    own_group: bool,
) -> None:
    """The child's main: run the call as a thread task, inline, and report its
    outcome on the run's link (*linked*); in a process group of its own if
    *own_group*."""
    # Out of the terminal's process group: its Ctrl-C reaches the main process
    # alone, whose stop then reaches this child, after those depending on it
    if own_group:
        os.setpgrp()
    _, stop = open_child(linked)
    read_sent()
    lg = child_lg(lg_carry[0])
    task_id, name, in_scope, fn, args = call
    spawner.open(lg, child_io(), stop, in_scope or InScope(None, PLAIN), task_id)
    end = functools.partial(_end, lg, spawner)
    if _makes_coroutine(fn):
        fn, args = _on_loop, (spawner, lg_carry[1], fn, *args)
    # In a Scope of the main process: what the call spawns here is in it too
    asker = None if in_scope is None else Asker(task_id, in_scope)
    with _asking_as(asker):  # the task's context is copied as it is made
        task = _ThreadTask(_task_lg(*lg_carry), end, task_id, name, fn, args, stop)
    task.bind(spawner, child_io().call_soon)
    # No task runs here yet: one spawned once the stop is set starts stopped
    at_child_stop(spawner.cancel_tasks)
    task._context.run(task._run)


def _on_loop(
    spawner: _ChildSpawner, derive_lg: str | None, fn: Callable[..., Any], *args: Any
) -> Any:
    """In the child, as its call: run the async function *fn*(*args*) as a task
    on the child's own loop, under this task's id, and end as it does. This,
    the main thread, serves that task's sync calls meanwhile."""
    me = this_task()
    home = Home(me.id)
    token = _home.set(home)  # copied by the task made next, its context made
    try:
        task = spawner.spawn_own(me.id, fn, *args, name=me.name, derive_lg=derive_lg)
    finally:
        _home.reset(token)
    task._on_end(lambda _: home.close())
    home.serve()
    return task.wait()


def _task_lg(carried: Carried, derive_lg: str | None) -> Logger:
    """In the child: its task's logger, derived with *derive_lg* if given."""
    lg = child_lg(carried)
    return lg if derive_lg is None else LoggerFactory.derive(lg, derive_lg)


def _end(lg: Logger, spawner: _ChildSpawner, task: _Task) -> None:
    """The child's call has ended: set its stop and stop *spawner*, then
    report *task*'s outcome to the parent."""
    try:
        task.stop.set()
        spawner.stop()
    finally:
        report_child(_payload(lg, task))


def _payload(lg: Logger, task: _Task) -> bytes:
    """*task*'s outcome, pickled; a RuntimeError naming why in its place if it
    does not pickle or exceeds a frame.

    Plain pickle, not the link's codec: the Report is the child's last frame,
    so a Chan homed here would be gone as it arrives. One in the outcome is
    refused, as anything else that does not pickle."""
    error = task.exception
    note = None
    if error is not None:
        where = in_process_of(task.id)
        note = note_trace(lg, error, task.id, where, trace_of(error))
    try:
        payload = pickle.dumps((task.result, error, task.stopped))
        pickle.loads(payload)
    except Exception as e:
        failure = not_sent(bounded(describe(e), MAX_PAYLOAD // 8))  # half at most
    else:
        if len(payload) <= MAX_PAYLOAD:
            return payload
        failure = not_sent(f"{len(payload)} bytes exceed a frame of {MAX_PAYLOAD}")
    if note is not None:  # the room the error leaves, in characters of 4 bytes
        room = MAX_PAYLOAD - len(pickle.dumps((None, failure, False))) - _NOTE_COST
        failure.add_note(bounded(note, room // 4))
    return pickle.dumps((None, failure, False))


# Bytes a note adds to a pickled error beyond its text, with room to spare
_NOTE_COST = 256
