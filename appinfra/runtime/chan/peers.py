# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process's links, by the id of the process at the other end, and the
Chans a process hands to a third one.

Main is process 0. A child that needs a link to another asks main for it
(Want), and main's Broker (broker.py) makes it.

A Chan a process holds the proxy of, handed to a third process, crosses as a
token: the home is told (Hand) and names it on its link to that process
(Handed); the frames that carry the token wait behind an Await until it is
named. A home main could not link to that process tells it so through main
(Unnamed). No call is relayed: each goes to the Chan's home over a link of
its caller's process.

Everything but add(), link(), token(), take() and close_links() runs on
rt-io."""

from __future__ import annotations

import contextlib
import itertools
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, assert_never

from ...log import Logger
from .broker import MAIN, Broker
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
    Linking,
    NoPeer,
    PeerEnd,
    Token,
    Unnamed,
    Want,
)


class Exports(Protocol):
    """The objects a link hands across: a Home."""

    def exported(self, object_id: int) -> Any:
        """The Chan *object_id*, or None once released."""

    def register(self, obj: Any) -> int:
        """Count one handing over of *obj*; its id."""


class Side(Protocol):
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
        """Post *frame*, a Linking frame or a Departed."""

    def release(self, object_id: int, count: int) -> None:
        """Release *count* handings over of *object_id*, homed on the other side."""

    def send_end(self, frame: PeerEnd, end: socket.socket) -> None:
        """Post *frame* with *end*'s descriptor attached."""

    def open_peer(self, peer: int) -> Side:
        """Open the end of a link to *peer* that came with a PeerEnd."""

    def drop_fd(self) -> None:
        """Close the descriptor that came with a PeerEnd."""

    def resume(self) -> None:
        """Handle the frames held behind an Await."""

    def end_held(self) -> None:
        """End now a link that ended with frames held: they never resume."""

    def flush(self) -> bool:
        """Wait until the frames posted so far are written."""

    def close(self) -> None:
        """End this side now."""


# Called on rt-io with the link to a process, or None if there is none
OnLink = Callable[[Side | None], None]


@dataclass
class _Awaiting:
    """Tokens not named yet, by their homes, and what resumes once they are."""

    homes: dict[Token, int]
    resume: Callable[[], None]


