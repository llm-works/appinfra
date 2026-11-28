# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""LogQueueListener.close(): drain, then close the queue, once; and stop()
and close() called from several threads at once."""

from __future__ import annotations

import logging
import queue as queue_module
import threading
from collections.abc import Callable
from multiprocessing import Queue
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.log.mp import LogQueueListener

# Waits on the listener end on an event; running out of this timeout is the
# failure, never the expected path.
_TIMEOUT = 5.0


def _record(i: int, msg: str | None = None) -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, "t.py", i, msg or f"r{i}", (), None)


@pytest.fixture
def queue() -> Any:
    return Queue()


@pytest.fixture
def mock_logger() -> Any:
    logger = MagicMock(spec=Logger)
    handler = MagicMock(spec=logging.Handler)
    handler.level = logging.DEBUG
    logger.handlers = [handler]
    logger._root_logger = None
    return logger


class Held:
    """A handler held on the first record until released; every record's
    message is kept in the order handled."""

    def __init__(self) -> None:
        self.handled: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, record: logging.LogRecord) -> None:
        if not self.handled:
            self.entered.set()
            self.release.wait(_TIMEOUT)
        self.handled.append(record.getMessage())


def _listening(queue: Any, logger: Any, handle: Callable[[Any], None]) -> Any:
    listener = LogQueueListener(queue, logger)
    listener._handle_record = handle
    listener.start()
    return listener


class TestClose:
    def test_records_are_handled_then_the_queue_is_closed(self, queue, mock_logger):
        handled: list[str] = []
        listener = _listening(
            queue, mock_logger, lambda r: handled.append(r.getMessage())
        )
        for i in range(3):
            queue.put(_record(i))
        assert listener.close(wait=_TIMEOUT)
        assert handled == ["r0", "r1", "r2"]
        assert queue._closed

    def test_the_caller_waits_no_longer_than_its_wait(self, queue, mock_logger):
        """The handler is held on the first record: close(wait=0) returns at
        once, unfinished, and the drain goes on to every record."""
        held = Held()
        listener = _listening(queue, mock_logger, held)
        for i in range(3):
            queue.put(_record(i))
        assert held.entered.wait(_TIMEOUT)
        assert not listener.close(wait=0)
        assert not queue._closed
        held.release.set()
        assert listener.close(wait=_TIMEOUT)  # waits for the close under way
        assert held.handled == ["r0", "r1", "r2"]
        assert queue._closed

    def test_a_second_close_starts_no_second_one(self, queue, mock_logger):
        listener = _listening(queue, mock_logger, lambda r: None)
        closes = []
        close = queue.close
        queue.close = lambda: (closes.append(1), close())
        assert listener.close(wait=_TIMEOUT)
        assert listener.close(wait=_TIMEOUT)
        assert closes == [1]

    def test_a_listener_never_started_does_not_wait_on_a_full_pipe(
        self, queue, mock_logger
    ):
        """More is queued than the pipe holds, with no reader: the feeder
        blocks on the pipe, and the close does not wait on it."""
        for i in range(4):
            queue.put(_record(i, "x" * 50_000))
        listener = LogQueueListener(queue, mock_logger)
        assert listener.close(wait=_TIMEOUT)
        assert queue._closed

    def test_a_listener_never_started_lets_the_feeder_end(self, queue, mock_logger):
        """close() starts the listener, which reads what this process queued,
        so the feeder blocked on the full pipe ends."""
        for i in range(4):
            queue.put(_record(i, "x" * 50_000))
        listener = LogQueueListener(queue, mock_logger)
        assert listener.close(wait=_TIMEOUT)
        feeder = queue._thread
        assert feeder is not None
        feeder.join(_TIMEOUT)
        assert not feeder.is_alive()

    def test_a_stop_closes_the_queue_once_the_records_are_handled(
        self, queue, mock_logger
    ):
        """The listener owns the queue: it closes it as it reads the
        sentinel, after the last record, however it was stopped."""
        handled: list[str] = []
        listener = _listening(
            queue, mock_logger, lambda r: handled.append(r.getMessage())
        )
        for i in range(3):
            queue.put(_record(i))
        listener.stop(timeout=_TIMEOUT)
        assert handled == ["r0", "r1", "r2"]
        assert queue._closed

    def test_a_sentinel_a_full_queue_refused_is_posted_by_a_later_call(
        self, mock_logger
    ):
        """A bounded queue, full when stop() runs, refuses the sentinel: stop()
        raises Full, and a later close() posts it once there is room."""
        records: Any = Queue(1)
        handled: list[str] = []
        entered, release, second = (threading.Event() for _ in range(3))

        def handle(record: logging.LogRecord) -> None:
            if not handled:
                entered.set()
                release.wait(_TIMEOUT)
            handled.append(record.getMessage())
            if len(handled) == 2:
                second.set()

        listener = _listening(records, mock_logger, handle)
        records.put(_record(0))
        assert entered.wait(_TIMEOUT)
        records.put(_record(1))  # the queue is full
        with pytest.raises(queue_module.Full):
            listener.stop(timeout=0)
        release.set()
        assert second.wait(_TIMEOUT)
        assert listener.close(wait=_TIMEOUT)
        assert handled == ["r0", "r1"]

    def test_a_closed_listener_cannot_start(self, queue, mock_logger):
        listener = LogQueueListener(queue, mock_logger)
        assert listener.close(wait=_TIMEOUT)
        with pytest.raises(RuntimeError, match="closed"):
            listener.start()


class TestStartsOnce:
    def test_a_stop_before_start_leaves_no_sentinel_behind(self, queue, mock_logger):
        """A stop with no listener running posts nothing a later listener
        would read as its own stop, ending it before the record."""
        handled: list[str] = []
        listener = LogQueueListener(queue, mock_logger)
        listener._handle_record = lambda r: handled.append(r.getMessage())
        listener.stop()
        listener.start()
        queue.put(_record(0))
        assert listener.close(wait=_TIMEOUT)
        assert handled == ["r0"]

    def test_a_stopped_listener_cannot_start_again(self, queue, mock_logger):
        """Two stops queue two sentinels: a second listener would read the
        one left over as its own stop."""
        listener = _listening(queue, mock_logger, lambda r: None)
        listener.stop(timeout=_TIMEOUT)
        with pytest.raises(RuntimeError, match="once"):
            listener.start()
        assert listener.close(wait=_TIMEOUT)


def _calling(*calls: Callable[[], Any]) -> list[BaseException]:
    """Run *calls* on threads of their own, released together; the errors
    they raised."""
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> None:
        barrier.wait(_TIMEOUT)
        try:
            call()
        except BaseException as e:  # noqa: BLE001 - reported by the caller
            errors.append(e)

    threads = [threading.Thread(target=run, args=(c,)) for c in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(_TIMEOUT)
    return errors


class TestCallsFromTheListenerThread:
    def test_a_handler_closing_its_listener_does_not_wait_on_itself(
        self, queue, mock_logger
    ):
        """close(wait=None) from a handler starts the close and returns; the
        close ends once the handler does."""
        listener = LogQueueListener(queue, mock_logger)
        returned: list[bool] = []
        called = threading.Event()

        def handle(record: logging.LogRecord) -> None:
            returned.append(listener.close(wait=None))
            called.set()

        listener._handle_record = handle
        listener.start()
        queue.put(_record(0))
        assert called.wait(_TIMEOUT)
        assert returned == [False]
        assert listener.close(wait=_TIMEOUT)
        assert queue._closed

    def test_a_handler_stopping_its_listener_does_not_raise(self, queue, mock_logger):
        listener = LogQueueListener(queue, mock_logger)
        errors: list[BaseException] = []
        called = threading.Event()

        def handle(record: logging.LogRecord) -> None:
            try:
                listener.stop()
            except BaseException as e:  # noqa: BLE001 - reported by the assert
                errors.append(e)
            called.set()

        listener._handle_record = handle
        listener.start()
        queue.put(_record(0))
        assert called.wait(_TIMEOUT)
        assert errors == []
        assert listener.close(wait=_TIMEOUT)


class TestConcurrentCalls:
    def test_stops_and_a_close_together_end_closed(self, queue, mock_logger):
        listener = _listening(queue, mock_logger, lambda r: None)
        errors = _calling(
            lambda: listener.stop(timeout=_TIMEOUT),
            lambda: listener.stop(timeout=_TIMEOUT),
            lambda: listener.close(wait=_TIMEOUT),
        )
        assert errors == []
        assert listener.close(wait=_TIMEOUT)
        assert queue._closed
