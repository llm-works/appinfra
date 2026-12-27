# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every wire of a link does with the frames it is given, both ends in
one process, and with the values of a task in a child."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import queue
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, Config, ProcessConfig, Runtime, Target
from appinfra.runtime.chan.broker import MAIN
from appinfra.runtime.chan.errors import ClosedError
from appinfra.runtime.chan.io import IO
from appinfra.runtime.chan.link import (
    Await,
    Call,
    Cancel,
    Control,
    Frame,
    PeerEnd,
    Release,
    Result,
    Return,
    link,
)
from appinfra.runtime.chan.wire import WIRES, PickleWire, Wire
from appinfra.runtime.core.cross import Crossing
from appinfra.runtime.core.cross import controls as controls_module
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import NO_CONTROLS, PEER, as_rt_io, running_io

# Seconds a frame may take: the failure path, not a wait
DUE = 10.0
# Longer than a read of the socket, and than what it holds unread
LARGE = os.urandom(3 << 20)
FRAMES: tuple[Frame, ...] = (
    Call(-3, 7, "send", b"args", None),
    Call(4, 7, "recv", b"", 0.5),
    Call(5, 7, "recv", b"", 0),
    Call(6, 7, "recv", b"", 10**400),  # valid, and more than a float holds
    Call(7, 7, "an op of no wire's", b"args", 1.5),
    Result(3, value=b"v", seq=2),
    Call(-5, 7, "send", LARGE, None),
    Result(4, error=b"e"),
    Result(5, cancelled=True),
    Return(7, LARGE, 2),
    Cancel(3),
    Release(7, 2),
    Await(((0, (1, 2)),)),
    Control({"any": ["picklable", 1]}),
)


class Side:
    """One end of a wire, open: what came to it, and whether it has ended."""

    def __init__(self, io: IO, wire: Wire) -> None:
        self.io, self.wire = io, wire
        self.came: queue.SimpleQueue[Frame] = queue.SimpleQueue()
        self.ended = threading.Event()
        wire.open(self.came.put, self.ended.set, fds=True)

    def send(self, *frames: Frame, fd: int | None = None) -> None:
        """Send *frames* from rt-io, as an endpoint does."""

        def send() -> None:
            for frame in frames:
                self.wire.send(frame, fd=fd)

        assert self.io.call_and_wait(send)

    def got(self, count: int) -> list[Frame]:
        """The next *count* frames that came."""
        return [self.came.get(timeout=DUE) for _ in range(count)]

    def flush(self) -> bool:
        """The wire's flush(), on a thread: queue.Empty if it does not return."""
        flushed: queue.SimpleQueue[bool] = queue.SimpleQueue()
        flush = threading.Thread(
            target=lambda: flushed.put(self.wire.flush()), daemon=True
        )
        flush.start()
        return flushed.get(timeout=DUE)

    def take_fd(self) -> int:
        """The descriptor of a frame that came; RuntimeError if it had none."""
        with as_rt_io():
            return self.wire.take_fd()


@pytest.fixture(params=sorted(WIRES))
def sides(request: pytest.FixtureRequest) -> Iterator[tuple[Side, Side]]:
    """The two ends of each wire a config may name, on one rt-io."""
    kind = WIRES[request.param]
    with running_io() as io:
        near, far = link()
        yield Side(io, kind(io, near)), Side(io, kind(io, far))


def test_frames_arrive_whole_and_in_order(sides: tuple[Side, Side]) -> None:
    near, far = sides
    near.send(*FRAMES)
    far.send(*reversed(FRAMES))
    assert far.got(len(FRAMES)) == list(FRAMES)
    assert near.got(len(FRAMES)) == list(reversed(FRAMES))


@pytest.mark.parametrize("args", [b"args", LARGE], ids=["short", "long"])
def test_a_call_its_thread_cannot_write_is_not_sent(
    sides: tuple[Side, Side], args: bytes
) -> None:
    near, far = sides
    call = Call(1, 7, "send", args, None)
    if not near.wire.send_now(call):
        near.send(call)
    near.send(Cancel(1))
    assert far.got(2) == [call, Cancel(1)]


