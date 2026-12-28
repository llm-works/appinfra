# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An Inbox whose callers are in other processes than its handler."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent import futures
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

import appinfra.runtime.chan.deadline as deadline_module
from appinfra.runtime import (
    BacklogError,
    Chan,
    ChanClosedError,
    Inbox,
    InboxClient,
    InboxConfig,
    ProcessConfig,
    Runtime,
    StoppedError,
    StopSignal,
    Target,
    Task,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0
STREAMS, VALUES = 20, 50
BIG = b"x" * 10_000
SMALL = InboxConfig(max_unread=50_000)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), local_config()) as runtime:
        yield runtime


@pytest.fixture
def child_rt() -> Iterator[Runtime]:
    """One whose processes are children of this one, as _stopped() needs."""
    config = local_config(process=ProcessConfig(method="spawn"))
    with Runtime(quiet_lg(), config) as runtime:
        yield runtime


# -- tasks: module level, so another process imports them ---------------------


async def streams(client: InboxClient, name: str) -> dict[str, list[int]]:
    """STREAMS streams at once; the values of each."""

    async def one(body: str) -> list[int]:
        return [value async for value in client.astream(body, DUE)]

    bodies = [f"{name}-{n}" for n in range(STREAMS)]
    return dict(zip(bodies, await asyncio.gather(*map(one, bodies)), strict=True))


def one_value(client: InboxClient) -> None:
    """Reads one value of a stream, then none until it is stopped."""
    values = client.stream("stream", DUE)
    next(values)
    this_task().stop.wait(DUE)


def slowly(client: InboxClient, read_on: Chan[None]) -> tuple[int, str]:
    """Reads one value, and the rest once told: how many, and how it ended."""
    count, end = 0, "last"
    try:
        for _ in client.stream("stream", DUE):
            count += 1
            if count == 1:
                read_on.recv(DUE)
    except BacklogError as e:
        end = str(e)
    return count, end


def gives_up(client: InboxClient, times: int, done: Chan[None]) -> str:
    """Leaves *times* requests at once, tells it is done, and waits on one more."""
    for _ in range(times):
        with contextlib.suppress(TimeoutError):
            client.submit("left", timeout=0)
        assert wait_until(lambda: client.pending_count == 0)  # else over max_pending
    done.send(None, DUE)
    return client.submit("stays", DUE)


def handles_one(clients: Chan[InboxClient]) -> None:
    """Has the Inbox here; answers one request, and ends."""
    inbox = Inbox(InboxConfig())
    clients.send(inbox.client(), DUE)
    for key, body in inbox:
        inbox.reply(key, body.upper())
        inbox.close()


def handles(clients: Chan[tuple[InboxClient, int]], max_pending: int) -> None:
    """Has the Inbox here; answers each request with itself, until stopped."""
    inbox = Inbox(InboxConfig(max_pending=max_pending))
    clients.send((inbox.client(), os.getpid()), DUE)
    while True:
        inbox.reply(*inbox.recv(stop=this_task().stop))


# -----------------------------------------------------------------------------


def _isolated(rt: Runtime, fn: Any, *args: Any) -> Task:
    return rt.spawn(fn, *args, target=Target.ISOLATED)


def _handler(rt: Runtime, max_pending: int) -> tuple[Task, InboxClient, int]:
    """A task of handles(), a client of its Inbox, and its process's id."""
    clients: Chan[tuple[InboxClient, int]] = Chan(1)
    task = _isolated(rt, handles, clients, max_pending)
    return task, *clients.recv(DUE)


@contextlib.contextmanager
def _stopped(pid: int) -> Iterator[None]:
    """The process *pid*, a child, does not run for the block, and is alive."""
    os.kill(pid, signal.SIGSTOP)
    try:
        os.waitpid(pid, os.WUNTRACED)  # until then a thread of it may still run
        yield
    finally:
        with contextlib.suppress(ProcessLookupError):  # killed meanwhile
            os.kill(pid, signal.SIGCONT)


async def _first_of(values: AsyncIterator[Any]) -> Any:
    return await anext(values)


