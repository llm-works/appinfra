# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Process Chans in a process task's arguments: they cross into the child
as references, over a link made for the run, and work there as here."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ProcessExitError,
    Runtime,
    StoppedError,
    Target,
    TaskDone,
    this_task,
)
from appinfra.runtime.chan import ClosedError
from tests.helpers.crash import crash
from tests.helpers.runtime import local_config

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: the runtime carries it into each
    child, which a mock cannot be."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel().join()


# The children run these by name: module level, as the spawn method needs


def greet(out: Chan[str]) -> None:
    out.send("hello", timeout=DUE)


def double_each(requests: Chan[tuple[int, Chan[int]]]) -> None:
    for x, reply in requests:
        reply.send(2 * x, timeout=DUE)


def ask(requests: Chan[tuple[str, Chan[str]]]) -> str:
    reply: Chan[str] = Chan(1)
    requests.send(("ping", reply), timeout=DUE)
    return reply.recv(timeout=DUE)


def wait_forever(inbox: Chan[Any]) -> None:
    inbox.recv()


def post_and_die(out: Chan[int]) -> None:
    out.post(1)
    out.flush()
    os._exit(1)


def close_it(chan: Chan[Any]) -> None:
    chan.close()  # posted: the child returns without waiting for it


# Posted by post_many(): far more than one write to the link takes
POSTS, POST_SIZE = 200, 256 << 10


def post_many(chan: Chan[bytes]) -> None:
    for i in range(POSTS):
        chan.post(bytes([i % 256]) * POST_SIZE)  # the child returns at once


def set_and_send(event: Any, out: Chan[int]) -> None:
    event.set()
    out.send(1, timeout=DUE)


def send_range(out: Chan[int], start: int, count: int) -> None:
    for x in range(start, start + count):
        out.send(x, timeout=DUE)


def collect(inbox: Chan[int]) -> list[int]:
    """Every value this child received, until the Chan was closed."""
    return list(inbox)


def home_and_wait(out: Chan[Chan[int]], parked: Chan[bool]) -> None:
    """Make a Chan homed here and hand it to the parent; once the parent's
    receive waits on it, say so, then wait on it too."""
    mine: Chan[int] = Chan(1)
    out.send(mine, timeout=DUE)
    parked.send(_parked(mine, receivers=1), timeout=DUE)
    mine.recv()


async def doubled(x: int) -> int:
    return 2 * x


async def post_from_the_loop(out: Chan[int]) -> None:
    """post(), sync, on the child's event loop: where send() is refused."""
    out.post(1)
    out.post(2)


def report_ends(done: Chan[TaskDone], quit_: Chan[bool]) -> None:
    """Run a loop task and a thread task on a runtime of this child's own,
    each reporting its end on *done*; stay until told to go, so the runtime
    does not stop them first."""
    with Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    ) as rt:
        rt.spawn(doubled, 21, name="loop", done=done)
        rt.spawn(abs, -5, name="thread", done=done)
        quit_.recv(timeout=DUE)


async def parks(entered: Chan[None]) -> None:
    await entered.asend(None, timeout=DUE)
    await asyncio.Event().wait()


def waits_for_its_stop(entered: Chan[None]) -> None:
    entered.send(None, timeout=DUE)
    this_task().stop.wait(DUE)


def leaves_with_tasks_running(done: Chan[TaskDone], count: int) -> None:
    """Spawn *count* loop tasks and as many thread tasks, each reporting its
    end on *done*, and return once all run: this child's runtime stops them
    as the call ends, and shuts down."""
    entered: Chan[None] = Chan(None, process=False)
    for _ in range(count):
        this_task().spawn(parks, entered, done=done)
        this_task().spawn(waits_for_its_stop, entered, done=done)
    for _ in range(2 * count):
        entered.recv(timeout=DUE)


class _UndecodableError(Exception):
    """Pickles, but cannot be unpickled: its args do not fit its __init__."""

    def __init__(self, a: int, b: int) -> None:
        super().__init__(f"{a} {b}")


