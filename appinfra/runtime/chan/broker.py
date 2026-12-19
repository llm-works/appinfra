# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Main's part in the links between its children: it makes the link a child
asks for (Want), and tells a child of a naming another could not send it for
want of one (Unnamed).

Main makes a socket pair and hands each child its end over the link it has
to it (PeerEnd, the descriptor attached), and closes its copy of an end once
that child has it (Joined). Each pair gets one link; either process ending
ends it. As a child's link to main ends, each child linked to it is told
(Departed), ahead of anything main sends it after.

Everything but links() runs on rt-io."""

from __future__ import annotations

import errno
import os
import socket
import threading
from dataclasses import dataclass, field
from typing import Protocol

from ...log import Logger
from .link import Departed, Frame, Handed, NoPeer, PeerEnd, Unnamed

MAIN = 0  # the id of the main process, the broker


class Child(Protocol):
    """Main's end of its link to a child, as the broker uses it."""

    @property
    def peer(self) -> int:
        """The child at the other end."""

    def send_linking(self, frame: Frame) -> None:
        """Post *frame*."""

    def send_end(self, frame: PeerEnd, end: socket.socket) -> None:
        """Post *frame* with *end*'s descriptor attached."""


class Children(Protocol):
    """Main's links to its children: its Peers."""

    def link(self, peer: int) -> Child | None:
        """The link to child *peer*, or None if there is none."""


@dataclass
class _Pair:
    """A link main is making: its ends, until each child has its own."""

    ends: dict[int, socket.socket] = field(default_factory=dict)


class Broker:
    """Main's making of the links between its children."""

    def __init__(self, lg: Logger, children: Children) -> None:
        """The broker of the links between *children*."""
        self._lg = lg
        self._children = children
        self._lock = threading.Lock()  # guards _linked, which links() reads
        self._linked: set[frozenset[int]] = set()  # both ends taken
        self._pairs: dict[frozenset[int], _Pair] = {}  # being made

    def links(self) -> set[frozenset[int]]:
        """The pairs of children linked to each other."""
        with self._lock:
            return set(self._linked)

    def want(self, link: Child, peer: int) -> None:
        """rt-io: child *link.peer* wants a link to *peer*."""
        asker = link.peer
        target = self._children.link(peer)
        if target is None or peer in (asker, MAIN):
            link.send_linking(NoPeer(peer))
            return
        key = frozenset((asker, peer))
        pair = self._pairs.get(key)
        if pair is not None and pair.ends:  # being made: its ends are on their way
            return
        # None yet, or one that ended at the asker: a new one
        try:
            near, far = socket.socketpair()
        except OSError as e:  # out of descriptors: no link, and no retry
            self._lg.warning(
                "link not made", extra={"exception": e, "asker": asker, "peer": peer}
            )
            # The asker tells the other of each naming it drops (Unnamed)
            link.send_linking(NoPeer(peer, e.errno or errno.EIO))
            return
        self._pairs[key] = _Pair({asker: near, peer: far})
        with self._lock:
            self._linked.discard(key)
        link.send_end(PeerEnd(peer), near)
        target.send_end(PeerEnd(asker), far)

    def unnamed(self, link: Child, frame: Unnamed) -> None:
        """rt-io: child *link.peer* could not name *frame.token* to *frame.to*:
        tell *frame.to*, unless it has gone."""
        target = self._children.link(frame.to)
        if target is None:  # gone: nothing waits for it
            return
        why = f"main could not link to process {link.peer}: {os.strerror(frame.errno)}"
        target.send_linking(Handed(frame.token, error=why, errno=frame.errno))

    def joined(self, child: int, peer: int) -> None:
        """rt-io: *child* has its end of the link to *peer*: close main's copy."""
        key = frozenset((child, peer))
        pair = self._pairs.get(key)
        if pair is None:
            return
        end = pair.ends.pop(child, None)
        if end is not None:
            end.close()
        if not pair.ends:
            del self._pairs[key]
            if all(self._children.link(p) is not None for p in key):
                with self._lock:  # both children still here
                    self._linked.add(key)

    def departed(self, peer: int) -> None:
        """rt-io: *peer*'s link to main has ended; each child linked to it,
        or with a link to it on its way, holds what main sends next behind a
        Departed until that link has ended there too."""
        with self._lock:
            keys = [k for k in self._linked if peer in k]
        keys += [k for k in self._pairs if peer in k]
        others = dict.fromkeys(p for k in keys for p in k if p != peer)
        for other in others:  # once each, in order
            link = self._children.link(other)
            if link is not None:
                link.send_linking(Departed(peer))

    def drop(self, peer: int) -> None:
        """rt-io: *peer* has gone: forget its links, and close its ends of
        those being made; the other child's end may still be on its way, kept
        until it joins."""
        with self._lock:
            self._linked.difference_update([k for k in self._linked if peer in k])
        for key in [k for k in self._pairs if peer in k]:
            pair = self._pairs[key]
            end = pair.ends.pop(peer, None)
            if end is not None:
                end.close()
            if not pair.ends:
                del self._pairs[key]