class Peers:
    """This process's links, keyed by the process at the other end."""

    def __init__(self, lg: Logger, io: IO, me: int, wire: str) -> None:
        """The links of process *me*, served on *io*, each over the *wire* of
        that name (WIRES): the same one in every process of a runtime."""
        self._io, self.me, self.wire = io, me, wire
        # Main's: the making of the links between its children
        self.broker = Broker(lg, self) if me == MAIN else None
        # Guards _links, _departed, _handed, _named_on, _taking, _owed and
        # _io_gone; take() waits on it. Reentrant: _resume_ready() runs under it
        self._cond = threading.Condition(threading.RLock())
        self._links: dict[int, Side] = {}
        # Link closed with frames held, not ended: each Hand they sent is read
        self._departed: set[int] = set()
        self._handed: dict[Token, Handed] = {}  # named, not yet decoded
        # The link each was named on: its id is one of that link's home
        self._named_on: dict[Token, Side] = {}
        self._taking: set[Token] = set()  # take() waits for each
        self._owed: dict[Token, int] = {}  # failed here: its home's answer may come
        self._counts = itertools.count(1)  # of tokens
        # rt-io's alone
        self._wanting: dict[int, list[OnLink]] = {}
        self._awaiting: list[_Awaiting] = []
        # At a home: Expects not answered yet, by the process that handed
        # each token, then token, with the link that asked
        self._expected: dict[int, dict[Token, Side]] = {}
        self._closing = False
        self._broker_gone = False  # a child's: its link to main has ended
        # What resumes once the link to a process has ended (Departed)
        self._after_ended: dict[int, list[Callable[[], None]]] = {}
        # Links that ended with frames held, until they resume or rt-io ends
        self._held_ends: set[Side] = set()
        self._naming: dict[Token, int] = {}  # Hands not answered yet: to whom
        self._watch_io_end()

    def _watch_io_end(self) -> None:
        """Have _io_gone set as rt-io ends, or now if it has."""
        # False first: an end as this registers is not overwritten
        self._io_gone = False  # rt-io has ended
        if not self._io.at_end(self._io_ended):
            self._io_gone = True

    def add(self, link: Side) -> None:
        """*link* is this process's end of its link to *link.peer*."""
        with self._cond:
            self._links[link.peer] = link
            self._departed.discard(link.peer)  # its Hands may come on this one

    def link(self, peer: int) -> Side | None:
        """The link to process *peer*, or None if there is none."""
        with self._cond:
            return self._links.get(peer)

    def token(self) -> Token:
        """A new token, for a Chan this process hands to a third one."""
        return (self.me, next(self._counts))

    def take(self, home: int, token: Token) -> tuple[Side, Handed]:
        """The link to *home* the Chan of *token* was named on, and its naming;
        waits off rt-io until it is named.

        Raises:
            ClosedError: If its home has gone, or never named it.
            OSError: If main could not link this process to its home.
        """
        with self._cond:
            if token not in self._handed and not self._io.on_thread():
                self._taking.add(token)
                try:
                    self._io.call_soon(lambda: self._await_taken(token, home))
                    # rt-io's end: the call may never have run
                    self._cond.wait_for(lambda: token in self._handed or self._io_gone)
                finally:
                    self._taking.discard(token)
            named = self._handed.pop(token, None)
            link = self._named_on.pop(token, None)
        if named is None or named.error is not None or link is None:
            why = "never named" if named is None else named.error
            message = f"channel of process {home} not handed: {why}"
            if named is not None and named.errno:  # retrying may succeed
                raise OSError(named.errno, message)
            raise ClosedError(message)
        return link, named

    def _await_taken(self, token: Token, home: int) -> None:
        """rt-io: have *token* named for the take() waiting for it, unless it
        is named already or take() has returned."""
        with self._cond:
            if token not in self._taking or token in self._handed:
                return
        self._await({token: home}, _nothing)

    def handle(self, link: Side, frame: Linking) -> None:
        """rt-io: a Linking frame that came on *link*."""
        if isinstance(frame, Hand):
            self._hand(link, frame)
        elif isinstance(frame, Handed):
            self._named(link, frame)
        elif isinstance(frame, Expect):
            self._expect(link, frame.tokens)
        elif isinstance(frame, PeerEnd):
            self._peer_end(link, frame.peer)
        elif isinstance(frame, NoPeer):
            self._no_peer(frame)
        elif self.broker is None:  # a child: no frame for main's part comes
            raise TypeError(f"{type(frame).__name__} is main's: none comes to a child")
        elif isinstance(frame, Want):
            self.broker.want(link, frame.peer)
        elif isinstance(frame, Joined):
            self.broker.joined(link.peer, frame.peer)
        elif isinstance(frame, Unnamed):
            self.broker.unnamed(link, frame)
        else:
            assert_never(frame)  # a Linking type with no branch: mypy says which

    def ready(self, link: Side, frame: Await) -> bool:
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
        with None if *peer* has gone, this process is closing, or main has
        gone with no link made."""
        with self._cond:
            link = self._links.get(peer)
            main = self._links.get(MAIN)
        if link is not None:
            then(link)
        elif self.me == MAIN or main is None or self._closing or self._broker_gone:
            then(None)  # main links to every child it has
        else:
            waiting = self._wanting.setdefault(peer, [])
            waiting.append(then)
            if len(waiting) == 1:
                main.send_linking(Want(peer))

    def _hand(self, link: Side, frame: Hand) -> None:
        """At a Chan's home: name it to the process it was handed to."""
        self._expected.get(link.peer, {}).pop(frame.token, None)  # named now
        chan = link.home.exported(frame.object_id)  # kept until named
        self._naming[frame.token] = frame.to

        def name(to: Side | None) -> None:
            if self._naming.pop(frame.token, None) is None:  # answered: Unnamed
                return
            if to is None:  # gone: nothing waits for it
                return
            if chan is None:
                error = "channel released or closed"
                to.send_linking(Handed(frame.token, error=error))
                return
            object_id = to.home.register(chan)
            to.send_linking(Handed(frame.token, object_id, chan._bounded()))

        self.with_link(frame.to, name)

    def sender_gone(self, link: Side) -> None:
        """rt-io: *link* ended with frames held behind its sender's Awaits:
        ask each home of the tokens it handed and are not named whether their
        Hands came (Expect)."""
        self._held_ends.add(link)  # until ended(), or rt-io's end
        sender = link.peer
        with self._cond:
            current = self._links.get(sender) is link
            if current:  # not if replaced: its Hands come on the new link
                self._departed.add(sender)
        if current:
            self._answer_gone(sender)  # asked here before its link closed
        if sender == MAIN:
            self._lose_broker()  # no link it was asked for comes now
        by_home: dict[int, list[Token]] = {}
        with self._cond:
            for waiting in self._awaiting:
                for t, home in waiting.homes.items():
                    if t[0] == sender and t not in self._handed:
                        by_home.setdefault(home, []).append(t)
        for home, tokens in by_home.items():
            self.with_link(home, _expecting(self, home, tuple(tokens)))

    def _expect(self, link: Side, tokens: tuple[Token, ...]) -> None:
        """At a home: *link*'s process waits for *tokens*. A Hand that came
        was answered ahead of this; one whose sender has gone never comes."""
        for t in tokens:
            sender = t[0]
            with self._cond:
                alive = sender in self._links and sender not in self._departed
            if alive:  # its Hand may be on its way: answered as it comes
                self._expected.setdefault(sender, {})[t] = link
            else:
                link.send_linking(Handed(t, error=GONE))

    def _named(self, link: Side, frame: Handed) -> None:
        """A Chan handed here is named on *link*: resume what waits for it."""
        with self._cond:
            owed = self._owed.pop(frame.token, None) is not None  # failed here
            if owed or frame.token in self._handed:  # the first answer stands
                if frame.error is None:  # no proxy takes this handing over
                    link.release(frame.object_id, 1)
                return
            if frame.error == GONE and not self._awaited(frame.token):
                return  # named before the answer to its Expect, and taken
            self._handed[frame.token] = frame
            if frame.error is None:
                self._named_on[frame.token] = link
            self._cond.notify_all()
            # Under the lock: a take() woken by it pops the token once it is free
            self._resume_ready()

    def fail(self, home: int, code: int = 0) -> None:
        """rt-io: there is no link to *home*: its tokens not named fail; with
        errno *code* if main could not make one, as gone if not."""
        if code:
            error = f"main could not link to process {home}: {os.strerror(code)}"
        else:
            error = f"process {home} has gone"
        with self._cond:
            for waiting in self._awaiting:
                for t, h in waiting.homes.items():
                    if h == home and t not in self._handed:
                        self._handed[t] = Handed(t, error=error, errno=code)
                        if code:  # its home lives: its answer may come yet
                            self._owed[t] = home
            self._cond.notify_all()
            self._resume_ready()  # under the lock, as _named()'s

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

    def _peer_end(self, main: Side, peer: int) -> None:
        """In a child: main sent an end of a link to *peer*: open it."""
        link: Side | None = None
        failed: Exception | None = None
        if self._closing:
            main.drop_fd()  # the other side sees the link end
        else:
            try:
                link = main.open_peer(peer)
            except (RuntimeError, OSError) as e:  # its descriptor never came
                failed = e  # none now: the other side sees the link end
        main.send_linking(Joined(peer))  # main may close its copy now
        for then in self._wanting.pop(peer, []):
            then(link)
        if failed is not None:
            raise failed  # rt-io logs it

    def _no_peer(self, frame: NoPeer) -> None:
        """In a child: there is no link to process *frame.peer*."""
        # First: the waits below would fail its tokens as gone, not with why
        self.fail(frame.peer, frame.errno)
        if frame.errno:  # it lives on: its tokens named here are owed an answer
            self._unnamed(frame.peer, frame.errno)
        for then in self._wanting.pop(frame.peer, []):
            then(None)

    def _unnamed(self, to: int, code: int) -> None:
        """rt-io: main could not link this process to *to*, errno *code*: tell
        *to*, through main, of each Chan not named to it for that."""
        with self._cond:
            main = self._links.get(MAIN)
        for token in [t for t, at in self._naming.items() if at == to]:
            del self._naming[token]
            if main is not None:
                main.send_linking(Unnamed(to, token, code))

    def after_ended(self, peer: int, then: Callable[[], None]) -> bool:
        """rt-io: call *then* soon once the link to *peer* has ended; False,
        and *then* never called, if there is none."""
        with self._cond:
            if peer not in self._links:
                return False
        self._after_ended.setdefault(peer, []).append(then)
        return True

    def ended(self, link: Side) -> None:
        """rt-io: *link* has ended."""
        self._held_ends.discard(link)
        peer = link.peer
        with self._cond:
            replaced = self._links.get(peer) is not link
        if replaced:  # its process lives on, over the link that replaced it
            self._forget_asker(link)
            return
        if self.broker is not None:
            self.broker.departed(peer)  # ahead of all main sends of its end
        with self._cond:
            del self._links[peer]
            for token in [t for t, home in self._owed.items() if home == peer]:
                del self._owed[token]  # gone: it names nothing more
        for resume in self._after_ended.pop(peer, []):
            self._io.call_soon(resume)
        if self.broker is not None:
            self.broker.drop(peer)
        if peer == MAIN:
            self._lose_broker()
        for then in self._wanting.pop(peer, []):
            then(None)
        with self._cond:
            self._departed.discard(peer)
        self._answer_gone(peer)
        self._forget_asker(link)
        self.fail(peer)

    def _io_ended(self) -> None:
        """rt-io, as it ends: each link that ended with frames held ends now,
        and a take() waiting returns."""
        with self._cond:  # first: an end below that raises skips nothing else
            self._io_gone = True
            self._cond.notify_all()
        for link in list(self._held_ends):
            self._io.guarded(link.end_held)

    def _forget_asker(self, link: Side) -> None:
        """rt-io: *link* has ended: the Expects it asked are answered no more."""
        for expected in self._expected.values():
            for t in [t for t, asker in expected.items() if asker is link]:
                del expected[t]

    def _answer_gone(self, sender: int) -> None:
        """rt-io: every frame of *sender* read here: a Hand of it asked about
        and not come never comes."""
        for t, asker in self._expected.pop(sender, {}).items():
            asker.send_linking(Handed(t, error=GONE))

    def _lose_broker(self) -> None:
        """rt-io, in a child: its link to main has ended. A link asked for
        never comes: each waiting for one gets None, and later ones too."""
        self._broker_gone = True
        wanting, self._wanting = self._wanting, {}
        for waiting in wanting.values():
            for then in waiting:
                then(None)

    def close_links(self) -> None:
        """In a child, off rt-io, as it exits: close each link to another
        child once the frames posted on it so far are written."""

        def close() -> None:
            self._closing = True

        # Not run: rt-io has ended, closing every link
        self._io.call_and_wait(close)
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

    def then(link: Side | None) -> None:
        if link is None:
            peers.fail(home)
        else:
            link.send_linking(Expect(tokens))

    return then


def _fail_if_none(peers: Peers, home: int) -> OnLink:
    """What fails *home*'s tokens if there is no link to it."""

    def then(link: Side | None) -> None:
        if link is None:
            peers.fail(home)

    return then
