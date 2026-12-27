# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan handed to a third process: homed at A, handed on by main, used at B
over the link of A and B that main brokers. Three processes' links in one
process, on one rt-io: main's to A and to B, and A's to B as main makes it."""

from __future__ import annotations

import asyncio
import errno
import gc
import os
import queue
import socket
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, ChanClosedError, ChanReply, Promise
from appinfra.runtime.chan import broker as broker_module
from appinfra.runtime.chan import chan as chan_module
from appinfra.runtime.chan import handing as handing_module
from appinfra.runtime.chan import io as io_module
from appinfra.runtime.chan import promise as promise_module
from appinfra.runtime.chan.broker import MAIN, Broker
from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.io import IO
from appinfra.runtime.chan.link import GONE, Expect, Handed, Want, link
from appinfra.runtime.chan.peers import Peers
from appinfra.runtime.chan.proxy import _ChanProxy
from appinfra.runtime.chan.waiter import ThreadWaiter
from tests.helpers.rt_io import NO_CONTROLS, WIRE, running_io
from tests.helpers.wait import wait_until

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 5.0
A, B = 1, 2  # the children's ids, their blocks as main's runtime numbers them


@dataclass
class Three:
    """Main, A and B, by their Peers and their links to main."""

    io: IO
    main: Peers
    a: Peers
    b: Peers
    a_main: Endpoint
    b_main: Endpoint

    def proxy(self, chan: Chan[Any]) -> _ChanProxy[Any]:
        """*chan*, homed at A, as B has it once main handed it on."""
        at_main = self.link(self.main, A).decode(_encoded(self.a_main, chan))
        user: _ChanProxy[Any] = self.b_main.decode(
            _encoded(self.link(self.main, B), at_main)
        )
        # Private: taken, and its Await no longer holds B's link to main
        assert wait_until(lambda: self.b_main._held is None)
        return user

    def link(self, peers: Peers, peer: int) -> Endpoint:
        """The link of *peers* to *peer*."""
        return cast(Endpoint, peers._links[peer])  # Private

    @property
    def broker(self) -> Broker:
        """Main's making of the links between A and B."""
        return _broker(self.main)


def _broker(main: Peers) -> Broker:
    assert main.broker is not None  # main's Peers
    return main.broker


def _encoded(endpoint: Endpoint, value: Any) -> bytes:
    """*value* as a frame of *endpoint* posted next carries it: what it hands
    over is handed on at once."""
    return endpoint._codec.encode(value)  # Private


def _peers(io: IO, me: int) -> Peers:
    """The links of process *me*, its log a mock."""
    return Peers(MagicMock(), io, me, WIRE)


def _child(io: IO, main: Peers, child: int, lg: Any) -> tuple[Peers, Endpoint]:
    """Child *child*'s Peers and its link to main, main's end made too."""
    near, far = link()
    Endpoint(MagicMock(), io, near, NO_CONTROLS, main, child)
    peers = Peers(lg, io, child, WIRE)
    return peers, Endpoint(lg, io, far, NO_CONTROLS, peers, MAIN, fds=True)


@pytest.fixture
def three() -> Iterator[Three]:
    with running_io() as io:
        main = _peers(io, MAIN)
        a, a_main = _child(io, main, A, MagicMock())
        b, b_main = _child(io, main, B, MagicMock())
        yield Three(io, main, a, b, a_main, b_main)


def _out_of_descriptors(
    monkeypatch: pytest.MonkeyPatch,
    times: int,
    on_fail: Callable[[], None] = lambda: None,
) -> None:
    """Main's socketpair() fails its first *times* calls, out of descriptors,
    calling *on_fail* on rt-io at each."""
    pair = socket.socketpair
    failed: list[bool] = []

    def socketpair() -> tuple[socket.socket, socket.socket]:
        if len(failed) < times:
            failed.append(True)
            on_fail()
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return pair()

    monkeypatch.setattr(broker_module.socket, "socketpair", socketpair)


class _HeldAsk:
    """*peers*' asks for a link to *peer*, held until release(); those after
    it go on at once. On rt-io, as with_link()."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, peers: Peers, peer: int
    ) -> None:
        self._with_link, self._peer = peers.with_link, peer
        self._held: list[Callable[[Any], None]] = []
        self._released = False
        monkeypatch.setattr(peers, "with_link", self._asked)

    def _asked(self, peer: int, then: Callable[[Any], None]) -> None:
        if peer == self._peer and not self._released:
            self._held.append(then)
            return
        self._with_link(peer, then)

    def release(self) -> None:
        self._released = True
        held, self._held = self._held, []
        for then in held:
            self._with_link(self._peer, then)


def _raised_in_thread(fn: Callable[[], Any]) -> queue.SimpleQueue[BaseException | None]:
    """Call *fn* on a thread of its own; what it raised, or None, comes on
    the queue returned."""
    raised: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

    def call() -> None:
        try:
            fn()
            raised.put(None)
        except BaseException as e:
            raised.put(e)

    threading.Thread(target=call, daemon=True).start()
    return raised


def _fails() -> None:
    raise ImportError("no such class here")


class Undecodable:
    """Pickles, and fails to unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_fails, ())


