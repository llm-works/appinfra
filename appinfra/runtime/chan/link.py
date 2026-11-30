# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A link: the duplex channel of frames between two processes that the
runtime makes for each run of a process task. Objects a process hands across
it (a Chan made with process=True) stay in that process, their home; the
other side holds proxies, whose operations reach the home as calls and come
back as results. The home pushes to proxies that keep a copy.

Frames:
    Call     proxy -> home   an operation on an object, with its timeout
    Result   home -> proxy   how a call ended: a value, an error, or cancelled
    Cancel   proxy -> home   the caller gave up: the home answers with the
                             result already decided, or cancelled, never both
    Return   proxy -> home   a value received for a caller that left, given
                             back to be received again in its send order
    Taken    proxy -> home   a value received was kept (or dropped): every
                             receive's value is answered by a Taken or a
                             Return, and in flight at its home until then
    Push     home -> proxy   the latest version of an object a proxy copies
    Release  proxy -> home   a proxy is gone, with the times its object was
                             handed to it: dropped there once every handing
                             over is released
    Stop     parent -> child the process task's token stopped
    Report   child -> parent how the task ended, the child's last frame
    Log      child -> parent a record the child logged
    Ask      child -> parent a request to the parent's runtime: an op, and
                             its argument (the next task id, say)
    Answer   parent -> child the answer to the Ask of the same seq: a value,
                             or why there is none

A frame's payload (Call.args, Result.value and Result.error, Return.value,
Push.value) crosses as bytes, encoded by the Codec of the side that sends
it, and decoded by the side that uses it. Only the payload: a payload that
cannot be decoded fails its own call, while the frame itself, with the call
it answers, still arrives. Every other field is a plain int, str, float or
bool, which any side can rebuild: a frame's own pickling never fails at the
receiver, where the link would have to drop it, leaving its caller waiting.

The link itself is an AF_UNIX socketpair, one end per process, each served
by its process's rt-io as a framed connection (runtime/io.py): a frame is
one pickled dataclass above.

Internal: callers use the objects, never the link."""

from __future__ import annotations

import pickle
import socket
from dataclasses import dataclass
from typing import Any, Self

from ..io import IO, Conn, OnClose, OnFrame


@dataclass(frozen=True, slots=True)
class Call:
    """An operation *op* on the object *object_id*, homed on the other side,
    with *args*, the encoded tuple of its arguments. *timeout*, relative,
    becomes a deadline as the home receives the call: the wait is kept
    there, so a call that timed out took nothing."""

    call_id: int
    object_id: int
    op: str
    args: bytes
    timeout: float | None


@dataclass(frozen=True, slots=True)
class Result:
    """How the call *call_id* ended: its *value*, the *error* it raised, or
    *cancelled* after a Cancel came before any outcome; value and error are
    encoded once on the link. A value received carries its *seq*, its number
    in the send order, for a Return."""

    call_id: int
    value: Any = None
    error: Any = None  # an exception at the home; its bytes on the link
    cancelled: bool = False
    seq: int = 0


@dataclass(frozen=True, slots=True)
class Return:
    """*value*, encoded, number *seq* in the send order of the object
    *object_id*, received by the call *call_id* for a caller that left:
    received again in its place. Encoded anew by the side giving it back,
    which decoded it, its Chans with it, as it does every Result."""

    object_id: int
    value: bytes
    seq: int
    call_id: int


@dataclass(frozen=True, slots=True)
class Taken:
    """The value the Result of the receive *call_id* carried is kept by its
    caller, or dropped on the side that received it: no longer in flight at
    its home, which a Return would otherwise give it back to."""

    call_id: int


@dataclass(frozen=True, slots=True)
class Cancel:
    """The caller of *call_id* gave up waiting."""

    call_id: int


@dataclass(frozen=True, slots=True)
class Push:
    """The latest *value*, encoded, of the object *object_id*, its
    *version*-th."""

    object_id: int
    version: int
    value: bytes


@dataclass(frozen=True, slots=True)
class Release:
    """The proxy of *object_id* on the sending side is gone, the object
    handed to it *count* times."""

    object_id: int
    count: int


@dataclass(frozen=True, slots=True)
class Stop:
    """Parent -> child: the task's token stopped; the child stops its own."""


