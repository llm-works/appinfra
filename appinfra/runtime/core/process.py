# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task whose call runs in a process of its own."""

from __future__ import annotations

import contextlib
import functools
import multiprocessing as mp
import pickle
import sys
import threading
import traceback
from collections.abc import Callable
from multiprocessing.context import ForkServerContext, SpawnContext
from multiprocessing.process import BaseProcess
from typing import Any, Final, Protocol, cast

from ...log import Logger, LoggerFactory
from ..chan.codec import MAX_PAYLOAD
from ..chan.crossing import (
    Carried,
    Crossing,
    Linked,
    child_io,
    child_lg,
    open_child,
    read_sent,
    report_child,
)
from ..chan.errors import ClosedError
from ..chan.link import Answer, Ask, Control, Log, Report
from ..config import ProcessConfig
from ..errors import ProcessExitError, StoppedError
from ..io import IO
from ..relay import Relay
from ..stop import StopToken
from .task import ProcessDetail, TaskKind, _label, _Task, _TokenSpawner
from .thread import _ThreadTask

# What terminate() and kill() ask of a child, the stronger one winning
_TERMINATE, _KILL = 1, 2


def _nothing() -> None:
    """A task's Stop unregistering, before the child's start registers it."""


class _ChildSpawner(_TokenSpawner, Protocol):
    """What a process task's child spawns on, pickled to it: a runtime of the
    child's own, made on its first spawn."""

    def open(self, lg: Logger, io: IO) -> None:
        """In the child, before the call: its logger and rt-io."""
        ...

    def stop(self) -> None:
        """At the end of the call: stop the tasks it spawned, and wait."""
        ...


# The package whose modules the fork server imports before it forks a child
_PRELOADED: Final = __package__.split(".")[0]


