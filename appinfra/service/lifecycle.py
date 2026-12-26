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
    TaskContext,
    loop_closing,
    sync_lane,
    this_task,
)
from .base import Service
from .errors import SetupError
from .messages import Message, Readiness, Ready, Retired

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
    service: Service, launch_id: int, ready: Handoff, inbox: Chan[Message]
) -> Any:
    """run(), for a sync service: its steps in one context, as one plain
    function's; on a Scheduler, it counts toward max_threads."""
    context = contextvars.copy_context()
    # Entered by one step at a time: a call waits for its step to end, but on
    # the loop's closing, after which run() calls no step
    return await run(
        service,
        launch_id,
        ready,
        inbox,
        lambda step: functools.partial(context.run, step),
    )


# The task's function itself for an AsyncService: a coroutine between it and
# the service's own would stay for the service's life
async def run(
    service: Service,
    launch_id: int,
    ready: Handoff,
    inbox: Chan[Message],
    steps: Steps,
) -> Any:
    """The lifecycle, each step called as *steps* gives it; returns what
    run() returned, or None if it retired and ended on its stop."""
    news = _begin(service, launch_id, ready, inbox)
    me = this_task()
    try:
        with _setting_up(service):
            await me.call(steps(service.setup))
    except StoppedError:
        if news.retired and not _cancelled():
            return None
        raise
    try:
        _started(service)
        result = await me.call(steps(service.run))
    except asyncio.CancelledError:
        if loop_closing():
            _skip_finalize(service)
        else:
            await _finalize(service, steps)
        raise
    except BaseException as e:
        # Before finalize(): a retire() in there did not bring this error
        retired = news.retired and isinstance(e, StoppedError)
        # The cancel that stopped it, raised by the call once finalize()
        # has ended, would replace the error
        with contextlib.suppress(asyncio.CancelledError):
            await _finalize(service, steps)
        if retired and not _cancelled():
            return None
        raise
    await _finalize(service, steps)
    return result


def _cancelled() -> bool:
    """True if a cancel came to the run, one its step caught included."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _finalize(service: Service, steps: Steps) -> None:
    """Call finalize(), through the cancel that stopped the service."""

    async def finalize() -> None:
        # Logged in here: the call of this one raises that cancel in its place
        with _finalizing(service):
            await this_task().call(steps(service.finalize))

    await this_task().call(finalize, uninterrupted=True)


def _skip_finalize(service: Service) -> None:
    """Log that finalize() is not called: the runtime's loop is closing."""
    # The loop's last wait has no bound: a finalize() now could hold it for
    # good, and a sync run() may still be running on its thread
    extra = {"service": service.name}
    service.lg.warning("finalize skipped: the runtime closed during run()", extra=extra)


def _begin(
    service: Service, launch_id: int, ready: Handoff, inbox: Chan[Message]
) -> _News:
    """Begin a run of *service*; returns what tells *inbox* of its readiness
    and its retirement."""
    me = this_task()
    service.stopping = me.stop
    news = _News(me, launch_id, ready, inbox)
    service._announce, service._retire = news.announce, news.retire
    return news


class _News:
    """What a run tells its Services' manager."""

    # One slotted object, not a closure per call: an idle service keeps it
    __slots__ = ("_me", "_launch_id", "_ready", "_inbox", "retired")

    def __init__(
        self, me: TaskContext, launch_id: int, ready: Handoff, inbox: Chan[Message]
    ) -> None:
        self._me, self._launch_id = me, launch_id
        self._ready, self._inbox = ready, inbox
        self.retired = False  # True once retire() sets the stop

    def announce(self) -> None:
        """Tell the service is ready, the first time."""
        try:
            # Let go once settled: in a worker, its export is released with it
            self._ready.pop().settle(None)
        except IndexError:  # announced already
            return
        self._tell(Ready(self._me.id))

    def retire(self) -> None:
        """Tell the service ends for good, then set the run's stop."""
        name = self._me.name
        assert name is not None, "a service's task is named after it"
        # In this order: the manager is told before the end the stop brings, and
        # though this process dies next, with no end of its own to tell
        self._tell(Retired(name, self._me.id, self._launch_id))
        with contextlib.suppress(ChanClosedError):
            self._inbox.flush()
        self.retired = True  # before the stop, which may end the run at once
        self._me.stop.set()

    def _tell(self, msg: Message) -> None:
        """Tell the manager *msg*, without waiting; dropped once it has stopped."""
        with contextlib.suppress(ChanClosedError):  # the Services is stopping
            self._inbox.post(msg)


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
