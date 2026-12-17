# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Route and middleware configuration builder."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar

from ....runtime import Lazy
from ..runtime.app import CORS, MIDDLEWARE, ROUTER, Step

if TYPE_CHECKING:
    from .server import ServerBuilder

# The parent's concrete type, so done() on a subclass of ServerBuilder
# (the AppBuilder server scope) returns that subclass.
P = TypeVar("P", bound="ServerBuilder")


class RouteConfigurer(Generic[P]):
    """ServerBuilder's routes, handlers and middleware; done() returns to it."""

    def __init__(self, parent: P) -> None:
        """Configure *parent*'s routes."""
        self._parent: P = parent

    def with_route(
        self,
        path: str,
        handler: Callable[..., Any] | Lazy,
        methods: list[str] | None = None,
        response_model: type[Any] | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> Self:
        """Add a route, as FastAPI's add_api_route(); GET by default."""
        options = {
            "methods": methods or ["GET"],
            "response_model": response_model,
            "tags": tags,
            **kwargs,
        }
        self._parent._steps.append(Step("add_api_route", (path, handler), options))
        return self

    def with_router(
        self,
        router: Any | Lazy,  # APIRouter, or Lazy returning one
        prefix: str = "",
        tags: list[str] | None = None,
    ) -> Self:
        """Include an APIRouter; its routes come after with_route()'s."""
        options = {"prefix": prefix, "tags": tags}
        self._parent._steps.append(Step("include_router", (router,), options, ROUTER))
        return self

    def with_exception_handler(
        self,
        exc_class: type[Exception],
        handler: Callable[..., Any] | Lazy,
    ) -> Self:
        """Handle *exc_class* with *handler(request, exc)*."""
        step = Step("add_exception_handler", (exc_class, handler))
        self._parent._steps.append(step)
        return self

    def with_middleware(
        self,
        middleware_class: type[Any] | Lazy,
        **options: Any,
    ) -> Self:
        """Add middleware, outside CORS and inside the rate limiters."""
        step = Step("add_middleware", (middleware_class,), options, MIDDLEWARE)
        self._parent._steps.append(step)
        return self

    def with_cors(
        self,
        origins: list[str],
        allow_credentials: bool = False,
        allow_methods: list[str] | None = None,
        allow_headers: list[str] | None = None,
    ) -> Self:
        """Allow *origins* by CORS, any method and header by default; replaces
        an earlier with_cors()."""
        from starlette.middleware.cors import CORSMiddleware

        options = {
            "allow_origins": origins,
            "allow_credentials": allow_credentials,
            "allow_methods": allow_methods or ["*"],
            "allow_headers": allow_headers or ["*"],
        }
        steps = [s for s in self._parent._steps if s.rank != CORS]
        steps.append(Step("add_middleware", (CORSMiddleware,), options, CORS))
        self._parent._steps = steps
        return self

    def done(self) -> P:
        """Return to the ServerBuilder."""
        return self._parent
