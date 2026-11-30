# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chan(0), the unbuffered channel, used correctly wherever a buffered one
could be: slower, never different in outcome.

Each scenario runs rounds of random interleavings (tests.helpers.interleave)
and checks, every round: each value whose send returned is received exactly
once, and one whose send raised never; each sender's values reach each
receiver in send order; every actor ends; no waiter is left on a channel and
no send is left pending in the runtime."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import random
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ChanRecv,
    ChanSend,
    Pool,
    Runtime,
    StoppedError,
    Task,
    TaskDone,
    aselect,
    select,
)
from tests.helpers.interleave import DUE, Round, rounds
from tests.helpers.lg import quiet_lg

# Rounds per variant: raise them for a soak run
ROUNDS = 30
PROCESS_ROUNDS = 3
PER_SENDER = 15

Value = tuple[int, int]  # (sender, sequence number)


def _started(runtime: Runtime) -> Runtime:
    """*runtime*, started, its loop thread too: one that starts in a round
    would count as left behind by it."""
    runtime.start()
    runtime.spawn(asyncio.sleep, 0).wait(DUE)
    return runtime


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = _started(Runtime(quiet_lg()))
    yield runtime
    runtime.stop()


@pytest.fixture
def prt() -> Iterator[Runtime]:
    """A runtime with a real logger: the runtime carries it into each
    child, which a mock cannot be."""
    lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
    runtime = _started(Runtime(lg))
    yield runtime
    runtime.stop()


class Ledger:
    """What a round's senders handed over and its receivers got.

    *sent*: values whose send returned. *unsent*: values whose send raised
    (closed, timed out, stopped). *maybe*: values whose send was cancelled
    on the loop, at the point the value may have been handed over already:
    received at most once."""

    def __init__(self, senders: int, *, ordered: bool = True) -> None:
        self._lock = threading.Lock()
        self._ordered = ordered
        self.sent: set[Value] = set()
        self.unsent: set[Value] = set()
        self.maybe: set[Value] = set()
        self.got: list[list[Value]] = []
        self._senders_left = senders
        self.senders_done = threading.Event()

    def receiver(self) -> list[Value]:
        """A list of its own for one receiver to append to."""
        got: list[Value] = []
        with self._lock:
            self.got.append(got)
        return got

    def mark(self, value: Value, sent: bool) -> None:
        with self._lock:
            (self.sent if sent else self.unsent).add(value)

    def sender_done(self) -> None:
        with self._lock:
            self._senders_left -= 1
            if self._senders_left == 0:
                self.senders_done.set()

    def check(self, sent: int | None = None, at_least: int = 0) -> None:
        """The round's invariants; with *sent*, exactly that many values went
        through, and at least *at_least* in any case."""
        if sent is not None:
            assert len(self.sent) == sent, f"{len(self.sent)} sent, not {sent}"
        assert len(self.sent) >= at_least, f"only {len(self.sent)} sent"
        received = [v for got in self.got for v in got]
        assert len(received) == len(set(received)), "a value was received twice"
        assert not self.sent & self.unsent, "a send both returned and raised"
        extra = set(received) - self.sent - self.maybe
        assert not extra, f"received, but its send raised: {sorted(extra)[:5]}"
        lost = self.sent - set(received)
        assert not lost, f"its send returned, never received: {sorted(lost)[:5]}"
        if self._ordered:
            for got in self.got:
                for sender in {s for s, _ in got}:
                    seqs = [seq for s, seq in got if s == sender]
                    assert seqs == sorted(seqs), f"sender {sender} out of order"


# -- actors ------------------------------------------------------------------


def thread_sender(
    r: Round, ch: Chan[Value], book: Ledger, s: int, *, reports: bool = True
) -> Callable[[], None]:
    """Send this sender's values, blocking; stop at a close. Reports itself
    done unless *reports* is False: a task's actor does, as a task stopped
    before it ran never runs this."""

    def send() -> None:
        try:
            for seq in range(PER_SENDER):
                r.jitter()
                value = (s, seq)
                try:
                    ch.send(value, timeout=DUE)
                except (ChanClosedError, StoppedError):
                    book.mark(value, sent=False)
                    return
                book.mark(value, sent=True)
        finally:
            if reports:
                book.sender_done()

    return send


