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
from dataclasses import dataclass, field, fields
from typing import Any, Protocol, Self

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
    """An encoded *value* a receive of *object_id* took, given back at *seq*."""

    object_id: int
    value: bytes
    seq: int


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


# A Chan handed to a third process, until its home names it on a link to that
# process: the process that handed it, and its count there
Token = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Hand:
    """Handing side -> home: hand *object_id* of this link to process *to*,
    named *token* there."""

    object_id: int
    to: int
    token: Token


@dataclass(frozen=True, slots=True)
class Handed:
    """Home -> the process a Chan was handed to: *token* is *object_id* on
    this link; or *error* says why there is none, with an *errno* if it is an
    OSError's."""

    token: Token
    object_id: int = 0
    bounded: bool = False
    error: str | None = None
    errno: int = 0


@dataclass(frozen=True, slots=True)
class Await:
    """Handing side -> the process it hands to: the frames after this one
    carry *tokens*, (home, token) each: hold them until each is Handed."""

    tokens: tuple[tuple[int, Token], ...]


@dataclass(frozen=True, slots=True)
class Expect:
    """Receiver -> home: the link from the process that handed *tokens* has
    ended with them not named here. Answered with a Handed of each: named,
    or GONE once the home has read the last frame of that process."""

    tokens: tuple[Token, ...]


# The error of a Handed whose Hand never came: its sender ended first
GONE = "the process that handed it has gone"


@dataclass(frozen=True, slots=True)
class Departed:
    """Main -> a child linked to *peer*: *peer*'s link to main has ended. The
    frames after this one wait until the child's link from *peer* has too:
    what *peer* sent comes before what main sends of its end."""

    peer: int


@dataclass(frozen=True, slots=True)
class Want:
    """Child -> main: a link to process *peer*, please."""

    peer: int


@dataclass(frozen=True, slots=True)
class PeerEnd:
    """Main -> child: an end of a link to process *peer*, the descriptor
    attached to the frame."""

    peer: int


@dataclass(frozen=True, slots=True)
class NoPeer:
    """Main -> child: there is no process *peer* to link to; or, with an
    *errno*, main could not make the link, and is not asked again."""

    peer: int
    errno: int = 0


@dataclass(frozen=True, slots=True)
class Joined:
    """Child -> main: the end of the link to *peer* is open here."""

    peer: int


@dataclass(frozen=True, slots=True)
class Unnamed:
    """Child -> main, for process *to*: *token* is not named to it, as main
    could not link the two (*errno*). Main tells *to* (Handed)."""

    to: int
    token: Token
    errno: int


# The frames a home handles, the frames that set links up and hand Chans to a
# third process (handled as they come, never held), and every frame of a link
Homed = Call | Cancel | Return | Release
Linking = Hand | Handed | Expect | Want | PeerEnd | NoPeer | Joined | Unnamed
Frame = Homed | Result | Control | Await | Departed | Linking


def posted(call_id: int) -> bool:
    """Whether a Call of *call_id* was posted: one with an id below zero has no Result."""
    return call_id < 0


# Pickled, a frame is a tuple of its type's place here, then its fields: several
# times cheaper than the frame itself. A wire may encode a Call, a Result or a
# Return its own way (wire.py): a field added to one is added there too
_TYPES: tuple[type[Frame], ...] = (
    Call,
    Result,
    Cancel,
    Return,
    Release,
    Control,
    Hand,
    Handed,
    Await,
    Want,
    PeerEnd,
    NoPeer,
    Joined,
    Expect,
    Departed,
    Unnamed,
)
_TAGS = {kind: tag for tag, kind in enumerate(_TYPES)}


def _fields_of(kind: type[Frame]) -> Callable[[Frame], tuple[Any, ...]]:
    """What gives a frame of *kind* as the tuple of its fields."""
    names = [field.name for field in fields(kind)]
    get = operator.attrgetter(*names)
    return get if len(names) > 1 else lambda frame: (get(frame),)


_FIELDS = {kind: _fields_of(kind) for kind in _TYPES}


def pack(frame: Frame) -> bytes:
    """*frame* pickled, as unpack() reads it."""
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


class Far(Protocol):
    """The link to the home of a Chan handed on: this process's end of it."""

    @property
    def peer(self) -> int:
        """The process at the other end: the Chan's home."""

    def hand(self, object_id: int, to: int, token: Token) -> None:
        """Tell the home *object_id* was handed to process *to* as *token*."""


@dataclass(frozen=True, slots=True)
class Handing:
    """What an encoding handed over: *ids*, of Chans of the encoding side;
    *hands*, the Chans of other links, by their link, id there and token;
    *proxies*, those Chans' proxies, kept until this is let go so that their
    Release comes after their Hand."""

    ids: tuple[int, ...] = ()
    hands: tuple[tuple[Far, int, Token], ...] = ()
    proxies: tuple[object, ...] = field(default=(), compare=False, repr=False)

    def __add__(self, other: Handing) -> Handing:
        """What both handed over."""
        return Handing(
            self.ids + other.ids,
            self.hands + other.hands,
            self.proxies + other.proxies,
        )

    def tokens(self) -> tuple[tuple[int, Token], ...]:
        """The tokens of *hands*, with their homes: an Await's."""
        return tuple((far.peer, token) for far, _, token in self.hands)


class Codec:
    """Encodes and decodes frame payloads: plain pickle, which refuses a Chan."""

    def encode(self, value: Any) -> bytes:
        """*value* as bytes for a frame; raises as pickle.dumps()."""
        return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)

    def encode_handed(self, value: Any) -> tuple[bytes, Handing]:
        """encode(), and what it handed over: nothing."""
        return self.encode(value), Handing()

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

    @classmethod
    def of(cls, sock: socket.socket) -> Self:
        """The end over *sock*, an end of a socket pair another process holds
        the other end of: handed over a link (PeerEnd)."""
        return cls._of(sock)

    def open(
        self, io: IO, on_frame: OnFrame, on_close: OnClose, *, fds: bool = False
    ) -> Conn:
        """Serve this end on *io*: frames to *on_frame*, its end to *on_close*;
        with *fds*, the descriptors attached to frames kept for take_fd()."""
        sock = self._claim()
        try:
            return io.open(sock, on_frame, on_close, fds=fds)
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