@pytest.mark.parametrize("carrier", [PeerEnd(2), FRAMES[0]], ids=["end", "call"])
def test_a_descriptor_comes_with_its_frame(
    sides: tuple[Side, Side], carrier: Frame
) -> None:
    near, far = sides
    read, write = os.pipe()
    os.set_blocking(read, False)  # what is written is there, or never comes
    with os.fdopen(read, "rb", 0) as reader, os.fdopen(write, "wb", 0):
        near.send(Cancel(1))
        near.send(carrier, fd=write)
        near.send(Cancel(2))
        assert far.got(3) == [Cancel(1), carrier, Cancel(2)]
        with os.fdopen(far.take_fd(), "wb", 0) as came:
            came.write(b"x")
        assert reader.read(1) == b"x"


@pytest.mark.parametrize("about", [16 << 10, 64 << 10])
def test_payloads_arrive_whole_where_a_wire_sends_them_another_way(
    sides: tuple[Side, Side], about: int
) -> None:
    near, far = sides
    calls = [
        Call(size, 7, "send", LARGE[:size], None)
        for size in range(about - 40, about + 2)
    ]
    near.send(*calls)
    assert far.got(len(calls)) == calls
    for call in calls:
        if not near.wire.send_now(call):
            near.send(call)
    assert far.got(len(calls)) == calls


def test_what_was_flushed_arrives_before_the_end(sides: tuple[Side, Side]) -> None:
    near, far = sides
    near.send(*FRAMES)
    assert near.flush()
    near.wire.close()
    assert far.ended.wait(DUE) and near.ended.wait(DUE)
    assert [far.came.get_nowait() for _ in FRAMES] == list(FRAMES)
    for side in sides:
        assert not side.wire.send_now(Call(1, 7, "len", b"", None))
        assert not side.flush()
        with pytest.raises(ClosedError):
            side.wire.send(Cancel(1))


def echo(requests: Chan[bytes], replies: Chan[bytes]) -> None:
    """In a child: send back what comes."""
    for value in requests:
        replies.send(value, timeout=DUE)


@pytest.mark.parametrize("wire", sorted(WIRES))
def test_values_of_any_size_cross_to_a_child_and_back(wire: str) -> None:
    values = [LARGE[:size] for size in (200, 32 << 10, 100 << 10, 3 << 20)] * 3
    requests: Chan[bytes] = Chan(None, process=True)
    replies: Chan[bytes] = Chan(None, process=True)
    with Runtime(quiet_lg(), Config(process=ProcessConfig(wire=wire))) as rt:
        rt.spawn(echo, requests, replies, target=Target.ISOLATED)
        for value in values:
            requests.post(value)
        assert [replies.recv(timeout=DUE) for _ in values] == values
        requests.close()


class Other(PickleWire):
    """A wire told from a runtime's default one by its type."""


def test_both_ends_of_a_child_s_link_are_the_wire_the_config_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child's end is opened in this process, the only one that knows the
    wire, on a link of the test's."""
    monkeypatch.setitem(WIRES, "other", Other)
    monkeypatch.setattr(controls_module, "child_lg", lambda *_: MagicMock())
    for attr in ("sink", "io", "endpoint", "peers", "stop", "controls"):
        monkeypatch.setattr(controls_module._Child, attr, None)
    lg = quiet_lg()
    config = Config(process=ProcessConfig(wire="other"))
    with Runtime(lg, config) as rt, contextlib.ExitStack() as opened:
        assert rt._io is not None and rt._peers is not None  # Private: started
        crossing = Crossing(
            lg, rt._io, MagicMock(), NO_CONTROLS, 1 << 16, rt._peers, PEER
        )
        opened.callback(crossing.close)
        near, far = link()
        opened.callback(near.release)
        linked = dataclasses.replace(crossing.linked, end=far)
        child, _ = controls_module.open_child(linked)
        child_io = controls_module._Child.io
        assert child_io is not None  # open_child() started it
        opened.callback(child_io.stop)  # if an assertion fails before the last
        assert child.peer == MAIN
        for endpoint in (crossing.endpoint, child):
            assert isinstance(endpoint._wire, Other)  # Private
        assert child_io.stop()