def _raises_undecodable() -> None:
    raise _UndecodableError(1, 2)


ENDS = {"returns-a-lock": threading.Lock, "raises-undecodable": _raises_undecodable}


def report_end(kind: str, done: Chan[TaskDone], quit_: Chan[bool]) -> None:
    """Run one task of *kind* on a runtime of this child's own, its end
    reported on *done*, a proxy of the parent's Chan; stay until told to go,
    so the runtime does not stop it first."""
    with Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    ) as rt:
        rt.spawn(ENDS[kind], done=done)
        quit_.recv(timeout=DUE)


def _parked(chan: Chan[Any], receivers: int) -> bool:
    """Whether *receivers* receives wait at *chan* before DUE: a child's call
    parks here after its frame crosses, which signals nothing. The deadline
    is the failure path."""
    deadline = time.monotonic() + DUE
    while len(chan._state.receivers) != receivers:  # Private
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class TestCrossing:
    def test_a_child_sends_on_a_chan_of_the_parent(self, rt: Runtime) -> None:
        out: Chan[str] = Chan(1)
        t = rt.spawn(greet, out, target=Target.ISOLATED)
        assert out.recv(timeout=DUE) == "hello"
        t.wait(timeout=DUE)

    def test_a_reply_chan_of_the_parent_is_answered_by_the_child(
        self, rt: Runtime
    ) -> None:
        """Capacity 0: each request handed straight to the child's receive."""
        requests: Chan[tuple[int, Chan[int]]] = Chan(0)
        t = rt.spawn(double_each, requests, target=Target.ISOLATED)
        for x in (1, 21):
            reply: Chan[int] = Chan(1)
            requests.send((x, reply), timeout=DUE)
            assert reply.recv(timeout=DUE) == 2 * x
        requests.close()  # ends the child's iteration
        t.wait(timeout=DUE)

    def test_a_reply_chan_of_the_child_is_answered_by_the_parent(
        self, rt: Runtime
    ) -> None:
        requests: Chan[tuple[str, Chan[str]]] = Chan(1)
        t = rt.spawn(ask, requests, target=Target.ISOLATED)
        message, reply = requests.recv(timeout=DUE)
        reply.send(message + "-pong", timeout=DUE)
        assert t.wait(timeout=DUE) == "ping-pong"

    def test_a_childs_runtime_reports_its_task_ends_on_a_chan_of_the_parent(
        self, rt: Runtime
    ) -> None:
        """done= takes the child's proxy of the parent's Chan: a loop task's end
        is sent from the loop, where a proxy cannot send without waiting."""
        done: Chan[TaskDone] = Chan(2)
        quit_: Chan[bool] = Chan(1)
        t = rt.spawn(report_ends, done, quit_, target=Target.ISOLATED)
        ends = {end.name: end for end in (done.recv(timeout=DUE) for _ in range(2))}
        quit_.send(True, timeout=DUE)
        t.wait(timeout=DUE)
        assert (ends["loop"].result, ends["loop"].error) == (42, None)
        assert (ends["thread"].result, ends["thread"].error) == (5, None)

    def test_the_ends_of_tasks_a_childs_shutdown_stopped_reach_the_parent(
        self, rt: Runtime
    ) -> None:
        """The child's call returns with its tasks running: its runtime stops
        them and shuts down, and waits for their ends to cross. The Chan has
        room for one, so most are still waiting for room as it shuts down."""
        count = 20
        done: Chan[TaskDone] = Chan(1)
        t = rt.spawn(leaves_with_tasks_running, done, count, target=Target.ISOLATED)
        ends = [done.recv(timeout=DUE) for _ in range(2 * count)]
        t.wait(timeout=DUE)
        assert len({end.task_id for end in ends}) == 2 * count
        assert sum(isinstance(end.error, StoppedError) for end in ends) >= count

    @pytest.mark.parametrize("kind", sorted(ENDS))
    def test_an_end_that_cannot_cross_arrives_as_a_runtime_error(
        self, rt: Runtime, kind: str
    ) -> None:
        """The child's runtime sends the end, so there is no caller to raise
        to: a result that cannot be pickled, or an error that cannot be
        unpickled, still arrives, as a RuntimeError naming why."""
        done: Chan[TaskDone] = Chan(1)
        quit_: Chan[bool] = Chan(1)
        t = rt.spawn(report_end, kind, done, quit_, target=Target.ISOLATED)
        end = done.recv(timeout=DUE)
        quit_.send(True, timeout=DUE)
        t.wait(timeout=DUE)
        assert end.result is None
        assert isinstance(end.error, RuntimeError)
        assert ("pickle" if kind == "returns-a-lock" else "_Undecodable") in str(
            end.error
        )

    def test_a_shared_event_crosses_next_to_a_chan(self, rt: Runtime) -> None:
        """Made from the children's context, it pickles only as the child
        starts: the Chan's link does not change that."""
        event = rt.process_context.Event()
        out: Chan[int] = Chan(1)
        t = rt.spawn(set_and_send, event, out, target=Target.ISOLATED)
        assert out.recv(timeout=DUE) == 1
        t.wait(timeout=DUE)
        assert event.is_set()


