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
from typing import Protocol

from ..log import Logger
from ..log.mp.queue_listener import handle_record

THREAD_NAME = "appinfra-rt-log"


class Relay(Protocol):
    """Hands the records the children send to the runtime logger's handlers."""

    def deliver(self, payload: bytes) -> None:
        """rt-io: a record a child sent, pickled. Never raises."""

    def drained(self, timeout: float) -> bool:
        """Wait until every record delivered before this call is handled,
        for *timeout* seconds at most: True if they are."""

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

    def drained(self, timeout: float) -> bool:
        """True: each record was handled as it came."""
        return True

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
        # Pickled records, an Event a drained() waits on, or None to end
        self._records: queue.SimpleQueue[bytes | threading.Event | None] = (
            queue.SimpleQueue()
        )
        self._lock = threading.Lock()  # guards _thread and _closed
        self._thread: threading.Thread | None = None
        self._closed = False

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

    def drained(self, timeout: float) -> bool:
        """Wait for the records queued so far, behind which a marker goes,
        under the lock: a close() then queues its end after the marker, or
        this sees the relay closed. Closed, the thread ends once it has
        handled the records queued before the end, so this waits for it:
        close() may have stopped waiting first, or not waited at all."""
        with self._lock:
            thread, closed = self._thread, self._closed
            if thread is None:
                return True  # none delivered
            if not closed:
                done = threading.Event()
                self._records.put(done)
        if closed:
            thread.join(timeout)
            return not thread.is_alive()
        return done.wait(timeout)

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
        """Thread: handle each record, and set each marker, in order."""
        while (item := self._records.get()) is not None:
            if isinstance(item, threading.Event):
                item.set()
            else:
                _handle(self._lg, item)
            del item  # not kept, with its record, until the next one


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
        _report_failure()


def _report_failure() -> None:
    """Write the exception being handled to stderr; a failure doing so is
    dropped, as nothing is left to report it to."""
    try:
        sys.stderr.write("runtime log relay: error handling a child's record:\n")
        traceback.print_exc(file=sys.stderr)
    except Exception:
        pass
