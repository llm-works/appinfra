# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""rt-io: one thread that serves a process's runtime communication.

A selector waits on every connection the thread serves, on the descriptors
it watches until readable (a child's sentinel, as it exits), and on timers. A
connection (Conn) carries frames, each a 4-byte big-endian length and its
payload, over a non-blocking stream socket, an AF_UNIX socketpair end:
written as the socket takes them, read and reassembled as bytes come. Its
frames and its end go to callbacks on the thread, each given the connection,
which must not block: the thread is every connection's, and a callback that
waits holds them all. A frame can come before IO.open() has returned, so a
callback answers on the connection it is given.

Any thread may send, close, and set timers: what touches the selector, the
sockets or the timer heap runs on the thread, handed to it through a queue
that never blocks and a wake socket. A sender off the thread waits while its
connection holds more than HIGH_WATER bytes not yet written, the
backpressure a slow peer puts on it; on the thread, a send never waits.

Internal: the runtime's links and process tasks are built on it."""

from __future__ import annotations

import contextlib
import functools
import heapq
import itertools
import queue
import selectors
import socket
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from ..log import Logger
from .chan.errors import ClosedError

THREAD_NAME = "appinfra-rt-io"

# A frame's length, before its payload
_HEADER = struct.Struct("!I")
# The largest payload a frame carries: a longer length read is taken for a
# corrupt stream, and the connection is closed
MAX_FRAME = 1 << 30
# Bytes queued on a connection past which a sender off the thread waits, and
# the level they must fall to before it goes on
HIGH_WATER = 4 << 20
LOW_WATER = HIGH_WATER // 2
# Socket buffers asked of the kernel, which may cap them: macOS gives an
# AF_UNIX stream 8 KiB by default
_BUFFER = 1 << 20
# Bytes read from a socket at a time
_CHUNK = 1 << 18
# Queued chunks one write gathers, well under IOV_MAX (1024 on Linux and macOS)
_GATHER = 64
# The longest a select waits: an early wake finds nothing due and waits again;
# epoll takes its timeout as int milliseconds (about 24.8 days at most)
_MAX_WAIT = 3600.0

# Timers on the heap before cancelled ones are first dropped from it
_COMPACT_MIN = 64

_OPEN, _CLOSING, _CLOSED = "open", "closing", "closed"

# A connection's callbacks, run on the thread: a frame's payload, and its end
OnFrame = Callable[["Conn", bytes], None]
OnClose = Callable[["Conn"], None]


def _nothing() -> None:
    """A cancelled timer's callback, in place of the one it let go."""


@dataclass(order=True)
class Timer:
    """A callback due at *when* (time.monotonic()), run on the thread unless
    cancelled before the thread claims it; from IO.call_at()."""

    when: float
    seq: int
    fn: Callable[[], None] = field(compare=False)
    cancelled: bool = field(default=False, compare=False)
    _claimed: bool = field(default=False, compare=False, repr=False)
    # Guards cancelled and _claimed: a cancel() and the thread's claim of the
    # timer to run cannot both win
    _lock: threading.Lock = field(
        default_factory=threading.Lock, compare=False, repr=False
    )

    def cancel(self) -> bool:
        """Stop the callback from running; from any thread. True if it will
        not run, and the callback is let go at once, with what it holds;
        False if the thread had already claimed it to run (or it ran)."""
        with self._lock:
            if self._claimed:
                return False
            self.cancelled = True
            self.fn = _nothing
            return True

    def _claim(self) -> bool:
        """Thread: take the timer to run, unless cancelled first."""
        with self._lock:
            if self.cancelled:
                return False
            self._claimed = True
            return True


@dataclass(eq=False)
class Watch:
    """A file descriptor watched until it is readable, as a child process's
    sentinel is once it exits; from IO.watch(). One of its callbacks runs,
    once, on the thread: *on_ready* when it is readable, *on_shut* if the
    thread ends first."""

    fd: int
    on_ready: Callable[[], None]
    on_shut: Callable[[], None]


class IO:
    """The thread and its selector: the connections it serves, the
    descriptors it watches, its timers, and the callbacks other threads hand
    it. start() it before use."""

    def __init__(self, lg: Logger) -> None:
        """A thread not yet started, logging a callback's failure on *lg*."""
        self._lg = lg
        self._selector = selectors.DefaultSelector()
        self._wake_r, self._wake_w = socket.socketpair()
        for end in (self._wake_r, self._wake_w):
            end.setblocking(False)
        self._selector.register(self._wake_r, selectors.EVENT_READ, None)
        self._calls: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._timers: list[Timer] = []  # a heap; the thread's only
        self._compact_at = _COMPACT_MIN  # the heap's size to rebuild it at
        self._seq = itertools.count()
        self._conns: set[Conn] = set()  # the thread's only
        self._stopping = False  # the thread's: leave the loop this round
        self._ended = False  # the thread has ended: call_soon() drops
        # Set by stop() under _lock, which open() takes too: a connection
        # opened before it queues its registration ahead of _stop, so the
        # thread serves it and _shut() closes it; one after it is refused
        self._stopped = False
        self._lock = threading.Lock()
        # Opened, not yet registered (under _lock): a thread that ends before
        # their registration runs closes them in _shut(); watches likewise
        self._pending: set[Conn] = set()
        self._pending_watches: set[Watch] = set()
        self._watches: set[Watch] = set()  # the thread's only
        # at_shut() callbacks (under _lock); None once _shut() has taken them
        self._at_shut: dict[object, Callable[[], None]] | None = {}
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)

    def start(self) -> None:
        """Start the thread."""
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """End the thread: every connection closes at once, its unwritten
        frames dropped, and timers not yet claimed to run do not run (one the
        thread claimed before this call may). Off the thread, waits
        up to *timeout* seconds for it to end; on it (from a callback), the
        thread ends once the callback returns. open() after it raises
        ClosedError."""
        with self._lock:
            self._stopped = True
            self.call_soon(self._stop)
        if not self.on_thread():
            self._thread.join(timeout)

    def on_thread(self) -> bool:
        """True if the caller runs on the thread."""
        return threading.current_thread() is self._thread

    def call_soon(self, fn: Callable[[], None]) -> None:
        """Run *fn* on the thread, after the callbacks handed it before; from
        any thread, without waiting. Once the thread has ended, *fn* is
        dropped: nothing would run it."""
        if self._ended:
            return
        self._calls.put(fn)
        # The thread may have ended, and drained, between the check and the
        # put: then this call releases what it left, as _shut() would have
        if self._ended:
            self._drain_calls()
            return
        # BlockingIOError: a wake is pending already; OSError: the thread ended
        with contextlib.suppress(OSError):
            self._wake_w.send(b"\0")

    def call_at(self, when: float, fn: Callable[[], None]) -> Timer:
        """Run *fn* on the thread once time.monotonic() reaches *when*; from
        any thread. Timers due together run in the order they were set: every
        timer reaches the heap through the call queue, set on the thread or
        not."""
        timer = Timer(when, next(self._seq), fn)
        self.call_soon(lambda: self._push(timer))
        return timer

    def at_shut(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Run *fn* once the thread ends, on it, after every connection and
        watch is shut; from any thread. Once it has ended, *fn* runs now, on
        the caller's. For what a timer would end, which the thread's end
        drops.

        Returns:
            A function that unregisters *fn*, from any thread; it does nothing
            once *fn* has run or is running.
        """
        key = object()
        with self._lock:
            if self._at_shut is not None:
                self._at_shut[key] = fn
                return functools.partial(self._drop_at_shut, key)
        fn()
        return _nothing

    def _run_at_shut(self) -> None:
        """Thread, at its end: run the at_shut() callbacks in the order given,
        each claimed under _lock as it runs, so one unregistered meanwhile,
        by a callback before it or another thread, does not run. Once none
        is left, at_shut() runs its callback at once."""
        while True:
            with self._lock:
                if not self._at_shut:
                    self._at_shut = None
                    return
                key = next(iter(self._at_shut))
                fn = self._at_shut.pop(key)
            self._guarded(fn)

    def _drop_at_shut(self, key: object) -> None:
        """Unregister the at_shut() callback *key*, unless taken to run."""
        with self._lock:
            if self._at_shut is not None:
                self._at_shut.pop(key, None)

    def _push(self, timer: Timer) -> None:
        """Thread: put *timer* on the heap. Once the heap has doubled since
        it was last rebuilt, it is rebuilt without the cancelled timers: a
        cancelled one behind a live one due sooner is otherwise kept until
        its own time, and timers cancelled long before they are due (calls
        that settle) would pile up. Amortized: at most twice the timers
        live, or _COMPACT_MIN."""
        heapq.heappush(self._timers, timer)
        if len(self._timers) >= self._compact_at:
            # A cancel racing this read is seen at the next rebuild, or as
            # the timer reaches the top
            self._timers = [t for t in self._timers if not t.cancelled]
            heapq.heapify(self._timers)
            self._compact_at = max(_COMPACT_MIN, 2 * len(self._timers))

    def open(self, sock: socket.socket, on_frame: OnFrame, on_close: OnClose) -> Conn:
        """Serve *sock*, a stream socket: each frame read goes to *on_frame*,
        and its end, once, to *on_close*, both on the thread and given the
        Conn returned here. The first frame can come before this returns.

        Raises:
            ClosedError: If stop() was called; *sock* stays the caller's.
        """
        with self._lock:
            if self._stopped:
                raise ClosedError("rt-io stopped")
            conn = Conn(self, self._lg, sock, on_frame, on_close)
            self._pending.add(conn)
            self.call_soon(lambda: self._register(conn))
        return conn

    def _register(self, conn: Conn) -> None:
        """Thread: start reading *conn*, unless it closed meanwhile. One the
        selector refuses (epoll's watch limit, say) closes at once: it is
        never in _conns, so nothing unregisters it."""
        with self._lock:
            self._pending.discard(conn)
        if conn._state is _CLOSED:
            return
        try:
            self._selector.register(conn._sock, selectors.EVENT_READ, conn)
        except OSError as e:
            self._lg.warning("rt-io register failed", extra={"exception": e})
            conn._lost()
            return
        self._conns.add(conn)

    def watch(
        self, fd: int, on_ready: Callable[[], None], on_shut: Callable[[], None]
    ) -> None:
        """Watch *fd* until it is readable, then stop: *on_ready* runs then,
        or *on_shut* if the thread ends first, or the selector refuses *fd*;
        one of them, once, on the thread. *fd* stays the caller's, open until
        one has run.

        Raises:
            ClosedError: If stop() was called.
        """
        with self._lock:
            if self._stopped:
                raise ClosedError("rt-io stopped")
            watch = Watch(fd, on_ready, on_shut)
            self._pending_watches.add(watch)
            self.call_soon(lambda: self._register_watch(watch))

    def _register_watch(self, watch: Watch) -> None:
        """Thread: start watching *watch*'s descriptor; one the selector
        refuses (closed, already held, or epoll's limit) is shut at once,
        and what it already held goes on."""
        with self._lock:
            self._pending_watches.discard(watch)
        try:
            self._selector.register(watch.fd, selectors.EVENT_READ, watch)
        except (OSError, ValueError, KeyError) as e:
            self._lg.warning("rt-io watch failed", extra={"exception": e})
            self._guarded(watch.on_shut)
            return
        self._watches.add(watch)

    def _ready(self, watch: Watch) -> None:
        """Thread: *watch*'s descriptor is readable: stop watching it, then
        run its callback."""
        self._watches.discard(watch)
        self._selector.unregister(watch.fd)
        self._guarded(watch.on_ready)

    def _interest(self, conn: Conn, writing: bool) -> None:
        """Thread: wait for *conn* to be readable, and writable if *writing*."""
        events = selectors.EVENT_READ | (selectors.EVENT_WRITE if writing else 0)
        self._selector.modify(conn._sock, events, conn)

    def _forget(self, conn: Conn) -> None:
        """Thread: stop serving *conn*."""
        self._conns.discard(conn)
        self._selector.unregister(conn._sock)

    def _stop(self) -> None:
        """Thread: leave the loop once this round ends."""
        self._stopping = True

    def _run(self) -> None:
        """Thread: wait, then serve what is ready, the calls handed in, and
        the timers due, until stopped."""
        try:
            while not self._stopping:
                for key, events in self._selector.select(self._timeout()):
                    self._dispatch(key, events)
                self._run_calls()
                if not self._stopping:  # stop() drops the timers still pending
                    self._run_timers()
        finally:
            self._shut()

    def _timeout(self) -> float | None:
        """Seconds to wait: until the next timer is due, at most _MAX_WAIT;
        None with none."""
        while self._timers and self._timers[0].cancelled:
            heapq.heappop(self._timers)
        if not self._timers:
            return None
        return min(_MAX_WAIT, max(0.0, self._timers[0].when - time.monotonic()))

    def _dispatch(self, key: selectors.SelectorKey, events: int) -> None:
        """Thread: serve one ready socket."""
        conn = key.data
        if conn is None:  # the wake socket: its bytes only woke the thread
            while True:
                try:
                    if not self._wake_r.recv(4096):
                        return
                except BlockingIOError:
                    return
        if isinstance(conn, Watch):
            self._ready(conn)
            return
        if conn._state is _CLOSED:  # closed by a callback earlier this round
            return
        if events & selectors.EVENT_READ:
            conn._on_readable()
        if events & selectors.EVENT_WRITE and conn._state is not _CLOSED:
            conn._on_writable()

    def _run_calls(self) -> None:
        """Thread: the callbacks handed in so far; one handed in by them
        runs next round."""
        for _ in range(self._calls.qsize()):
            self._guarded(self._calls.get_nowait())

    def _run_timers(self) -> None:
        """Thread: the timers due, in order; none claimed once stop() was
        called, by a timer of this pass or another thread. The stop check and
        the claim are one step under _lock, which stop() takes to set
        _stopped: one claimed before it may still run, none after."""
        now = time.monotonic()
        while self._timers and self._timers[0].when <= now:
            timer = heapq.heappop(self._timers)
            with self._lock:
                if self._stopped:
                    heapq.heappush(
                        self._timers, timer
                    )  # pending; _shut() clears the heap
                    return
                claimed = timer._claim()
            if claimed:
                self._guarded(timer.fn)

    def _guarded(self, fn: Callable[[], None]) -> None:
        """Thread: run *fn*; one that raises is logged, not the thread's end."""
        try:
            fn()
        except Exception as e:
            self._lg.warning("rt-io callback failed", extra={"exception": e})

    def _drain_calls(self) -> None:
        """Release the calls queued that will not run; from any thread, once
        the thread has ended."""
        while True:
            try:
                self._calls.get_nowait()
            except queue.Empty:
                return

    def _shut(self) -> None:
        """Thread, at its end, however it came: refuse new connections and
        watches, then close every connection, shut every watch, run the
        at_shut() callbacks, and close the selector."""
        with self._lock:
            self._stopped = True
            pending, self._pending = self._pending, set()
            watches, self._pending_watches = self._pending_watches, set()
        # Outside the lock: on_close runs here. A pending one is not in _conns,
        # so _finish() does not unregister it
        for conn in [*self._conns, *pending]:
            conn._lost()
        # After the connections: a watch's owner sees its link end first
        for watch in [*self._watches, *watches]:
            self._guarded(watch.on_shut)
        self._watches.clear()
        self._timers.clear()
        self._run_at_shut()  # after the watches: what they end comes first
        # After every on_close: what they handed in is released with the rest
        self._ended = True
        self._drain_calls()
        self._selector.close()
        for end in (self._wake_r, self._wake_w):
            end.close()


class Conn:
    """A framed connection served by an IO thread: send() and close() from
    any thread; its frames and its end go to the callbacks given to
    IO.open(), on the thread, with the Conn. Made by IO.open()."""

    def __init__(
        self,
        io: IO,
        lg: Logger,
        sock: socket.socket,
        on_frame: OnFrame,
        on_close: OnClose,
    ) -> None:
        """*sock* made non-blocking, its buffers asked for; for IO.open()."""
        sock.setblocking(False)
        _tune(sock)
        self._io, self._lg, self._sock = io, lg, sock
        self._on_frame, self._on_close = on_frame, on_close
        # Guards _state, _buffered and _writing; senders wait on it for room
        self._cond = threading.Condition()
        self._state = _OPEN
        self._out: deque[memoryview] = (
            deque()
        )  # appended by senders, taken by the thread
        self._sent = 0  # of the first chunk of _out; the thread's only
        self._buffered = 0  # bytes in _out
        self._writing = False  # the thread was told to write
        self._in = bytearray()  # bytes read, not yet a whole frame; the thread's
        self.closed = threading.Event()  # set once the connection has closed

    def send(self, payload: bytes) -> None:
        """Queue a frame of *payload*; its frames reach the peer in the order
        sent. Off the thread, waits while more than HIGH_WATER bytes are
        queued, until they fall to LOW_WATER or the connection closes.

        Raises:
            ClosedError: If the connection is closing or closed.
            ValueError: If *payload* is longer than MAX_FRAME.
        """
        size = len(payload)
        if size > MAX_FRAME:
            raise ValueError(f"frame of {size} bytes exceeds {MAX_FRAME}")
        with self._cond:
            if self._state is not _OPEN:
                raise ClosedError("connection closed")
            self._out.append(memoryview(_HEADER.pack(size)))
            if size:  # no empty chunk: a write of it would take no bytes
                self._out.append(memoryview(payload))
            self._buffered += _HEADER.size + size
            if not self._writing:
                self._writing = True
                self._io.call_soon(self._want_write)
            if not self._io.on_thread() and self._buffered > HIGH_WATER:
                while self._buffered > LOW_WATER and self._state is _OPEN:
                    self._cond.wait()

    def close(self) -> None:
        """Close the connection once the frames queued so far are written;
        idempotent. A send after it raises ClosedError; the peer reads every
        frame sent before it, then its end. closed is set once done."""
        with self._cond:
            if self._state is not _OPEN:
                return
            self._state = _CLOSING
            self._cond.notify_all()
        self._io.call_soon(self._flush_close)

    def _want_write(self) -> None:
        """Thread: write once the socket takes bytes."""
        if self._state is not _CLOSED:
            self._io._interest(self, writing=True)

    def _flush_close(self) -> None:
        """Thread: close now if nothing is left to write, else once it is."""
        if self._state is not _CLOSED and not self._out:
            self._finish()

    def _on_readable(self) -> None:
        """Thread: read what the socket holds, and deliver the whole frames."""
        try:
            data = self._sock.recv(_CHUNK)
        except BlockingIOError:
            return
        except OSError:
            self._lost()
            return
        if not data:  # the peer closed, or its process ended
            self._lost()
            return
        self._in += data
        self._deliver_frames()

    def _deliver_frames(self) -> None:
        """Thread: each whole frame in _in to on_frame, then drop their bytes
        at once: one deletion per read, not one per frame."""
        buf, start = self._in, 0
        while len(buf) - start >= _HEADER.size:
            (size,) = _HEADER.unpack_from(buf, start)
            if size > MAX_FRAME:
                self._lg.warning("rt-io frame too long", extra={"size": size})
                self._lost()
                return
            end = start + _HEADER.size + size
            if len(buf) < end:
                break
            frame = bytes(buf[start + _HEADER.size : end])
            start = end
            self._io._guarded(lambda: self._on_frame(self, frame))
            if self._state is _CLOSED:  # the callback closed it, or lost it
                return
        del buf[:start]

    def _on_writable(self) -> None:
        """Thread: write queued bytes until the socket takes no more. Each
        write gathers up to _GATHER chunks in one call, a frame's header with
        its payload: a frame queued while nothing else is, small enough for
        the socket's buffer, reaches the peer in one write, whole. Otherwise
        a write can end anywhere in a frame (one sent while earlier ones are
        written, a buffer that fills, a frame larger than it), and the
        peer's reads reassemble it."""
        written = 0
        while self._out:
            # Indexing, not iterating: send() appends from other threads
            count = min(len(self._out), _GATHER)
            chunks = [self._out[0][self._sent :]]
            chunks.extend(self._out[i] for i in range(1, count))
            try:
                n = self._sock.sendmsg(chunks)
            except BlockingIOError:
                break
            except OSError:
                self._read_rest()
                self._lost()
                return
            written += n
            self._consume(n)
        self._wrote(written)

    def _consume(self, n: int) -> None:
        """Thread: drop the *n* bytes just written from the front of _out; a
        chunk written in part is resumed from _sent."""
        while n:
            left = len(self._out[0]) - self._sent
            if n < left:
                self._sent += n
                return
            n -= left
            self._out.popleft()
            self._sent = 0

    def _wrote(self, written: int) -> None:
        """Thread: account for *written* bytes; stop writing once nothing is
        queued, and close then if a close waits for it."""
        with self._cond:
            self._buffered -= written
            if self._buffered <= LOW_WATER:
                self._cond.notify_all()
            idle = not self._out
            if idle:
                self._writing = False
            closing = self._state is _CLOSING
        if idle:
            if closing:
                self._finish()
            else:
                self._io._interest(self, writing=False)

    def _read_rest(self) -> None:
        """Thread: a write failed, the peer most likely gone: deliver the
        frames it sent before it went, which the socket still holds unread.
        The selector can see the socket writable before those bytes come,
        so the write can come first."""
        while self._state is not _CLOSED:
            try:
                data = self._sock.recv(_CHUNK)
            except OSError:  # BlockingIOError too: nothing more held
                return
            if not data:
                return
            self._in += data
            self._deliver_frames()

    def _lost(self) -> None:
        """Thread: the peer is gone or the socket failed: close now, dropping
        what was not written."""
        if self._state is not _CLOSED:
            self._finish()

    def _finish(self) -> None:
        """Thread: close the socket, wake the senders, and tell on_close."""
        with self._cond:
            self._state = _CLOSED
            self._out.clear()
            self._buffered = 0
            self._cond.notify_all()
        if self in self._io._conns:
            self._io._forget(self)
        self._in.clear()  # a partial frame no one can read now
        self._sock.close()
        self.closed.set()
        self._io._guarded(lambda: self._on_close(self))


def _tune(sock: socket.socket) -> None:
    """Ask for socket buffers of _BUFFER bytes; the kernel may give less."""
    for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        with contextlib.suppress(OSError):  # kept at the kernel's default
            sock.setsockopt(socket.SOL_SOCKET, option, _BUFFER)
