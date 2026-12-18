# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Where the records a process task's child logs are handled in the parent:
on one thread of the runtime's own, never on rt-io, which a handler would
hold. Internal."""

from __future__ import annotations

import pickle
import queue
import threading
from collections.abc import Callable
from typing import Protocol

from ..log import Logger
from ..log.mp.carry import handle_record

THREAD_NAME = "appinfra-rt-log"


class Relay(Protocol):
    """Hands the records the children send to the runtime logger's handlers."""

    def deliver(self, payload: bytes) -> None:
        """rt-io: a record a child sent, pickled. Never raises."""

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Call *fn* once every record delivered so far is handled; never waits.
        Dropped once the relay is closed."""

    def close(self, timeout: float) -> None:
        """Handle what was delivered, within *timeout* seconds; drop the rest."""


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
        self._lock = threading.Lock()  # guards _thread and _closed
        self._thread: threading.Thread | None = None
        self._closed = False

    def deliver(self, payload: bytes) -> None:
        """Queue the record, starting the thread on the first; dropped once closed."""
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
        """Call *fn* after the records queued so far, or now with no thread
        started; dropped once closed."""
        with self._lock:
            if self._closed:
                return
            now = self._thread is None
            if not now:
                self._records.put(fn)
        if now:
            fn()

    def close(self, timeout: float) -> None:
        """End the thread once it has handled what was queued; drop the rest."""
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            self._records.put(None)
            if thread is not threading.current_thread():
                thread.join(timeout)

    def _run(self) -> None:
        """Thread: handle records and after_drained() callbacks, in order."""
        while (item := self._records.get()) is not None:
            if isinstance(item, bytes):
                _handle(self._lg, item)
            else:
                item()
            del item  # not kept, with its record, until the next one


def _handle(lg: Logger, payload: bytes) -> None:
    """Hand the record *payload* pickles to *lg*'s handlers."""
    try:
        record = pickle.loads(payload)
    except Exception as e:
        lg.warning(
            "child log record dropped: cannot be decoded", extra={"exception": e}
        )
        return
    handle_record(lg, record)