class _Gated:
    """*peers*' condition: once armed, rt-io's release of it after naming a
    token a take() waits for holds rt-io until that take() has returned."""

    def __init__(self, peers: Peers, taken: threading.Event) -> None:
        self._cond, self._peers, self._taken = peers._cond, peers, taken  # Private
        self._depth = threading.local()
        self.armed, self.won = True, False

    def __enter__(self) -> _Gated:
        self._cond.__enter__()
        self._depth.n = getattr(self._depth, "n", 0) + 1
        return self

    def __exit__(self, *exc: object) -> None:
        self._depth.n -= 1
        peers = self._peers
        fire = (
            self.armed
            and self._depth.n == 0
            and peers._io.on_thread()  # Private
            and any(t in peers._handed for t in peers._taking)  # Private
        )
        self.armed = self.armed and not fire
        self._cond.__exit__(*exc)
        if fire:
            self.won = self._taken.wait(DUE)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cond, name)


class TestLinks:
    def test_a_wait_named_as_a_take_returns_is_resumed(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B's take() pops the token as soon as rt-io lets go of the lock it
        named it under: the Await that holds B's link to main still resumes."""
        taken = threading.Event()
        take = three.b.take

        def taking(home: int, token: Any) -> Any:
            try:
                return take(home, token)
            finally:
                taken.set()

        monkeypatch.setattr(three.b, "take", taking)
        named = three.b._named  # Private

        def held_for_take(link: Any, frame: Handed) -> None:  # on rt-io
            wait_until(lambda: bool(three.b._taking))  # Private: take() waits first
            named(link, frame)

        monkeypatch.setattr(three.b, "_named", held_for_take)
        gated = _Gated(three.b, taken)
        monkeypatch.setattr(three.b, "_cond", gated)
        three.proxy(Chan(1))  # waits for B's link to main to resume
        assert not gated.armed and gated.won  # the take() waited, and returned first

    def test_the_user_calls_the_home_over_their_own_link(self, three: Three) -> None:
        proxy = three.proxy(Chan(1))
        assert proxy._endpoint is three.link(three.b, A)  # Private
        assert wait_until(lambda: three.broker.links() == {frozenset((A, B))})

    @pytest.mark.parametrize("flag", [True, False], ids=["flag", "no flag"])
    def test_an_end_that_came_is_not_inherited_by_a_program_it_runs(
        self, three: Three, monkeypatch: pytest.MonkeyPatch, flag: bool
    ) -> None:
        """Where reads cannot ask for it (macOS), each end is made so as it comes."""
        if not flag:
            monkeypatch.setattr(io_module, "_CLOEXEC", 0)
        three.proxy(Chan(1))  # the link of A and B made
        for end in (three.link(three.a, B), three.link(three.b, A)):
            conn = end._wire._conn  # Private
            assert not os.get_inheritable(conn._sock.fileno())

    def test_a_chan_handed_twice_is_one_proxy(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        assert three.proxy(chan) is three.proxy(chan)

    def test_both_asking_at_once_get_one_link(self, three: Three) -> None:
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.a.with_link(B, got.put))
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        ends = {got.get(timeout=DUE).peer, got.get(timeout=DUE).peer}
        assert ends == {A, B}
        assert wait_until(lambda: three.broker.links() == {frozenset((A, B))})

    def test_a_frame_of_mains_part_at_a_child_is_refused(self, three: Three) -> None:
        raised: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def handle() -> None:
            try:
                three.a.handle(three.a_main, Want(B))
                raised.put(None)
            except BaseException as e:
                raised.put(e)

        three.io.call_soon(handle)
        assert isinstance(raised.get(timeout=DUE), TypeError)

    def test_a_link_to_no_process_is_none(self, three: Three) -> None:
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.b.with_link(99, got.put))
        assert got.get(timeout=DUE) is None

    @pytest.mark.parametrize("a_first", [False, True], ids=["B fails", "A fails"])
    def test_a_chan_handed_over_a_pair_main_cannot_make_raises_oserror(
        self, three: Three, monkeypatch: pytest.MonkeyPatch, a_first: bool
    ) -> None:
        """Whichever of A's and B's asks main fails, B's use of the Chan A
        names to B raises main's error, for the user to retry. A failed: A
        tells B through main, and B's own ask, after, makes the link."""
        # The other's ask waits until main has failed the first
        if a_first:
            held = _HeldAsk(monkeypatch, three.b, A)
        else:
            held = _HeldAsk(monkeypatch, three.a, B)
        _out_of_descriptors(monkeypatch, 1, lambda: three.io.call_soon(held.release))
        at_main = three.link(three.main, A).decode(_encoded(three.a_main, Chan(1)))
        raised: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def use() -> None:
            try:
                three.b_main.decode(_encoded(three.link(three.main, B), at_main))
                raised.put(None)
            except BaseException as e:
                raised.put(e)

        threading.Thread(target=use, daemon=True).start()
        error = raised.get(timeout=DUE)
        assert isinstance(error, OSError) and error.errno == errno.EMFILE

    def test_a_chan_awaited_after_main_could_not_link_its_home_raises_oserror(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B's link to main is held as A's naming to B fails, out of
        descriptors: the Await for that Chan, read once the link resumes,
        fails with main's error, though B's own ask would make the link."""
        to_b, held = three.link(three.main, B), (MAIN, 999)
        to_b.awaiting(((MAIN, held),))
        assert wait_until(lambda: three.b_main._held is not None)  # Private
        _out_of_descriptors(monkeypatch, 1)
        at_main = three.link(three.main, A).decode(_encoded(three.a_main, Chan(1)))
        sent = _encoded(to_b, at_main)  # its Await held behind the first
        # Private: A's failed naming, through main, came ahead of the Await
        assert wait_until(lambda: bool(three.b._handed))
        to_b.send_linking(Handed(held, error="closed"))  # the link resumes
        assert wait_until(lambda: three.b_main._held is None)  # Private
        raised = _raised_in_thread(lambda: three.b_main.decode(sent))
        error = raised.get(timeout=DUE)
        assert isinstance(error, OSError) and error.errno == errno.EMFILE

    def test_a_chan_handed_once_main_can_link_again_is_taken(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Main could not link A and B once: the next Chan of A handed to B
        is taken, though B awaits it before A asks to name it."""
        _HeldAsk(monkeypatch, three.b, A)  # A's asks alone make the link
        _out_of_descriptors(monkeypatch, 1)

        def hand(to_b: Endpoint) -> queue.SimpleQueue[BaseException | None]:
            at_main = three.link(three.main, A).decode(_encoded(three.a_main, Chan(1)))
            sent = _encoded(to_b, at_main)
            return _raised_in_thread(lambda: three.b_main.decode(sent))

        to_b = three.link(three.main, B)
        assert isinstance(hand(to_b).get(timeout=DUE), OSError)
        held = _HeldAsk(monkeypatch, three.a, B)  # A's naming after B's wait
        raised = hand(to_b)
        assert wait_until(lambda: bool(three.b._taking) or not raised.empty())
        three.io.call_soon(held.release)
        assert raised.get(timeout=DUE) is None

    def test_a_send_of_a_chan_over_a_pair_main_cannot_make_raises_at_the_sender(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Main sends a Chan homed at A to one homed at B: B's home cannot
        take it, and the send raises main's error."""
        _out_of_descriptors(monkeypatch, 1)
        at_b: Chan[Any] = Chan(1)
        to_b = three.link(three.main, B).decode(_encoded(three.b_main, at_b))
        of_a = three.link(three.main, A).decode(_encoded(three.a_main, Chan(1)))
        raised: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def send() -> None:
            try:
                to_b.send(of_a, timeout=DUE)
                raised.put(None)
            except BaseException as e:
                raised.put(e)

        threading.Thread(target=send, daemon=True).start()
        error = raised.get(timeout=DUE)
        assert isinstance(error, OSError) and error.errno == errno.EMFILE
        assert len(at_b) == 0

    @pytest.mark.parametrize("order", ["named", "taken first", "home failed"])
    def test_a_naming_after_a_token_failed_does_not_replace_the_failure(
        self, three: Three, order: str
    ) -> None:
        """A token failed, as when main could not link B to A: a naming of
        it that comes after, over a link made since, is not taken, and its
        handing over is released at its home, though the failure was taken.
        Nothing is kept for it once its home has answered."""
        token = (MAIN, 999)
        to_b = three.link(three.main, B)
        object_id = to_b.home.register(Chan(1))

        def on_io(fn: Callable[[], None]) -> None:
            done = threading.Event()
            three.io.call_soon(lambda: (fn(), done.set()))
            assert done.wait(DUE)

        def name() -> None:
            three.b._named(three.b_main, Handed(token, object_id))  # Private

        def take() -> None:
            with pytest.raises(OSError) as raised:
                three.b.take(A, token)
            assert raised.value.errno == errno.EMFILE

        on_io(lambda: three.b._await({token: A}, lambda: None))  # Private
        if order == "home failed":  # A's own ask failed: main relays its answer
            failed = Handed(token, error="no link", errno=errno.EMFILE)
            on_io(lambda: three.b._named(three.b_main, failed))  # Private
            take()
        else:
            on_io(lambda: three.b.fail(A, errno.EMFILE))
            if order == "taken first":
                take()
                on_io(name)
            else:
                on_io(name)
                take()
            assert wait_until(lambda: to_b.home.exported(object_id) is None)
        assert token not in three.b._handed  # Private
        assert token not in three.b._owed  # Private

    def test_a_take_once_rt_io_has_ended_raises(self, three: Three) -> None:
        three.io.stop()
        raised = _raised_in_thread(lambda: three.b.take(A, (MAIN, 999)))
        assert isinstance(raised.get(timeout=DUE), ChanClosedError)

    def test_a_take_returns_as_rt_io_ends_though_a_held_link_end_raises(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """take()'s call to rt-io never runs, as when rt-io ended first: only
        rt-io's end answers it, though ending a held link raised then."""
        token, raising = (MAIN, 999), MagicMock()
        raising.end_held.side_effect = RuntimeError("its end failed")
        three.b._held_ends.add(raising)  # Private
        monkeypatch.setattr(three.b, "_await_taken", lambda token, home: None)
        raised = _raised_in_thread(lambda: three.b.take(A, token))
        assert wait_until(lambda: token in three.b._taking)  # Private: waits
        three.io.stop()
        assert isinstance(raised.get(timeout=DUE), ChanClosedError)

    def test_closing_the_links_once_rt_io_has_ended_returns(self, three: Three) -> None:
        three.proxy(Chan(1))  # B has a link to A
        three.io.stop()
        raised = _raised_in_thread(three.b.close_links)
        assert raised.get(timeout=DUE) is None

    def test_a_call_held_behind_an_await_as_rt_io_ends_raises(
        self, three: Three
    ) -> None:
        """B's link to main holds frames behind an Await never named: rt-io's
        end ends that link at once, and B's call on it raises."""
        to_b = three.link(three.main, B)
        user: Chan[int] = three.b_main.decode(_encoded(to_b, Chan(1)))
        to_b.awaiting(((A, (MAIN, 999)),))
        assert wait_until(lambda: three.b_main._held is not None)  # Private
        raised = _raised_in_thread(user.recv)
        assert wait_until(lambda: bool(three.b_main._pending))  # Private: asked
        three.io.stop()
        assert isinstance(raised.get(timeout=DUE), ChanClosedError)

    def test_an_ask_after_a_pair_main_could_not_make_makes_it(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _out_of_descriptors(monkeypatch, 1)
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        assert got.get(timeout=DUE) is None
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        assert got.get(timeout=DUE) is three.link(three.b, A)
        assert wait_until(lambda: three.broker.links() == {frozenset((A, B))})

    def test_an_end_whose_descriptor_never_came_is_none(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B is out of descriptors as A's end comes: B's wait ends, main closes
        its copy, so A's end ends too, and B asks anew."""
        open_peer = three.b_main.open_peer
        lost: list[bool] = []

        def no_descriptor(peer: int) -> Any:
            if not lost:
                lost.append(True)
                three.b_main.drop_fd()  # as the kernel would have
                raise RuntimeError("no descriptor came with the frame")
            return open_peer(peer)

        monkeypatch.setattr(three.b_main, "open_peer", no_descriptor)
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        assert got.get(timeout=DUE) is None
        assert wait_until(lambda: three.a.link(B) is None)  # its end closed
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        assert got.get(timeout=DUE) is three.link(three.b, A)

    def test_an_end_sent_as_its_pair_ends_keeps_the_link(self, three: Three) -> None:
        """B's link ends in the round A's Want is handled: A's end still goes out."""
        to_a, to_b = three.link(three.main, A), three.link(three.main, B)
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()

        def want_then_end() -> None:
            three.a._wanting[B] = [got.put]  # Private: as A's Want left it
            three.main.handle(to_a, Want(B))
            three.main.ended(to_b)

        three.io.call_soon(want_then_end)
        assert got.get(timeout=DUE).peer == B  # the end of a link to a process gone
        assert not three.a_main._closed  # Private
        assert wait_until(lambda: not three.broker._pairs)  # Private: A joined
        assert three.broker.links() == set()  # B has gone

    def test_a_chan_named_on_a_replaced_link_is_taken_on_it(self, three: Three) -> None:
        """Its id is one of that link's home: a link replacing it is not used."""
        three.proxy(Chan(1))  # the link of A and B made
        first, token = three.link(three.b, A), (MAIN, 55)
        named = threading.Event()

        def name() -> None:
            three.b.handle(first, Handed(token, object_id=7, bounded=True))
            named.set()

        three.io.call_soon(name)
        assert named.wait(DUE)
        near, far = link()
        Endpoint(MagicMock(), three.io, near, NO_CONTROLS, _peers(three.io, A), B)
        second = Endpoint(MagicMock(), three.io, far, NO_CONTROLS, three.b, A)
        assert three.link(three.b, A) is second  # replaced
        assert three.b.take(A, token)[0] is first

    def test_a_token_named_before_take_registers_leaves_no_wait(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """take() queues its registration; the naming comes first and take()
        returns: the registration, run after, waits for nothing."""
        three.proxy(Chan(1))  # the link of A and B made
        first, token = three.link(three.b, A), (MAIN, 66)
        gate, queued = threading.Event(), threading.Event()

        def name_at_the_gate() -> None:
            assert gate.wait(DUE)
            three.b.handle(first, Handed(token, object_id=7, bounded=True))

        three.io.call_soon(name_at_the_gate)
        call_soon = three.io.call_soon

        def spied(fn: Any) -> None:
            call_soon(fn)
            queued.set()

        monkeypatch.setattr(three.io, "call_soon", spied)
        taken: queue.SimpleQueue[Any] = queue.SimpleQueue()
        thread = threading.Thread(
            target=lambda: taken.put(three.b.take(A, token)), daemon=True
        )
        thread.start()
        assert queued.wait(DUE)  # take() queued its registration
        gate.set()
        assert taken.get(timeout=DUE)[0] is first
        thread.join(DUE)
        assert not thread.is_alive()
        synced = threading.Event()
        call_soon(synced.set)  # after the registration
        assert synced.wait(DUE)
        assert not three.b._awaiting  # Private

    def test_a_link_that_ended_is_made_again(self, three: Three) -> None:
        first = three.proxy(Chan(1))
        three.link(three.b, A).close()
        assert wait_until(lambda: A not in three.b._links)  # Private
        chan: Chan[int] = Chan(1)
        again = three.proxy(chan)
        assert again is not first
        again.send(3, timeout=DUE)
        assert chan.recv(0) == 3


class TestSenderGone:
    """Main hands B a Chan of A whose Hand to A it never writes, and its link
    to B ends with B's frames held behind the Await."""

    TOKEN = (MAIN, 999)
    LATER = (MAIN, 1000)  # of a second Await, held behind the first

    def _held_then_cut(self, three: Three, later: bool = False) -> Endpoint:
        """B's link to main, held on TOKEN (and LATER behind it) and ended;
        A's question parked."""
        three.proxy(Chan(1))  # the link of A and B made
        three.link(three.main, B).awaiting(((A, self.TOKEN),))
        if later:
            three.link(three.main, B).awaiting(((A, self.LATER),))
        # Private: held, LATER too, before close() drops what is unwritten
        held = three.b_main
        assert wait_until(lambda: held._held is not None and len(held._held) >= later)
        three.link(three.main, B).close()
        expected = three.a._expected  # Private
        assert wait_until(lambda: self.TOKEN in expected.get(MAIN, {}))
        return three.b_main

    def test_a_gone_after_its_token_was_named_is_ignored(self, three: Three) -> None:
        """A named TOKEN, then answered B's Expect for it GONE, while LATER, of
        the same Await, was still to come: TOKEN stays named."""
        three.proxy(Chan(1))  # the link of A and B made
        three.link(three.main, B).awaiting(((A, self.TOKEN), (A, self.LATER)))
        held = three.b_main
        assert wait_until(lambda: held._held is not None)  # Private
        to_b = three.link(three.a, B)
        object_id = to_b.home.register(Chan(1))
        to_b.send_linking(Handed(self.TOKEN, object_id, True))
        to_b.send_linking(Handed(self.TOKEN, error=GONE))
        to_b.send_linking(Handed(self.LATER, to_b.home.register(Chan(1)), True))
        assert wait_until(lambda: held._held is None)  # Private
        assert three.b._handed[self.TOKEN].error is None  # Private

    def test_the_hand_never_comes_once_its_sender_has_gone(self, three: Three) -> None:
        held = self._held_then_cut(three)
        three.link(three.main, A).close()  # A has read main's last frame
        assert wait_until(lambda: held._held is None and held._closed)  # Private
        named = three.b._handed[self.TOKEN]  # Private
        assert named.error is not None and "gone" in named.error

    def test_a_hand_that_comes_after_the_question_names_it(self, three: Three) -> None:
        held = self._held_then_cut(three)
        chan: Chan[int] = Chan(1)
        object_id = three.a_main.home.register(chan)  # as main holds its proxy
        three.link(three.main, A).hand(object_id, B, self.TOKEN)
        assert wait_until(lambda: held._held is None and held._closed)  # Private
        assert three.b._handed[self.TOKEN].error is None  # Private
        assert not three.a._expected.get(MAIN)  # Private

    def test_an_await_reached_after_the_end_is_asked_about(self, three: Three) -> None:
        """TOKEN named once the link ended; LATER, held behind it, never handed."""
        held = self._held_then_cut(three, later=True)
        to_a = three.link(three.main, A)
        object_id = three.a_main.home.register(Chan(1))
        to_a.hand(object_id, B, self.TOKEN)
        expected = three.a._expected  # Private
        assert wait_until(lambda: self.LATER in expected.get(MAIN, {}))
        to_a.close()
        assert wait_until(lambda: held._closed)  # Private
        assert three.b._handed[self.LATER].error == GONE  # Private

    def test_a_sender_over_a_link_that_replaced_its_last_is_alive(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B's link from A ends held, and a new one replaces it: a token A
        handed may still be named, and B as its home waits for its Hand."""
        three.proxy(Chan(1))  # the link of A and B made
        a_to_b, b_from_a = three.link(three.a, B), three.link(three.b, A)
        a_to_b.awaiting(((MAIN, (MAIN, 5)),))
        assert wait_until(lambda: b_from_a._held is not None)  # Private
        a_to_b.close()
        assert wait_until(lambda: A in three.b._departed)  # Private
        near, far = link()
        Endpoint(MagicMock(), three.io, near, NO_CONTROLS, _peers(three.io, A), B)
        Endpoint(MagicMock(), three.io, far, NO_CONTROLS, three.b, A)
        sent: list[Any] = []
        send = three.b_main.send_linking
        monkeypatch.setattr(
            three.b_main, "send_linking", lambda f: [sent.append(f), send(f)]
        )
        three.link(three.main, B).send_linking(Expect(((A, 9),)))
        expected = three.b._expected  # Private
        assert wait_until(lambda: sent or (A, 9) in expected.get(A, {}))
        assert not sent  # no GONE

    def test_two_held_on_each_other_both_end(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A and B each hold main's link on a token homed at the other, and
        main dies: it tells neither of the other's end (Departed)."""
        monkeypatch.setattr(three.broker, "departed", lambda peer: None)
        three.proxy(Chan(1))  # the link of A and B made
        to_a, to_b = three.link(three.main, A), three.link(three.main, B)
        to_a.awaiting(((B, (MAIN, 998)),))
        to_b.awaiting(((A, (MAIN, 999)),))
        held = (three.a_main, three.b_main)
        assert wait_until(lambda: all(e._held is not None for e in held))  # Private
        to_a.close()
        to_b.close()
        assert wait_until(lambda: three.a_main._closed and three.b_main._closed)


class TestDeparted:
    def test_what_main_sends_after_a_child_ends_comes_after_its_values(
        self, three: Three
    ) -> None:
        """A's post to B's Chan is held as A ends; main posts to it once A has
        ended: B gets A's value first."""
        three.proxy(Chan(1))  # the link of A and B made
        inbox: Chan[int] = Chan(None)
        a_to_b, b_from_a = three.link(three.a, B), three.link(three.b, A)
        at_a = a_to_b.decode(_encoded(b_from_a, inbox))
        at_main = three.link(three.main, B).decode(_encoded(three.b_main, inbox))
        late = (MAIN, 77)  # named only when the test says
        a_to_b.awaiting(((MAIN, late),))
        at_a.post(1)
        assert wait_until(lambda: bool(b_from_a._held))  # Private: the post held
        a_to_b.close()  # A's links to children close before its link to main
        assert wait_until(lambda: b_from_a._ended_held)  # Private
        three.link(three.main, A).close()
        assert wait_until(lambda: A not in three.main._links)  # Private
        at_main.post(2)  # as main posts a TaskDone of A
        assert wait_until(lambda: len(inbox) or three.b_main._held is not None)
        three.link(three.main, B).send_linking(Handed(late, error="named late"))
        assert [inbox.recv(timeout=DUE), inbox.recv(timeout=DUE)] == [1, 2]


class TestUnsent:
    def test_a_proxy_dropped_once_sent_still_reaches_its_receiver(
        self, three: Three
    ) -> None:
        """B posts A's Chan to main and lets go of it before rt-io writes the
        Call: its Release reaches A after its Hand, so A names it to main."""
        chan: Chan[int] = Chan(1)
        held = [three.proxy(chan)]  # B's only reference, on its link to A
        box: Chan[Any] = Chan(None)
        at_b = three.b_main.decode(_encoded(three.link(three.main, B), box))
        done: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def post_then_drop() -> None:  # on rt-io: the drain runs after
            try:
                assert three.b_main.post(at_b._object_id, "send", (held.pop(),))
                gc.collect()  # the proxy's finalizer posts its Release now
            except BaseException as e:  # caught on rt-io, raised below
                done.put(e)
            else:
                done.put(None)

        three.io.call_soon(post_then_drop)
        if (error := done.get(timeout=DUE)) is not None:
            raise error
        at_main = box.recv(timeout=DUE)
        at_main.send(5, timeout=DUE)
        assert chan.recv(timeout=DUE) == 5

    def test_a_post_on_a_closed_link_hands_nothing_on(self, three: Three) -> None:
        """B posts A's Chan to main on a link that has closed: A names it to
        no one."""
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)  # B's, on its link to A
        three.b_main.close()
        assert not three.b_main.post(1, "send", (proxy,))
        proxy.send(1, timeout=DUE)  # A has read what B sent it before
        assert chan.recv(0) == 1
        # Main's link to A holds behind B's Departed: A posts to main, unanswered
        box: Chan[int] = Chan(None)
        at_a = three.a_main.decode(_encoded(three.link(three.main, A), box))
        at_a.post(2)
        assert box.recv(timeout=DUE) == 2  # main has read what A sent it before
        assert not three.main._handed  # Private

    @pytest.mark.parametrize("sent", ["post", "give_back", "control"])
    def test_a_frame_queued_as_its_link_closes_hands_nothing_on(
        self, three: Three, sent: str
    ) -> None:
        """Queued, then dropped by the close before rt-io writes it: A names
        the Chan it carries to no one."""
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)  # B's, on its link to A
        to_main = three.b_main

        def send() -> None:  # on rt-io: the drain runs after
            if sent == "post":
                assert to_main.post(1, "send", (proxy,))
            elif sent == "give_back":
                to_main.give_back(1, proxy, 1)
            else:
                data, handing = to_main.encode_handed(proxy)
                to_main.send_control(data, handing)
            to_main.close()

        done: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def sending() -> None:
            try:
                send()
            except BaseException as e:  # caught on rt-io, raised below
                done.put(e)
            else:
                done.put(None)

        three.io.call_soon(sending)
        if (error := done.get(timeout=DUE)) is not None:
            raise error
        proxy.send(1, timeout=DUE)  # A has read what B sent it before
        assert chan.recv(0) == 1
        box: Chan[int] = Chan(None)
        at_a = three.a_main.decode(_encoded(three.link(three.main, A), box))
        at_a.post(2)
        assert box.recv(timeout=DUE) == 2  # main has read what A sent it before
        assert not three.main._handed  # Private


class TestOtherRuntime:
    @pytest.fixture
    def foreign(self, three: Three) -> Iterator[_ChanProxy[int]]:
        """A proxy main holds on a link of another runtime, its home there."""
        near, far = link()
        home = Endpoint(
            MagicMock(), three.io, near, NO_CONTROLS, _peers(three.io, MAIN), A
        )
        user = Endpoint(
            MagicMock(), three.io, far, NO_CONTROLS, _peers(three.io, A), MAIN
        )
        try:
            yield _ChanProxy(user, home.home.register(Chan(1)), True)
        finally:
            user.close()
            home.close()

    def test_a_chan_of_another_runtime_in_start_args_is_refused(
        self, three: Three, foreign: _ChanProxy[int]
    ) -> None:
        """Handed to a child as it starts, as the codec refuses it in a value."""
        to_b = three.link(three.main, B)  # a link of this runtime
        with pytest.raises(TypeError, match="another runtime"):
            handing_module._reference(to_b, MagicMock(), foreign)

    def test_a_chan_of_another_runtime_in_a_value_is_refused(
        self, three: Three, foreign: _ChanProxy[int]
    ) -> None:
        """Sent in a value on a link of this runtime: refused where it is sent."""
        to_b = three.link(three.main, B)
        with pytest.raises(TypeError, match="another runtime"):
            to_b.encode_handed([1, foreign])


class TestBrokerGone:
    def test_a_link_held_on_a_want_ends_with_main(
        self, three: Three, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Main ends with B's Want for A not answered: B's link to it ends."""
        monkeypatch.setattr(three.broker, "want", lambda link, peer: None)
        three.link(three.main, B).awaiting(((A, (MAIN, 999)),))
        assert wait_until(lambda: A in three.b._wanting)  # Private: B wants A
        three.link(three.main, B).close()
        assert wait_until(lambda: three.b_main._closed)  # Private
        assert three.b._handed[(MAIN, 999)].error is not None  # Private


class TestCalls:
    def test_values_go_both_ways(self, three: Three) -> None:
        chan: Chan[Any] = Chan(2)
        proxy = three.proxy(chan)
        proxy.send({"x": [1]}, timeout=DUE)
        assert chan.recv(0) == {"x": [1]}
        chan.send(2)
        assert proxy.recv(timeout=DUE) == 2

    def test_a_coroutine_uses_it(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)

        async def through() -> Any:
            await proxy.asend(3, timeout=DUE)
            return await proxy.arecv(timeout=DUE)

        assert asyncio.run(through()) == 3

    def test_a_timeout_takes_and_stores_nothing(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)
        with pytest.raises(TimeoutError):
            proxy.recv(timeout=0)
        chan.send(1)
        with pytest.raises(TimeoutError):
            proxy.send(2, timeout=0)
        assert (chan.recv(0), len(chan)) == (1, 0)

    def test_its_length_and_its_close_are_the_homes(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        chan.send(1)
        assert len(proxy) == 1
        proxy.close()
        assert proxy.recv(timeout=DUE) == 1
        with pytest.raises(ChanClosedError):
            proxy.recv(timeout=DUE)
        with pytest.raises(ChanClosedError):
            chan.send(2)

    def test_a_value_undecodable_fails_at_its_caller(self, three: Three) -> None:
        """The call alone: the next one runs."""
        chan: Chan[Any] = Chan(None)
        proxy = three.proxy(chan)
        with pytest.raises(ImportError):
            proxy.send(Undecodable(), timeout=DUE)
        chan.send(Undecodable())
        with pytest.raises(ImportError):
            proxy.recv(timeout=DUE)
        chan.send(1)
        assert proxy.recv(timeout=DUE) == 1

    def test_a_chan_in_a_value_goes_over_the_link(self, three: Three) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        proxy = three.proxy(outer)
        mine: Chan[int] = Chan(1)
        proxy.send(mine, timeout=DUE)  # made at the user
        outer.recv(0).send(8, timeout=DUE)
        assert mine.recv(DUE) == 8

    def test_back_at_its_home_it_is_the_chan_itself(self, three: Three) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        outside, inside = three.proxy(outer), Chan[int](1)
        outside.send(three.proxy(inside), timeout=DUE)
        assert outer.recv(0) is inside

    def test_released_by_its_user_its_home_lets_go_of_it(self, three: Three) -> None:
        proxy = three.proxy(Chan(1))
        proxy.send(1, timeout=DUE)
        home = three.link(three.a, B).home
        assert len(home._objects) == 1  # Private: held for the user
        del proxy

        def released() -> bool:
            gc.collect()
            return not home._objects

        assert wait_until(released)


class TestPost:
    @pytest.mark.parametrize("capacity", [None, 0, 2])
    def test_a_proxy_handed_on_is_bounded_as_its_chan(
        self, three: Three, capacity: int | None
    ) -> None:
        chan: Chan[int] = Chan(capacity)
        assert three.proxy(chan)._bounded() is chan._bounded()  # Private

    def test_a_post_reaches_the_home(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)

        async def posts() -> None:
            proxy.post(1)

        asyncio.run(posts())
        assert chan.recv(timeout=DUE) == 1

    def test_posts_and_a_close_arrive_in_order(self, three: Three) -> None:
        """The close posted last does not overtake the values posted before it."""
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        for i in range(500):
            proxy.post(i)
        proxy.close()
        assert [chan.recv(timeout=DUE) for _ in range(500)] == list(range(500))
        with pytest.raises(ChanClosedError):
            chan.recv(timeout=DUE)


class TestEnds:
    def test_a_receive_cancelled_takes_nothing(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)

        async def cancelled() -> None:
            receive = asyncio.ensure_future(proxy.arecv())
            assert await asyncio.to_thread(
                wait_until, lambda: len(chan._state.receivers) == 1
            )
            receive.cancel()
            with pytest.raises(asyncio.CancelledError):
                await receive

        asyncio.run(cancelled())
        assert wait_until(lambda: not chan._state.receivers)  # Private
        chan.send(7)
        assert chan.recv(0) == 7

    def test_a_value_its_receiver_left_behind_goes_back(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        chan.send(1)
        chan.send(2)
        waiter = ThreadWaiter()
        user = three.link(three.b, A)
        # Private: a receive answered as its caller leaves
        pending = user._start(proxy._object_id, "recv", (), None, waiter)
        assert waiter.wait(DUE)
        user.abandon(pending)
        assert wait_until(lambda: len(chan) == 2)
        assert [chan.recv(0), chan.recv(0)] == [1, 2]

    def test_the_users_end_leaves_the_values_to_others(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        user = three.link(three.b, A)
        user._start(proxy._object_id, "recv", (), None, ThreadWaiter())
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        user.close()
        assert wait_until(lambda: not chan._state.receivers)
        chan.send(7)
        assert chan.recv(0) == 7

    def test_the_homes_end_closes_it_for_its_user(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        errors: list[BaseException] = []

        def receives() -> None:
            try:
                proxy.recv()
            except ChanClosedError as e:
                errors.append(e)

        receiving = threading.Thread(target=receives)
        receiving.start()
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        three.link(three.a, B).close()
        receiving.join(DUE)
        assert len(errors) == 1
        with pytest.raises(ChanClosedError):
            proxy.send(1, timeout=DUE)


@pytest.mark.parametrize("bad, why", [(Undecodable, "no such class")])
class TestAnswersLost:
    def test_a_reply_is_answered_with_why(
        self, three: Three, bad: type[Any], why: str
    ) -> None:
        reply: ChanReply[Any] = ChanReply()
        copy = chan_module._rebuilt(three.proxy(reply._chan))  # Private: as it crosses
        copy.answer(bad())
        with pytest.raises(RuntimeError, match=f"could not be sent.*{why}"):
            reply.wait(DUE)

    def test_a_promise_is_settled_with_why(
        self, three: Three, bad: type[Any], why: str
    ) -> None:
        promise: Promise[Any] = Promise()
        copy = promise_module._rebuilt(three.proxy(promise._chan))
        copy.settle(bad())
        with pytest.raises(RuntimeError, match=f"could not be settled.*{why}"):
            promise.wait(DUE)
