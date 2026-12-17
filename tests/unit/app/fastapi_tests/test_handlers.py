# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for exception handler subprocess support."""

from __future__ import annotations

import pickle
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from appinfra.app.fastapi.config.api import ApiConfig
from appinfra.app.fastapi.handlers import ExceptionHandler, LoggerInjectable

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response


class ConcreteHandler(ExceptionHandler):
    """Concrete implementation of ExceptionHandler for testing."""

    async def handle(self, request: Request, exc: Exception) -> Response:
        from starlette.responses import JSONResponse

        self._lg.warning("handled exception", extra={"error": str(exc)})
        return JSONResponse({"error": str(exc)}, status_code=500)


class HandlerWithState(ExceptionHandler):
    """Handler with additional state for pickling tests."""

    def __init__(self, lg: object, extra_config: dict) -> None:
        super().__init__(lg)  # type: ignore[arg-type]
        self.extra_config = extra_config

    async def handle(self, request: Request, exc: Exception) -> Response:
        from starlette.responses import JSONResponse

        return JSONResponse({"error": str(exc)}, status_code=500)


class TestLoggerInjectableProtocol:
    """Tests for LoggerInjectable protocol."""

    def test_exception_handler_implements_protocol(self):
        """Test ExceptionHandler implements LoggerInjectable."""
        mock_lg = MagicMock()
        handler = ConcreteHandler(mock_lg)
        assert isinstance(handler, LoggerInjectable)

    def test_custom_class_with_set_logger_implements_protocol(self):
        """Test custom class with set_logger implements protocol."""

        class CustomHandler:
            def set_logger(self, lg):
                self._lg = lg

        handler = CustomHandler()
        assert isinstance(handler, LoggerInjectable)

    def test_class_without_set_logger_does_not_implement_protocol(self):
        """Test class without set_logger does not implement protocol."""

        class NoSetLogger:
            pass

        obj = NoSetLogger()
        assert not isinstance(obj, LoggerInjectable)


class TestExceptionHandler:
    """Tests for ExceptionHandler base class."""

    def test_init_stores_logger(self):
        """Test __init__ stores the logger."""
        mock_lg = MagicMock()
        handler = ConcreteHandler(mock_lg)
        assert handler._lg is mock_lg

    def test_getstate_strips_logger(self):
        """Test __getstate__ sets logger to None for pickling."""
        mock_lg = MagicMock()
        handler = ConcreteHandler(mock_lg)

        state = handler.__getstate__()

        assert state["_lg"] is None

    def test_setstate_restores_state(self):
        """Test __setstate__ restores state from dict."""
        handler = ConcreteHandler.__new__(ConcreteHandler)
        state = {"_lg": None, "other_attr": "value"}

        handler.__setstate__(state)

        assert handler._lg is None
        assert handler.other_attr == "value"

    def test_set_logger_injects_logger(self):
        """Test set_logger injects the logger."""
        mock_lg = MagicMock()
        handler = ConcreteHandler.__new__(ConcreteHandler)
        handler._lg = None

        handler.set_logger(mock_lg)

        assert handler._lg is mock_lg


class TestExceptionHandlerPickling:
    """Tests for ExceptionHandler pickling behavior."""

    def test_handler_can_be_pickled(self):
        """Test handler can be pickled."""
        mock_lg = MagicMock()
        handler = ConcreteHandler(mock_lg)

        pickled = pickle.dumps(handler)
        unpickled = pickle.loads(pickled)

        assert isinstance(unpickled, ConcreteHandler)
        assert unpickled._lg is None  # Logger stripped

    def test_pickled_handler_works_after_logger_injection(self):
        """Test pickled handler works after logger is re-injected."""
        mock_lg = MagicMock()
        handler = ConcreteHandler(mock_lg)

        # Pickle and unpickle
        pickled = pickle.dumps(handler)
        unpickled = pickle.loads(pickled)

        # Inject new logger
        new_lg = MagicMock()
        unpickled.set_logger(new_lg)

        assert unpickled._lg is new_lg

    def test_handler_with_additional_state_preserves_it(self):
        """Test handler preserves additional state during pickling."""
        mock_lg = MagicMock()
        handler = HandlerWithState(mock_lg, {"timeout": 30})

        pickled = pickle.dumps(handler)
        unpickled = pickle.loads(pickled)

        assert unpickled.extra_config == {"timeout": 30}
        assert unpickled._lg is None  # Logger still stripped


class TestExceptionHandlerCall:
    """Tests for ExceptionHandler.__call__."""

    @pytest.mark.asyncio
    async def test_call_raises_without_logger(self):
        """Test __call__ raises RuntimeError if logger not injected."""
        handler = ConcreteHandler.__new__(ConcreteHandler)
        handler._lg = None

        mock_request = MagicMock()
        mock_exc = ValueError("test")

        with pytest.raises(RuntimeError, match="Logger not injected"):
            await handler(mock_request, mock_exc)

    @pytest.mark.asyncio
    async def test_call_delegates_to_handle(self):
        """Test __call__ delegates to handle() when logger is present."""

        class TestHandler(ExceptionHandler):
            def __init__(self, lg):
                super().__init__(lg)
                self.handled = False

            async def handle(self, request, exc):
                self.handled = True
                return MagicMock()

        mock_lg = MagicMock()
        handler = TestHandler(mock_lg)

        mock_request = MagicMock()
        mock_exc = ValueError("test")

        await handler(mock_request, mock_exc)

        assert handler.handled is True


def test_a_handler_sent_to_the_subprocess_gets_its_logger():
    """Pickling strips its logger; building the app there gives it one."""
    from appinfra.app.fastapi import ServerBuilder
    from appinfra.app.fastapi.runtime.app import Child, build_app

    handler = ConcreteHandler(MagicMock())
    builder = ServerBuilder(MagicMock(), "test").routes
    builder.with_exception_handler(ValueError, handler)
    steps = pickle.loads(pickle.dumps(builder.done()._steps))
    lg = MagicMock()

    build_app(ApiConfig(), steps, Child(None, lg))

    assert steps[0].args[1]._lg is lg
