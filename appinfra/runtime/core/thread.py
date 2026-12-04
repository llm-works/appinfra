# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task whose call runs on a thread of its own."""

from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..errors import StoppedError, TaskKilled
from ..stop import StopToken
from .task import TaskKind, _label, _Task

# PyThreadState_SetAsyncExc, under two signatures. _raise_in raises an
# exception in the thread with that id, at its next step of Python code.
# _take_back passes it NULL, which a py_object cannot be (None is an object):
# one that has not been raised yet is dropped
_raise_in = ctypes.PYFUNCTYPE(ctypes.c_int, ctypes.c_ulong, ctypes.py_object)(
    ("PyThreadState_SetAsyncExc", ctypes.pythonapi)
)
_take_back = ctypes.PYFUNCTYPE(ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p)(
    ("PyThreadState_SetAsyncExc", ctypes.pythonapi)
)


class _ThreadTask(_Task):
    """Calls a function on a daemon thread of its own. Its stop does not
    interrupt it: the function sees its token and returns. Its hard stop
    raises TaskKilled in the function while it runs."""

    __slots__ = ("_thread", "_finished", "_kill_lock", "_killed", "_calling")

    kind = TaskKind.THREAD

    stop_signals = (StoppedError, TaskKilled)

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
        """Initialize task; see _Task."""
        super().__init__(lg, on_end, task_id, name, fn, args, token)
        self._thread: threading.Thread | None = None
        # Set by _run() as its last step. Thread.is_alive() on Python 3.13+
        # stays True until the OS thread handle is marked done, after the GIL
        # is released, so it alone can report an ended call as running
        self._finished = False
        # The hard stop. Under _kill_lock: _killed, set by the one
        # hard_stop() that counts, and _calling, the id of the thread while
        # the function runs on it, which is when TaskKilled may be raised
        self._kill_lock = threading.Lock()
        self._killed = False
        self._calling = 0

    def launch(self) -> None:
        """Start the task's thread."""
        self._thread = threading.Thread(
            target=self._context.run,
            args=(self._run,),
            name=_label(self.id, self.name),
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        """Thread target: call the function, unless its token is stopped already."""
        try:
            if self.token.is_set():
                self.stopped = True
            else:
                self._call()
            self._end()
        finally:
            # Last, so the outcome is settled before is_running() reports the
            # end
            self._finished = True
            # A failure's traceback reaches this frame, its callee's linking
            # back to it: it keeps nothing of the task
            del self

    def _begin(self) -> bool:
        """Open the function's call to a hard stop; False if one came already."""
        with self._kill_lock:
            if self._killed:
                return False
            self._calling = threading.get_ident()
            return True

    def _call(self) -> None:
        """Call the function and record its outcome, unless a hard stop came first."""
        settled = False
        fn: Callable[..., Any] | None = None
        args: tuple[Any, ...] = ()
        try:
            if self._begin():
                try:
                    fn, args = self._take_call()
                    self.result = fn(*args)
                except BaseException as e:
                    self._raised(e)
            else:
                self.stopped = True
            settled = True
            self._close()
        except TaskKilled as e:
            # Raised around the function. No lock from here on: it may have
            # come with _kill_lock held, which then stays held, and nothing
            # takes it again once _killed is set (hard_stop())
            self._calling = 0
            if not settled:
                # Before the call, or as its outcome was recorded: the hard
                # stop is the outcome
                self._fn, self._args = None, ()
                self.result, self.exception, self.exception_tb = None, None, None
                self._raised(e)
        finally:
            # A failure's traceback reaches this frame, its callee's linking
            # back to it: it keeps nothing of the task or the call
            del self, fn, args

    def _close(self) -> None:
        """Close the call to a hard stop, taking back one not yet raised."""
        ident = self._calling
        with self._kill_lock:
            self._calling = 0
            killed = self._killed
        if killed:
            _take_back(ident, None)

    def cancel(self) -> None:
        """Stop the task's token; the function sees it and returns."""
        self.token.stop()

    def hard_stop(self) -> None:
        """Stop the task's token and raise TaskKilled in the function, if running."""
        try:
            self.token.stop()
        finally:
            self._kill()

    def _kill(self) -> None:
        """Raise TaskKilled in the function, if it is running, once."""
        if self._killed:  # before the lock: see _call()
            return
        with self._kill_lock:
            if self._killed:
                return
            self._killed = True
            if self._calling:
                _raise_in(self._calling, TaskKilled)

    def join(self, timeout: float | None = None) -> bool:
        """Join the task's thread up to *timeout* seconds; False if still running."""
        thread = self._thread
        if thread is threading.current_thread():
            raise RuntimeError(f"task {self.id} cannot wait for itself")
        if thread is not None:
            thread.join(timeout)
        return not self.is_running()

    def is_running(self) -> bool:
        """True while the task's thread has not finished the call."""
        thread = self._thread
        return thread is not None and not self._finished and thread.is_alive()
