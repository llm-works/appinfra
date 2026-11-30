# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Queue listener for receiving log records from subprocesses.

This module provides a listener that runs in the parent process, receiving
log records from subprocess queue handlers and dispatching them to the
parent's logging handlers.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import sys
import threading
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from multiprocessing import Queue as QueueType

    from ..logger import Logger


def handle_record(
    logger: Logger, record: logging.LogRecord, respect_handler_level: bool = True
) -> None:
    """Dispatch *record*, logged in another process, to *logger*'s handlers:
    not logger.handle(), as the other process filtered it by level already.
    A view logger's are its root's. With *respect_handler_level*, a handler
    above the record's level skips it. A handler that fails reports it
    itself (handleError()); the others still get the record."""
    root = getattr(logger, "_root_logger", None)
    handlers = list(root.handlers if root is not None else logger.handlers)
    for handler in handlers:
        if respect_handler_level and record.levelno < handler.level:
            continue
        try:
            handler.handle(record)
        except Exception:
            handler.handleError(record)


def _report(doing: str) -> None:
    """Write the exception being handled to stderr, as the listener met it
    *doing* a record: no logger can be trusted with its own failure."""
    sys.stderr.write(f"LogQueueListener: error {doing} record:\n")
    traceback.print_exc(file=sys.stderr)


class LogQueueListener:
    """
    Receives log records from subprocesses and dispatches to handlers.

    Runs a background thread that reads from a multiprocessing.Queue and
    passes records to the specified logger's handlers.

    Usage:
        from multiprocessing import Queue
        from . import LogQueueListener

        queue = Queue()
        listener = LogQueueListener(queue, parent_logger)
        listener.start()

        # ... spawn subprocesses that use MPQueueHandler with this queue,
        # then join them ...

        listener.close()

    The queue handed to the listener is the listener's: its thread is the
    only reader, and it closes the queue when it reads the sentinel stop()
    or close() posts, after every record queued before it. close() on a
    listener never started starts it, so the records are read all the same.
    That holds for:

    - an unbounded queue, ``Queue()``: a full bounded one can refuse the
      sentinel;
    - producers stopped before the sentinel is posted, by joining the
      worker processes (a process flushes its queues as it exits), as the
      example above does. A record still in a producer's feeder thread
      then can reach the queue after it, and is not handled.

    A listener starts once. A handler that never returns holds the
    listener: close(wait) keeps returning False, and the queue stays open.

    Thread Safety:
        The listener runs in its own daemon thread. start(), stop() and
        close() may be called from any thread, several at once.
    """

    def __init__(
        self,
        log_queue: QueueType[logging.LogRecord | None],
        logger: Logger,
        respect_handler_level: bool = True,
    ) -> None:
        """
        Initialize the queue listener.

        Args:
            log_queue: multiprocessing.Queue to receive records from
            logger: Logger whose handlers will process the records
            respect_handler_level: If True, only dispatch to handlers whose
                                   level is <= record level (default True)
        """
        self._queue = log_queue
        self._logger = logger
        self._respect_handler_level = respect_handler_level
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()  # guards _thread, _closed and _stopping
        self._closed = False  # close() was called: no start() after it
        self._stopping = False  # the sentinel is posted, once

    def start(self) -> None:
        """
        Start the listener thread.

        The thread runs as a daemon, so it won't prevent process exit.
        Call close() for graceful shutdown. A listener starts once: its
        thread closes the queue as it ends.

        Raises:
            RuntimeError: If the listener was closed, or stopped.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("LogQueueListener is closed")
            self._start()

    def _start(self) -> None:
        """Start the thread, with the lock held; a running one is left as is."""
        if self._thread is not None:
            if self._thread.is_alive():
                return  # Already running
            raise RuntimeError("LogQueueListener starts once")
        self._thread = threading.Thread(
            target=self._listen, name="appinfra-lg-listen", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """
        Stop the listener once it has handled every record queued before
        the call; its thread then closes the queue. With no listener ever
        started, it does nothing.

        Args:
            timeout: Maximum seconds to wait for the thread to finish; None
                waits until it has handled every record before the sentinel
        """
        with self._lock:
            thread = self._thread
            if thread is not None:
                self._post_sentinel()
        if thread is not None:
            self._join(thread, timeout)

    def close(self, wait: float | None = 5.0) -> bool:
        """
        Stop the listener as stop() does, starting it first if it never
        was, so every record queued before the call is handled and the queue
        closed; terminal. Every call waits up to *wait* seconds.

        Args:
            wait: Maximum seconds to wait for the close; None waits until
                it is done

        Returns:
            Whether the close is done.
        """
        with self._lock:
            self._closed = True
            if self._thread is None:
                self._start()
            thread = self._thread
            self._post_sentinel()
        assert thread is not None  # _start() set it
        return self._join(thread, wait)

    def _post_sentinel(self) -> None:
        """Post the sentinel, once, with the lock held. An unbounded queue
        takes it; a queue already closed has no reader left to stop. It is
        recorded only once in, so a later call retries one a full queue
        refused."""
        if not self._stopping:
            with contextlib.suppress(ValueError, OSError):
                self._queue.put_nowait(None)
                self._stopping = True

    def _join(self, thread: threading.Thread, wait: float | None) -> bool:
        """Wait up to *wait* for *thread*, unless this is it (a handler
        stopping its own listener); whether it ended."""
        if thread is not threading.current_thread():
            thread.join(wait)
        return not thread.is_alive()

    def _listen(self) -> None:
        """
        Main listener loop - runs in background thread.

        Reads records and dispatches them to handlers until the sentinel,
        reading on through empty reads (a multiprocessing.Queue's feeder
        writes it some time after put()), or until the queue is closed under
        it. A record get() cannot decode is reported and skipped. However
        the loop ends, the thread closes the queue: this process queued
        nothing after the sentinel, so its feeder has nothing left to write.
        """
        try:
            self._read()
        finally:
            self._queue.cancel_join_thread()
            self._queue.close()

    def _read(self) -> None:
        """Handle records up to the sentinel, or until the queue is closed."""
        while True:
            try:
                record = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            except Exception:
                # multiprocessing.Queue unpickles in get(), so a bad record
                # raises here too; a closed queue is told by the flag close()
                # sets (private, but what get() itself checks), not the error
                if getattr(self._queue, "_closed", False):
                    return
                _report("decoding")
                continue
            if record is None:  # the sentinel: shutdown
                return
            try:
                self._handle_record(record)
            except Exception:  # the listener thread outlives a bad record
                _report("handling")

    def _handle_record(self, record: logging.LogRecord) -> None:
        """
        Dispatch a record to the logger's handlers.

        Args:
            record: Log record to handle
        """
        handle_record(self._logger, record, self._respect_handler_level)

    @property
    def is_alive(self) -> bool:
        """Check if the listener thread is running."""
        return self._thread is not None and self._thread.is_alive()
