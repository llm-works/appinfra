# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime block for AppBuilder: the App's runtime and its services."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from ....service import Service
from ...core.runtime import RuntimeSpec, ServiceSource

if TYPE_CHECKING:
    from ..app import AppBuilder


class RuntimeConfigurer:
    """Runtime block: the services the App's runtime runs.

    Example:
        AppBuilder("myapp").runtime().with_service(MyService()).done()
    """

    block_name = "runtime"

    def __init__(self, app_builder: AppBuilder, spec: RuntimeSpec):
        """Bind the block to its parent builder and the *spec* it fills."""
        self._app_builder = app_builder
        self._spec = spec

    def with_service(self, service: ServiceSource) -> Self:
        """Add a service, or a function that makes one, called with the App's
        logger and config as the App runs, and again for each restart."""
        if not isinstance(service, Service) and not callable(service):
            raise TypeError(
                f"with_service() takes a Service or a function that makes one, "
                f"not {service!r}"
            )
        self._spec.services.append(service)
        return self

    def done(self) -> AppBuilder:
        """Return to the AppBuilder."""
        self._app_builder._close(self)
        return self._app_builder
