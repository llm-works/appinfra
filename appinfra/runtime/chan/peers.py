# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process's links, by the id of the process at the other end, and the
Chans a process hands to a third one.

Main is process 0, the broker. A child that needs a link to another asks it
(Want); main makes a socket pair and hands each child its end over the link
it has to it (PeerEnd, the descriptor attached), and closes its copy of an
end once that child has it (Joined). Each pair gets one link; either process
ending ends it.

A Chan a process holds the proxy of, handed to a third process, crosses as a
token: the home is told (Hand) and names it on its link to that process
(Handed); the frames that carry the token wait behind an Await until it is
named. No call is relayed: each goes to the Chan's home over a link of its
caller's process.

Everything but token(), take(), links() and close_links() runs on rt-io."""

from __future__ import annotations

import contextlib
import itertools
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .errors import ClosedError
from .io import IO
from .link import (
    GONE,
    Await,
    Expect,
    Frame,
    Hand,
    Handed,
    Joined,
    NoPeer,
    PeerEnd,
    Token,
    Want,
)

MAIN = 0  # the id of the main process, the broker


class Exports(Protocol):
    """The objects a link hands across: a Home."""

    def exported(self, object_id: int) -> Any:
        """The Chan *object_id*, or None once released."""

    def register(self, obj: Any) -> int:
        """Count one handing over of *obj*; its id."""


class Link(Protocol):
    """This process's end of a link, as Peers uses it: an Endpoint."""

    @property
    def peer(self) -> int:
        """The process at the other end."""

    @property
    def home(self) -> Exports:
        """The objects this side hands across."""

    def proxy(self, object_id: int, bounded: bool) -> Any:
        """The proxy of *object_id*, homed on the other side."""

    def send_linking(self, frame: Frame) -> None:
        """Post *frame*, of link.LINKING."""

    def send_end(self, frame: PeerEnd, end: socket.socket) -> None:
        """Post *frame* with *end*'s descriptor attached."""

    def open_peer(self, peer: int) -> Link:
        """Open the end of a link to *peer* that came with a PeerEnd."""

    def drop_fd(self) -> None:
        """Close the descriptor that came with a PeerEnd."""

    def resume(self) -> None:
        """Handle the frames held behind an Await."""

    def flush(self) -> bool:
        """Wait until the frames posted so far are written."""

    def close(self) -> None:
        """End this side now."""


# Called on rt-io with the link to a process, or None if there is none
OnLink = Callable[[Link | None], None]


@dataclass
class _Awaiting:
    """Tokens not named yet, by their homes, and what resumes once they are."""

    homes: dict[Token, int]
    resume: Callable[[], None]


@dataclass
class _Pair:
    """A link main is making: its ends, until each child has its own."""

    ends: dict[int, socket.socket] = field(default_factory=dict)


