# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The link codec: pickles an endpoint's payloads, the Chans in them crossing
as references to their homes.

A Chan homed on the encoding side arrives as a proxy, one per Chan; a proxy
of this link arrives back as the Chan itself. A proxy of another link crosses
as a token its home names on a link of its own to the decoding side
(peers.py): the decoding side's proxy calls the home over that link. A Chan
made with process=False is refused."""

from __future__ import annotations

import io
import pickle
import threading
import weakref
from typing import Any, Protocol

from .chan import _LOCAL_ONLY, Chan
from .errors import ClosedError
from .home import Home
from .io import MAX_FRAME
from .link import Codec, Handing, Token
from .peers import Peers
from .proxy import Caller, _ChanProxy

_HOMED = "h"  # homed at the side that encoded it
_FAR = "f"  # homed in a third process, which names it to the decoding side
# The longest payload an encoding gives: a frame's own fields (its class,
# ids, op and timeout) take far under the room left to MAX_FRAME
MAX_PAYLOAD = MAX_FRAME - (64 << 10)
# The longest pickled call of a task: room is left for the rest of the message
# it goes in, a child's spawn request or a Scheduler's job
MAX_CALL = MAX_PAYLOAD - 4096
_BACK = "b"  # going back to its home, the side that decodes it


class Side(Caller, Protocol):
    """This process's end of the link, as the codec uses it."""

    home: Home

    def release(self, object_id: int, count: int) -> None:
        """Post a Release of *count* handings over of *object_id*; takes no lock."""

    def awaiting(self, tokens: tuple[tuple[int, Token], ...]) -> None:
        """Have an Await of *tokens* go out ahead of the frame being encoded."""


class _Imported:
    """The handings over of one object one proxy received, for its Release."""

    __slots__ = ("count",)

    def __init__(self) -> None:
        """One handing over, the proxy's first."""
        self.count = 1


class LinkCodec(Codec):
    """The codec of one endpoint: the Chans in its payloads as references."""

    def __init__(self, side: Side) -> None:
        """The codec of *side*, whose home may be set after the codec is made."""
        self._side = side
        self._lock = threading.Lock()  # guards _proxies and _imported
        # The proxy of each object while it lives, and what it received: an
        # entry made with its proxy, so one found with a live proxy is that
        # proxy's. Both drop their entries themselves as a proxy dies; the
        # proxy's finalizer touches neither, as it may run under this lock
        self._proxies: weakref.WeakValueDictionary[int, _ChanProxy[Any]] = (
            weakref.WeakValueDictionary()
        )
        self._imported: weakref.WeakKeyDictionary[_ChanProxy[Any], _Imported] = (
            weakref.WeakKeyDictionary()
        )

    def encode(self, value: Any) -> bytes:
        """*value* as bytes, its Chans as references, for a frame sent next.

        Raises:
            TypeError: If *value* holds a Chan made with process=False.
            ValueError: If the encoding is longer than MAX_PAYLOAD.
            Exception: As pickle.dumps().
        """
        data, handing = self.encode_handed(value)
        self.ahead(handing)
        self.hand_on(handing)
        return data

    def encode_handed(self, value: Any) -> tuple[bytes, Handing]:
        """encode(), and what it handed over; nothing is posted: the frame
        that carries the bytes is posted with it (Endpoint.send_control()),
        or unsent() releases it."""
        buffer = io.BytesIO()
        pickler = _Pickler(buffer, self)
        try:
            pickler.dump(value)
            if (size := buffer.tell()) > MAX_PAYLOAD:
                raise ValueError(f"payload of {size} bytes exceeds {MAX_PAYLOAD}")
        except BaseException:
            for object_id in pickler.handed:
                self._side.home.release(object_id, 1)
            raise
        handing = Handing(
            tuple(pickler.handed), tuple(pickler.hands), tuple(pickler.proxies)
        )
        return buffer.getvalue(), handing

    def ahead(self, handing: Handing) -> None:
        """Post the Await of the Chans of other links *handing* carries: ahead
        of the frame that carries them."""
        if handing.hands:
            self._side.awaiting(handing.tokens())

    def hand_on(self, handing: Handing) -> None:
        """Tell the homes of the Chans of other links *handing* carries that
        they were handed: once the frame that carries them is written, or for
        encode(), is to be posted next."""
        for far, object_id, token in handing.hands:
            far.hand(object_id, self._side.peer, token)

    def unsent(self, handing: Handing) -> None:
        """The bytes of *handing* are never sent: release the Chans of this
        side it handed over; its Chans of other links were never handed."""
        for object_id in handing.ids:
            self._side.home.release(object_id, 1)

    def decode(self, data: bytes) -> Any:
        """The value *data*, from the other side, encodes.

        Raises:
            ClosedError: If a Chan coming back is no longer held at its home.
            Exception: As pickle.loads().
        """
        return _Unpickler(io.BytesIO(data), self).load()

    def _proxy(self, object_id: int, bounded: bool) -> _ChanProxy[Any]:
        """The proxy of *object_id*, one per object, one more handing over
        counted; *bounded*, as its reference says."""
        with self._lock:
            proxy = self._proxies.get(object_id)
            if proxy is not None:
                self._imported[proxy].count += 1
                return proxy
            proxy = _ChanProxy(self._side, object_id, bounded)
            imported = _Imported()
            self._proxies[object_id] = proxy
            self._imported[proxy] = imported
        finalizer = weakref.finalize(proxy, _release, self._side, object_id, imported)
        finalizer.atexit = False  # the link ends with the interpreter
        return proxy

    def _homed(self, object_id: int) -> Chan[Any]:
        """The Chan *object_id* homed here; ClosedError if no longer held."""
        chan = self._side.home.exported(object_id)
        if chan is None:
            raise ClosedError("channel released or closed")
        return chan


