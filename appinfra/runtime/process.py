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
from typing import Any, Final, cast

from ..log import Logger, LoggerFactory
from .chan.codec import MAX_PAYLOAD
from .chan.crossing import (
    Carried,
    Crossing,
    Linked,
    child_lg,
    open_child,
    read_sent,
    report_child,
)
from .chan.link import Control, Log, Report
from .config import ProcessConfig
from .errors import ProcessExitError, StoppedError
from .io import IO
from .relay import Relay
from .stop import StopToken
from .task import ProcessDetail, TaskKind, _label, _Task
from .thread import _ThreadTask

# What terminate() and kill() ask of a child, the stronger one winning
_TERMINATE, _KILL = 1, 2

# The package whose modules the fork server imports before it forks a child
_PRELOADED: Final = __package__.split(".")[0]


class _ProcessTask(_ThreadTask):
    """Calls a function in a child process, started with the runtime's start
    method (ProcessConfig): the function and its arguments are pickled, and
    the function is found by import in the child. A thread of the parent's
    starts the child and waits for it, so the task is waited for, cancelled
    and joined as a thread task. A child that outlives its stop gets SIGTERM,
    then SIGKILL, the config's grace apart.

    The child runs the call as a thread task of its own, inline: this_task()
    works there, with this task's id and name. Every run has a link to the
    child, served by rt-io on both sides (chan/crossing.py): its token stops
    when this task's does, on a Stop frame, or when the link ends, so a child
    outliving its parent stops. The outcome comes back as the child's last
    frame, a Report: the result, the exception with the child's traceback as
    a note (PEP 678), which, unlike a cause, survives any later pickling, as
    a done process channel's, or the stop. A child that exits without one
    fails the task with ProcessExitError, unless the task was stopped.

    The runtime's logger, *lg*, is carried to every child: the child's task
    logs through a logger of the same name, or one derived from it with
    *derive_lg*, whose records *lg* emits here. A process Chan in the
    arguments pickles, as the child starts, as a reference over the run's
    link, and arrives in the child as a proxy.
    """

    __slots__ = (
        "_lg",
        "_io",
        "_relay",
        "_config",
        "_derive_lg",
        "_process",
        "_lock",
        "_forced",
        "_ended",
        "_reported",
    )

    killable = True

    kind = TaskKind.PROCESS

    def __init__(
        self,
        lg: Logger,
        io: IO,
        relay: Relay,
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
        the runtime's *relay*, its child started and forced to end as
        *config* says, its call logging through a logger derived from *lg*
        with the suffix *derive_lg*, or through *lg*'s name without one; see
        _Task."""
        super().__init__(lg, on_end, task_id, name, fn, args, token)
        self._lg = lg
        self._io = io
        self._relay = relay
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

    def control(self, frame: Control) -> None:
        """rt-io: a control frame from the child: a record it logged goes
        to the runtime's relay; its Report is kept."""
        if isinstance(frame, Log):
            self._relay.deliver(frame.payload)
        elif isinstance(frame, Report):
            self._reported = frame.payload

    def link_ended(self) -> None:
        """rt-io: the link to the child ended; the run's thread waits for it
        (Crossing.finish())."""

    def _call(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> Any:
        """Run *fn*(*args*) in a child and return or raise its outcome."""
        # One of the methods ProcessConfig accepts, which both start children
        ctx = cast(
            "ForkServerContext | SpawnContext", mp.get_context(self._config.method)
        )
        if self._config.method == "forkserver":
            _preload(ctx)
        with contextlib.ExitStack() as ends:
            # Closed last: it waits for the child's end of the link, which the
            # child closes as it ends, told to stop by then on an early exit
            crossing = Crossing(self._lg, self._io, self._relay, self)
            ends.callback(crossing.close)
            ends.callback(self.token._on_stop(crossing.stop_child))
            process = ctx.Process(
                target=_child,
                args=(
                    self.id,
                    self.name,
                    fn,
                    args,
                    (crossing.carried(), self._derive_lg),
                    crossing.linked,
                ),
                name=_label(self.id, self.name),
            )
            with crossing.starting():  # the arguments are pickled here
                process.start()
            crossing.handed()
            self._publish(process)
            return self._outcome(process, crossing)

    def _outcome(self, process: BaseProcess, crossing: Crossing) -> Any:
        """Wait for the child's end of the link, every frame it sent handled,
        and for it to exit. Its Report is recorded on this task as the child
        made it, and its result returned. Without one: StoppedError if this
        task's token is stopped, else ProcessExitError, read as any call's
        error is (_raised())."""
        crossing.finish()
        process.join()
        exitcode = process.exitcode
        self._release(process)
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
    task_id: int,
    name: str | None,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    lg_carry: tuple[Carried, str | None],
    linked: Linked,
) -> None:
    """The child's main: run the call as a thread task, inline, and report
    its outcome, last, on the run's link (*linked*), opened here unless a
    Chan in the arguments opened it; its token stops on a Stop frame or the
    link's end. The task logs through the logger *lg_carry* carries, derived
    with its suffix if it has one. What the parent sent before the child
    started is read before the call: the runtime's stop signals a child
    before it forces it, so a child its stop forced before it was started
    skips the call, as one whose parent is gone does."""
    _, token = open_child(linked)
    read_sent()
    task = _ThreadTask(_task_lg(*lg_carry), _report, task_id, name, fn, args, token)
    task._context.run(task._run)


def _task_lg(carried: Carried, derive_lg: str | None) -> Logger:
    """In the child: the logger of its task, the runtime's as *carried*, or
    one derived from it with the suffix *derive_lg*."""
    lg = child_lg(*carried)
    return lg if derive_lg is None else LoggerFactory.derive(lg, derive_lg)


def _report(task: _Task) -> None:
    """Send *task*'s outcome to the parent, the link's last frame, then close
    the link and stop rt-io (report_child())."""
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
