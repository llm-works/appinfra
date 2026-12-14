# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as its task's function: setup(), run(), teardown()."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

from ..runtime import Promise, StoppedError, this_task
from .base import AsyncService, Service
from .errors import NotReadyError, SetupError


def run_sync(service: Service, readiness: Promise[None]) -> Any:
    """The lifecycle on a thread; returns what run() returned."""
    _begin(service, readiness)
    error: BaseException | None = None
    try:
        with _setting_up(service):
            service.setup()
        try:
            _started(service)
            return service.run()
        finally:
            with _tearing_down(service):
                service.teardown()
    except BaseException as e:
        error = e
        raise
    finally:
        _end_readiness(service, readiness, error)


async def run_async(service: AsyncService, readiness: Promise[None]) -> Any:
    """The lifecycle on an event loop; returns what run() returned."""
    _begin(service, readiness)
    error: BaseException | None = None
    try:
        with _setting_up(service):
            await service.setup()
        try:
            _started(service)
            return await service.run()
        finally:
            with _tearing_down(service):
                await service.teardown()
    except BaseException as e:
        error = e
        raise
    finally:
        _end_readiness(service, readiness, error)


def _begin(service: Service, readiness: Promise[None]) -> None:
    """A run of *service* begins on the calling task."""
    service.stopping = this_task().stop
    service._readiness = readiness


@contextlib.contextmanager
def _setting_up(service: Service) -> Iterator[None]:
    """Around setup(): its failure as a SetupError, its own stop as it is."""
    try:
        yield
    except SetupError:
        raise
    except (Exception, asyncio.CancelledError) as e:
        stop = isinstance(e, (StoppedError, asyncio.CancelledError))
        if stop and service.stopping.is_set():
            raise  # a wait in there ended on the stop
        raise SetupError.of(service.name, e) from e


def _started(service: Service) -> None:
    """setup() has returned: StoppedError if the service was stopped meanwhile;
    else ready, unless it announces that itself."""
    if service.stopping.is_set():
        raise StoppedError()
    if not service.announces_ready:
        service.ready()


@contextlib.contextmanager
def _tearing_down(service: Service) -> Iterator[None]:
    """Around teardown(): its failure is logged, and the run's outcome stands."""
    try:
        yield
    except Exception as e:
        extra = {"service": service.name, "exception": e}
        service.lg.warning("teardown failed", extra=extra)


def _end_readiness(
    service: Service, readiness: Promise[None], error: BaseException | None
) -> None:
    """Fail *readiness*, caused by *error*, unless the service was ready."""
    why = NotReadyError(service.name)
    why.__cause__ = error
    readiness.fail(why)  # ignored once settled