async def loop_sender(
    ch: Chan[Value], book: Ledger, s: int, seed: int, reports: bool = True
) -> None:
    """thread_sender(), awaited on the loop. Cancelled, its last value may
    have been handed over already: it is a maybe."""
    rng = random.Random(seed)
    try:
        for seq in range(PER_SENDER):
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            value = (s, seq)
            try:
                await ch.asend(value, timeout=DUE)
            except (ChanClosedError, StoppedError):
                book.mark(value, sent=False)
                return
            except asyncio.CancelledError:
                with book._lock:
                    book.maybe.add(value)
                raise
            book.mark(value, sent=True)
    finally:
        if reports:
            book.sender_done()


def thread_receiver(r: Round, ch: Chan[Value], got: list[Value]) -> Callable[[], None]:
    """Receive until the channel is closed and drained, or a stop."""

    def receive() -> None:
        while True:
            r.jitter()
            try:
                got.append(ch.recv(timeout=DUE))
            except (ChanClosedError, StoppedError):
                return

    return receive


async def loop_receiver(ch: Chan[Value], got: list[Value], seed: int) -> None:
    """thread_receiver(), awaited on the loop."""
    rng = random.Random(seed)
    while True:
        for _ in range(rng.randrange(4)):
            await asyncio.sleep(0)
        try:
            got.append(await ch.arecv(timeout=DUE))
        except (ChanClosedError, StoppedError):
            return


def on_loop(rt: Runtime, fn: Callable[..., Any], *args: Any) -> Callable[[], None]:
    """An actor running *fn*(*args*) as a loop task, until it ends."""
    return lambda: rt.spawn(fn, *args).wait(DUE)


def closer(
    r: Round, chans: list[Chan[Value]], book: Ledger, race: bool
) -> Callable[[], None]:
    """Close *chans*: at a random point, or once every sender is done, when
    no send may still wait on them."""

    def close() -> None:
        if race:
            for _ in range(r.rng.randrange(PER_SENDER)):
                r.jitter()
        else:
            assert book.senders_done.wait(DUE)
            for ch in chans:
                assert not ch._senders, "a send's wait was left behind"  # Private
        for ch in chans:
            ch.close()

    return close


def wait_until(condition: Callable[[], bool]) -> bool:
    """Poll *condition* until it holds, or DUE passes: for a change that
    nothing signals."""
    deadline = time.monotonic() + DUE
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.001)
    return True


# -- A: thread and loop sides ------------------------------------------------


