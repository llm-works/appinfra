# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The wire of a link: what carries its frames from one process to the other.

An endpoint gives it frames and gets frames back; how they travel is the
wire's own. The two ends of a link use the same one. A frame's payload is
bytes already: a wire never pickles or unpickles a caller's value."""

from __future__ import annotations

import struct
from collections.abc import Callable
from typing import Protocol

from .io import IO, MAX_DIRECT, Conn
from .link import Call, Frame, LinkEnd, Result, Return, pack, unpack
from .waiter import on_io

# A wire's callbacks, run on rt-io: a frame that came, and the link's end
OnFrame = Callable[[Frame], None]
OnClose = Callable[[], None]


class Wire(Protocol):
    """One end of a link's wire: each frame arrives whole, once, in the order
    sent, and the frames that came before the link's end arrive before it."""

    def open(self, on_frame: OnFrame, on_close: OnClose, *, fds: bool = False) -> None:
        """Start: each frame goes to *on_frame*, the link's end, once, to
        *on_close*, maybe before this returns; with *fds*, descriptors are
        kept for take_fd(). ClosedError, and the end closed, if rt-io is
        stopped."""

    def send(self, frame: Frame, fd: int | None = None) -> None:
        """rt-io: queue *frame*, never waiting; ClosedError once closed. *fd*
        goes with it, open until the other side has it."""

    def send_now(self, call: Call) -> bool:
        """Write *call* from the caller's thread; False, and nothing sent, if
        it cannot go at once: send() it then."""

    def take_fd(self) -> int:
        """rt-io: the descriptor that came with the frame just read, now the
        caller's; RuntimeError if none did."""

    def flush(self) -> bool:
        """Wait, off rt-io, until the frames sent so far are written; False if
        the link closed first."""

    def close(self) -> None:
        """Close now, dropping the frames not written yet; idempotent."""


class PickleWire:
    """A wire that sends each frame pickled whole over the link's socket."""

    _conn: Conn
    _on_frame: OnFrame
    _on_close: OnClose

    def __init__(self, io: IO, end: LinkEnd) -> None:
        """The wire of *end*, to be served on *io* once open()."""
        self._io, self._end = io, end

    def open(self, on_frame: OnFrame, on_close: OnClose, *, fds: bool = False) -> None:
        """As Wire.open()."""
        self._on_frame, self._on_close = on_frame, on_close
        self._conn = self._end.open(self._io, self._read, self._ended, fds=fds)

    def send(self, frame: Frame, fd: int | None = None) -> None:
        """As Wire.send()."""
        self._conn.send(pack(frame), fd=fd)

    def send_now(self, call: Call) -> bool:
        """As Wire.send_now()."""
        return self._conn.send_now(pack(call))

    def take_fd(self) -> int:
        """As Wire.take_fd()."""
        return self._conn.take_fd()

    def flush(self) -> bool:
        """As Wire.flush()."""
        return self._conn.flush()

    def close(self) -> None:
        """As Wire.close()."""
        self._conn.close()

    @on_io
    def _read(self, conn: Conn, payload: bytes) -> None:
        """rt-io: hand on the frame *payload* holds; TypeError, which rt-io
        logs, if it holds none."""
        self._conn = conn  # open() may not have returned yet
        self._on_frame(unpack(payload))

    @on_io
    def _ended(self, conn: Conn) -> None:
        """rt-io: the link ended."""
        self._conn = conn  # as in _read()
        self._on_close()


# The fixed-length binary header, little-endian: the frame's kind and flags, two
# ids (or an id and a seq), a timeout
_HEAD = struct.Struct("<BBqqd")
_FOLLOWS, _NO_TIMEOUT = 1, 2  # flags: the payload is the next message; no timeout
# The longest payload rt-io copies behind its header; a longer one follows
# uncopied, which costs less from about here
_BESIDE = 16 << 10
# The longest payload a caller's thread sends, always in one message with its
# header: of two, the second could be refused
_AT_ONCE = MAX_DIRECT - _HEAD.size
# The kinds of a header, all below 0x80, the first byte of every pickle: a
# Call's is its op's place here, and the other frames' come after
_OPS = ("send", "recv", "len", "close", "undeliverable")
_CALLS = {op: kind for kind, op in enumerate(_OPS)}
_VALUE, _ERROR, _CANCELLED, _RETURN = range(len(_OPS), len(_OPS) + 4)
_PICKLED = 0x80