class _ProcessTask(_Task):
    """Calls a function in a child process, started with the runtime's start
    method (ProcessConfig): the function and its arguments are pickled, and
    the function is found by import in the child. A thread of the parent's
    starts the child and hands it to rt-io, then ends: rt-io watches the
    child's sentinel and the run's link, and ends the task once the child has
    exited, the link has ended and the records it logged are handled. While
    its child runs, a task holds no thread here. A child that outlives its
    stop gets SIGTERM, then SIGKILL, the config's grace apart.

    The child runs the call as a thread task of its own, inline: this_task()
    works there, with this task's id and name. Every run has a link to the
    child, served by rt-io on both sides (chan/crossing.py): its token stops
    when this task's does, on a Stop frame, or when the link ends, so a child
    outliving its parent stops. The outcome comes back as the child's last
    frame, a Report: the result, the exception with the child's traceback as
    a note (PEP 678), which, unlike a cause, survives any later pickling, as
    a done channel's in another process, or the stop. A child that exits
    without one fails the task with ProcessExitError, unless the task was
    stopped.

    The runtime's logger, *lg*, is carried to every child: the child's task
    logs through a logger of the same name, or one derived from it with
    *derive_lg*, whose records *lg* emits here. A Chan in the arguments
    pickles, as the child starts, as a reference over the run's
    link, and arrives in the child as a proxy.
    """

    __slots__ = (
        "_lg",
        "_io",
        "_relay",
        "_answer",
        "_spawner",
        "_config",
        "_derive_lg",
        "_process",
        "_lock",
        "_forced",
        "_ended",
        "_reported",
        "_starter",
        "_done",
        "_crossing",
        "_unstop",
        "_link_ended",
        "_exited",
    )

    killable = True

    kind = TaskKind.PROCESS

    def __init__(
        self,
        lg: Logger,
        io: IO,
        relay: Relay,
        answer: Callable[[Ask], Answer],
        spawner: _ChildSpawner,
        config: ProcessConfig,
        on_end: Callable[[_Task], None],
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        token: StopToken,
        derive_lg: str | None,
    ) -> None:
        """Initialize task, logging to the runtime's *lg*, the link to its
        child served by the runtime's *io*, the child's records handled by
        the runtime's *relay* and its Asks answered by the runtime's
        *answer*, the call spawning on *spawner* in the child, its child
        started and forced to end as *config* says, its call logging through
        a logger derived from *lg* with the suffix *derive_lg*, or through
        *lg*'s name without one; see _Task."""
        super().__init__(lg, on_end, task_id, name, fn, args, token)
        self._lg = lg
        self._io = io
        self._relay = relay
        self._answer = answer
        self._spawner = spawner
        self._config = config
        self._derive_lg = derive_lg
        # The child, once started. Under _lock: terminate() and kill() record
        # what they were asked in _forced and signal it, so a force between
        # the child's start and its publication is not lost; and _release()
        # closes it, never in the middle of a signal
        self._process: BaseProcess | None = None
        self._lock = threading.Lock()
        self._forced = 0  # _TERMINATE or _KILL once forced
        # The reaped child, as it ended: a closed Process answers nothing
        self._ended: ProcessDetail | None = None
        # The child's Report, pickled, once its frame arrived; set on rt-io,
        # read once the link has ended
        self._reported: bytes | None = None
        # The thread that starts the child, once launched; ends with the start
        self._starter: threading.Thread | None = None
        self._done = threading.Event()  # set once the task has ended
        # The run's crossing, once made, and the unregistering of its Stop
        self._crossing: Crossing | None = None
        self._unstop: Callable[[], None] = _nothing
        # rt-io's: the link has ended; the child has exited
        self._link_ended = False
        self._exited = False

    def launch(self) -> None:
        """Start the thread that starts the child."""
        self._starter = threading.Thread(
            target=self._context.run,
            args=(self._start,),
            name=_label(self.id, self.name),
            daemon=True,
        )
        self._starter.start()

    def cancel(self) -> None:
        """Stop the task's token: the child is told, and stops its own."""
        self.token.stop()

    def hard_stop(self) -> None:
        """Stop the task's token and send the child SIGKILL, now or once it
        has started: without its report, it ends as stopped (_outcome())."""
        self.token.stop()
        self._force(_KILL)

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the task to end.

        Returns:
            False if it is still running after *timeout*.
        """
        return self._done.wait(timeout)

    def is_running(self) -> bool:
        """True from the launch until the task has ended."""
        return self._starter is not None and not self._done.is_set()

    def control(self, frame: Control) -> None:
        """rt-io: a control frame from the child: a record it logged goes
        to the runtime's relay; its Report is kept; its Ask is answered by
        the runtime, on the same link."""
        if isinstance(frame, Log):
            self._relay.deliver(frame.payload)
        elif isinstance(frame, Report):
            self._reported = frame.payload
        elif isinstance(frame, Ask):
            crossing = self._crossing
            assert crossing is not None  # made before the child started
            crossing.endpoint.send_control(self._answer(frame))

    def link_ended(self) -> None:
        """rt-io: the link to the child ended, every frame it sent handled."""
        self._link_ended = True
        self._maybe_settle()

    def _start(self) -> None:
        """The starting thread, in the task's context: start the child and
        hand it to rt-io, unless the token stopped first, which skips the
        call. A child that fails to start fails the task here."""
        try:
            if not self.token.is_set():
                self._start_child(*self._take_call())
                return  # rt-io ends the task
            self.stopped = True
        except BaseException as e:
            self._raised(e)
        self._complete()

    def _start_child(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        """Start the child calling *fn*(*args*) and have rt-io watch it. A
        start that fails ends the link first, and raises."""
        crossing = self._crossing = Crossing(self._lg, self._io, self._relay, self)
        self._unstop = self.token._on_stop(crossing.stop_child)
        process = self._process_for(crossing, fn, args)
        try:
            with crossing.starting():  # the arguments are pickled here
                process.start()
        except BaseException:
            self._unstop()
            crossing.close()  # no child: its end goes, and the link ends
            raise
        crossing.handed()
        self._publish(process)
        try:
            self._io.watch(process.sentinel, self._child_exited, self._io_ended)
        except ClosedError:  # the runtime's stop has ended rt-io
            self._io_ended()

    def _process_for(
        self, crossing: Crossing, fn: Callable[..., Any], args: tuple[Any, ...]
    ) -> BaseProcess:
        """The child, not started, that runs *fn*(*args*) over *crossing*'s
        link, made by the start method's context."""
        # One of the methods ProcessConfig accepts, which both start children
        ctx = cast(
            "ForkServerContext | SpawnContext", mp.get_context(self._config.method)
        )
        if self._config.method == "forkserver":
            _preload(ctx)
        carried = (crossing.carried(), self._derive_lg)
        call = (self.id, self.name, fn, args)
        return ctx.Process(
            target=_child,
            args=(call, carried, crossing.linked, self._spawner),
            name=_label(self.id, self.name),
        )

    def _child_exited(self) -> None:
        """rt-io: the child's sentinel is readable: it has exited."""
        self._exited = True
        self._maybe_settle()

    def _maybe_settle(self) -> None:
        """rt-io: once the child has exited and its link has ended, reap it
        and record its outcome; the task ends once the records it logged
        are handled."""
        if not (self._link_ended and self._exited):
            return
        crossing, process = self._crossing, self._process
        assert crossing is not None and process is not None  # set at the start
        self._unstop()
        crossing.finish()  # the link ended: closes this side, never waits
        # Its sentinel readable, the child has exited: the reap is at hand
        process.join()
        exitcode = process.exitcode
        self._release(process)
        self._record(exitcode)
        crossing.after_drained(self._complete)

    def _io_ended(self) -> None:
        """rt-io ended with the child still watched: past the runtime's stop
        and its forcing, or before the child was handed to it. End the task
        now, with what is known: nothing will tell more. A child that has not
        exited is left unreaped, as detail() shows it."""
        self._unstop()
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
        """End the task: once, on the thread that got here. It has ended even
        if reporting the end raises (a log handler, for a detached task's
        failure): the error goes on to the caller."""
        try:
            self._end()
        finally:
            self._done.set()

    def _outcome(self, exitcode: int | None) -> Any:
        """The child's Report, recorded on this task as the child made it,
        and its result returned. Without one: StoppedError if this task's
        token is stopped, else ProcessExitError with *exitcode*, read as any
        call's error is (_raised())."""
        payload = self._reported
        if payload is None:
            if self.token.is_set():
                raise StoppedError()
            raise ProcessExitError(self.id, exitcode)
        # The child's report is the outcome, recorded as reported: raised, it
        # would be read against this task's token (_raised()), which can
        # differ from the child's
        result, error, stopped = self._decode(payload)
        if stopped:
            self.stopped = True
        elif error is not None:
            self.exception, self.exception_tb = error, error.__traceback__
        return result

    def _decode(self, payload: bytes) -> tuple[Any, BaseException | None, bool]:
        """The child's report: its result, its error, and whether it was
        stopped.

        Raises:
            RuntimeError: If it does not unpickle here, though it did in the
                child: a class only the child can import.
        """
        try:
            report: tuple[Any, BaseException | None, bool] = pickle.loads(payload)
        except Exception as e:
            raise RuntimeError(
                f"task {self.id}'s outcome could not be unpickled here: {e!r}"
            ) from e
        return report

    def terminate(self) -> None:
        """Send the child SIGTERM, if it is running, or once it is published."""
        self._force(_TERMINATE)

    def kill(self) -> None:
        """Send the child SIGKILL, if it is running, or once it is published."""
        self._force(_KILL)

    def _force(self, level: int) -> None:
        """Record *level*, so a child not yet published gets it as it is
        (_publish()), and send it to one that is."""
        with self._lock:
            self._forced = max(self._forced, level)
            _send(self._process, level)

    def _publish(self, process: BaseProcess) -> None:
        """Make the started *process* the one terminate() and kill() reach,
        and send it what they were asked before: the stop that forced this
        task may have come between its start and here."""
        with self._lock:
            self._process = process
            _send(process, self._forced)

    def _release(self, process: BaseProcess) -> None:
        """Forget the reaped *process* and close it, releasing its descriptors,
        as the handle may be held long after. Under the lock that signals take
        too: Process.close() clears its handle before it marks itself closed,
        so a signal sent across a close fails with AttributeError."""
        with self._lock:
            self._ended = ProcessDetail(process.pid, process.exitcode, alive=False)
            self._process = None
            process.close()

    def grace(self) -> float:
        """Seconds past a stop's timeout by which a forced child has been
        terminated, killed a grace later, and given a grace more to be reaped."""
        return 2 * self._config.grace

    def process_detail(self) -> ProcessDetail:
        """The child as it is now: running, or ended and not yet reaped; as
        it ended once reaped; no pid before it has started."""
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