class TestThreadsAndLoop:
    @pytest.mark.parametrize("race", [False, True], ids=["close_after", "close_racing"])
    def test_senders_receivers_and_a_close(self, rt: Runtime, race: bool) -> None:
        """Two senders and two receivers on threads, as many on the loop."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0)
            book = Ledger(senders=4)
            for s in range(2):
                r.actor(thread_sender(r, ch, book, s))
            for s in range(2, 4):
                r.actor(on_loop(rt, loop_sender, ch, book, s, r.seed + s))
            for i in range(2):
                r.actor(thread_receiver(r, ch, book.receiver()))
                r.actor(on_loop(rt, loop_receiver, ch, book.receiver(), r.seed + i))
            r.actor(closer(r, [ch], book, race))
            r.run()
            book.check(sent=None if race else 4 * PER_SENDER)

        rounds(scenario, ROUNDS)


# -- B: timeouts racing the hand-off -----------------------------------------


def polling_sender(
    r: Round, ch: Chan[Value], book: Ledger, s: int
) -> Callable[[], None]:
    """Send with timeout=0, each attempt a value of its own, until
    PER_SENDER went through: an attempt that timed out is never received."""

    def send() -> None:
        try:
            attempt, delivered = 0, 0
            while delivered < PER_SENDER:
                r.jitter()
                value = (s, attempt)
                attempt += 1
                try:
                    ch.send(value, timeout=0)
                except TimeoutError:
                    book.mark(value, sent=False)
                    continue
                book.mark(value, sent=True)
                delivered += 1
        finally:
            book.sender_done()

    return send


def polling_receiver(r: Round, ch: Chan[Value], got: list[Value]) -> Callable[[], None]:
    """Receive with timeout=0, retrying, until closed and drained."""

    def receive() -> None:
        while True:
            r.jitter()
            try:
                got.append(ch.recv(timeout=0))
            except TimeoutError:
                continue
            except ChanClosedError:
                return

    return receive


def brief_sender(r: Round, ch: Chan[Value], book: Ledger, s: int) -> Callable[[], None]:
    """polling_sender() with short waits: the timeout races the hand-off."""

    def send() -> None:
        try:
            attempt, delivered = 0, 0
            while delivered < PER_SENDER:
                value = (s, attempt)
                attempt += 1
                try:
                    ch.send(value, timeout=r.rng.choice((1e-5, 1e-4, 1e-3)))
                except TimeoutError:
                    book.mark(value, sent=False)
                    continue
                book.mark(value, sent=True)
                delivered += 1
        finally:
            book.sender_done()

    return send


def brief_receiver(r: Round, ch: Chan[Value], got: list[Value]) -> Callable[[], None]:
    """polling_receiver() with short waits."""

    def receive() -> None:
        while True:
            try:
                got.append(ch.recv(timeout=r.rng.choice((1e-5, 1e-4, 1e-3))))
            except TimeoutError:
                continue
            except ChanClosedError:
                return

    return receive


class TestTimeouts:
    """A send that times out takes nothing; one that returns was received.
    On Chan(0) a timeout=0 call meets only a side already waiting: polling
    senders need parked receivers, and polling receivers parked senders."""

    def test_polling_senders_meet_parked_receivers(self) -> None:
        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0)
            book = Ledger(senders=3)
            for s in range(3):
                r.actor(polling_sender(r, ch, book, s))
            for _ in range(2):
                r.actor(thread_receiver(r, ch, book.receiver()))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(sent=3 * PER_SENDER)

        rounds(scenario, ROUNDS)

    def test_polling_receivers_meet_parked_senders(self) -> None:
        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0)
            book = Ledger(senders=3)
            for s in range(3):
                r.actor(thread_sender(r, ch, book, s))
            for _ in range(2):
                r.actor(polling_receiver(r, ch, book.receiver()))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(sent=3 * PER_SENDER)

        rounds(scenario, ROUNDS)

    def test_short_timeouts_on_both_sides(self) -> None:
        """Timeouts are the behavior under test here, not a wait for it:
        each one may expire or not, and either way nothing is lost."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0)
            book = Ledger(senders=3)
            for s in range(3):
                r.actor(brief_sender(r, ch, book, s))
            for _ in range(2):
                r.actor(brief_receiver(r, ch, book.receiver()))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(sent=3 * PER_SENDER)

        rounds(scenario, ROUNDS)


# -- C: stops racing the hand-off --------------------------------------------


class Stoppable:
    """Tasks spawned by a round's actors, which its canceller stops once all
    of them run."""

    def __init__(self, count: int) -> None:
        self._count = count
        self._lock = threading.Lock()
        self.tasks: list[Task] = []
        self.ready = threading.Event()

    def spawn(
        self,
        rt: Runtime,
        fn: Callable[..., Any],
        *args: Any,
        ended: Callable[[], None] | None = None,
    ) -> Callable[[], None]:
        """An actor that spawns *fn*(*args*) and waits for it to end, by
        itself or stopped, then calls *ended*: also for a task stopped
        before it ran, which never runs *fn*."""

        def run() -> None:
            task = rt.spawn(fn, *args)
            with self._lock:
                self.tasks.append(task)
                if len(self.tasks) == self._count:
                    self.ready.set()
            try:
                with contextlib.suppress(StoppedError):
                    task.wait(DUE)
            finally:
                if ended is not None:
                    ended()

        return run

    def canceller(self, r: Round) -> Callable[[], None]:
        """Cancel every task, in random order, at random points."""

        def cancel() -> None:
            assert self.ready.wait(DUE)
            tasks = list(self.tasks)
            r.rng.shuffle(tasks)
            for task in tasks:
                for _ in range(r.rng.randrange(PER_SENDER)):
                    r.jitter()
                task.cancel()

        return cancel


