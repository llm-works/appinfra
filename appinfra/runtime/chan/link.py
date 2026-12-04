# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A link: the duplex channel of frames between the two processes of a
process task's run. A Chan handed across it stays in its process, its home;
the other side holds a proxy, whose operations reach the home as calls.

Frames:
    Call     proxy -> home   an operation on an object, with its timeout
    Result   home -> proxy   how a call ended: a value, an error, or cancelled
    Cancel   proxy -> home   the caller gave up waiting
    Return   proxy -> home   a value received for a caller that left, given
                             back to be received again in its send order
    Taken    proxy -> home   a value received was kept, or dropped
    Release  proxy -> home   a proxy is gone, with the times its object was
                             handed to it
    Stop     parent -> child the process task's token stopped
    Report   child -> parent how the task ended, the child's last frame
    Log      child -> parent a record the child logged
    Ask      child -> parent a request to the parent's runtime
    Answer   parent -> child the answer to the Ask of the same seq
"""

from __future__ import annotations

import pickle
import socket
from dataclasses import dataclass
from typing import Any, Self

from ..io import IO, Conn, OnClose, OnFrame


@dataclass(frozen=True, slots=True)
class Call:
    """An operation *op* on *object_id* with encoded *args*, waited at the home."""

    call_id: int
    object_id: int
    op: str
    args: bytes
    timeout: float | None


@dataclass(frozen=True, slots=True)
class Result:
    """How the call *call_id* ended: a *value*, an *error*, or *cancelled*."""

    call_id: int
    value: Any = None
    error: Any = None  # an exception at the home; its bytes on the link
    cancelled: bool = False
    seq: int = 0


@dataclass(frozen=True, slots=True)
class Return:
    """An encoded *value* that call *call_id* received, given back at *seq*."""

    object_id: int
    value: bytes
    seq: int
    call_id: int


@dataclass(frozen=True, slots=True)
class Taken:
    """The value the receive *call_id* carried was kept, or dropped."""

    call_id: int


@dataclass(frozen=True, slots=True)
class Cancel:
    """The caller of *call_id* gave up waiting."""

    call_id: int


@dataclass(frozen=True, slots=True)
class Release:
    """The proxy of *object_id* is gone, the object handed to it *count* times."""

    object_id: int
    count: int


@dataclass(frozen=True, slots=True)
class Stop:
    """Parent -> child: the task's token stopped; the child stops its own."""


@dataclass(frozen=True, slots=True)
class Report:
    """Child -> parent: how the task ended, pickled; the child's last frame."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Log:
    """Child -> parent: a record the child logged, pickled."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Ask:
    """Child -> parent: a request *op* to the parent's runtime, numbered *seq*."""

    seq: int
    op: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class Answer:
    """Parent -> child: the answer to the Ask *seq*: a pickled value, or *error*."""

    seq: int
    payload: bytes = b""
    error: str | None = None


# The frames of a process task's run, beside the objects' frames
Control = Stop | Report | Log | Ask | Answer

Frame = (
    Call
    | Result
    | Cancel
    | Return
    | Taken
    | Release
    | Stop
    | Report
    | Log
    | Ask
    | Answer
)


class Codec:
    """Encodes and decodes frame payloads: plain pickle, which refuses a Chan."""

    def encode(self, value: Any) -> bytes:
        """*value* as bytes for a frame; raises as pickle.dumps()."""
        return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)

    def decode(self, data: bytes) -> Any:
        """The value *data* encodes; raises as pickle.loads()."""
        return pickle.loads(data)


def describe(error: BaseException) -> str:
    """*error* as "Type: message", or its type alone; never raises."""
    name = type(error).__name__
    try:
        message = str(error)
    except Exception:
        return name
    return f"{name}: {message}" if message else name


def link() -> tuple[LinkEnd, LinkEnd]:
    """The two ends of a new link; each process open()s the end it uses."""
    near, far = socket.socketpair()
    return LinkEnd._of(near), LinkEnd._of(far)


class LinkEnd:
    """One end of a link, made by link(): opened or released once in each
    process that holds it. Picklable while a child process starts."""

    _sock: socket.socket | None

    def __init__(self) -> None:
        """Raise TypeError: a link end comes from link()."""
        raise TypeError("a link end comes from link()")

    @classmethod
    def _of(cls, sock: socket.socket) -> Self:
        """The end over *sock*; for link()."""
        end = object.__new__(cls)
        end._sock = sock
        return end

    def open(self, io: IO, on_frame: OnFrame, on_close: OnClose) -> Conn:
        """Serve this end on *io*: frames to *on_frame*, its end to *on_close*."""
        sock = self._claim()
        try:
            return io.open(sock, on_frame, on_close)
        except BaseException:
            sock.close()  # the other side sees the link end
            raise

    def release(self) -> None:
        """Close this process's copy of the end; RuntimeError if taken already."""
        self._claim().close()

    def _claim(self) -> socket.socket:
        """The end's socket, taken once; RuntimeError if taken already."""
        sock, self._sock = self._sock, None
        if sock is None:
            raise RuntimeError("link end already opened or released")
        return sock