def _send(process: BaseProcess | None, level: int) -> None:
    """Send *process* SIGKILL for _KILL, SIGTERM for _TERMINATE, if it is
    running; nothing for no process or no level. Called under the task's
    lock, which _release() closes the process under: a closed one is never
    signalled. ValueError, a closed process's, is suppressed all the same."""
    if process is None or not level:
        return
    with contextlib.suppress(ValueError):
        if process.is_alive():
            if level >= _KILL:
                process.kill()
            else:
                process.terminate()


@functools.cache
def _preload(ctx: Any) -> None:
    """Have the fork server import, before it forks a child, the main module
    and every module of _PRELOADED this process has imported by now; once per
    process. Each child then shares them with the others instead of importing
    its own copy: Python before 3.13.8, and 3.14.0, never hands the server the
    main module's path, nor does any version for a main module run with -m, so
    a child would import the main module, and all it imports, alone.
    Process-wide, and replacing a preload the application set; it takes
    effect only before the server starts."""
    root = _PRELOADED
    # A copy: another thread importing would change the dict mid-iteration
    names = tuple(sys.modules)
    imported = sorted(m for m in names if m == root or m.startswith(f"{root}."))
    ctx.set_forkserver_preload(["__main__", *imported])


def _child(
    call: tuple[int, str | None, Callable[..., Any], tuple[Any, ...]],
    lg_carry: tuple[Carried, str | None],
    linked: Linked,
    spawner: _ChildSpawner,
) -> None:
    """The child's main: run the call, the task's id, name, function and
    arguments, as a thread task, inline, and report its outcome, last, on
    the run's link (*linked*), opened here unless a Chan in the arguments
    opened it; its token stops on a Stop frame or the link's end. The task
    logs through the logger *lg_carry* carries, derived with its suffix if it
    has one, and spawns on *spawner*: the tasks it spawned are stopped and
    waited for before the report. What the parent sent before the child
    started is read before the call: the runtime's stop signals a child
    before it forces it, so a child its stop forced before it was started
    skips the call, as one whose parent is gone does."""
    _, token = open_child(linked)
    read_sent()
    carried, _ = lg_carry
    spawner.open(child_lg(*carried), child_io())
    end = functools.partial(_end, spawner)
    task = _ThreadTask(_task_lg(*lg_carry), end, *call, token)
    task.bind(spawner)
    task._context.run(task._run)


