# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An I/O thread of the runtime: framed connections (Conn), descriptors
watched until readable, and timers, served on one thread.

A process has two: rt-io, which serves its runtime's links, and the log
thread, which reads its children's log sockets. Callbacks run on the thread
and must not block; any thread may send, close and set timers. Internal."""

from __future__ import annotations

import contextlib
import heapq
import itertools
import os
import queue
import selectors
import socket
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ...log import Logger
from .errors import ClosedError
from .waiter import serves_io

THREAD_NAME = "appinfra-rt-io"

# A frame's length, before its payload
_HEADER = struct.Struct("!I")


def framed(payload: bytes) -> bytes:
    """*payload* as a frame on the wire: its length, then itself."""
    return _HEADER.pack(len(payload)) + payload


# The largest payload a frame carries: a longer length read is taken for a
# corrupt stream, and the connection is closed
MAX_FRAME = 1 << 30
# Socket buffers asked of the kernel, which may cap them: macOS gives an
# AF_UNIX stream 8 KiB by default
_BUFFER = 1 << 20
# Bytes read from a socket at a time
_CHUNK = 1 << 18
# The longest frame a caller's thread writes itself: its bytes are copied once,
# and written under the connection's lock
_DIRECT = 1 << 16
# Queued chunks one write gathers, well under IOV_MAX (1024 on Linux and macOS)
_GATHER = 64
# The longest a select waits: an early wake finds nothing due and waits again;
# epoll takes its timeout as int milliseconds (about 24.8 days at most)
_MAX_WAIT = 3600.0

# Seconds the thread stays hot after traffic: it polls, not waits, so the next
# frame or call finds it awake and call_soon() writes it no wake byte. Turned
# off for now (zero: never hot): at 10 ms it made no measurable difference to
# a send() or a post() across a link
_HOT = 0.0

# Timers on the heap before cancelled ones are first dropped from it
_COMPACT_MIN = 64

# Room for the descriptors one read of a connection that takes them gets: a
# sender attaches one per frame, and a read stops at the bytes they came with
_FD = struct.Struct("i")
_FDS_SPACE = socket.CMSG_SPACE(16 * _FD.size)
# Descriptors received close on exec, as Python's own are; where the flag is
# not (macOS), each is made so as it comes
_CLOEXEC = getattr(socket, "MSG_CMSG_CLOEXEC", 0)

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
        """Stop the callback from running; False if the thread already claimed it."""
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
    """A file descriptor watched until it is readable; from IO.watch(). One of
    its callbacks runs, once, on the thread."""

    fd: int
    on_ready: Callable[[], None]
    on_shut: Callable[[], None]


@dataclass(eq=False)
class _Waited:
    """A call another thread waits for, from call_and_wait(): *done* is set
    once it has run (*ran*), or as the thread ends with it never run."""

    fn: Callable[[], None]
    done: threading.Event = field(default_factory=threading.Event)
    ran: bool = False

    def run(self) -> None:
        """Thread: run the call, and end its wait."""
        try:
            self.fn()
        finally:
            self.ran = True
            self.done.set()


class IO:
    """An I/O thread: its connections, watches, timers and handed-in
    callbacks. start() it before use."""

    # What ended the thread, raised past its loop: set by it before _shut()
    _died: BaseException | None = None

    def __init__(self, lg: Logger, *, name: str = THREAD_NAME) -> None:
        """A thread named *name*, not yet started, logging a callback's failure
        on *lg*."""
        self._lg = lg
        self.name = name
        self._selector, self._wake_r, self._wake_w = _woken_selector()
        # The buffer every read on the thread goes into: one made per read is slow
        self._read_buffer = memoryview(bytearray(_CHUNK))
        self._calls: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._timers: list[Timer] = []  # a heap; the thread's only
        self._compact_at = _COMPACT_MIN  # the heap's size to rebuild it at
        self._seq = itertools.count()
        self._conns: set[Conn] = set()  # the thread's only
        # Connections sent on from the thread this round, written at its end:
        # one write for all a round queued; the thread's only
        self._unwritten: list[Conn] = []
        self._stopping = False  # the thread's: leave the loop this round
        self._hot, self._hot_until = False, 0.0  # polling, and until when: _HOT
        self._ended = False  # ending or ended: call_soon() drops, at_end() refuses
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
        # Under _lock: the calls waited for, whose waits end with the thread
        self._waited: set[_Waited] = set()
        self._at_end: list[Callable[[], None]] = []  # under _lock: at_end()'s
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        """Start the thread; one that cannot start leaves nothing open."""
        try:
            self._thread.start()
        except BaseException:
            self._ended = True  # call_soon() drops
            self._selector.close()
            for end in (self._wake_r, self._wake_w):
                end.close()
            raise

    def stop(self, timeout: float = 5.0) -> bool:
        """End the thread, closing every connection; wait *timeout* seconds at
        most. True if it has ended; False if it still runs, or on the thread."""
        with self._lock:
            self._stopped = True
            self.call_soon(self._stop)
        if self.on_thread():
            return False
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def died(self) -> BaseException | None:
        """What ended the thread, raised past its loop; None while it runs, or
        once it ended stopped. Set before its at_end callbacks run."""
        return self._died

    def on_thread(self) -> bool:
        """True if the caller runs on the thread."""
        return threading.current_thread() is self._thread

    def call_soon(self, fn: Callable[[], None]) -> None:
        """Run *fn* on the thread, from any thread, without waiting; dropped once
        the thread has ended."""
        if self._ended:
            return
        self._calls.put(fn)
        # The thread may have ended, and drained, between the check and the
        # put: then this call releases what it left, as _shut() would have
        if self._ended:
            self._drain_calls()
            return
        # Awake, or hot: it runs the call before it waits again. A thread going
        # cold clears _hot before it looks for calls, so it sees this one
        if self._hot or self.on_thread():
            return
        # BlockingIOError: a wake is pending already; OSError: the thread ended
        with contextlib.suppress(OSError):
            self._wake_w.send(b"\0")

    def at_end(self, fn: Callable[[], None]) -> bool:
        """Run *fn* on the thread as it ends, once every connection's on_close
        and every watch's on_shut has run; False, never run, once its at_end
        callbacks have begun."""
        with self._lock:
            if self._ended:
                return False
            self._at_end.append(fn)
            return True

    def call_and_wait(self, fn: Callable[[], None]) -> bool:
        """Run *fn* on the thread, from another, and wait until it has run;
        False, *fn* never run, if the thread ends first. RuntimeError on the
        thread."""
        if self.on_thread():
            raise RuntimeError("call_and_wait() would wait on the IO thread")
        waited = _Waited(fn)
        with self._lock:
            if self._ended:
                return False
            self._waited.add(waited)
        self.call_soon(waited.run)
        waited.done.wait()
        with self._lock:
            self._waited.discard(waited)
        return waited.ran

    def call_at(self, when: float, fn: Callable[[], None]) -> Timer:
        """Run *fn* on the thread once time.monotonic() reaches *when*."""
        timer = Timer(when, next(self._seq), fn)
        self.call_soon(lambda: self._push(timer))
        return timer

    def _push(self, timer: Timer) -> None:
        """Thread: put *timer* on the heap, dropping cancelled timers as it grows."""
        heapq.heappush(self._timers, timer)
        if len(self._timers) >= self._compact_at:
            # A cancel racing this read is seen at the next rebuild, or as
            # the timer reaches the top
            self._timers = [t for t in self._timers if not t.cancelled]
            heapq.heapify(self._timers)
            self._compact_at = max(_COMPACT_MIN, 2 * len(self._timers))

    def open(
        self,
        sock: socket.socket,
        on_frame: OnFrame,
        on_close: OnClose,
        *,
        buffer: int = _BUFFER,
        fds: bool = False,
    ) -> Conn:
        """Serve *sock*, asking for socket buffers of *buffer* bytes: each
        frame goes to *on_frame* and its end, once, to *on_close*; ClosedError
        if stop() was called. With *fds*, it takes the descriptors a sender
        attaches (take_fd())."""
        with self._lock:
            if self._stopped:
                raise ClosedError(f"{self.name} stopped")
            conn = Conn(self, self._lg, sock, on_frame, on_close, buffer, fds)
            self._pending.add(conn)
            self.call_soon(lambda: self._register(conn))
        return conn

    def _register(self, conn: Conn) -> None:
        """Thread: start reading *conn*, unless it closed meanwhile."""
        with self._lock:
            self._pending.discard(conn)
        if conn._state is _CLOSED:
            return
        try:
            self._selector.register(conn._sock, selectors.EVENT_READ, conn)
        except OSError as e:
            self._lg.warning("io register failed", extra={"exception": e})
            conn._lost()
            return
        self._conns.add(conn)

    def watch(
        self, fd: int, on_ready: Callable[[], None], on_shut: Callable[[], None]
    ) -> None:
        """Watch *fd* until readable: *on_ready* runs then, or *on_shut* if the
        thread ends first; ClosedError if stop() was called."""
        with self._lock:
            if self._stopped:
                raise ClosedError(f"{self.name} stopped")
            watch = Watch(fd, on_ready, on_shut)
            self._pending_watches.add(watch)
            self.call_soon(lambda: self._register_watch(watch))

    def _register_watch(self, watch: Watch) -> None:
        """Thread: start watching *watch*'s descriptor; shut at once if refused."""
        with self._lock:
            self._pending_watches.discard(watch)
        try:
            self._selector.register(watch.fd, selectors.EVENT_READ, watch)
        except (OSError, ValueError, KeyError) as e:
            self._lg.warning("io watch failed", extra={"exception": e})
            self.guarded(watch.on_shut)
            return
        self._watches.add(watch)

    def _ready(self, watch: Watch) -> None:
        """Thread: stop watching *watch*'s readable descriptor, and run on_ready."""
        self._watches.discard(watch)
        self._selector.unregister(watch.fd)
        self.guarded(watch.on_ready)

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
        """Thread: serve ready sockets, calls and due timers until stopped."""
        serves_io(rt_io=self.name == THREAD_NAME)
        try:
            while not self._stopping:
                ready = self._selector.select(self._timeout())
                for key, events in ready:
                    self._dispatch(key, events)
                if (self._run_calls() or ready) and _HOT:
                    self._hot_until = time.monotonic() + _HOT
                if not self._stopping:  # stop() drops the timers still pending
                    self._run_timers()
                self._write_unwritten()
        except BaseException as e:
            self._died = e  # read by the at_end callbacks _shut() runs
            raise
        finally:
            self._shut()

    def _timeout(self) -> float | None:
        """Seconds until the next timer is due, at most _MAX_WAIT; None with
        none; 0 while hot, or while a call or a write waits unannounced."""
        self._hot = bool(self._hot_until) and time.monotonic() < self._hot_until
        if self._hot or self._unwritten or not self._calls.empty():
            return 0.0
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

    def _run_calls(self) -> int:
        """Thread: run the callbacks handed in so far; returns how many."""
        count = self._calls.qsize()
        for _ in range(count):
            self.guarded(self._calls.get_nowait())
        return count

    def _write_unwritten(self) -> None:
        """Thread: write what this round queued on its connections."""
        unwritten, self._unwritten = self._unwritten, []
        for conn in unwritten:
            if conn._state is not _CLOSED:
                conn._on_writable()

    def _run_timers(self) -> None:
        """Thread: run the timers due, in order; none once stop() was called."""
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
                self.guarded(timer.fn)

    def guarded(self, fn: Callable[[], None]) -> None:
        """Thread: run *fn*; one that raises is logged, not the thread's end."""
        try:
            fn()
        except Exception as e:
            self._lg.warning("io callback failed", extra={"exception": e})

    def _drain_calls(self) -> None:
        """Release the queued calls that will not run, once the thread has ended."""
        while True:
            try:
                self._calls.get_nowait()
            except queue.Empty:
                return

    def _shut(self) -> None:
        """Thread, at its end: close every connection and shut every watch;
        release what waits on it, though a callback raises SystemExit."""
        try:
            self._end_all()
        finally:
            self._release()

    def _end_all(self) -> None:
        """Thread, at its end: run every on_close, on_shut and at_end; the
        first SystemExit among them is raised once all have run."""
        raised: list[BaseException] = []
        with self._lock:
            self._stopped = True
            pending, self._pending = self._pending, set()
            watches, self._pending_watches = self._pending_watches, set()
        # Outside the lock: on_close runs here. A pending one is not in _conns,
        # so _finish() does not unregister it
        self._run_each([c._lost for c in [*self._conns, *pending]], raised)
        # After the connections: a watch's owner sees its link end first
        self._run_each([w.on_shut for w in [*self._watches, *watches]], raised)
        self._watches.clear()
        self._timers.clear()
        # After every on_close: what they handed in is released with the rest.
        # With the list taken: an at_end() after it is refused, not left unrun
        with self._lock:
            at_end, self._at_end = self._at_end, []
            self._ended = True
        self._run_each(at_end, raised)
        if raised:
            raise raised[0]

    def _run_each(
        self, fns: list[Callable[[], None]], raised: list[BaseException]
    ) -> None:
        """Thread: run each of *fns*, guarded; one past guarded(), as a
        SystemExit, is kept in *raised*, and the rest still run."""
        for fn in fns:
            try:
                self.guarded(fn)
            except BaseException as e:
                raised.append(e)

    def _release(self) -> None:
        """Thread, at its very end: drop the calls and waits left, close the rest."""
        # A call_and_wait() reads _ended under the lock: none is added after
        with self._lock:
            self._ended = True  # if a callback raised before it was set
            waited, self._waited = self._waited, set()
        self._drain_calls()
        for call in waited:  # never run: dropped with the rest
            call.done.set()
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
        buffer: int,
        fds: bool,
    ) -> None:
        """*sock* made non-blocking, its buffers of *buffer* bytes asked for;
        reading attached descriptors if *fds*; for IO.open()."""
        sock.setblocking(False)
        tune(sock, buffer)
        self._io, self._lg, self._sock = io, lg, sock
        self._on_frame, self._on_close = on_frame, on_close
        # Guards _state, _buffered, _written, _flushing and _writing; flush()
        # waits on it for its bytes
        self._cond = threading.Condition()
        self._state = _OPEN
        self._out: deque[memoryview] = (
            deque()
        )  # appended by senders, taken by the thread
        self._sent = 0  # of the first chunk of _out; the thread's only
        self._buffered = 0  # bytes in _out
        self._written = 0  # bytes taken from _out by the socket, ever
        self._flushing = 0  # flush() calls waiting
        self._writing = False  # the thread was told to write
        self._watched = False  # the selector tells when writable; the thread's
        self._in = bytearray()  # bytes read, not yet a whole frame; the thread's
        self.closed = threading.Event()  # set once the connection has closed
        # Descriptors read, in the order sent, until taken; None: none are
        # read, and the kernel closes any attached. The thread's
        self._fds_in: deque[int] | None = deque() if fds else None
        # Queued chunks a descriptor goes with, in order: each is written as
        # the first chunk of a write of its own. Appended under _cond
        self._fds_out: deque[tuple[memoryview, int]] = deque()

    def send(self, payload: bytes, fd: int | None = None) -> None:
        """Queue a frame of *payload*, never waiting; ClosedError if the
        connection is closing or closed. Called on the thread in production:
        a sender off it, as tests are, has its frames queued without bound.
        *fd* goes with it, to the reader's take_fd(): the caller keeps it
        open until the reader has it."""
        size = len(payload)
        if size > MAX_FRAME:
            raise ValueError(f"frame of {size} bytes exceeds {MAX_FRAME}")
        with self._cond:
            if self._state is not _OPEN:
                raise ClosedError("connection closed")
            header = memoryview(_HEADER.pack(size))
            if fd is not None:
                self._fds_out.append((header, fd))
            self._out.append(header)
            if size:  # no empty chunk: a write of it would take no bytes
                self._out.append(memoryview(payload))
            self._buffered += _HEADER.size + size
            on_thread = self._io.on_thread()
            if not self._writing:
                self._writing = True
                if on_thread:  # written as its round ends, with what follows
                    self._io._unwritten.append(self)
                else:
                    self._io.call_soon(self._want_write)

    def send_now(self, payload: bytes) -> bool:
        """Write a frame of *payload* from the caller's thread, with no hand
        to the IO thread; False, and nothing sent, unless the connection is
        open, no bytes wait ahead of the frame and it is at most _DIRECT long."""
        if len(payload) > _DIRECT:
            return False
        data = framed(payload)
        # Under the lock: the thread writes only while _writing, and closes
        # the socket only after it set _state under it
        with self._cond:
            if self._state is not _OPEN or self._writing:
                return False
            try:
                n = self._sock.send(data)
            except OSError:  # full, or failed: the thread finds which
                n = 0
            if n < len(data):
                self._out.append(memoryview(data)[n:])
                self._buffered += len(data) - n
                self._writing = True
                self._io.call_soon(self._want_write)
        return True

    def flush(self) -> bool:
        """Wait, off the thread, until the frames queued so far are written;
        False if the connection closed first."""
        if self._io.on_thread():
            raise RuntimeError("flush() would wait on the IO thread")
        with self._cond:
            if self._state is not _OPEN:  # what was queued is dropped
                return False
            target = self._written + self._buffered
            self._flushing += 1
            try:
                while self._written < target and self._state is _OPEN:
                    self._cond.wait()
                return self._written >= target
            finally:
                self._flushing -= 1

    def close(self) -> None:
        """Close now, dropping the frames not written yet; idempotent."""
        with self._cond:
            if self._state is not _OPEN:
                return
            self._state = _CLOSING
            self._cond.notify_all()
        self._io.call_soon(self._lost)

    def _want_write(self) -> None:
        """Thread: write now; what the socket does not take, once it does."""
        if self._state is not _CLOSED:
            self._on_writable()

    def take_fd(self) -> int:
        """Thread: the next descriptor read, its owner now the caller;
        RuntimeError if none came."""
        if not self._fds_in:
            raise RuntimeError("no descriptor came with the frame")
        return self._fds_in.popleft()

    def _recv(self, read: memoryview) -> int:
        """Thread: read into *read*, keeping attached descriptors if asked to."""
        if self._fds_in is None:
            return self._sock.recv_into(read)
        n, ancdata, flags, _ = self._sock.recvmsg_into([read], _FDS_SPACE, _CLOEXEC)
        for level, kind, data in ancdata:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                usable = len(data) - len(data) % _FD.size
                for (fd,) in _FD.iter_unpack(data[:usable]):
                    if not _CLOEXEC:
                        os.set_inheritable(fd, False)
                    self._fds_in.append(fd)
        if flags & socket.MSG_CTRUNC:
            self._lg.warning("io descriptors dropped: too many in one read")
        return n

    def _on_readable(self) -> None:
        """Thread: read what the socket holds, and deliver the whole frames."""
        read = self._io._read_buffer
        try:
            n = self._recv(read)
        except BlockingIOError:
            return
        except OSError:
            self._lost()
            return
        if not n:  # the peer closed, or its process ended
            self._lost()
            return
        self._in += read[:n]
        self._deliver_frames()

    def _deliver_frames(self) -> None:
        """Thread: hand each whole frame in _in to on_frame, then drop their bytes."""
        buf, start = self._in, 0
        while len(buf) - start >= _HEADER.size:
            (size,) = _HEADER.unpack_from(buf, start)
            if size > MAX_FRAME:
                self._lg.warning("io frame too long", extra={"size": size})
                self._lost()
                return
            end = start + _HEADER.size + size
            if len(buf) < end:
                break
            # Through a view: a slice of a bytearray would be a copy of its own
            frame = bytes(memoryview(buf)[start + _HEADER.size : end])
            start = end
            self._io.guarded(lambda: self._on_frame(self, frame))
            if self._state is _CLOSED:  # the callback closed it, or lost it
                return
        del buf[:start]

    def _on_writable(self) -> None:
        """Thread: write queued bytes until the socket takes no more."""
        written = 0
        while self._out:
            # Indexing, not iterating: send() appends from other threads
            count = min(len(self._out), _GATHER)
            chunks, ancdata = self._gather(count)
            try:
                n = self._sock.sendmsg(chunks, ancdata)
                if ancdata:  # went with the write's first byte
                    self._fds_out.popleft()
            except BlockingIOError:
                break
            except OSError:
                self._read_rest()
                self._lost()
                return
            written += n
            self._consume(n)
        self._wrote(written)

    def _gather(self, count: int) -> tuple[list[memoryview], list[Any]]:
        """Thread: the next write's chunks, up to *count*, and its ancillary
        data: a chunk a descriptor goes with starts a write, alone with it."""
        first = self._out[0]
        attach = self._fds_out[0] if self._fds_out else None
        ancdata: list[Any] = []
        if attach is not None and attach[0] is first and not self._sent:
            fds = _FD.pack(attach[1])
            ancdata = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)]
            attach = self._fds_out[1] if len(self._fds_out) > 1 else None
        chunks = [first[self._sent :]]
        for i in range(1, count):
            chunk = self._out[i]
            if attach is not None and chunk is attach[0]:
                break
            chunks.append(chunk)
        return chunks, ancdata

    def _consume(self, n: int) -> None:
        """Thread: drop the *n* bytes just written from the front of _out."""
        while n:
            left = len(self._out[0]) - self._sent
            if n < left:
                self._sent += n
                return
            n -= left
            self._out.popleft()
            self._sent = 0

    def _wrote(self, written: int) -> None:
        """Thread: account for *written* bytes, waking who waits for them."""
        with self._cond:
            self._buffered -= written
            self._written += written
            if written and self._flushing:
                self._cond.notify_all()
            idle = not self._out
            if idle:
                self._writing = False
        if idle == self._watched:  # watch while bytes wait, and only then
            self._watched = not idle
            self._io._interest(self, writing=self._watched)

    def _read_rest(self) -> None:
        """Thread: after a failed write, deliver the frames the socket still holds."""
        while self._state is not _CLOSED:
            try:
                n = self._recv(self._io._read_buffer)
            except OSError:  # BlockingIOError too: nothing more held
                return
            if not n:
                return
            self._in += self._io._read_buffer[:n]
            self._deliver_frames()

    def _lost(self) -> None:
        """Thread: the peer is gone or the socket failed: close now."""
        if self._state is not _CLOSED:
            self._finish()

    def _finish(self) -> None:
        """Thread: close the socket, wake the senders, and tell on_close."""
        with self._cond:
            self._state = _CLOSED
            self._out.clear()
            self._fds_out.clear()  # their owners close them
            self._buffered = 0
            self._cond.notify_all()
        if self in self._io._conns:
            self._io._forget(self)
        self._in.clear()  # a partial frame no one can read now
        while self._fds_in:  # came, and no frame took them
            os.close(self._fds_in.popleft())
        self._sock.close()
        self.closed.set()
        self._io.guarded(lambda: self._on_close(self))


def _woken_selector() -> tuple[selectors.BaseSelector, socket.socket, socket.socket]:
    """A thread's selector, and the sockets it is woken by, read and write
    end, non-blocking: the read end registered with no data."""
    selector = selectors.DefaultSelector()
    wake_r, wake_w = socket.socketpair()
    for end in (wake_r, wake_w):
        end.setblocking(False)
    selector.register(wake_r, selectors.EVENT_READ, None)
    return selector, wake_r, wake_w


def tune(sock: socket.socket, buffer: int) -> None:
    """Ask for socket buffers of *buffer* bytes; the kernel may give less."""
    for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        with contextlib.suppress(OSError):  # kept at the kernel's default
            sock.setsockopt(socket.SOL_SOCKET, option, buffer)
