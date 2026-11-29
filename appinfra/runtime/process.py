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
from multiprocessing.connection import Connection, wait
from multiprocessing.context import ForkServerContext, SpawnContext
from multiprocessing.process import BaseProcess
from typing import Any, Final, cast

from ..log import Logger, LoggerFactory
from .chan.crossing import Carried, Crossing, child_lg, close_child
from .config import ProcessConfig
from .errors import ProcessExitError, StoppedError
from .io import IO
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
    works there, with this task's id and name. Its token stops when this
    task's does, or when the parent's end of the stop connection closes, so a
    child outliving its parent stops. The outcome comes back over a second
    connection: the result, the exception with the child's traceback as a
    note (PEP 678), which, unlike a cause, survives any later pickling, as a
    done process channel's, or the stop. A child that exits without one
    fails the task with ProcessExitError, unless the task was stopped.

    The runtime's logger, *lg*, is carried to every child: the child's task
    logs through a logger of the same name, or one derived from it with
    *derive_lg*, whose records *lg* emits here. A process Chan in the
    arguments pickles, as the child starts, as a reference over a link made
    for the run, and arrives in the child as a proxy (chan/crossing.py). A
    start that meets none makes no link.
    """

    __slots__ = (
        "_lg",
        "_io",
        "_config",
        "_derive_lg",
        "_process",
        "_lock",
        "_forced",
        "_ended",
    )

    killable = True

    kind = TaskKind.PROCESS

    def __init__(
        self,
        lg: Logger,
        io: IO,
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
        child served by the runtime's *io*, its child started and forced to
        end as *config* says, its call logging through a logger derived from
        *lg* with the suffix *derive_lg*, or through *lg*'s name without one;
        see _Task."""
        super().__init__(lg, on_end, task_id, name, fn, args, token)
        self._lg = lg
        self._io = io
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
            crossing = Crossing(self._lg, self._io, ctx)
            ends.callback(crossing.close)
            # Each end is closed on any exit from the moment it is opened
            outcome_recv, outcome_send = _opened(ends, ctx.Pipe(duplex=False))
            stop_recv, stop_send = _opened(ends, ctx.Pipe(duplex=False))
            ends.callback(self.token._on_stop(functools.partial(_signal, stop_send)))
            lg_carry = (crossing.carry(), self._derive_lg)
            process = ctx.Process(
                target=_child,
                args=(self.id, self.name, fn, args, lg_carry, stop_recv, outcome_send),
                name=_label(self.id, self.name),
            )
            with crossing.starting():  # the arguments are pickled here
                process.start()
            crossing.handed()
            self._publish(process)
            # The child has its copies: EOF on either side means the other end
            # is gone
            stop_recv.close()
            outcome_send.close()
            return self._outcome(process, outcome_recv)

    def _outcome(self, process: BaseProcess, outcome: Connection) -> Any:
        """Wait for the child to report its outcome or exit. A report is
        recorded on this task as the child made it, and its result returned.
        Without one: StoppedError if this task's token is stopped, else
        ProcessExitError, read as any call's error is (_raised())."""
        wait([outcome, process.sentinel])
        payload: bytes | None = None
        if outcome.poll():
            with contextlib.suppress(EOFError, OSError):
                payload = outcome.recv_bytes()
        process.join()
        exitcode = process.exitcode
        self._release(process)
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


def _opened(
    ends: contextlib.ExitStack, pair: tuple[Connection, Connection]
) -> tuple[Connection, Connection]:
    """*pair*, each end closed when *ends* exits."""
    for end in pair:
        ends.callback(end.close)
    return pair


def _signal(stop: Connection) -> None:
    """Stop callback: tell the child to stop. A write that never waits for the
    reader; a child already gone, or a connection closed meanwhile, needs no
    signal."""
    with contextlib.suppress(OSError, ValueError):
        stop.send_bytes(b"")


def _child(
    task_id: int,
    name: str | None,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    lg_carry: tuple[Carried, str | None],
    stop: Connection,
    outcome: Connection,
) -> None:
    """The child's main: run the call as a thread task, inline, and send its
    outcome; its token stops on a signal or EOF on *stop*. The task logs
    through the logger *lg_carry* carries, derived with its suffix if it has
    one. A signal sent before the child started is read here, before the
    call, not left to the listener thread to win the race against it: the
    runtime's stop signals a child before it forces it, so a child its stop
    forced before it was started skips the call. The run's link, if a Chan
    in the arguments opened one, closes before the outcome is sent: what its
    proxies posted reaches the parent first."""
    token = StopToken()
    if stop.poll(0):  # a signal, or EOF: the parent is gone
        token.stop()
    threading.Thread(
        target=_stop_on_signal, args=(stop, token), name="stop", daemon=True
    ).start()
    report = functools.partial(_report, outcome=outcome)
    task = _ThreadTask(_task_lg(*lg_carry), report, task_id, name, fn, args, token)
    task._context.run(task._run)


def _task_lg(carried: Carried, derive_lg: str | None) -> Logger:
    """In the child: the logger of its task, the runtime's as *carried*, or
    one derived from it with the suffix *derive_lg*."""
    lg = child_lg(*carried)
    return lg if derive_lg is None else LoggerFactory.derive(lg, derive_lg)


def _stop_on_signal(stop: Connection, token: StopToken) -> None:
    """Stop *token* once the parent signals or its end of *stop* closes."""
    with contextlib.suppress(EOFError, OSError):
        stop.recv_bytes()
    token.stop()


def _report(task: _Task, outcome: Connection) -> None:
    """Close the run's link, if one was opened, then send *task*'s outcome
    to the parent: pickled, once the bytes unpickle here; else a
    RuntimeError naming why, in place of its result and error. An error
    carries its traceback in the child as a note."""
    close_child()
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
        failure = RuntimeError(f"task {task.id} ended unpicklable: {e!r}")
        if note is not None:
            failure.add_note(note)
        payload = pickle.dumps((None, failure, False))
    outcome.send_bytes(payload)