CHILDREN = 4
VALUES = 20


class TestMany:
    """One Chan, its senders or its receivers in several processes."""

    def test_the_values_of_many_child_senders_each_arrive_once(
        self, rt: Runtime
    ) -> None:
        out: Chan[int] = Chan(0)
        tasks = [
            rt.spawn(send_range, out, i * VALUES, VALUES, target=Target.ISOLATED)
            for i in range(CHILDREN)
        ]
        got = [out.recv(timeout=DUE) for _ in range(CHILDREN * VALUES)]
        for t in tasks:
            t.wait(timeout=DUE)
        assert sorted(got) == list(range(CHILDREN * VALUES))

    def test_each_value_goes_to_exactly_one_of_many_child_receivers(
        self, rt: Runtime
    ) -> None:
        """Capacity 0: a send completes only once a child took the value, so
        the close after the last one leaves none behind."""
        inbox: Chan[int] = Chan(0)
        tasks = [
            rt.spawn(collect, inbox, target=Target.ISOLATED) for _ in range(CHILDREN)
        ]
        for x in range(CHILDREN * VALUES):
            inbox.send(x, timeout=DUE)
        inbox.close()  # ends every child's iteration
        got = [x for t in tasks for x in t.wait(timeout=DUE)]
        assert sorted(got) == list(range(CHILDREN * VALUES))


