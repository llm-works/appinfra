# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task whose call runs on a thread of its own."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..stop import StopSignal
from .task import TaskKind, _label, _Task


class _ThreadTask(_Task):
    """Calls a function on a daemon thread of its own. Nothing interrupts a
    thread: the function sees its stop and returns. One that does not is
    left running, and declared lost by the runtime."""

    __slots__ = ("_thread", "_finished")

    kind = TaskKind.THREAD
    claims_start = True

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
        """Initialize task; see _Task."""
        super().__init__(lg, on_end, task_id, name, fn, args, stop)
        self._thread: threading.Thread | None = None
        # Set by _run() as its last step. Thread.is_alive() on Python 3.13+
        # stays True until the OS thread handle is marked done, after the GIL
        # is released, so it alone can report an ended call as running
        self._finished = False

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
        """Thread target: call the function, unless its stop is set already."""
        fn: Callable[..., Any] | None = None
        args: tuple[Any, ...] = ()
        try:
            call = self._start_call()
            if isinstance(call, tuple):
                fn, args = call
                try:
                    self.result = fn(*args)
                except BaseException as e:
                    self._raised(e)
                self._end()
            elif call:  # its stop came first
                self.stopped = True
                self._end()
            # Else a kill came first, and has ended the task
        finally:
            # Last, so the outcome is settled before is_running() reports the
            # end
            self._finished = True
            # A failure's traceback reaches this frame, its callee's linking
            # back to it: it keeps nothing of the task or the call
            del self, fn, args

    def discard(self) -> None:
        """_Task.discard(): end here, with no thread started."""
        if self._start_call():  # its stop is set: no call; True unless a kill ended it
            self.stopped = True
            self._end()

    def cancel(self) -> None:
        """Set the task's stop; the function sees it and returns."""
        self.stop.set()

    def hard_stop(self) -> None:
        """As cancel(): nothing ends a thread but its function's return."""
        self.stop.set()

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