# Each way to make a request, to its answer or first value
ASKS: list[Callable[..., Any]] = [
    lambda client, **limit: client.submit("left", **limit),
    lambda client, **limit: next(client.stream("left", **limit)),
    lambda client, **limit: asyncio.run(client.asubmit("left", **limit)),
    lambda client, **limit: asyncio.run(_first_of(client.astream("left", **limit))),
]


def _count_up(inbox: Inbox, key: Any) -> None:
    for value in range(VALUES):
        inbox.reply(key, value, final=value == VALUES - 1)


def _first(inbox: Inbox) -> Any:
    """The key of the next request, its first value sent."""
    key, _ = inbox.recv(DUE)
    assert inbox.reply(key, "first", final=False)
    return key


def test_streams_of_two_processes_answered_from_threads(rt: Runtime) -> None:
    inbox = Inbox(InboxConfig())
    callers = [_isolated(rt, streams, inbox.client(), name) for name in ("a", "b")]
    with ThreadPoolExecutor(8) as threads:
        for _ in range(2 * STREAMS):
            key, _ = inbox.recv(DUE)
            threads.submit(_count_up, inbox, key)
    for caller, name in zip(callers, ("a", "b"), strict=True):
        got = caller.wait(DUE)
        assert set(got) == {f"{name}-{n}" for n in range(STREAMS)}
        assert all(values == list(range(VALUES)) for values in got.values())
    assert inbox.pending_count == 0


def test_an_async_handler_answers_another_process(rt: Runtime) -> None:
    inbox = Inbox(InboxConfig())

    async def handles() -> None:
        async for key, _ in inbox:
            for value in range(VALUES):
                await inbox.areply(key, value, final=value == VALUES - 1, timeout=DUE)

    handler = rt.spawn(handles)
    got = _isolated(rt, streams, inbox.client(), "a").wait(DUE)
    inbox.close()
    handler.wait(DUE)
    assert all(values == list(range(VALUES)) for values in got.values())


def test_a_killed_callers_requests_end(rt: Runtime) -> None:
    inbox = Inbox(InboxConfig())
    caller = _isolated(rt, one_value, inbox.client())
    key = _first(inbox)
    gone = inbox.gone(key)
    assert not gone.is_set()
    caller.kill()
    assert gone.wait(DUE)
    assert wait_until(lambda: inbox.pending_count == 0)
    assert not inbox.reply(key, "late", final=False)
    assert caller.join(DUE)


def test_no_more_than_max_pending_wait_for_a_handler_that_takes_none(
    rt: Runtime,
) -> None:
    inbox, done = Inbox(InboxConfig(max_pending=2)), Chan[None](1)
    caller = _isolated(rt, gives_up, inbox.client(), 10, done)
    done.recv(DUE)
    given = []
    while not given or given[-1] != "stays":
        key, body = inbox.recv(DUE)
        given.append(body)
    assert inbox.reply(key, "answer")
    assert caller.wait(DUE) == "answer"
    assert len(given) <= 3  # two of those left, and the one that stays


def test_a_sender_that_waits_loses_nothing_to_a_slow_reader(rt: Runtime) -> None:
    inbox, read_on = Inbox(SMALL), Chan[None](1)
    caller = _isolated(rt, slowly, inbox.client(), read_on)
    key = _first(inbox)
    for n in range(VALUES):
        if n == 5:  # full: the next one waits
            read_on.send(None)
        assert inbox.reply(key, BIG, final=False, timeout=DUE)
    assert inbox.reply(key, "last")
    assert caller.wait(DUE) == (VALUES + 2, "last")


@pytest.mark.parametrize("timeout", [0, 0.01])
def test_a_reader_over_the_limit_gets_what_was_sent_and_why(
    rt: Runtime, timeout: float
) -> None:
    inbox, read_on = Inbox(SMALL), Chan[None](1)
    caller = _isolated(rt, slowly, inbox.client(), read_on)
    key = _first(inbox)
    assert all(inbox.reply(key, BIG, final=False) for _ in range(5))  # full
    if timeout:
        with pytest.raises(TimeoutError, match="50000 bytes of it unread"):
            inbox.reply(key, BIG, final=False, timeout=timeout)
    else:
        assert not inbox.reply(key, BIG, final=False)
    assert inbox.gone(key).is_set()
    read_on.send(None)
    assert caller.wait(DUE) == (6, "answer ended: 50000 bytes of it unread")


