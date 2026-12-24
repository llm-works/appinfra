# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as its task's function, once its Services' manager
let it go: setup(), run(), finalize()."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
from collections.abc import Callable, Iterator
from typing import Any

from ..runtime import (
    Chan,
    ChanClosedError,
    StoppedError,
    TaskLostError,
    loop_closing,
    sync_lane,
    this_task,
)
from .base import Service
from .errors import Error, SetupError, message_of
from .messages import Message, Readiness, Ready, Stopped

# A run's readiness, handed to its task in a list the run empties as it
# announces: the call's own arguments are held until the call returns
Handoff = list[Readiness]


# Given a step, what the lifecycle calls for it
Step = Callable[[], Any]
Steps = Callable[[Step], Step]


def as_is(step: Step) -> Step:
    """*step* itself: an AsyncService's steps."""
    return step


@sync_lane
async def run_on_sync_lane(
    service: Service, ready: Handoff, inbox: Chan[Message]
) -> Any:
    """run(), for a sync service: its steps in one context, as one plain
    function's; on a Scheduler, it holds a sync slot."""
    context = contextvars.copy_context()
    # Entered by one step at a time: a call waits for its step to end, but on
    # the loop's closing, after which run() calls no step
    return await run(
        service, ready, inbox, lambda step: functools.partial(context.run, step)
    )


# The task's function itself for an AsyncService: a coroutine between it and
# the service's own would stay for the service's life
async def run(
    service: Service, ready: Handoff, inbox: Chan[Message], steps: Steps
) -> Any:
    """The lifecycle, each step called as *steps* gives it; returns what
    run() returned."""
    _begin(service, ready, inbox)
    me = this_task()
    try:
        with _setting_up(service):
            await me.call(steps(service.setup))
        closing = failed = False
        try:
            _started(service)
            return await me.call(steps(service.run))
        except asyncio.CancelledError:
            closing = loop_closing()
            raise
        except BaseException as e:
            failed = True
            _raise_if_another_task_s(service, e)
            raise
        finally:
            await _finalize(service, steps, closing, failed)
    finally:
        _tell_if_stopped(service, inbox)


async def _finalize(
    service: Service, steps: Steps, closing: bool, failed: bool
) -> None:
    """Call finalize(), unless the runtime's loop is *closing*; if run()
    *failed*, its error is the one to be raised."""
    if closing:
        # The loop's last wait has no bound: a finalize() now could hold it
        # for good, and a sync run() may still be running on its thread
        extra = {"service": service.name}
        service.lg.warning(
            "finalize skipped: the runtime closed during run()", extra=extra
        )
        return
    try:
        with _finalizing(service):  # through the cancel that stopped it
            await this_task().call(steps(service.finalize), uninterrupted=True)
    except asyncio.CancelledError:
        # That cancel, raised by the call once finalize() has ended: from here
        # it would replace the error run() raised
        if not failed:
            raise


def _begin(service: Service, ready: Handoff, inbox: Chan[Message]) -> None:
    """Begin a run of *service*, telling *inbox* as it is ready."""
    me = this_task()
    service.stopping = me.stop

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


def _raise_if_another_task_s(service: Service, error: BaseException) -> None:
    """Raise an Error caused by *error*, from run(), if it is another task's
    stop or loss: as it is, it would read as the service's own."""
    stopped = isinstance(error, StoppedError) and not service.stopping.is_set()
    # Its own loss is never raised in it: the runtime reports that
    if stopped or isinstance(error, TaskLostError):
        why = f"{service.name}: run failed: {message_of(error)}"
        raise Error(why) from error


def _tell_if_stopped(service: Service, inbox: Chan[Message]) -> None:
    """Tell the manager the run ended with its stop set, however it ended."""
    # A run that polls its stop returns as one that ends on its own does, its
    # result kept: told here, before its end, it is not restarted
    if service.stopping.is_set():
        _tell(inbox, Stopped(this_task().id))


def _started(service: Service) -> None:
    """After setup(): StoppedError if stopped meanwhile, else ready unless it announces."""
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
