# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A lost task: still running after its hard stop, it has ended for the
runtime, as every wait for it and every end report says."""

from __future__ import annotations

import pickle
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, Runtime, Scope, TaskDone, TaskLostError

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0


class Deaf:
    """Runs until *release* is set, whatever its token says, and returns
    "late"; *entered* is set once it runs."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()

    def __call__(self) -> str:
        self.entered.set()
        try:
            self.release.wait(DUE * 2)
            return "late"
        finally:
            self.returned.set()


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(MagicMock())
    runtime.start()
    yield runtime
    runtime.shutdown()


@pytest.fixture
def deaf() -> Iterator[Deaf]:
    """A function deaf to its stop, released as the test ends."""
    fn = Deaf()
    yield fn
    fn.release.set()


class TestAThreadTaskLost:
    def test_it_has_ended_with_a_lost_error(self, rt: Runtime, deaf: Deaf) -> None:
        task = rt.spawn(deaf, name="deaf")
        assert deaf.entered.wait(DUE)
        task.kill()
        assert task.lost and not task.alive()
        assert task.join(0) is True
        with pytest.raises(TaskLostError, match=f"task {task.id} "):
            task.wait(0)

    def test_a_wait_under_way_ends_as_it_is_lost(self, rt: Runtime, deaf: Deaf) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        waiting, joined = threading.Event(), []

        def join() -> None:
            waiting.set()
            joined.append(task.join(DUE * 2))

        joiner = threading.Thread(target=join, daemon=True)
        joiner.start()
        assert waiting.wait(DUE)
        task.kill()
        joiner.join(DUE)
        assert joined == [True]

    def test_an_await_under_way_ends_as_it_is_lost(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        awaiting: Chan[str] = Chan(1)

        async def awaits() -> str:
            await awaiting.asend("awaiting")
            try:
                await task
            except TaskLostError:
                return "lost"
            return "ended"

        awaiter = rt.spawn(awaits)
        assert awaiting.recv(DUE) == "awaiting"
        task.kill()
        assert awaiter.wait(DUE) == "lost"

    def test_its_done_channel_gets_its_end(self, rt: Runtime, deaf: Deaf) -> None:
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(deaf, name="deaf", done=done)
        assert deaf.entered.wait(DUE)
        task.kill()
        end = done.recv(DUE)
        assert (end.task_id, end.name, end.result) == (task.id, "deaf", None)
        assert isinstance(end.error, TaskLostError)

    def test_its_end_functions_are_called(self, rt: Runtime, deaf: Deaf) -> None:
        ends: list[TaskDone] = []
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.on_end(ends.append)
        task.kill()
        assert len(ends) == 1
        assert isinstance(ends[0].error, TaskLostError)

    def test_a_flush_loses_it_the_same_way(self, rt: Runtime, deaf: Deaf) -> None:
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(deaf, done=done)
        assert deaf.entered.wait(DUE)
        task.cancel()
        rt.flush(0)
        assert task.lost and not task.alive()
        assert isinstance(done.recv(DUE).error, TaskLostError)

    def test_its_done_channel_hears_how_its_call_ended_after_all(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """A second TaskDone, for whoever listens; the runtime's stays the first."""
        done: Chan[TaskDone] = Chan(2)
        ends: list[TaskDone] = []
        task = rt.spawn(deaf, name="deaf", done=done)
        assert deaf.entered.wait(DUE)
        task.on_end(ends.append)
        task.kill()
        assert isinstance(done.recv(DUE).error, TaskLostError)
        deaf.release.set()
        assert done.recv(DUE) == TaskDone(task.id, "deaf", "late", None)
        assert len(ends) == 1  # told of the loss, and of nothing after
        late: list[TaskDone] = []
        task.on_end(late.append)  # at once: it has ended
        assert late[0].result is None
        assert isinstance(late[0].error, TaskLostError)

    def test_its_done_channel_hears_what_its_call_raised_after_all(
        self, rt: Runtime
    ) -> None:
        entered, release = threading.Event(), threading.Event()

        def fails_late() -> None:
            entered.set()
            release.wait(DUE * 2)
            raise OSError("no disk")

        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(fails_late, done=done)
        assert entered.wait(DUE)
        task.kill()
        assert isinstance(done.recv(DUE).error, TaskLostError)
        release.set()
        end = done.recv(DUE)
        assert end.task_id == task.id and isinstance(end.error, OSError)
        rt.lg.warning.assert_called_once()  # "task lost": the late failure is not logged

    def test_without_a_done_channel_what_it_does_later_reaches_nobody(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.kill()
        deaf.release.set()
        assert deaf.returned.wait(DUE)
        task._t.join(DUE)  # Private: the thread itself, until it has finished
        with pytest.raises(TaskLostError):
            task.wait(0)

    def test_a_scope_lets_go_of_it(self, rt: Runtime, deaf: Deaf) -> None:
        scope = Scope(rt)
        task = scope.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.kill()
        assert scope.tasks == ()
        assert scope.close(DUE) is True


def test_the_lost_error_names_its_task_across_a_pickle() -> None:
    error = pickle.loads(pickle.dumps(TaskLostError(7)))
    assert error.task_id == 7
    assert str(error) == "task 7 was lost: still running after its hard stop"
