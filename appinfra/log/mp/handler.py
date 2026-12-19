# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The handler of a runtime process task's child logger: each record made
safe to pickle, then put on the sink that sends it to the parent. Internal."""

from __future__ import annotations

import logging
import sys
import traceback
from typing import Any, Protocol


class Sink(Protocol):
    """Where a child's records go: put() may wait for room, and orders the
    records of several threads itself."""

    def put(self, record: logging.LogRecord) -> None:
        """Take *record*, prepared for pickling."""


class SinkHandler(logging.Handler):
    """
    Puts each record on its sink, prepared for pickling.

    Unlike Python's standard QueueHandler, this handler properly handles:
    - Exception tracebacks (formatted to string before pickling)
    - appinfra's __infra__extra with exception objects
    - Format arguments that may not be picklable
    """

    def __init__(self, sink: Sink) -> None:
        """The handler putting records on *sink*."""
        super().__init__()
        self.sink = sink

    def handle(self, record: logging.LogRecord) -> bool:
        """Handler.handle() without the handler's lock: the sink may wait for
        room, and a thread logging meanwhile must not wait on the lock."""
        rv = self.filter(record)
        if isinstance(rv, logging.LogRecord):
            record = rv
        if rv:
            self.emit(record)
        return bool(rv)

    def emit(self, record: logging.LogRecord) -> None:
        """Put *record* on the sink, prepared for pickling."""
        try:
            prepared = self._prepare(record)
            self.sink.put(prepared)
        except Exception:
            self.handleError(record)

    def _prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        """
        Prepare a record for cross-process pickling.

        This method:
        1. Formats exception tracebacks to strings (tracebacks aren't picklable)
        2. Handles exception objects in __infra__extra
        3. Formats message arguments into the message string

        Args:
            record: Log record to prepare

        Returns:
            Prepared log record safe for pickling
        """
        # Format exception to string while we have the traceback context
        if record.exc_info:
            record.exc_text = self._format_exc_info(record.exc_info)
            record.exc_info = None

        # Handle exception in __infra__extra (appinfra's extra={"exception": e} pattern)
        self._prepare_infra_extra(record)

        # Format args into message (args might contain unpicklable objects)
        try:
            record.msg = record.getMessage()
            record.args = None
        except Exception:
            # If getMessage() fails, keep original msg and clear args
            record.args = None

        return record

    def _prepare_infra_extra(self, record: logging.LogRecord) -> None:
        """
        Prepare __infra__extra dict for pickling.

        Converts exception objects to formatted strings. Handles:
        - The standard "exception" key (renamed to "exception_formatted")
        - Any other keys containing exceptions (converted in-place)
        - Nested dicts, lists, tuples, and sets containing exceptions
        - Cyclic container references (replaced with a placeholder)

        Args:
            record: Log record to modify in place
        """
        extra = getattr(record, "__infra__extra", None)
        if extra is None:
            return

        # Recursively sanitize to handle exceptions anywhere in the structure
        extra = self._sanitize_for_pickle(extra, set())
        setattr(record, "__infra__extra", extra)

    def _sanitize_for_pickle(self, obj: Any, seen: set[int]) -> Any:
        """
        Recursively sanitize an object for pickling.

        Converts BaseException instances to formatted strings.
        Handles dicts, lists, tuples, and sets. Detects cycles to prevent
        infinite recursion on self-referential structures.

        Args:
            obj: Object to sanitize
            seen: Set of object ids already visited (for cycle detection)

        Returns:
            Sanitized object safe for pickling
        """
        if isinstance(obj, BaseException):
            return self._format_exception_in_context(obj)

        # Opaque types with a preferred string form (e.g., sqlalchemy URL)
        # must be coerced before the tuple branch below would otherwise
        # destructure them positionally.
        from ..serialize import coerce_leaf

        coerced = coerce_leaf(obj)
        if coerced is not obj:
            return coerced

        # Cycle detection for mutable container types
        if isinstance(obj, (dict, list, set)):
            if id(obj) in seen:
                return "<cyclic reference>"
            seen = seen | {id(obj)}

        if isinstance(obj, dict):
            return self._sanitize_dict(obj, seen)
        if isinstance(obj, list):
            return [self._sanitize_for_pickle(item, seen) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self._sanitize_for_pickle(item, seen) for item in obj)
        if isinstance(obj, set):
            return {self._sanitize_for_pickle(item, seen) for item in obj}
        return obj

    def _sanitize_dict(self, obj: dict[Any, Any], seen: set[int]) -> dict[Any, Any]:
        """Sanitize a dict, handling the special 'exception' key rename."""
        result = {}
        for key, value in obj.items():
            sanitized = self._sanitize_for_pickle(value, seen)
            if key == "exception" and isinstance(value, BaseException):
                # Find a unique key to avoid overwriting existing entries
                new_key = "exception_formatted"
                suffix = 1
                while new_key in result or new_key in obj:
                    new_key = f"exception_formatted_{suffix}"
                    suffix += 1
                result[new_key] = sanitized
            else:
                result[key] = sanitized
        return result

    def _format_exc_info(
        self, exc_info: tuple[type, BaseException, Any] | tuple[None, None, None]
    ) -> str:
        """
        Format exc_info tuple to string.

        Args:
            exc_info: Exception info tuple from sys.exc_info()

        Returns:
            Formatted traceback string
        """
        if exc_info[0] is None:
            return ""
        return "".join(traceback.format_exception(*exc_info))

    def _format_exception_in_context(self, exc: BaseException) -> str:
        """
        Format an exception with traceback if we're in the exception context.

        If the exception is the current exception being handled, we can get
        its full traceback. Otherwise, we just format the exception itself.

        Args:
            exc: Exception to format

        Returns:
            Formatted exception string, with traceback if available
        """
        # Check if this exception is the one currently being handled
        current_exc_info = sys.exc_info()
        if current_exc_info[1] is exc:
            return "".join(traceback.format_exception(*current_exc_info))

        # Not the current exception - format without traceback
        return f"{exc.__class__.__name__}: {exc}"

    def close(self) -> None:
        """Close the handler."""
        self.acquire()
        try:
            super().close()
        finally:
            self.release()
