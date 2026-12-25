# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An Inbox whose callers are in other processes than its handler."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from appinfra.runtime import (
    BacklogError,
    Chan,
    ChanClosedError,
    Inbox,
    InboxClient,
    InboxConfig,
    Runtime,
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
    done.send(None, DUE)
    return client.submit("stays", DUE)


def handles_one(clients: Chan[InboxClient]) -> None:
    """Has the Inbox here; answers one request, and ends."""
    inbox = Inbox(InboxConfig())
    clients.send(inbox.client(), DUE)
    for key, body in inbox:
        inbox.reply(key, body.upper())
        inbox.close()


# -----------------------------------------------------------------------------


def _isolated(rt: Runtime, fn: Any, *args: Any) -> Task:
    return rt.spawn(fn, *args, target=Target.ISOLATED)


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