def test_requests_to_an_inbox_whose_process_ended_are_refused(rt: Runtime) -> None:
    clients: Chan[InboxClient] = Chan(1)
    handler = _isolated(rt, handles_one, clients)
    client = clients.recv(DUE)
    assert client.submit("hello", DUE) == "HELLO"
    handler.wait(DUE)
    with pytest.raises(ChanClosedError):
        client.submit("anyone?", DUE)


def test_each_later_value_of_stream_has_the_whole_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that is set ends a wait; one with no time left does not start, and
    raises a TimeoutError."""
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(deadline_module, "time", clock)
    inbox, stop = Inbox(InboxConfig()), StopSignal()
    values = inbox.client().stream("s", DUE, stop=stop)
    # No wait here on the main thread: those go by the clock, which stands still
    with ThreadPoolExecutor(2) as threads:
        first = threads.submit(next, values)
        threads.submit(_first, inbox).result(DUE)
        assert first.result(DUE) == "first"
        now[0] += DUE
        stop.set()
        assert type(threads.submit(next, values).exception(DUE)) is StoppedError


# -- a handler's process that is stopped --------------------------------------


def test_a_timeout_and_a_stop_hold_while_the_handlers_process_is_stopped(
    child_rt: Runtime,
) -> None:
    _, client, pid = _handler(child_rt, max_pending=100)
    stop = StopSignal()
    stop.set()
    limits = {TimeoutError: {"timeout": 0.1}, StoppedError: {"stop": stop}}
    # The threads end last: one still waiting needs the process to run again
    with ThreadPoolExecutor(len(ASKS) * len(limits)) as threads, _stopped(pid):
        asked = {
            threads.submit(ask, client, **limit): error
            for ask in ASKS
            for error, limit in limits.items()
        }
        ended, waiting = futures.wait(asked, DUE)
    assert not waiting
    assert all(type(ask.exception()) is asked[ask] for ask in ended)
    assert client.submit("runs again", DUE) == "runs again"


async def _cancels_one(client: InboxClient) -> None:
    asked = asyncio.ensure_future(client.asubmit("left", DUE))
    await asyncio.sleep(0)  # its first step sends the request
    asked.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asked


def test_requests_left_to_a_stopped_process_count_until_it_runs_or_ends(
    child_rt: Runtime,
) -> None:
    """One whose time was up, and one whose coroutine was cancelled."""
    handler, client, pid = _handler(child_rt, max_pending=2)
    with ThreadPoolExecutor(1) as thread:  # waited for with a limit: no hang
        with _stopped(pid):
            asyncio.run(_cancels_one(client))
            timed_out = thread.submit(client.submit, "left", 0)
            assert type(timed_out.exception(DUE)) is TimeoutError
            with pytest.raises(RuntimeError, match="max pending requests exceeded"):
                client.submit("one more", timeout=0)
            assert client.pending_count == 2
        assert wait_until(lambda: client.pending_count == 0)
        with _stopped(pid):
            asyncio.run(_cancels_one(client))
            assert client.pending_count == 1
            handler.kill()
            assert wait_until(lambda: client.pending_count == 0)


# -- a request that cannot be sent --------------------------------------------


def _broken() -> None:
    raise ValueError("bad state")


class Unloadable:
    """One that pickles, and whose copy cannot be made."""

    def __reduce__(self) -> tuple[Callable[[], None], tuple[()]]:
        return _broken, ()


def test_a_request_that_cannot_be_sent_fails_with_why(rt: Runtime) -> None:
    _, client, _ = _handler(rt, max_pending=1)
    with pytest.raises(TypeError, match="pickle"):
        client.submit(threading.Lock(), DUE)
    with pytest.raises(ValueError, match="bad state"):  # as it arrives there
        client.submit(Unloadable(), DUE)
    assert client.submit("fine", DUE) == "fine"  # neither counts any more
