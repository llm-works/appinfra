# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as its task's function, once its Services' manager
let it go: setup(), run(), finalize()."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

from ..runtime import Chan, ChanClosedError, StoppedError, this_task
from .base import AsyncService, Service
from .errors import SetupError
from .messages import Message, Readiness, Ready, Started

# A run's readiness, handed to its task in a list the run empties as it
# announces: the call's own arguments are held until the call returns
Handoff = list[Readiness]


def run_sync(service: Service, ready: Handoff, inbox: Chan[Message]) -> Any:
    """The lifecycle on a thread; returns what run() returned."""
    _begin(service, ready, inbox)
    with _setting_up(service):
        service.setup()
    try:
        _started(service)
        return service.run()
    finally:
        with _finalizing(service):
            service.finalize()


async def run_async(service: AsyncService, ready: Handoff, inbox: Chan[Message]) -> Any:
    """The lifecycle on an event loop; returns what run() returned."""
    _begin(service, ready, inbox)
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


def _begin(service: Service, ready: Handoff, inbox: Chan[Message]) -> None:
    """A run of *service* begins on the calling task: the manager is told on
    *inbox*, now and as its ready() is called."""
    me = this_task()
    service.stopping = me.stop
    _tell(inbox, Started(me.id))

    def announce() -> None:
        try:
            # Let go once settled: in a worker, its export is released with it
            ready.pop().settle(None)
        except IndexError:  # announced already
            return
        _tell(inbox, Ready(me.id))

    service._announce = announce


def _tell(inbox: Chan[Message], msg: Message) -> None:
    """Tell the manager *msg*, without waiting; dropped once it has stopped."""
    with contextlib.suppress(ChanClosedError):  # the Services is stopping
        inbox.post(msg)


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
