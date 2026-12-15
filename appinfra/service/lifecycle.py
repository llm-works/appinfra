# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as its task's function: a join to its Services'
manager, then setup(), run(), finalize()."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

from ..runtime import Chan, ChanClosedError, StoppedError, this_task
from .base import AsyncService, Service
from .errors import SetupError
from .manager import Join, Ready, Request


def run_sync(service: Service, requests: Chan[Request]) -> Any:
    """The lifecycle on a thread; returns what run() returned."""
    me = this_task()
    with _joining():
        requests.call(lambda reply: Join(me.id, service.name, reply), stop=me.stop)
    _begin(service, requests)
    with _setting_up(service):
        service.setup()
    try:
        _started(service)
        return service.run()
    finally:
        with _finalizing(service):
            service.finalize()


async def run_async(service: AsyncService, requests: Chan[Request]) -> Any:
    """The lifecycle on an event loop; returns what run() returned."""
    me = this_task()
    with _joining():
        await requests.acall(lambda reply: Join(me.id, service.name, reply))
    _begin(service, requests)
    with _setting_up(service):
        await service.setup()
    try:
        _started(service)
        return await service.run()
    finally:
        await _finalize_async(service)


async def _finalize_async(service: AsyncService) -> None:
    """finalize() run to its end; a stop meanwhile is raised once it has ended.
    The runtime cancels a task once: the second await is not cut short."""
    finalize = asyncio.ensure_future(service.finalize())
    try:
        with _finalizing(service):
            await asyncio.shield(finalize)
    except asyncio.CancelledError:
        with _finalizing(service):
            await finalize
        raise


@contextlib.contextmanager
def _joining() -> Iterator[None]:
    """Around the join: the manager gone, the Services is stopping."""
    try:
        yield
    except ChanClosedError as e:
        raise StoppedError("services stopped") from e


def _begin(service: Service, requests: Chan[Request]) -> None:
    """A run of *service*, admitted, begins on the calling task."""
    me = this_task()
    service.stopping = me.stop
    task_id = me.id

    def announce() -> None:
        # Closed: the manager is gone, the Services stopping
        with contextlib.suppress(ChanClosedError):
            requests.post(Ready(task_id))

    service._announce = announce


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
def _finalizing(service: Service) -> Iterator[None]:
    """Around finalize(): its failure is logged, and the run's outcome stands."""
    try:
        yield
    except Exception as e:
        extra = {"service": service.name, "exception": e}
        service.lg.warning("finalize failed", extra=extra)