class TestStops:
    def test_senders_and_receivers_stopped_while_waiting(self, rt: Runtime) -> None:
        """A sender and a receiver that are never stopped keep the channel
        live; one of each on a thread task and on the loop are stopped at
        random points. A value handed to a receiver as it is stopped is given
        back, and received once. Order per receiver is not checked: a value
        given back reaches a receiver after later ones may have."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0)
            book = Ledger(senders=3, ordered=False)
            stoppable = Stoppable(4)
            done = book.sender_done
            r.actor(thread_sender(r, ch, book, 0))
            sender = thread_sender(r, ch, book, 1, reports=False)
            r.actor(stoppable.spawn(rt, sender, ended=done))
            r.actor(
                stoppable.spawn(rt, loop_sender, ch, book, 2, r.seed, False, ended=done)
            )
            r.actor(thread_receiver(r, ch, book.receiver()))
            r.actor(stoppable.spawn(rt, thread_receiver(r, ch, book.receiver())))
            r.actor(stoppable.spawn(rt, loop_receiver, ch, book.receiver(), r.seed))
            r.actor(stoppable.canceller(r))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(at_least=PER_SENDER)  # the sender never stopped

        rounds(scenario, ROUNDS)


# -- D: select ---------------------------------------------------------------


def select_sender(
    r: Round, a: Chan[Value], b: Chan[Value], book: Ledger, s: int
) -> Callable[[], None]:
    """Send each value on whichever of *a* and *b* a receiver takes first."""

    def send() -> None:
        try:
            for seq in range(PER_SENDER):
                r.jitter()
                value = (s, seq)
                select(ChanSend(a, value), ChanSend(b, value), timeout=DUE)
                book.mark(value, sent=True)
        finally:
            book.sender_done()

    return send


def select_receiver(
    r: Round, chans: list[Chan[Value]], got: list[Value]
) -> Callable[[], None]:
    """Receive from whichever of *chans* is ready, until all are closed."""

    def receive() -> None:
        open_ = list(chans)
        while open_:
            r.jitter()
            try:
                _, value = select(*(ChanRecv(ch) for ch in open_), timeout=DUE)
            except ChanClosedError as e:
                del open_[e.index]
                continue
            got.append(value)

    return receive


async def aselect_receiver(chans: list[Chan[Value]], got: list[Value]) -> None:
    """select_receiver(), awaited on the loop."""
    open_ = list(chans)
    while open_:
        try:
            _, value = await aselect(*(ChanRecv(ch) for ch in open_), timeout=DUE)
        except ChanClosedError as e:
            del open_[e.index]
            continue
        got.append(value)


class TestSelect:
    def test_select_over_two_unbuffered_chans(self, rt: Runtime) -> None:
        """Senders by select over a and b, and plainly on each; receivers by
        select, by aselect, and plainly on each. No select entry is left
        queued once its select is done."""

        def scenario(r: Round) -> None:
            a: Chan[Value] = Chan(0)
            b: Chan[Value] = Chan(0)
            book = Ledger(senders=4)
            r.actor(select_sender(r, a, b, book, 0))
            r.actor(select_sender(r, a, b, book, 1))
            r.actor(thread_sender(r, a, book, 2))
            r.actor(thread_sender(r, b, book, 3))
            r.actor(select_receiver(r, [a, b], book.receiver()))
            r.actor(on_loop(rt, aselect_receiver, [a, b], book.receiver()))
            r.actor(thread_receiver(r, a, book.receiver()))
            r.actor(thread_receiver(r, b, book.receiver()))
            r.actor(closer(r, [a, b], book, race=False))
            r.run()
            book.check(sent=4 * PER_SENDER)

        rounds(scenario, ROUNDS)


# -- E: arrival order --------------------------------------------------------


def _parked(ch: Chan[Any], senders: int = 0, receivers: int = 0) -> bool:
    return len(ch._senders) == senders and len(ch._receivers) == receivers  # Private


class TestArrivalOrder:
    """Waiters are served in the order they came, threads and loop tasks
    alike: none is passed over, so none starves."""

    COUNT = 6

    def test_receivers_get_values_in_the_order_they_parked(self, rt: Runtime) -> None:
        ch: Chan[int] = Chan(0)
        tasks: list[Task] = []
        for i in range(self.COUNT):
            if i % 2:
                tasks.append(rt.spawn(ch.arecv, DUE))
            else:
                tasks.append(rt.spawn(ch.recv, DUE))
            assert wait_until(lambda: _parked(ch, receivers=i + 1))
        for value in range(self.COUNT):
            ch.send(value, timeout=DUE)
        assert [t.wait(DUE) for t in tasks] == list(range(self.COUNT))

    def test_senders_are_taken_in_the_order_they_parked(self, rt: Runtime) -> None:
        ch: Chan[int] = Chan(0)
        tasks: list[Task] = []
        for i in range(self.COUNT):
            if i % 2:
                tasks.append(rt.spawn(ch.asend, i, DUE))
            else:
                tasks.append(rt.spawn(ch.send, i, DUE))
            assert wait_until(lambda: _parked(ch, senders=i + 1))
        assert [ch.recv(timeout=DUE) for _ in range(self.COUNT)] == list(
            range(self.COUNT)
        )
        for t in tasks:
            t.wait(DUE)


# -- F: task ends on an unbuffered done --------------------------------------


def _ends_with(i: int) -> int:
    if i % 5 == 0:
        raise ValueError(i)
    return i * 2


async def _aends_with(i: int) -> int:
    return _ends_with(i)


class TestTaskEnds:
    COUNT = 200

    def test_every_end_arrives_once(self, rt: Runtime) -> None:
        """Ends on a Chan(0) received slowly: none lost, none twice, each
        with its outcome; then no send is left pending in the runtime."""
        done: Chan[TaskDone] = Chan(0)
        rng = random.Random()
        fns = (_ends_with, _aends_with)
        ids = {rt.spawn(fns[i % 2], i, done=done).id: i for i in range(self.COUNT)}
        ends: list[TaskDone] = []
        for _ in range(self.COUNT):
            for _ in range(rng.randrange(4)):
                time.sleep(0)
            ends.append(done.recv(timeout=DUE))
        assert sorted(e.task_id for e in ends) == sorted(ids)
        for end in ends:
            i = ids[end.task_id]
            if i % 5 == 0:
                assert isinstance(end.error, ValueError)
            else:
                assert end.error is None and end.result == i * 2
        assert wait_until(lambda: not rt._sending)  # Private
        assert _parked(done)

    def test_ends_nobody_receives_are_dropped_at_stop(self) -> None:
        """The ends wait on the loop, not on the ending tasks; a stop drops
        them and leaves nothing waiting."""
        rt = Runtime(quiet_lg())
        rt.start()
        done: Chan[TaskDone] = Chan(0)
        count = 50
        for i in range(count):
            rt.spawn((_ends_with, _aends_with)[i % 2], i, done=done)
        assert wait_until(lambda: len(rt._sending) == count)  # Private
        stopper = threading.Thread(target=rt.stop, args=(DUE,), daemon=True)
        stopper.start()
        stopper.join(DUE)
        assert not stopper.is_alive(), "stop() did not return"
        assert not rt._sending  # Private
        assert _parked(done)


# -- G: Pool with no queue ---------------------------------------------------


class PoolRound:
    """One round on a Pool(queue=0): its jobs, the ones that ran, and the
    actors racing them."""

    def __init__(self, r: Round, rt: Runtime) -> None:
        self._r = r
        self.pool = Pool(rt, workers=2, queue=0)
        self._lock = threading.Lock()
        self.ran: list[int] = []
        self.jobs: list[tuple[int, Any]] = []

    def _work(self, i: int) -> int:
        with self._lock:
            self.ran.append(i)
        return i * 2

    def submitter(self, base: int) -> Callable[[], None]:
        """Submit PER_SENDER jobs, until the pool takes no more."""

        def submit() -> None:
            for i in range(base, base + PER_SENDER):
                self._r.jitter()
                try:
                    job = self.pool.submit(self._work, i)
                except RuntimeError:
                    return  # closed or stopped
                with self._lock:
                    self.jobs.append((i, job))

        return submit

    def canceller(self) -> None:
        """Cancel jobs submitted so far, picked at random."""
        for _ in range(PER_SENDER):
            self._r.jitter()
            with self._lock:
                some = list(self.jobs)
            if some:
                self._r.rng.choice(some)[1].cancel()

    def ender(self, ending: str) -> Callable[[], None]:
        """close() or stop() the pool at a random point."""

        def end() -> None:
            for _ in range(self._r.rng.randrange(2 * PER_SENDER)):
                self._r.jitter()
            self.pool.close() if ending == "close" else self.pool.stop()

        return end

    def check(self) -> None:
        """Each job ran at most once: it ran and returned its result, or never
        ran and raises StoppedError."""
        self.pool.wait(DUE)
        counts = collections.Counter(self.ran).values()
        assert all(n == 1 for n in counts), "a job ran twice"
        for i, job in self.jobs:
            try:
                assert job.result(DUE) == i * 2
                assert i in self.ran
            except StoppedError:
                assert i not in self.ran, f"job {i} ran, yet ended stopped"
            assert job.done()


class TestPoolWithoutQueue:
    @pytest.mark.parametrize("ending", ["close", "stop"])
    def test_submits_racing_cancels_and_the_end(self, rt: Runtime, ending: str) -> None:
        """Pool(queue=0): each submit() hands its job to a worker. Every job
        ends exactly once: it ran and returned, or never ran and raises
        StoppedError."""

        def scenario(r: Round) -> None:
            p = PoolRound(r, rt)
            r.actor(p.submitter(0))
            r.actor(p.submitter(100))
            r.actor(p.canceller)
            r.actor(p.ender(ending))
            r.run()
            p.check()

        rounds(scenario, ROUNDS)


# -- H: across processes -----------------------------------------------------


# The children run these by name: module level, as the start method needs
def receive_until_closed(ch: Chan[Value]) -> list[Value]:
    """Receive until closed and drained, or stopped; what was received."""
    got: list[Value] = []
    while True:
        try:
            got.append(ch.recv(timeout=DUE))
        except (ChanClosedError, StoppedError):
            return got


def child_receiver(
    rt: Runtime, ch: Chan[Value], got: list[Value], stoppable: Stoppable | None = None
) -> Callable[[], None]:
    """An actor running receive_until_closed() in a child, its values put
    in *got*; registered with *stoppable* if given."""

    def run() -> None:
        task = rt.spawn(receive_until_closed, ch, process=True)
        if stoppable is not None:
            with stoppable._lock:
                stoppable.tasks.append(task)
                if len(stoppable.tasks) == stoppable._count:
                    stoppable.ready.set()
        # Stopped before its function ran, a child received nothing; one that
        # did and lost its values would show in the ledger as values lost
        with contextlib.suppress(StoppedError):
            got.extend(task.wait(DUE))

    return run


def doubled(i: int) -> int:
    return i * 2


class TestAcrossProcesses:
    def test_receivers_in_children_senders_here(self, prt: Runtime) -> None:
        """The Chan and its senders here, its receivers in children, each
        call parked at the home until the other side comes."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0, process=True)
            book = Ledger(senders=3)
            for s in range(3):
                r.actor(thread_sender(r, ch, book, s))
            for _ in range(2):
                r.actor(child_receiver(prt, ch, book.receiver()))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(sent=3 * PER_SENDER)

        rounds(scenario, PROCESS_ROUNDS)

    def test_children_stopped_while_parked_at_the_home(self, prt: Runtime) -> None:
        """Two child receivers stopped at random points, one never: a call
        cancelled at the home takes nothing, and a value it had been handed
        is given back."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(0, process=True)
            book = Ledger(senders=2, ordered=False)
            stoppable = Stoppable(2)
            for s in range(2):
                r.actor(thread_sender(r, ch, book, s))
            r.actor(child_receiver(prt, ch, book.receiver()))
            for _ in range(2):
                r.actor(child_receiver(prt, ch, book.receiver(), stoppable))
            r.actor(stoppable.canceller(r))
            r.actor(closer(r, [ch], book, race=False))
            r.run()
            book.check(sent=2 * PER_SENDER)  # the senders are never stopped

        rounds(scenario, PROCESS_ROUNDS)

    def test_process_task_ends_on_an_unbuffered_done(self, prt: Runtime) -> None:
        done: Chan[TaskDone] = Chan(0)
        ids = {prt.spawn(doubled, i, process=True, done=done).id: i for i in range(3)}
        ends = [done.recv(timeout=DUE) for _ in range(3)]
        assert {e.task_id: e.result for e in ends} == {t: i * 2 for t, i in ids.items()}
        assert wait_until(lambda: not prt._sending)  # Private