@dataclass(frozen=True, slots=True)
class Report:
    """Child -> parent: how the task ended, pickled (*payload*). The child's
    last frame: everything its proxies posted comes before it."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Log:
    """Child -> parent: a record the child logged, pickled (*payload*), as
    MPQueueHandler prepared it."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Ask:
    """Child -> parent: a request *op* to the parent's runtime, with its
    argument pickled (*payload*); answered by the Answer of the same *seq*."""

    seq: int
    op: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class Answer:
    """Parent -> child: the answer to the Ask *seq*: its value pickled
    (*payload*), or *error*, why the parent has none."""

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
    | Push
    | Release
    | Stop
    | Report
    | Log
    | Ask
    | Answer
)


class Codec:
    """Encodes the payloads of frames, and decodes them: plain pickle here,
    which refuses any Chan in a payload. An endpoint's link codec turns the
    process Chans in a payload into references to their homes."""

    def encode(self, value: Any) -> bytes:
        """*value* as bytes for a frame.

        Raises:
            Exception: As pickle.dumps(), for a value that cannot be encoded.
        """
        return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)

    def decode(self, data: bytes) -> Any:
        """The value *data* encodes.

        Raises:
            Exception: As pickle.loads(), for bytes that cannot be decoded
                here (a class this process cannot import).
        """
        return pickle.loads(data)


def describe(error: BaseException) -> str:
    """*error* as "Type: message", or its type alone when it has no message
    or str() of it raises: its code may be a payload's, run on a side that
    must not fail for it."""
    name = type(error).__name__
    try:
        message = str(error)
    except Exception:
        return name
    return f"{name}: {message}" if message else name


def link() -> tuple[LinkEnd, LinkEnd]:
    """A link between two processes: ``near, far = link()``. Each end goes to
    the process that uses it, which open()s it there; a process that hands
    an end to another release()s its own copy once the other has it."""
    near, far = socket.socketpair()
    return LinkEnd._of(near), LinkEnd._of(far)


class LinkEnd:
    """One end of a link, not opened yet: picklable while a child process
    starts, as multiprocessing hands its socket over then. Opened or
    released once in each process that holds it. Made by link()."""

    _sock: socket.socket | None

    def __init__(self) -> None:
        """Refused: a link end comes from link().

        Raises:
            TypeError: Always.
        """
        raise TypeError("a link end comes from link()")

    @classmethod
    def _of(cls, sock: socket.socket) -> Self:
        """The end over *sock*; for link()."""
        end = object.__new__(cls)
        end._sock = sock
        return end

    def open(self, io: IO, on_frame: OnFrame, on_close: OnClose) -> Conn:
        """Start using the link from this process, served by *io*: each
        frame from the other side goes to *on_frame*, the link's end to
        *on_close*, on *io*'s thread (IO.open()).

        Raises:
            RuntimeError: If the end was opened or released here already.
            ClosedError: If *io* is stopped; the end is closed then.
        """
        sock = self._claim()
        try:
            return io.open(sock, on_frame, on_close)
        except BaseException:
            sock.close()  # the other side sees the link end
            raise

    def release(self) -> None:
        """Close this process's copy of the end, leaving the link to the
        process that uses it.

        Raises:
            RuntimeError: If the end was opened or released here already.
        """
        self._claim().close()

    def _claim(self) -> socket.socket:
        """The end's socket, taken: once.

        Raises:
            RuntimeError: If it was taken already.
        """
        sock, self._sock = self._sock, None
        if sock is None:
            raise RuntimeError("link end already opened or released")
        return sock
