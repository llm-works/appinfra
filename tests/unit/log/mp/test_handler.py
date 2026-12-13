# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for SinkHandler: records prepared for pickling, put on a sink."""

import logging
import pickle
import sys
from unittest.mock import MagicMock

import pytest

from appinfra.log.mp.handler import SinkHandler


@pytest.fixture(autouse=True)
def reset_level_manager():
    """Reset LogLevelManager singleton before and after each test."""
    from appinfra.log import LogLevelManager

    LogLevelManager.reset_instance()
    yield
    LogLevelManager.reset_instance()


@pytest.fixture
def sink():
    """A sink taking anything."""
    return MagicMock()


@pytest.fixture
def handler(sink):
    """A SinkHandler on *sink*."""
    return SinkHandler(sink)


@pytest.fixture
def log_record():
    """Create a basic log record for testing."""
    return logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/file.py",
        lineno=42,
        msg="Test message",
        args=(),
        exc_info=None,
    )


class TestSinkHandlerInit:
    """Test SinkHandler initialization."""

    def test_basic_initialization(self, sink):
        """Test handler initializes with its sink."""
        handler = SinkHandler(sink)
        assert handler.sink is sink

    def test_inherits_from_handler(self, handler):
        """Test handler inherits from logging.Handler."""
        assert isinstance(handler, logging.Handler)


class TestSinkHandlerEmit:
    """Test SinkHandler.emit() method."""

    def test_emit_handles_exception_gracefully(self, handler, log_record):
        """Test emit handles sink errors without raising."""
        handler.sink.put_nowait.side_effect = Exception("sink failed")

        # Should not raise
        handler.emit(log_record)


class TestSinkHandlerPrepare:
    """Test SinkHandler._prepare() method."""

    def test_prepare_clears_exc_info(self, handler, log_record):
        """Test prepare clears exc_info after formatting."""
        try:
            raise ValueError("test error")
        except ValueError:
            log_record.exc_info = sys.exc_info()

        prepared = handler._prepare(log_record)

        assert prepared.exc_info is None
        assert prepared.exc_text is not None
        assert "ValueError" in prepared.exc_text
        assert "test error" in prepared.exc_text

    def test_prepare_formats_infra_extra_exception(self, handler, log_record):
        """Test prepare handles exception in __infra__extra."""
        try:
            raise RuntimeError("extra exception")
        except RuntimeError as e:
            setattr(log_record, "__infra__extra", {"exception": e, "key": "value"})

            prepared = handler._prepare(log_record)
            extra = getattr(prepared, "__infra__extra")

            assert "exception" not in extra
            assert "exception_formatted" in extra
            assert "RuntimeError" in extra["exception_formatted"]
            assert extra["key"] == "value"

    def test_prepare_preserves_other_infra_attrs(self, handler, log_record):
        """Test prepare preserves __infra__pathnames and __infra__linenos."""
        setattr(log_record, "__infra__pathnames", ["/a.py", "/b.py"])
        setattr(log_record, "__infra__linenos", [10, 20])
        setattr(log_record, "__infra__extra", {"key": "value"})

        prepared = handler._prepare(log_record)

        assert getattr(prepared, "__infra__pathnames") == ["/a.py", "/b.py"]
        assert getattr(prepared, "__infra__linenos") == [10, 20]

    def test_prepare_handles_getMessage_failure(self, handler, log_record):
        """Test prepare handles getMessage failure gracefully."""
        log_record.msg = "Format: %s %s"
        log_record.args = ("only_one",)  # Missing argument

        # Should not raise, just clear args
        prepared = handler._prepare(log_record)
        assert prepared.args is None

    def test_prepare_handles_exception_in_non_standard_key(self, handler, log_record):
        """Test prepare handles exception in non-standard key (not 'exception')."""
        import pickle

        exc = ValueError("test error")
        setattr(log_record, "__infra__extra", {"error": exc, "key": "value"})

        prepared = handler._prepare(log_record)
        extra = getattr(prepared, "__infra__extra")

        # Non-standard key should be converted in-place (not renamed)
        assert "error" in extra
        assert isinstance(extra["error"], str)
        assert "ValueError" in extra["error"]
        assert extra["key"] == "value"

        # Should be picklable
        pickled = pickle.dumps(prepared)
        unpickled = pickle.loads(pickled)
        assert "ValueError" in getattr(unpickled, "__infra__extra")["error"]

    def test_prepare_handles_nested_exception(self, handler, log_record):
        """Test prepare handles exception nested in dict."""
        import pickle

        exc = RuntimeError("nested error")
        setattr(log_record, "__infra__extra", {"context": {"exc": exc}})

        prepared = handler._prepare(log_record)
        extra = getattr(prepared, "__infra__extra")

        assert isinstance(extra["context"]["exc"], str)
        assert "RuntimeError" in extra["context"]["exc"]

        # Should be picklable
        pickled = pickle.dumps(prepared)
        unpickled = pickle.loads(pickled)
        assert "RuntimeError" in getattr(unpickled, "__infra__extra")["context"]["exc"]

    def test_prepare_handles_exception_in_list(self, handler, log_record):
        """Test prepare handles exception in list."""
        import pickle

        exc1 = KeyError("key1")
        exc2 = KeyError("key2")
        setattr(log_record, "__infra__extra", {"errors": [exc1, exc2]})

        prepared = handler._prepare(log_record)
        extra = getattr(prepared, "__infra__extra")

        assert len(extra["errors"]) == 2
        assert all(isinstance(e, str) for e in extra["errors"])
        assert "key1" in extra["errors"][0]
        assert "key2" in extra["errors"][1]

        # Should be picklable
        pickled = pickle.dumps(prepared)
        pickle.loads(pickled)

    def test_prepare_handles_exception_in_tuple_and_set(self, handler, log_record):
        """Test prepare handles exceptions in tuple and set."""
        import pickle

        exc_tuple = ValueError("tuple error")
        exc_set = RuntimeError("set error")
        setattr(
            log_record,
            "__infra__extra",
            {"tuple_errors": (exc_tuple,), "set_errors": {exc_set}},
        )

        prepared = handler._prepare(log_record)
        extra = getattr(prepared, "__infra__extra")

        assert isinstance(extra["tuple_errors"], tuple)
        assert isinstance(extra["tuple_errors"][0], str)
        assert "ValueError" in extra["tuple_errors"][0]

        assert isinstance(extra["set_errors"], set)
        assert all(isinstance(e, str) for e in extra["set_errors"])

        # Should be picklable
        pickled = pickle.dumps(prepared)
        pickle.loads(pickled)

    def test_prepare_handles_cyclic_reference(self, handler, log_record):
        """Test prepare handles cyclic references without infinite recursion."""
        import pickle

        # Create a cyclic structure
        cyclic_dict: dict = {"key": "value"}
        cyclic_dict["self"] = cyclic_dict

        setattr(log_record, "__infra__extra", cyclic_dict)

        # Should not hang or raise RecursionError
        prepared = handler._prepare(log_record)
        extra = getattr(prepared, "__infra__extra")

        assert extra["key"] == "value"
        assert extra["self"] == "<cyclic reference>"

        # Should be picklable
        pickled = pickle.dumps(prepared)
        pickle.loads(pickled)


