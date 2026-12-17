# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Exception handlers that log in subprocess mode: a Logger does not pickle,
so the handler drops its own and the subprocess gives it one."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from ...log import Logger


@runtime_checkable
class LoggerInjectable(Protocol):
    """An object given to ServerBuilder that takes the subprocess's Logger."""

    def set_logger(self, lg: Logger) -> None:
        """Take *lg*, the subprocess's Logger."""
        ...


class ExceptionHandler(ABC):
    """An exception handler with a Logger, dropped when pickled and given
    again in the subprocess; subclasses implement handle()."""

    def __init__(self, lg: Logger) -> None:
        """Log to *lg*."""
        self._lg: Logger | None = lg

    def __getstate__(self) -> dict[str, Any]:
        """The state without the Logger."""
        state = self.__dict__.copy()
        state["_lg"] = None
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore the state."""
        self.__dict__.update(state)

    def set_logger(self, lg: Logger) -> None:
        """Take *lg*, the subprocess's Logger."""
        self._lg = lg

    async def __call__(self, request: Request, exc: Exception) -> Response:
        """Handle *exc*, as FastAPI calls a handler."""
        if self._lg is None:
            raise RuntimeError(
                "Logger not injected - ExceptionHandler used in subprocess mode without "
                "Logger injection. This is a framework error."
            )
        return await self.handle(request, exc)

    @abstractmethod
    async def handle(self, request: Request, exc: Exception) -> Response:
        """The response to *exc*."""
        raise NotImplementedError
