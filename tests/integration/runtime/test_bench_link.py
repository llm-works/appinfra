# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The link benchmark: its values arrive by every way; its least round trip,
when its child cannot start or does not answer."""

from __future__ import annotations

import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ProcessExitError,
    Runtime,
    Target,
    this_task,
)
from appinfra.runtime.bench import Load, link_rates
from appinfra.runtime.bench import link as link_module
from tests.helpers.lg import quiet_lg

_ROOT = Path(__file__).parents[3]  # where tests.helpers imports from


class _NoStart(multiprocessing.Process):
    """A child process that fails to start."""

    def start(self) -> None:
        raise OSError("no fork")


class _Context:
    """A process context whose children fail to start."""

    def Process(self, **kwargs: Any) -> _NoStart:  # noqa: N802 (as the context's)
        return _NoStart(**kwargs)


def test_a_child_that_cannot_start_raises_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[socket.socket] = []
    socketpair = socket.socketpair

    def recorded() -> tuple[socket.socket, socket.socket]:
        pair = socketpair()
        made.extend(pair)
        return pair

    monkeypatch.setattr(link_module, "_context", _Context)
    monkeypatch.setattr(link_module.socket, "socketpair", recorded)
    with pytest.raises(OSError, match="no fork"):
        link_module.least_round_trip(1, b"x")
    assert len(made) == 2
    assert all(end.fileno() == -1 for end in made)  # both closed


def test_an_aborted_queue_stream_lets_its_process_exit() -> None:
    """Its values never reach the child: the process ends with the abort."""
    ended = subprocess.run(
        [sys.executable, "-m", "tests.helpers.queue_abort"],
        capture_output=True,
        text=True,
        timeout=60,  # the failure path: a process waiting at exit
        cwd=_ROOT,
    )
    assert ended.returncode == 1
    assert "RuntimeError: aborted" in ended.stderr


def hang(sock: socket.socket) -> None:
    """In the child: hold the socket and answer nothing, for far longer than
    the patched DUE; without the bound, the parent's read then fails."""
    threading.Event().wait(10.0)


def test_a_child_that_does_not_answer_times_out_and_is_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout is what is tested: DUE is made short."""
    monkeypatch.setattr(link_module, "DUE", 0.2)
    monkeypatch.setattr(link_module, "echo", hang)
    with pytest.raises(TimeoutError):
        link_module.least_round_trip(1, b"x")
    assert multiprocessing.active_children() == []


def fail(*args: Any) -> None:
    """In the child: fail before the first report."""
    raise ValueError("no values taken")


@pytest.mark.parametrize("way", ["post", "send", "recv", "queue"])
def test_a_child_that_fails_raises_its_own_error(
    monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    monkeypatch.setattr(link_module, "DUE", 10.0)  # the failure path: a timeout
    monkeypatch.setattr(link_module, "take", fail)
    plan = link_module._Plan(way, tasks=1, each=1, samples=0)
    with (
        Runtime(quiet_lg()) as rt,
        pytest.raises(ValueError, match="no values taken"),
    ):
        link_module._stream(rt, Load(b"x"), plan)


class Unreadable:
    """A value that can be pickled, but not unpickled."""

    def __reduce__(self) -> Any:
        """Unpickled by fail()."""
        return fail, ()


def test_a_value_the_child_cannot_unpickle_raises_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(link_module, "DUE", 10.0)  # the failure path: a timeout
    with (
        Runtime(quiet_lg()) as rt,
        pytest.raises(ValueError, match="no values taken"),
    ):
        link_rates(rt, Load(Unreadable()), count=12)


def test_a_killed_child_raises_how_it_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    """Though the sender sees the closed link before the runtime sees the exit."""

    def killed(rt: Any, load: Any, plan: Any, put: Any, taking: Any, _: Any) -> None:
        os.kill(taking.process.detail().pid, signal.SIGKILL)
        raise ChanClosedError("link closed")

    monkeypatch.setattr(link_module, "_measure", killed)
    plan = link_module._Plan("send", tasks=1, each=1, samples=0)
    with Runtime(quiet_lg()) as rt, pytest.raises(ProcessExitError) as raised:
        link_module._stream(rt, Load(b"x"), plan)
    assert raised.value.exitcode == -signal.SIGKILL


class Taken(list[int]):
    """A source of values: the id of the task that took each."""

    def get(self) -> None:
        """Take one, as from a Queue."""
        self.append(this_task().id)

    def recv(self, timeout: float) -> None:
        """Take one, as from a Chan."""
        self.get()


@pytest.mark.parametrize(
    ("way", "receivers"), [("post", 1), ("send", 1), ("recv", 4), ("queue", 1)]
)
def test_many_tasks_receive_only_with_recv(
    monkeypatch: pytest.MonkeyPatch, way: str, receivers: int
) -> None:
    monkeypatch.setattr(link_module, "ROUNDS", 1)
    plan, taken = link_module._Plan(way, tasks=4, each=3, samples=0), Taken()
    args = (plan, taken, Chan(1), Chan(None))
    with Runtime(quiet_lg()) as rt:
        rt.spawn(link_module.take, *args, target=Target.LOCAL).wait(timeout=10.0)
    assert (len(taken), len(set(taken))) == (12, receivers)


@pytest.mark.parametrize("senders", [1, 2])
def test_every_way_delivers_its_values(senders: int) -> None:
    """A latency is of one sender: with several there is none."""
    load = Load([1, 2, 3], holds=3, tasks=senders)
    with Runtime(quiet_lg()) as rt:
        rates = link_rates(rt, load, count=12)
    for stream in (rates.post, rates.send, rates.recv, rates.queue):
        assert stream.rate > 0
        assert (stream.latency is None) == (senders > 1)
