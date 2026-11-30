# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Where the records a process task's child logs are handled in the parent.

A child sends each record, pickled, as a Log frame on its run's link; rt-io
delivers it to the runtime's relay, which hands it to the runtime logger's
handlers (handle_record()). Those handlers do I/O (a console, a file, a
database), so where they run is a choice (ProcessConfig.logs):

- "thread", ThreadRelay, the default: one thread for every child of the
  runtime, started once one logs. rt-io only queues; a handler that waits
  holds the records alone, never the links.
- "rt-io", InlineRelay: on rt-io, no thread. A handler that waits holds
  every link and timer of the process while it does.

Internal: the runtime and its process tasks use it."""

from __future__ import annotations

import pickle
import queue
import sys
import threading
import traceback
from collections.abc import Callable
from typing import Protocol

from ..log import Logger
from ..log.mp.queue_listener import handle_record

THREAD_NAME = "appinfra-rt-log"


class Relay(Protocol):
    """Hands the records the children send to the runtime logger's handlers."""

    def deliver(self, payload: bytes) -> None:
        """rt-io: a record a child sent, pickled. Never raises."""

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Call *fn* once every record delivered before this call is
        handled: on the relay's thread, or now, on the caller's. Never waits;
        *fn* must not either."""

    def close(self, timeout: float) -> None:
        """Handle what was delivered, waiting for it *timeout* seconds at
        most; records delivered after it are dropped."""


class InlineRelay:
    """Handles each record as it is delivered, on rt-io."""

    def __init__(self, lg: Logger) -> None:
        """A relay to *lg*'s handlers."""
        self._lg = lg
        self._closed = False

    def deliver(self, payload: bytes) -> None:
        """Handle the record now; dropped once the relay is closed."""
        if not self._closed:
            _handle(self._lg, payload)

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Call *fn* now: each record was handled as it came."""
        _call(fn)

    def close(self, timeout: float) -> None:
        """Drop what comes after; a record being handled, on rt-io, ends
        as it would."""
        self._closed = True


class ThreadRelay:
    """Handles the records on a thread of its own, in the order delivered;
    the thread starts with the first record."""

    def __init__(self, lg: Logger) -> None:
        """A relay to *lg*'s handlers, its thread not started."""
        self._lg = lg
        # Pickled records, an after_drained() callback, or None to end
        self._records: queue.SimpleQueue[bytes | Callable[[], None] | None] = (
            queue.SimpleQueue()
        )
        self._lock = threading.Lock()  # guards _thread, _closed and _finished
        self._thread: threading.Thread | None = None
        self._closed = False
        self._finished = False  # the thread has handled its last record

    def deliver(self, payload: bytes) -> None:
        """Queue the record, starting the thread on the first; dropped once
        the relay is closed."""
        with self._lock:
            if self._closed:
                return
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name=THREAD_NAME, daemon=True
                )
                self._thread.start()
        self._records.put(payload)

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Queue *fn* behind the records queued so far, under the lock: the
        thread calls it in order, or, past close()'s end, as it finishes.
        Called now if no record was ever delivered, or the thread has
        finished."""
        with self._lock:
            now = self._thread is None or self._finished
            if not now:
                self._records.put(fn)
        if now:
            _call(fn)

    def close(self, timeout: float) -> None:
        """End the thread once it has handled what was queued; drop what
        comes after. From a handler, on the relay's own thread, it does not
        wait: the thread ends once the handler returns."""
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            self._records.put(None)
            if thread is not threading.current_thread():
                thread.join(timeout)

    def _run(self) -> None:
        """Thread: handle each record, and call each after_drained()
        callback, in order, until close()'s end; then the callbacks queued
        behind it. A record behind it, delivered as the relay closed, is
        dropped."""
        while (item := self._records.get()) is not None:
            if isinstance(item, bytes):
                _handle(self._lg, item)
            else:
                _call(item)
            del item  # not kept, with its record, until the next one
        with self._lock:
            self._finished = True
        while True:
            try:
                item = self._records.get_nowait()
            except queue.Empty:
                return
            if item is not None and not isinstance(item, bytes):
                _call(item)


def relay(lg: Logger, logs: str) -> Relay:
    """The relay to *lg*'s handlers *logs* names (ProcessConfig.logs): on a
    thread of its own ("thread"), or on rt-io ("rt-io")."""
    return ThreadRelay(lg) if logs == "thread" else InlineRelay(lg)


def _handle(lg: Logger, payload: bytes) -> None:
    """Hand the record *payload* pickles to *lg*'s handlers. One that cannot
    be unpickled here (a class only the child imports) is dropped, logged.
    A failure escaping the handlers is written to stderr, not to *lg*, whose
    handlers just failed: the relay goes on to the next record."""
    try:
        try:
            record = pickle.loads(payload)
        except Exception as e:
            lg.warning(
                "child log record dropped: cannot be decoded", extra={"exception": e}
            )
            return
        handle_record(lg, record)
    except Exception:
        _report_failure("handling a child's record")


def _call(fn: Callable[[], None]) -> None:
    """Call *fn*, an after_drained() callback; a failure is written to
    stderr, as a record's: the relay goes on."""
    try:
        fn()
    except Exception:
        _report_failure("in an after_drained() callback")


def _report_failure(doing: str) -> None:
    """Write the exception being handled, met *doing*, to stderr; a failure
    doing so is dropped, as nothing is left to report it to."""
    try:
        sys.stderr.write(f"runtime log relay: error {doing}:\n")
        traceback.print_exc(file=sys.stderr)
    except Exception:
        pass