def _task_lg(carried: Carried, derive_lg: str | None) -> Logger:
    """In the child: the logger of its task, the runtime's as *carried*, or
    one derived from it with the suffix *derive_lg*."""
    lg = child_lg(*carried)
    return lg if derive_lg is None else LoggerFactory.derive(lg, derive_lg)


def _end(spawner: _ChildSpawner, task: _Task) -> None:
    """The child's call has ended: its token stops, telling the tasks it
    spawned, which *spawner*'s stop waits for; then *task*'s outcome goes to
    the parent, the link's last frame, and the link closes and rt-io stops
    (report_child())."""
    try:
        task.token.stop()
        spawner.stop()
    finally:
        report_child(_payload(task))


def _payload(task: _Task) -> bytes:
    """*task*'s outcome, pickled, once the bytes unpickle here and fit a
    frame; else a RuntimeError naming why, in place of its result and error.
    An error carries its traceback in the child as a note."""
    error = task.exception
    note = None
    if error is not None:
        trace = "".join(traceback.format_exception(error))
        note = f"Traceback in the process of task {task.id}:\n{trace}"
        error.add_note(note)
    try:
        payload = pickle.dumps((task.result, error, task.stopped))
        pickle.loads(payload)
    except Exception as e:
        why = _bounded(repr(e), MAX_PAYLOAD // 8)  # half a payload at most
        failure = RuntimeError(f"task {task.id} ended unpicklable: {why}")
    else:
        if len(payload) <= MAX_PAYLOAD:
            return payload
        failure = RuntimeError(
            f"task {task.id}'s outcome of {len(payload)} bytes exceeds {MAX_PAYLOAD}"
        )
    if note is not None:  # the room the error leaves, in characters of 4 bytes
        room = MAX_PAYLOAD - len(pickle.dumps((None, failure, False))) - _NOTE_COST
        failure.add_note(_bounded(note, room // 4))
    return pickle.dumps((None, failure, False))


# Bytes a note adds to a pickled error beyond its text, with room to spare
_NOTE_COST = 256


def _bounded(text: str, limit: int) -> str:
    """*text*, cut to *limit* characters if longer, saying how many went."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[... {len(text) - limit} more characters]"