# A header's fields: kind, the two ids, and the timeout
_Head = tuple[int, int, int, float | None]


class FixedLenWire(PickleWire):
    """A wire that sends a Call, a Result or a Return as a fixed-length binary
    header and its payload, not pickled again: a long one in the next message of
    the socket, uncopied. Any other frame, and one with a descriptor, goes as
    PickleWire sends it."""

    # rt-io's: the header read last, if its payload is the next message
    _headed: _Head | None = None

    def send(self, frame: Frame, fd: int | None = None) -> None:
        """As Wire.send()."""
        packed = _packed(frame, _BESIDE) if fd is None else None
        if packed is None:
            super().send(frame, fd)
            return
        head, payload = packed
        if len(payload) > _BESIDE:
            # Nothing comes between the two: send_now() is refused while bytes
            # wait, and the codec keeps a payload within a message
            self._conn.send(head)
            self._conn.send(payload)
        else:
            self._conn.send(head + payload)

    def send_now(self, call: Call) -> bool:
        """As Wire.send_now()."""
        if len(call.args) > _AT_ONCE:
            return False
        packed = _packed(call, _AT_ONCE)
        if packed is None:
            return super().send_now(call)
        head, args = packed
        return self._conn.send_now(head + args)

    @on_io
    def _read(self, conn: Conn, payload: bytes) -> None:
        """rt-io: hand on the frame *payload* holds, or ends."""
        if self._headed is not None:
            head, self._headed = self._headed, None
        elif payload[0] == _PICKLED:
            super()._read(conn, payload)
            return
        else:
            kind, flags, first, second, timeout = _HEAD.unpack_from(payload)
            head = kind, first, second, None if flags & _NO_TIMEOUT else timeout
            if flags & _FOLLOWS:
                self._headed = head
                return
            payload = payload[_HEAD.size :]
        self._conn = conn  # as in PickleWire._read()
        self._on_frame(_framed(head, payload))


def _packed(frame: Frame, beside: int) -> tuple[bytes, bytes] | None:
    """*frame* as its header and its payload, which the header says follows if
    it is longer than *beside*; None for one to be pickled."""
    if (split := _split(frame)) is None:
        return None
    (kind, first, second, timeout), payload = split
    flags = _FOLLOWS if len(payload) > beside else 0
    if timeout is None:
        flags |= _NO_TIMEOUT
    try:
        return _HEAD.pack(kind, flags, first, second, timeout or 0.0), payload
    except (struct.error, OverflowError):  # a timeout too large for a float
        return None


def _split(frame: Frame) -> tuple[_Head, bytes] | None:
    """The header's fields of *frame*, and its payload; None if it has none."""
    if isinstance(frame, Call):
        kind = _CALLS.get(frame.op)
        if kind is None:
            return None
        return (kind, frame.call_id, frame.object_id, frame.timeout), frame.args
    if isinstance(frame, Return):
        return (_RETURN, frame.object_id, frame.seq, None), frame.value
    if not isinstance(frame, Result):
        return None
    if frame.cancelled:
        return (_CANCELLED, frame.call_id, frame.seq, None), b""
    if frame.error is not None:
        return (_ERROR, frame.call_id, frame.seq, None), frame.error
    return (_VALUE, frame.call_id, frame.seq, None), frame.value


def _framed(head: _Head, payload: bytes) -> Frame:
    """The frame _split() made *head* and *payload* of; TypeError for a header
    of no kind."""
    kind, first, second, timeout = head
    if kind < len(_OPS):
        return Call(first, second, _OPS[kind], payload, timeout)
    if kind == _VALUE:
        return Result(first, value=payload, seq=second)
    if kind == _ERROR:
        return Result(first, error=payload, seq=second)
    if kind == _CANCELLED:
        return Result(first, cancelled=True, seq=second)
    if kind == _RETURN:
        return Return(first, payload, second)
    raise TypeError(f"unknown link frame: kind {kind}")


# The wires a runtime's config may name (ProcessConfig.wire): what makes each,
# not yet open, over an end of a link
WIRES: dict[str, Callable[[IO, LinkEnd], Wire]] = {
    "pickle": PickleWire,
    "fixed_len": FixedLenWire,
}