class TestSinkHandlerFormatException:
    """Test exception formatting methods."""

    def test_format_exc_info_with_traceback(self, handler):
        """Test _format_exc_info formats full traceback."""
        try:
            raise ValueError("test")
        except ValueError:
            exc_info = sys.exc_info()
            result = handler._format_exc_info(exc_info)

            assert "ValueError" in result
            assert "test" in result
            assert "Traceback" in result

    def test_format_exc_info_with_none(self, handler):
        """Test _format_exc_info with None exc_info."""
        result = handler._format_exc_info((None, None, None))
        assert result == ""

    def test_format_exception_in_context_current_exception(self, handler):
        """Test _format_exception_in_context with current exception."""
        try:
            raise TypeError("context error")
        except TypeError as e:
            result = handler._format_exception_in_context(e)

            assert "TypeError" in result
            assert "context error" in result
            assert "Traceback" in result

    def test_format_exception_in_context_not_current(self, handler):
        """Test _format_exception_in_context with non-current exception."""
        old_exc = ValueError("old error")

        # No exception context
        result = handler._format_exception_in_context(old_exc)

        assert result == "ValueError: old error"
        assert "Traceback" not in result


class TestSinkHandlerClose:
    """Test SinkHandler.close() method."""

    def test_close_calls_parent_close(self, handler):
        """Test close calls parent class close."""
        handler.close()
        # Should not raise


class Pickled:
    """A sink that pickles each record as the runtime's does, and keeps the
    copy unpickled from it."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    def put_nowait(self, record: logging.LogRecord) -> None:
        payload = pickle.dumps(record, pickle.HIGHEST_PROTOCOL)
        self.records.append(pickle.loads(payload))


def through(*levels_and_msgs: tuple[int, str]) -> list[logging.LogRecord]:
    """The records a logger with a SinkHandler sends, as they arrive."""
    sink = Pickled()
    lg = logging.Logger("test.sink", logging.DEBUG)  # not in the global registry
    lg.addHandler(SinkHandler(sink))
    for level, msg in levels_and_msgs:
        lg.log(level, msg)
    return sink.records


class TestSinkHandlerPickled:
    """Records as they cross: pickled after _prepare()."""

    def test_emit_sends_the_record(self, log_record):
        sink = Pickled()
        SinkHandler(sink).emit(log_record)
        (result,) = sink.records
        assert (result.name, result.levelno, result.msg) == (
            "test.logger",
            logging.INFO,
            "Test message",
        )

    def test_emit_formats_message_args(self):
        sink = Pickled()
        record = logging.LogRecord(
            "test", logging.INFO, "/test.py", 1, "Value: %s", ("hello",), None
        )
        SinkHandler(sink).emit(record)
        (result,) = sink.records
        assert (result.msg, result.args) == ("Value: hello", None)

    def test_records_arrive_in_order(self):
        records = through((logging.INFO, "first"), (logging.WARNING, "second"))
        assert [(r.msg, r.levelno) for r in records] == [
            ("first", logging.INFO),
            ("second", logging.WARNING),
        ]

    def test_an_exception_arrives_formatted(self):
        sink = Pickled()
        lg = logging.Logger("test.sink.exc")
        lg.addHandler(SinkHandler(sink))
        try:
            raise KeyError("missing key")
        except KeyError:
            lg.error("error occurred", exc_info=True)
        (record,) = sink.records
        assert record.exc_info is None
        assert "KeyError" in record.exc_text and "missing key" in record.exc_text
