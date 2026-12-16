# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A link: the duplex channel of frames between two processes. A Chan handed
across it stays in its process, its home; the other side holds a proxy, whose
operations reach the home as calls.

Frames:
    Call     proxy -> home   an operation on an object, with its timeout; one
                             with an id below zero was posted: it has no Result
    Result   home -> proxy   how a call ended: a value, an error, or cancelled
    Cancel   proxy -> home   the caller gave up waiting
    Return   proxy -> home   a value received for a caller that left, given
                             back to be received again in its send order
    Taken    proxy -> home   a value received was kept, or dropped
    Release  proxy -> home   a proxy is gone, with the times its object was
                             handed to it
    Control  either way      a frame of whoever opened the link, to the other
                             side's controls; the link does not look inside

A frame of any other type is refused by the side that reads it.
"""

from __future__ import annotations

import operator
import pickle
import socket
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any, Self

from .io import IO, Conn, OnClose, OnFrame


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
class Control:
    """A *frame* of whoever opened the link, for the other side's controls."""

    frame: object


# The frames a home handles, and every frame of a link
Homed = Call | Cancel | Return | Taken | Release
Frame = Homed | Result | Control


def posted(call_id: int) -> bool:
    """Whether a Call of *call_id* was posted: one with an id below zero has no Result."""
    return call_id < 0


# On the link a frame is a tuple of its type's place here, then its fields:
# several times cheaper to pickle than the frame itself
_TYPES: tuple[type[Frame], ...] = (
    Call,
    Result,
    Cancel,
    Return,
    Taken,
    Release,
    Control,
)
_TAGS = {kind: tag for tag, kind in enumerate(_TYPES)}


def _fields_of(kind: type[Frame]) -> Callable[[Frame], tuple[Any, ...]]:
    """What gives a frame of *kind* as the tuple of its fields."""
    names = [field.name for field in fields(kind)]
    get = operator.attrgetter(*names)
    return get if len(names) > 1 else lambda frame: (get(frame),)


_FIELDS = {kind: _fields_of(kind) for kind in _TYPES}


def pack(frame: Frame) -> bytes:
    """*frame* as its bytes on the link."""
    kind = type(frame)
    return pickle.dumps((_TAGS[kind], *_FIELDS[kind](frame)), pickle.HIGHEST_PROTOCOL)


def unpack(payload: bytes) -> Frame:
    """The frame pack() made *payload* of; TypeError for bytes of no frame."""
    packed = pickle.loads(payload)
    try:
        tag = packed[0]
        if type(tag) is not int or not 0 <= tag < len(_TYPES):  # a bool or -1 too
            raise TypeError(f"no frame tag: {tag!r}")
        frame: Frame = _TYPES[tag](*packed[1:])
        return frame
    except (IndexError, KeyError, TypeError) as e:
        raise TypeError(f"unknown link frame: {type(packed).__name__}") from e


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
