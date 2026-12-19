# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Latest read by several threads and tasks, and one that follows a Chan of
another process."""

from __future__ import annotations

import asyncio
import contextlib
import pickle
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Latest,
    Runtime,
    StoppedError,
    Target,
    this_task,
)
from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.link import link
from appinfra.runtime.chan.proxy import _ChanProxy
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import NO_CONTROLS, PEER, own_peers, running_io
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@dataclass
class Homed:
    """A Chan at its *home*, and its proxy at the *user*, in one process."""

    home: Endpoint
    user: Endpoint
    chan: Chan[Any]
    proxy: _ChanProxy[Any]


@pytest.fixture
def homed() -> Iterator[Homed]:
    with running_io() as io:
        near, far = link()
        home = Endpoint(MagicMock(), io, near, NO_CONTROLS, own_peers(io), PEER)
        user = Endpoint(MagicMock(), io, far, NO_CONTROLS, own_peers(io), PEER)
        chan: Chan[Any] = Chan(None)
        proxy: _ChanProxy[Any] = _ChanProxy(
            user, home.home.register(chan), bounded=False
        )
        yield Homed(home, user, chan, proxy)
        user.close()
        home.close()


def at_least(level: int) -> Callable[[int], bool]:
    """True of a value of *level* or more."""
    return lambda value: value >= level


def waiting(latest: Latest[Any], count: int) -> bool:
    """Whether *count* readers wait on *latest* before wait_until() gives up."""
    return wait_until(lambda: len(latest._waiters) == count)  # Private


class TestReaders:
    def test_every_reader_is_woken_at_each_set(self) -> None:
        """Three readers wait for three levels, each returning at its own."""
        latest = Latest(0)
        got: dict[int, int] = {}

        def reads(level: int) -> None:
            got[level] = latest.wait(at_least(level), DUE)

        readers = [threading.Thread(target=reads, args=(n,)) for n in (1, 2, 3)]
        for reader in readers:
            reader.start()
        for level in (1, 2, 3):
            assert waiting(latest, 4 - level)
            latest.set(level)
        for reader in readers:
            reader.join(DUE)
        assert got == {1: 1, 2: 2, 3: 3}

    def test_the_close_ends_a_wait_under_way(self, rt: Runtime) -> None:
        latest = Latest(0)
        task = rt.spawn(latest.wait, at_least(1))
        assert waiting(latest, 1)
        latest.close()
        with pytest.raises(ChanClosedError):
            task.wait(DUE)

    @pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
    def test_the_stop_of_its_task_ends_a_wait(
        self, rt: Runtime, is_async: bool
    ) -> None:
        latest = Latest(0)

        def waits() -> str:
            try:
                return str(latest.wait(at_least(1), stop=this_task().stop))
            except StoppedError:
                return "stopped"

        async def awaits() -> str:
            try:
                stop = this_task().stop
                return str(await latest.awaited(at_least(1), stop=stop))
            except (StoppedError, asyncio.CancelledError):
                return "stopped"

        task = rt.spawn(awaits if is_async else waits)
        assert waiting(latest, 1)
        assert task.cancel().wait(DUE) == "stopped"
        assert not latest._waiters

    def test_a_wait_times_out(self) -> None:
        latest = Latest(0)
        with pytest.raises(TimeoutError):
            latest.wait(at_least(1), 0.01)
        with pytest.raises(TimeoutError):
            asyncio.run(latest.awaited(at_least(1), 0.01))
        assert not latest._waiters


def _fails() -> None:
    raise ImportError("no such class here")


class Undecodable:
    """Pickles, and fails to unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_fails, ())


class Unpicklable:
    """Fails to pickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        raise pickle.PicklingError("stays here")


class TestAcrossALink:
    @pytest.mark.parametrize(
        "bad, error, side",
        [
            (Undecodable, ImportError, "user"),
            (Unpicklable, pickle.PicklingError, "home"),
        ],
    )
    def test_a_value_that_cannot_cross_ends_it_with_why(
        self, homed: Homed, bad: Callable[[], Any], error: type[Exception], side: str
    ) -> None:
        """The *side* that could not have it cross logs it."""
        latest = Latest(0)
        latest.follow(homed.proxy)
        for value in (1, bad(), 2):
            homed.chan.send(value)
        with pytest.raises(error):
            latest.wait(at_least(2), DUE)
        assert (latest.get(), latest.is_closed()) == (1, True)
        assert homed.chan.recv(0) == 2  # no longer followed
        logged = getattr(homed, side)._lg.error.call_args.kwargs["extra"]["exception"]
        assert isinstance(logged, error)

    def test_closed_each_wait_raises_an_error_of_its_own(self, homed: Homed) -> None:
        latest = Latest(0)
        latest.follow(homed.proxy)
        homed.chan.close()
        with pytest.raises(ChanClosedError) as first:
            latest.wait(at_least(1), DUE)
        with pytest.raises(ChanClosedError) as second:
            latest.wait(at_least(1), DUE)
        assert first.value is not second.value

    def test_ended_it_takes_no_more(self, homed: Homed) -> None:
        latest = Latest(0)
        end = latest.follow(homed.proxy)
        homed.chan.send(1)
        latest.wait(at_least(1), DUE)
        end()
        assert wait_until(lambda: not homed.chan._state.receivers)  # Private
        homed.chan.send(2)
        # 2 may reach the late recv the end abandoned, and be given back in flight
        assert (latest.get(), homed.chan.recv(DUE)) == (1, 2)

    def test_ended_the_links_end_does_not_close_it(self, homed: Homed) -> None:
        latest = Latest(0)
        latest.follow(homed.proxy)()
        homed.user.close()
        assert not latest.is_closed()

    def test_following_over_a_closed_link_raises(self, homed: Homed) -> None:
        homed.user.close()
        with pytest.raises(ChanClosedError):
            Latest(0).follow(homed.proxy)


# -- in a child: module level, so it is imported there ------------------------


def sends_levels(chans: Chan[Chan[int]], top: int, end: Chan[None]) -> None:
    """Hand over a Chan made here, send each level up to *top* on it, and end
    with it open."""
    levels: Chan[int] = Chan(None)
    chans.send(levels, timeout=DUE)
    for level in range(1, top + 1):
        levels.send(level)
    end.recv(timeout=DUE)


def follows_to_the_end(levels: Chan[int]) -> int:
    """Follow *levels* until it is closed; the last value."""
    latest = Latest(0)
    latest.follow(levels)
    with contextlib.suppress(ChanClosedError):
        latest.wait(lambda level: False, DUE)
    return latest.get()


class TestAcrossProcesses:
    def test_a_chan_of_a_child_sets_it_until_the_child_ends(self, rt: Runtime) -> None:
        chans: Chan[Chan[int]] = Chan(1)
        end: Chan[None] = Chan(1)
        rt.spawn(sends_levels, chans, 50, end, target=Target.ISOLATED)
        latest = Latest(0)
        latest.follow(chans.recv(DUE))
        assert latest.wait(at_least(50), DUE) == 50
        end.send(None)
        with pytest.raises(ChanClosedError):
            latest.wait(at_least(51), DUE)

    def test_a_child_follows_a_chan_of_its_parent(self, rt: Runtime) -> None:
        levels: Chan[int] = Chan(None)
        task = rt.spawn(follows_to_the_end, levels, target=Target.ISOLATED)
        for level in (1, 2, 3):
            levels.send(level)
        levels.close()
        assert task.wait(DUE) == 3