class _Pickler(pickle.Pickler):
    """Pickles each Chan as a reference, recording the ids it handed over."""

    def __init__(self, file: io.BytesIO, codec: LinkCodec) -> None:
        """Pickle into *file* for *codec*."""
        super().__init__(file, pickle.HIGHEST_PROTOCOL)
        self._codec = codec
        self.handed: list[int] = []
        # The proxies of other links handed over: their link, id and token,
        # and the proxies themselves
        self.hands: list[tuple[Caller, int, Token]] = []
        self.proxies: list[_ChanProxy[Any]] = []

    def persistent_id(self, obj: Any) -> tuple[Any, ...] | None:
        """A Chan's reference: its kind, its id (with a third process's, its
        home and token), and whether it is bounded; None for anything else,
        pickled as usual."""
        if not isinstance(obj, Chan):
            return None
        side = self._codec._side
        if isinstance(obj, _ChanProxy):
            far = obj._endpoint
            if far is side:
                return (_BACK, obj._object_id, obj._bounded())
            token = far_token(side, obj)
            self.hands.append((far, obj._object_id, token))
            self.proxies.append(obj)
            return (_FAR, far.peer, token, obj._bounded())
        if not obj._process:
            raise TypeError(_LOCAL_ONLY)
        object_id = side.home.register(obj)
        self.handed.append(object_id)
        return (_HOMED, object_id, obj._bounded())


class _Unpickler(pickle.Unpickler):
    """Resolves each reference to its Chan: a proxy, or the Chan itself."""

    def __init__(self, file: io.BytesIO, codec: LinkCodec) -> None:
        """Unpickle *file* for *codec*."""
        super().__init__(file)
        self._codec = codec

    def persistent_load(self, pid: Any) -> Chan[Any]:
        """The Chan *pid* refers to."""
        kind = pid[0]
        if kind == _HOMED:
            return self._codec._proxy(pid[1], pid[2])
        if kind == _BACK:
            return self._codec._homed(pid[1])
        if kind == _FAR:
            return arrived(self._codec._side.peers, pid[1], pid[2])
        raise pickle.UnpicklingError(f"unknown Chan reference {pid!r}")


def far_token(side: Caller, proxy: _ChanProxy[Any]) -> Token:
    """The token *proxy*, of another link, crosses *side*'s link as.

    Raises:
        TypeError: If the proxy is of another runtime's process.
    """
    if proxy._endpoint.peers is not side.peers:
        raise TypeError("a Chan of another runtime's process cannot cross here")
    return side.peers.token()


def arrived(peers: Peers, home: int, token: Token) -> Chan[Any]:
    """The proxy, on this process's link to *home*, of the Chan handed here
    as *token*; waits off rt-io for it to be named. ClosedError if it never is."""
    link, named = peers.take(home, token)
    proxy: Chan[Any] = link.proxy(named.object_id, named.bounded)
    return proxy


def _release(side: Side, object_id: int, imported: _Imported) -> None:
    """Finalizer of a proxy: release the handings over it received."""
    side.release(object_id, imported.count)
