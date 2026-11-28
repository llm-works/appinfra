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

    The queue handed to the listener is the listener's to close: close()
    handles every record in the queue when it is called, then closes it.
    That holds for:

    - an unbounded queue, ``Queue()``: a full bounded one can refuse the
      sentinel;
    - producers that start after the listener and are stopped before
      close() by joining the worker processes (a process flushes its
      queues as it exits), as the example above does.

    A record still in a producer's feeder thread when close() runs, or put
    once the listener has stopped, is not handled, and can keep that
    producer's feeder, and so its exit, from finishing. A listener starts
    once. A handler that never returns holds the close: close(wait) keeps
    returning False, and the queue stays open.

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
        self._stop_event = threading.Event()
        # stop() queued its sentinel: the listener reads on until it arrives
        self._sentinel_queued = False
        self._lock = threading.Lock()  # guards _thread and _closer
        self._closer: threading.Thread | None = None  # set by the first close()

    def start(self) -> None:
        """
        Start the listener thread.

        The thread runs as a daemon, so it won't prevent process exit.
        Call close() for graceful shutdown. A listener starts once: a second
        one would read a sentinel left by a concurrent stop() as its own.

        Raises:
            RuntimeError: If the listener was closed, or stopped.
        """
        with self._lock:
            if self._closer is not None:
                raise RuntimeError("LogQueueListener is closed")
            if self._thread is not None:
                if self._thread.is_alive():
                    return  # Already running
                raise RuntimeError("LogQueueListener starts once")
            self._thread = threading.Thread(target=self._listen, daemon=True)
            self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """
        Stop the listener thread gracefully.

        Sends a sentinel value to unblock the queue.get() and waits for
        the thread to finish. The queue stays open: close() closes it.
        Called from the listener thread (a handler), it does not wait: the
        thread ends once the handler returns. With no listener running, it
        does nothing.

        Args:
            timeout: Maximum seconds to wait for thread to finish; None
                waits until it has handled every record before the sentinel
        """
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                # The queue might be full or closed. Whether the sentinel went
                # in is set before the stop: a listener that sees the stop
                # also sees whether to wait for the sentinel
                with contextlib.suppress(Exception):
                    self._queue.put_nowait(None)
                    self._sentinel_queued = True
                self._stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def close(self, wait: float | None = 5.0) -> bool:
        """
        Stop the listener once it has handled every record a stopped
        producer queued (see the class docstring), then close the queue;
        terminal. The first call starts the close on a thread of its own;
        every call waits for it up to *wait* seconds, except one from the
        listener thread (a handler), as the close waits for that thread.

        Args:
            wait: Maximum seconds to wait for the close; None waits until
                it is done

        Returns:
            Whether the close is done.
        """
        with self._lock:
            if self._closer is None:
                self._closer = threading.Thread(
                    target=self._close, name="log-queue-close", daemon=True
                )
                self._closer.start()
            closer, thread = self._closer, self._thread
        if thread is not threading.current_thread():  # a handler cannot wait on it
            closer.join(wait)
        return not closer.is_alive()

    def _close(self) -> None:
        """Drain the listener, then close the queue without waiting on its
        feeder: it holds only sentinels, of no use once nothing reads."""
        self.stop(timeout=None)
        self._queue.cancel_join_thread()
        self._queue.close()

    def _listen(self) -> None:
        """
        Main listener loop - runs in background thread.

        Continuously reads from the queue and dispatches records to handlers.
        Exits on the sentinel stop() posts, once every record queued before it
        is handled, reading on through empty reads until it arrives (a
        multiprocessing.Queue's feeder writes it some time after put()); or,
        stopped with no sentinel queued (the queue was full or closed), once
        the queue is empty; or once the queue is closed under it. A record
        get() cannot decode is reported and skipped.
        """
        while True:
            try:
                record = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set() and not self._sentinel_queued:
                    break
                continue
            except Exception:
                # multiprocessing.Queue unpickles in get(), so a bad record
                # raises here too; a closed queue is told by the flag close()
                # sets (private, but what get() itself checks), not the error
                if getattr(self._queue, "_closed", False):
                    break
                _report("decoding")
                continue
            if record is None:  # the sentinel: shutdown
                break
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
        # Use logger.handle() which respects the logger's level and calls handlers
        # But we want to use the logger's handlers directly to avoid level filtering
        # since the record was already filtered in the subprocess
        for handler in self._get_handlers():
            if self._respect_handler_level and record.levelno < handler.level:
                continue
            try:
                handler.handle(record)
            except Exception:
                handler.handleError(record)

    def _get_handlers(self) -> list[logging.Handler]:
        """
        Get handlers to dispatch to.

        For view loggers (those with _root_logger), uses the root's handlers.

        Returns:
            List of handlers to use
        """
        root = getattr(self._logger, "_root_logger", None)
        if root is not None:
            return list(root.handlers)
        return list(self._logger.handlers)

    @property
    def is_alive(self) -> bool:
        """Check if the listener thread is running."""
        return self._thread is not None and self._thread.is_alive()