class Peers:
    """This process's links, keyed by the process at the other end."""

    def __init__(self, io: IO, me: int) -> None:
        """The links of process *me*, served on *io*."""
        self._io = io
        self.me = me
        # Guards _links, _handed and _linked; take() waits on it for a token
        self._cond = threading.Condition()
        self._links: dict[int, Link] = {}
        self._handed: dict[Token, Handed] = {}  # named, not yet decoded
        self._linked: set[frozenset[int]] = set()  # main's: both ends taken
        self._counts = itertools.count(1)  # of tokens; of child ids in main
        # rt-io's alone
        self._wanting: dict[int, list[OnLink]] = {}
        self._awaiting: list[_Awaiting] = []
        # At a home: Expects not answered yet, by the process that handed
        # each token, then token, with the link that asked
        self._expected: dict[int, dict[Token, Link]] = {}
        self._closing = False
        self._pairs: dict[frozenset[int], _Pair] = {}  # main's

    def new_id(self) -> int:
        """In main: the id of a child about to start."""
        return next(self._counts)

    def add(self, link: Link) -> None:
        """*link* is this process's end of its link to *link.peer*."""
        with self._cond:
            self._links[link.peer] = link

    def links(self) -> set[frozenset[int]]:
        """In main: the pairs of children linked to each other."""
        with self._cond:
            return set(self._linked)

    def token(self) -> Token:
        """A new token, for a Chan this process hands to a third one."""
        return (self.me, next(self._counts))

    def take(self, home: int, token: Token) -> tuple[Link, Handed]:
        """The link to *home* the Chan of *token* was named on, and its naming;
        waits off rt-io until it is named.

        Raises:
            ClosedError: If its home has gone, or never named it.
        """
        with self._cond:
            if token not in self._handed and not self._io.on_thread():
                self._io.call_soon(lambda: self._await({token: home}, _nothing))
                self._cond.wait_for(lambda: token in self._handed)
            named = self._handed.pop(token, None)
            link = self._links.get(home)
        if named is None or named.error is not None or link is None:
            why = "never named" if named is None else named.error
            raise ClosedError(f"channel of process {home} not handed: {why}")
        return link, named

    def handle(self, link: Link, frame: Frame) -> None:
        """rt-io: a frame of link.LINKING that came on *link*."""
        if isinstance(frame, Hand):
            self._hand(link, frame)
        elif isinstance(frame, Handed):
            self._named(frame)
        elif isinstance(frame, Expect):
            self._expect(link, frame.tokens)
        elif isinstance(frame, PeerEnd):
            self._peer_end(link, frame.peer)
        elif isinstance(frame, NoPeer):
            self._no_peer(frame.peer)
        elif isinstance(frame, Want):
            self._want(link, frame.peer)
        elif isinstance(frame, Joined):
            self._joined(link.peer, frame.peer)

    def ready(self, link: Link, frame: Await) -> bool:
        """rt-io: True if every token of *frame* is named; if not, *link*'s
        frames are held, and resumed once they are."""
        with self._cond:
            missing = {t: h for h, t in frame.tokens if t not in self._handed}
        if not missing:
            return True
        self._await(missing, link.resume)
        return False

    def _await(self, homes: dict[Token, int], resume: Callable[[], None]) -> None:
        """rt-io: call *resume* once each of *homes*' tokens is named, or
        failed; have the links they come on."""
        self._awaiting.append(_Awaiting(homes, resume))
        for home in set(homes.values()):
            self.with_link(home, _fail_if_none(self, home))
        self._resume_ready()  # named meanwhile, or failed at once

    def with_link(self, peer: int, then: OnLink) -> None:
        """rt-io: call *then* with the link to *peer*, made if there is none;
        with None if *peer* has gone or this process is closing."""
        with self._cond:
            link = self._links.get(peer)
            main = self._links.get(MAIN)
        if link is not None:
            then(link)
        elif self.me == MAIN or main is None or self._closing:
            then(None)  # main links to every child it has
        else:
            waiting = self._wanting.setdefault(peer, [])
            waiting.append(then)
            if len(waiting) == 1:
                main.send_linking(Want(peer))

    def _hand(self, link: Link, frame: Hand) -> None:
        """At a Chan's home: name it to the process it was handed to."""
        self._expected.get(link.peer, {}).pop(frame.token, None)  # named now
        chan = link.home.exported(frame.object_id)  # kept until named

        def name(to: Link | None) -> None:
            if to is None:  # gone: nothing waits for it
                return
            if chan is None:
                error = "channel released or closed"
                to.send_linking(Handed(frame.token, error=error))
                return
            object_id = to.home.register(chan)
            to.send_linking(Handed(frame.token, object_id, chan._bounded()))

        self.with_link(frame.to, name)

    def sender_gone(self, sender: int) -> None:
        """rt-io: the link from *sender* ended with frames held behind its
        Awaits: ask each home of the tokens it handed and are not named
        whether their Hands came (Expect)."""
        by_home: dict[int, list[Token]] = {}
        with self._cond:
            for waiting in self._awaiting:
                for t, home in waiting.homes.items():
                    if t[0] == sender and t not in self._handed:
                        by_home.setdefault(home, []).append(t)
        for home, tokens in by_home.items():
            self.with_link(home, _expecting(self, home, tuple(tokens)))

    def _expect(self, link: Link, tokens: tuple[Token, ...]) -> None:
        """At a home: *link*'s process waits for *tokens*. A Hand that came
        was answered ahead of this; one whose sender has gone never comes."""
        for t in tokens:
            sender = t[0]
            with self._cond:
                alive = sender in self._links
            if alive:  # its Hand may be on its way: answered as it comes
                self._expected.setdefault(sender, {})[t] = link
            else:
                link.send_linking(Handed(t, error=GONE))

    def _named(self, frame: Handed) -> None:
        """A Chan handed here is named: resume what waits for it."""
        with self._cond:
            if frame.error == GONE and not self._awaited(frame.token):
                return  # named before the answer to its Expect: taken already
            self._handed[frame.token] = frame
            self._cond.notify_all()
        self._resume_ready()

    def fail(self, home: int) -> None:
        """rt-io: there is no link to *home*: its tokens not named fail."""
        error = f"process {home} has gone"
        with self._cond:
            for waiting in self._awaiting:
                for t, h in waiting.homes.items():
                    if h == home and t not in self._handed:
                        self._handed[t] = Handed(t, error=error)
            self._cond.notify_all()
        self._resume_ready()

    def _awaited(self, token: Token) -> bool:
        """Under the condition: whether something waits for *token*."""
        return any(token in w.homes for w in self._awaiting)

    def _resume_ready(self) -> None:
        """Resume, soon, what waits for tokens each of which is named."""
        with self._cond:
            handed = self._handed
            done = [w for w in self._awaiting if all(t in handed for t in w.homes)]
        for waiting in done:
            self._awaiting.remove(waiting)
            self._io.call_soon(waiting.resume)

    def _peer_end(self, main: Link, peer: int) -> None:
        """In a child: main sent an end of a link to *peer*: open it."""
        link: Link | None = None
        if self._closing:
            main.drop_fd()  # the other side sees the link end
        else:
            link = main.open_peer(peer)
        main.send_linking(Joined(peer))  # main may close its copy now
        for then in self._wanting.pop(peer, []):
            then(link)

    def _no_peer(self, peer: int) -> None:
        """In a child: there is no process *peer*."""
        for then in self._wanting.pop(peer, []):
            then(None)
        self.fail(peer)

    def _want(self, link: Link, peer: int) -> None:
        """In main: child *link.peer* wants a link to *peer*."""
        asker = link.peer
        with self._cond:
            target = self._links.get(peer)
        if target is None or peer in (asker, MAIN):
            link.send_linking(NoPeer(peer))
            return
        key = frozenset((asker, peer))
        pair = self._pairs.get(key)
        if pair is not None and pair.ends:  # being made: its ends are on their way
            return
        # None yet, or one that ended at the asker: a new one
        near, far = socket.socketpair()
        self._pairs[key] = _Pair({asker: near, peer: far})
        with self._cond:
            self._linked.discard(key)
        link.send_end(PeerEnd(peer), near)
        target.send_end(PeerEnd(asker), far)

    def _joined(self, child: int, peer: int) -> None:
        """In main: *child* has its end of the link to *peer*: close main's copy."""
        key = frozenset((child, peer))
        pair = self._pairs.get(key)
        if pair is None:
            return
        end = pair.ends.pop(child, None)
        if end is not None:
            end.close()
        if not pair.ends:
            with self._cond:
                self._linked.add(key)

    def ended(self, link: Link) -> None:
        """rt-io: *link* has ended."""
        peer = link.peer
        with self._cond:
            if self._links.get(peer) is not link:
                return  # a link replaced since
            del self._links[peer]
            self._linked.difference_update([k for k in self._linked if peer in k])
        for key in [k for k in self._pairs if peer in k]:  # main's
            for end in self._pairs.pop(key).ends.values():
                end.close()
        for then in self._wanting.pop(peer, []):
            then(None)
        # Every frame of *peer* read: a Hand of it not come never comes
        for t, asker in self._expected.pop(peer, {}).items():
            asker.send_linking(Handed(t, error=GONE))
        for expected in self._expected.values():  # those *peer* asked
            for t in [t for t, asker in expected.items() if asker is link]:
                del expected[t]
        self.fail(peer)

    def close_links(self) -> None:
        """In a child, off rt-io, as it exits: close each link to another
        child once the frames posted on it so far are written."""
        closing = threading.Event()

        def close() -> None:
            self._closing = True
            closing.set()

        self._io.call_soon(close)
        closing.wait()
        with self._cond:
            links = [link for peer, link in self._links.items() if peer != MAIN]
        for link in links:
            with contextlib.suppress(Exception):
                link.flush()
            link.close()


def _nothing() -> None:
    """A resume with nothing to resume: take() waits on the condition."""


def _expecting(peers: Peers, home: int, tokens: tuple[Token, ...]) -> OnLink:
    """What sends *home* an Expect of *tokens*; fails them without a link."""

    def then(link: Link | None) -> None:
        if link is None:
            peers.fail(home)
        else:
            link.send_linking(Expect(tokens))

    return then


def _fail_if_none(peers: Peers, home: int) -> OnLink:
    """What fails *home*'s tokens if there is no link to it."""

    def then(link: Link | None) -> None:
        if link is None:
            peers.fail(home)

    return then