class TestEnds:
    def test_a_home_killed_fails_the_calls_on_its_chan(self, rt: Runtime) -> None:
        """Its link at EOF: a receive waiting at the home when it is killed,
        and a send after, both raise ClosedError, not wait out their timeout."""
        out: Chan[Chan[int]] = Chan(1)
        parked: Chan[bool] = Chan(1)
        t = rt.spawn(home_and_wait, out, parked, target=Target.ISOLATED)
        theirs = out.recv(timeout=DUE)
        errors: list[type[BaseException]] = []

        def receive() -> None:
            try:
                theirs.recv(timeout=DUE * 6)
            except BaseException as e:  # what ended it, whatever it is
                errors.append(type(e))

        receiving = threading.Thread(target=receive)
        receiving.start()
        assert parked.recv(timeout=DUE)  # the parent's receive waits at the home
        assert t.process is not None
        crash(t.process)
        with pytest.raises(ProcessExitError):
            t.wait(timeout=DUE)
        receiving.join(DUE)
        assert errors == [ClosedError]
        with pytest.raises(ClosedError):
            theirs.send(1, timeout=DUE)

    def test_a_close_the_child_posts_last_reaches_the_chan(self, rt: Runtime) -> None:
        """Posted, not waited for, then the child ends: the run's end here
        still applies it before dropping what it handed the child."""
        chan: Chan[int] = Chan(1)
        t = rt.spawn(close_it, chan, target=Target.ISOLATED)
        t.wait(timeout=DUE)
        with pytest.raises(ClosedError):
            chan.recv(timeout=0)

    def test_what_a_child_posts_before_it_returns_all_arrives(
        self, rt: Runtime
    ) -> None:
        """Its exit flushes the link: the posts still queued in the child
        when it returns reach the Chan, in order."""
        chan: Chan[bytes] = Chan(None)
        t = rt.spawn(post_many, chan, target=Target.ISOLATED)
        t.wait(timeout=DUE)
        got = [chan.recv(timeout=DUE) for _ in range(POSTS)]
        assert [(v[0], len(v)) for v in got] == [
            (i % 256, POST_SIZE) for i in range(POSTS)
        ]

    def test_a_child_killed_leaves_the_chan_whole(self, rt: Runtime) -> None:
        """Its waiting receive goes with its link; a value sent after is
        kept for the next receiver."""
        inbox: Chan[int] = Chan(1)
        t = rt.spawn(wait_forever, inbox, target=Target.ISOLATED)
        assert _parked(inbox, receivers=1)
        assert t.process is not None
        crash(t.process)
        with pytest.raises(ProcessExitError):
            t.wait(timeout=DUE)
        assert _parked(inbox, receivers=0)
        inbox.send(5, timeout=0)
        assert inbox.recv(timeout=0) == 5

    def test_a_chan_that_stays_local_cannot_cross(self, rt: Runtime) -> None:
        t = rt.spawn(greet, Chan(1, process=False), target=Target.ISOLATED)
        with pytest.raises(TypeError, match="process=False"):
            t.wait(timeout=DUE)


def receive_error(inbox: Chan[Any]) -> str:
    """The name of the error this child's receive raised; '' if none."""
    try:
        inbox.recv(timeout=DUE)
    except Exception as e:
        return type(e).__name__
    return ""


class TestPost:
    def test_a_child_posts_from_its_event_loop(self, rt: Runtime) -> None:
        out: Chan[int] = Chan(None)
        t = rt.spawn(post_from_the_loop, out, target=Target.ISOLATED)
        assert [out.recv(timeout=DUE) for _ in range(2)] == [1, 2]
        t.wait(timeout=DUE)

    def test_what_a_child_flushed_arrives_though_it_dies(self, rt: Runtime) -> None:
        out: Chan[int] = Chan(None)
        t = rt.spawn(post_and_die, out, target=Target.ISOLATED)
        with pytest.raises(ProcessExitError):
            t.wait(timeout=DUE)
        assert out.recv(timeout=0) == 1

    def test_a_child_cannot_post_on_a_bounded_chan(self, rt: Runtime) -> None:
        out: Chan[int] = Chan(4)
        t = rt.spawn(post_from_the_loop, out, target=Target.ISOLATED)
        with pytest.raises(TypeError, match="unbounded"):
            t.wait(timeout=DUE)
        assert len(out) == 0


class TestCopies:
    """A value is copied only as it crosses; one that cannot cross fails
    where it does."""

    @pytest.mark.parametrize(
        "value",
        [threading.Lock(), ("ask", Chan(1, process=False))],
        ids=["lock", "chan-that-stays-local"],
    )
    def test_a_value_that_cannot_cross_fails_the_child_receiving_it(
        self, rt: Runtime, value: Any
    ) -> None:
        """The send here succeeds: nothing is pickled until the value
        crosses. The child's receive takes it and fails; the value is lost."""
        inbox: Chan[Any] = Chan(1)
        inbox.send(value, timeout=0)
        t = rt.spawn(receive_error, inbox, target=Target.ISOLATED)
        assert t.wait(timeout=DUE) == "PicklingError"
        assert len(inbox) == 0
