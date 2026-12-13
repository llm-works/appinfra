# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Promise: settled one time, read as often as wanted."""

from __future__ import annotations

import pickle

import pytest

from appinfra.runtime import Promise
from appinfra.runtime.chan import promise as promise_module
from appinfra.runtime.chan.waiter import Outcome, ThreadWaiter


class TestPromise:
    def test_a_new_promise_is_not_settled(self) -> None:
        promise: Promise[int] = Promise()
        assert not promise.is_settled()
        with pytest.raises(TimeoutError):
            promise.wait(0)

    def test_it_gives_its_value_as_often_as_asked(self) -> None:
        promise: Promise[int] = Promise()
        promise.settle(42)
        assert promise.is_settled()
        assert promise.wait(0) == 42
        assert promise.wait() == 42

    def test_none_is_a_value(self) -> None:
        promise: Promise[None] = Promise()
        promise.settle(None)
        assert promise.is_settled()
        assert promise.wait(0) is None

    def test_a_second_settle_is_ignored(self) -> None:
        promise: Promise[int] = Promise()
        promise.settle(1)
        promise.settle(2)
        promise.fail(ValueError("late"))
        assert promise.wait(0) == 1

    def test_a_settle_after_a_read_is_ignored(self) -> None:
        """Reading takes nothing out: there is never room for a second value."""
        promise: Promise[int] = Promise()
        promise.settle(1)
        assert promise.wait(0) == 1
        promise.settle(2)
        assert promise_module._rebuilt(promise._chan).wait(0) == 1

    def test_a_failed_promise_raises_its_error_at_every_wait(self) -> None:
        promise: Promise[int] = Promise()
        error = ValueError("broken")
        promise.fail(error)
        assert promise.is_settled()
        for _ in range(2):
            with pytest.raises(ValueError, match="broken") as raised:
                promise.wait(0)
            assert raised.value is error

    def test_a_settle_after_a_failure_is_ignored(self) -> None:
        promise: Promise[int] = Promise()
        promise.fail(ValueError("broken"))
        promise.settle(1)
        with pytest.raises(ValueError, match="broken"):
            promise.wait(0)

    def test_every_copy_reads_the_one_outcome(self) -> None:
        """Private: a copy, as one that crossed a process is, holds the same
        Chan and reads from it, before the settle or after."""
        promise: Promise[int] = Promise()
        early = promise_module._rebuilt(promise._chan)
        assert not early.is_settled()
        early.settle(42)
        late = promise_module._rebuilt(promise._chan)
        assert promise.wait(0) == early.wait(0) == late.wait(0) == 42

    def test_a_waiter_that_left_with_the_value_leaves_it_in_place(self) -> None:
        """Private: a wait handed the value as it gave up (its timeout, a
        cancel) gives it back, and the value is neither lost nor doubled."""
        promise: Promise[int] = Promise()
        chan = promise._chan
        waiter = ThreadWaiter()
        with chan._lock:
            chan._state.queue(sending=False).append(waiter)
        promise.settle(1)
        assert chan._state.inflight == 1  # handed to the waiter
        chan._end_wait(waiter, chan._state.receivers, Outcome.GONE)
        assert chan._state.inflight == 0
        assert len(chan) == 1
        assert promise.wait(0) == 1

    def test_its_state_is_never_closed(self) -> None:
        """Private: a close of its state, not only of its Chan, leaves a
        waiter waiting for the value."""
        promise: Promise[int] = Promise()
        chan = promise._chan
        waiter = ThreadWaiter()
        with chan._lock:
            chan._state.queue(sending=False).append(waiter)
            chan._state.close()
        promise.settle(1)
        assert waiter.outcome is Outcome.DONE
        assert promise.wait(0) == 1

    def test_a_negative_timeout_is_refused(self) -> None:
        with pytest.raises(ValueError, match="timeout"):
            Promise[int]().wait(-1)

    def test_a_negative_timeout_is_refused_after_a_read(self) -> None:
        """Whether a bad argument is refused does not depend on an earlier read."""
        promise: Promise[int] = Promise()
        promise.settle(42)
        assert promise.wait(0) == 42
        with pytest.raises(ValueError, match="timeout"):
            promise.wait(-1)

    def test_it_pickles_only_to_cross_a_link(self) -> None:
        """As the Chan it holds: a copy made any other way could not reach it."""
        with pytest.raises(TypeError, match="only over a link"):
            pickle.dumps(Promise())
