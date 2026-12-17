# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inbox replied to from several threads, over Chans in this process."""

import threading
from collections.abc import Hashable
from typing import Any
from unittest.mock import MagicMock

from appinfra.app.fastapi.runtime.inbox import Inbox, Serial
from appinfra.app.fastapi.runtime.ipc import Final, Request
from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError
from tests.helpers.wait import wait_until

# Seconds a thread expected to end now may take: the failure path, not a wait
DUE = 5.0


def _read(reply: Chan[Any], into: list[Any]) -> None:
    """Take *reply*'s values, as a route does, up to its close."""
    while True:
        try:
            into.append(reply.recv(timeout=DUE))
        except ClosedError:
            return


def test_replies_from_several_threads_keep_each_key_in_order() -> None:
    """Reply Chans of capacity 2: most replies are kept, and flushed as the
    producers go on."""
    requests: Chan[Any] = Chan(None)
    inbox = Inbox(MagicMock(), requests, Serial())
    inbox._bind_run(1)  # Private: as the server does for its first run
    replies: list[Chan[Any]] = [Chan(2) for _ in range(4)]
    for i, reply in enumerate(replies):
        requests.send(Request(i, reply, 1, i))
    keys = [inbox.recv(timeout=0)[0] for _ in replies]
    got: list[list[Any]] = [[] for _ in replies]
    taken: list[bool] = []  # each reply()'s answer, checked here

    def produce(key: Hashable) -> None:
        taken.extend(inbox.reply(key, i, final=False) for i in range(200))
        taken.append(inbox.reply(key, "end"))

    threads = [threading.Thread(target=produce, args=(key,)) for key in keys]
    threads += [
        threading.Thread(target=_read, args=(reply, into))
        for reply, into in zip(replies, got, strict=True)
    ]
    for thread in threads:
        thread.start()
    for thread in threads[: len(keys)]:
        thread.join(DUE)
        assert not thread.is_alive()
    assert taken == [True] * 201 * len(keys)
    # The readers take what the Chans hold; each flush sends more of the rest
    assert wait_until(lambda: not inbox.flush(), DUE)
    for thread in threads[len(keys) :]:
        thread.join(DUE)
        assert not thread.is_alive()
    assert got == [[*range(200), Final("end")]] * 4
    assert inbox.pending_count == 0


def test_a_recv_waiting_with_nothing_kept_sends_what_is_kept_since() -> None:
    """No other request comes to wake it: the kept value does."""
    requests = _Watched()
    inbox = Inbox(MagicMock(), requests, Serial())
    inbox._bind_run(1)  # Private: as the server does for its first run
    reply: Chan[Any] = Chan(1)
    requests.send(Request("x", reply, 1, 1))
    key, _ = inbox.recv(timeout=0)
    taking = threading.Thread(target=_take_until_closed, args=(inbox,))
    taking.start()
    try:
        assert requests.waiting.wait(DUE)  # flushed, and waits with no timeout
        assert inbox.reply(key, "a", final=False)
        assert inbox.reply(key, "end")  # kept: the Chan holds "a"
        assert reply.recv(timeout=DUE) == "a"
        assert reply.recv(timeout=DUE) == Final("end")
    finally:
        inbox.close()
        taking.join(DUE)
    assert not taking.is_alive()


class _Watched(Chan[Any]):
    """A requests Chan that tells when a recv() waits on it with no timeout."""

    def __init__(self) -> None:
        super().__init__(None)
        self.waiting = threading.Event()

    def recv(self, timeout: float | None = None, **kwargs: Any) -> Any:
        if timeout is None:
            self.waiting.set()
        return super().recv(timeout, **kwargs)


def _take_until_closed(inbox: Inbox) -> None:
    """Take requests, as a producer's loop does, until the inbox is closed."""
    for _ in inbox:
        pass
