# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services spawning children: Service.spawn() and aspawn(), who may spawn,
and the lifetime of a child within its parent's run."""

from __future__ import annotations

import asyncio
import signal
import threading
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import StoppedError
from appinfra.service import (
    AsyncService,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    Service,
    State,
)
from tests.helpers.service.runner import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


class Leaf(Service):
    """Blocks until stopped; notes its teardown in *log*."""

    def __init__(self, name: str, log: list[str]) -> None:
        self._lg = MagicMock()
        self._name = name
        self._log = log

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.stopping.wait()

    def teardown(self) -> None:
        self._log.append(self._name)


class AsyncLeaf(AsyncService):
    """Parks on the loop, never looking at its token; notes its teardown."""

    def __init__(self, name: str, log: list[str]) -> None:
        self._lg = MagicMock()
        self._name = name
        self._log = log

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        await asyncio.Event().wait()

    def teardown(self) -> None:
        self._log.append(self._name)


class Parent(Service):
    """Spawns *kids* as its run begins, then blocks until stopped, or returns
    once *end* is set if given; notes its teardown in *log*."""

    def __init__(
        self,
        name: str,
        log: list[str],
        kids: tuple[Service, ...] = (),
        end: threading.Event | None = None,
    ) -> None:
        self._lg = MagicMock()
        self._name = name
        self._log = log
        self._kids = kids
        self._end = end
        self.runners: list[Runner] = []
        self.spawned = threading.Event()

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.runners.extend(self.spawn(kid) for kid in self._kids)
        self.spawned.set()
        if self._end is None:
            self.stopping.wait()
        else:
            assert self._end.wait(DUE)

    def teardown(self) -> None:
        self._log.append(self._name)


class AsyncParent(AsyncService):
    """Spawns *kid* through aspawn(), then parks."""

    def __init__(self, kid: Service) -> None:
        self._lg = MagicMock()
        self._kid = kid
        self.runner: Runner | None = None
        self.error: BaseException | None = None
        self.spawned = threading.Event()

    @property
    def name(self) -> str:
        return "async-parent"

    async def run(self) -> None:
        self.runner = await self.aspawn(self._kid)
        self.spawned.set()
        await asyncio.Event().wait()


class AsyncSpawnRefused(AsyncParent):
    """Awaits aspawn() of a child whose name is taken: the refusal is raised."""

    async def run(self) -> None:
        try:
            await self.aspawn(self._kid)
        except ValueError as e:
            self.error = e
        self.spawned.set()
        await asyncio.Event().wait()


class SyncSpawnOnTheLoop(AsyncParent):
    """Calls the blocking spawn() from its coroutine."""

    async def run(self) -> None:
        try:
            self.spawn(self._kid)
        except RuntimeError as e:
            self.error = e
        self.spawned.set()
        await asyncio.Event().wait()


class SpawnsInSetup(Leaf):
    """Tries to spawn a child from setup(), before its run."""

    def __init__(self, log: list[str]) -> None:
        super().__init__("spawns-in-setup", log)
        self.error: BaseException | None = None

    def setup(self) -> None:
        try:
            self.spawn(Leaf("kid", self._log))
        except RuntimeError as e:
            self.error = e


class SpawnsOnceStopped(Leaf):
    """Tries to spawn a child once its run is told to stop."""

    def __init__(self, log: list[str]) -> None:
        super().__init__("spawns-once-stopped", log)
        self.error: BaseException | None = None

    def run(self) -> None:
        self.stopping.wait()
        try:
            self.spawn(Leaf("late", self._log))
        except StoppedError as e:
            self.error = e


class SpawnsFromAThread(Leaf):
    """Its run starts a plain thread, which tries to spawn a child."""

    def __init__(self, log: list[str]) -> None:
        super().__init__("spawns-from-a-thread", log)
        self.error: BaseException | None = None
        self.tried = threading.Event()

    def run(self) -> None:
        threading.Thread(target=self._spawn_from_here).start()
        self.stopping.wait()

    def _spawn_from_here(self) -> None:
        try:
            self.spawn(Leaf("kid", self._log))
        except RuntimeError as e:
            self.error = e
        self.tried.set()


class SpawnsIsolated(Service):
    """In a process of its own: its spawn() raises, failing the run. Module
    level, so the start method can pickle it."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "spawns-isolated"

    def run(self) -> None:
        self.spawn(Unnamed())


class Unnamed(Service):
    @property
    def name(self) -> str:
        return "unnamed"

    def run(self) -> None:
        self.stopping.wait()


class FailsOnce(Service):
    """Spawns a fresh child each run; the first run fails once released."""

    def __init__(self, log: list[str]) -> None:
        self._lg = MagicMock()
        self._log = log
        self.runs = 0
        self.runners: list[Runner] = []
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "fails-once"

    def run(self) -> None:
        self.runs += 1
        self.runners.append(self.spawn(Leaf("kid", self._log)))
        if self.runs == 1:
            assert self.release.wait(DUE)
            raise RuntimeError("first run fails")
        self.stopping.wait()


class GatedLeaf(Leaf):
    """Its teardown holds its stop until *release* is set: it stays STOPPING."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.tearing = threading.Event()
        self.release = threading.Event()

    def teardown(self) -> None:
        self.tearing.set()
        assert self.release.wait(DUE)
        super().teardown()


class EndsLeaf(Leaf):
    """Its run returns by itself once *end* is set."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.end = threading.Event()

    def run(self) -> None:
        assert self.end.wait(DUE)


class UnhealthyParent(Parent):
    """Spawns its children, then fails its health check: its start fails."""

    def is_healthy(self) -> bool:
        if not self.spawned.is_set():
            return False
        raise RuntimeError("unhealthy")


class IgnoresItsStop(Service):
    """Runs in its process until a signal ends it: never looks at stopping.
    Module level, so the start method can pickle it."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "ignores-its-stop"

    def run(self) -> None:
        threading.Event().wait()


class IsolatesItsKids(Parent):
    """Spawns each of *kids* in a process of its own, then blocks until
    stopped."""

    def run(self) -> None:
        self.runners.extend(self.spawn(kid, isolate=True) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


def stopping_in_background(rt: Runtime, runner: Runner) -> threading.Thread:
    """stop_service(*runner*) on a thread of its own, which the test joins."""
    thread = threading.Thread(target=rt.stop_service, args=(runner, DUE))
    thread.start()
    return thread


def started(rt: Runtime, parent: Parent) -> Runner:
    """Spawn *parent*, wait until it and the children it spawns are healthy."""
    runner = rt.spawn(parent)
    rt.ready(runner)
    assert parent.spawned.wait(DUE)
    rt.ready(*parent.runners)
    return runner


class TestSpawn:
    def test_a_running_service_spawns_a_child(self, rt: Runtime) -> None:
        parent = Parent("parent", [], kids=(Leaf("kid", []),))
        runner = started(rt, parent)
        kid = parent.runners[0]
        assert kid.parent is runner
        assert runner.children == (kid,)
        assert runner.parent is None
        assert rt.services["kid"] is kid

    def test_an_async_service_spawns_through_aspawn(self, rt: Runtime) -> None:
        parent = AsyncParent(AsyncLeaf("kid", []))
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        assert parent.runner is not None
        rt.ready(parent.runner)
        assert parent.runner.parent is runner

    def test_an_aspawn_refused_raises_in_the_run(self, rt: Runtime) -> None:
        rt.ready(rt.spawn(Leaf("taken", [])))
        parent = AsyncSpawnRefused(AsyncLeaf("taken", []))
        rt.ready(rt.spawn(parent))
        assert parent.spawned.wait(DUE)
        assert isinstance(parent.error, ValueError)
        assert "in the runtime already" in str(parent.error)

    def test_the_blocking_spawn_is_refused_on_the_loop(self, rt: Runtime) -> None:
        parent = SyncSpawnOnTheLoop(AsyncLeaf("kid", []))
        rt.ready(rt.spawn(parent))
        assert parent.spawned.wait(DUE)
        assert isinstance(parent.error, RuntimeError)
        assert "aspawn" in str(parent.error)
        assert "kid" not in rt.services

    def test_setup_cannot_spawn(self, rt: Runtime) -> None:
        svc = SpawnsInSetup([])
        rt.ready(rt.spawn(svc))
        assert isinstance(svc.error, RuntimeError)
        assert "kid" not in rt.services

    def test_a_service_outside_a_runtime_cannot_spawn(self) -> None:
        with pytest.raises(RuntimeError, match="not in a runtime"):
            Leaf("alone", []).spawn(Leaf("kid", []))

    def test_an_isolated_service_cannot_spawn(self, rt: Runtime) -> None:
        """Its spawn() raises in its process, failing the run: healthy first,
        so the failure is the run's, not its start's."""
        policy = RestartPolicy(restart_on_failure=False)
        runner = rt.spawn(SpawnsIsolated(), policy, isolate=True)
        assert wait_until(lambda: runner.state == State.FAILED, DUE)
        assert "it cannot spawn children" in str(runner.exception)
        assert "unnamed" not in rt.services

    def test_a_plain_thread_the_run_started_cannot_spawn(self, rt: Runtime) -> None:
        """The spawn handle comes with the run's task context, which a plain
        thread does not inherit."""
        svc = SpawnsFromAThread([])
        rt.ready(rt.spawn(svc))
        assert svc.tried.wait(DUE)
        assert isinstance(svc.error, RuntimeError)
        assert "not in a runtime" in str(svc.error)
        assert "kid" not in rt.services

    def test_a_service_told_to_stop_cannot_spawn(self, rt: Runtime) -> None:
        svc = SpawnsOnceStopped([])
        runner = rt.spawn(svc)
        rt.ready(runner)
        rt.stop_service(runner)
        assert isinstance(svc.error, StoppedError)
        assert "late" not in rt.services


class TestLifetime:
    def test_stopping_a_parent_stops_its_children_last_started_first(
        self, rt: Runtime
    ) -> None:
        log: list[str] = []
        kids = (Leaf("a", log), Leaf("b", log), Leaf("c", log))
        parent = Parent("parent", log, kids=kids)
        runner = started(rt, parent)
        rt.stop_service(runner)
        assert log == ["c", "b", "a", "parent"]
        assert all(k.state == State.STOPPED for k in parent.runners)
        assert runner.state == State.STOPPED
        assert rt.services == {}

    def test_stopping_the_runtime_stops_each_tree_children_first(self) -> None:
        log: list[str] = []
        first = Parent("first", log, kids=(Leaf("a", log), Leaf("b", log)))
        second = Parent("second", log, kids=(Leaf("c", log),))
        with Runtime(MagicMock()) as rt:
            started(rt, first)
            started(rt, second)
        assert log == ["c", "second", "b", "a", "first"]

    def test_a_parent_whose_run_ends_stops_its_children_first(
        self, rt: Runtime
    ) -> None:
        """Its run returned: its children are halted at once, the async one
        cancelled, and the parent is torn down and settles after them."""
        log: list[str] = []
        end = threading.Event()
        parent = Parent(
            "parent", log, kids=(Leaf("a", log), AsyncLeaf("b", log)), end=end
        )
        runner = started(rt, parent)
        at_settle: list[list[State]] = []
        runner.on_state_change(
            lambda _name, _old, new: (
                at_settle.append([k.state for k in parent.runners])
                if new == State.DONE
                else None
            )
        )
        end.set()
        assert wait_until(lambda: runner.state == State.DONE, DUE)
        assert sorted(log[:2]) == ["a", "b"] and log[2:] == ["parent"]
        assert at_settle == [[State.STOPPED, State.STOPPED]]
        assert all(k.service.stopping.is_set() for k in parent.runners)

    def test_a_restarted_parent_starts_with_no_children(self, rt: Runtime) -> None:
        log: list[str] = []
        svc = FailsOnce(log)
        runner = rt.spawn(svc, RestartPolicy(backoff=0.0))
        rt.ready(runner)
        assert wait_until(lambda: len(svc.runners) == 1, DUE)
        first = svc.runners[0]
        svc.release.set()
        assert wait_until(lambda: len(svc.runners) == 2, DUE)
        rt.ready(runner, svc.runners[1])
        assert first.state == State.STOPPED
        assert runner.children == (svc.runners[1],)

    def test_grandchildren_stop_before_their_parent_within_the_order(
        self, rt: Runtime
    ) -> None:
        log: list[str] = []
        middle = Parent("middle", log, kids=(Leaf("grandchild", log),))
        top = Parent("top", log, kids=(middle, Leaf("last", log)))
        runner = started(rt, top)
        assert middle.spawned.wait(DUE)
        rt.ready(*middle.runners)
        rt.stop_service(runner)
        assert log == ["last", "grandchild", "middle", "top"]
        assert rt.services == {}

    def test_a_failed_start_stops_the_children_before_the_teardown(
        self, rt: Runtime
    ) -> None:
        """The health check fails while children run: they leave all at once,
        then the parent is torn down and fails."""
        log: list[str] = []
        parent = UnhealthyParent("parent", log, kids=(Leaf("a", log), Leaf("b", log)))
        runner = rt.spawn(parent)
        with pytest.raises(RunError, match="unhealthy"):
            rt.ready(runner)
        assert sorted(log[:2]) == ["a", "b"] and log[2:] == ["parent"]
        assert all(k.state == State.STOPPED for k in parent.runners)
        assert runner.state == State.FAILED

    def test_a_run_ending_during_its_ordered_stop_stops_the_rest_at_once(
        self, rt: Runtime
    ) -> None:
        """The stop waits on the last child; the parent's run returns: the
        other child is halted too, and the parent settles after both, not
        restarted, as it was stopped."""
        log: list[str] = []
        end = threading.Event()
        last = GatedLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last), end=end)
        runner = started(rt, parent)
        stop = stopping_in_background(rt, runner)
        assert last.tearing.wait(DUE)
        end.set()
        first = parent.runners[0]
        assert wait_until(lambda: first.state == State.STOPPED, DUE)
        last.release.set()
        stop.join(DUE)
        assert not stop.is_alive()
        assert log == ["first", "last", "parent"]
        assert runner.state == State.DONE
        assert rt.services == {}

    def test_a_child_ending_by_itself_during_the_ordered_stop_stops_nothing(
        self, rt: Runtime
    ) -> None:
        """While the stop waits on the last child, an earlier one ends by
        itself: the parent is not halted until the last has left."""
        log: list[str] = []
        first = EndsLeaf("first", log)
        last = GatedLeaf("last", log)
        parent = Parent("parent", log, kids=(first, last))
        runner = started(rt, parent)
        stop = stopping_in_background(rt, runner)
        assert last.tearing.wait(DUE)
        first.end.set()
        assert wait_until(lambda: parent.runners[0].state == State.DONE, DUE)
        assert runner.children == (parent.runners[1],)
        assert runner.state == State.RUNNING
        last.release.set()
        stop.join(DUE)
        assert not stop.is_alive()
        assert log == ["first", "last", "parent"]
        assert runner.state == State.STOPPED

    def test_a_second_stop_of_a_parent_waits_on_the_same_children(
        self, rt: Runtime
    ) -> None:
        """A stop while its children leave already: both stops are answered
        once the parent has stopped after them."""
        log: list[str] = []
        last = GatedLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        runner = started(rt, parent)
        stops = [stopping_in_background(rt, runner)]
        assert last.tearing.wait(DUE)
        stops.append(stopping_in_background(rt, runner))
        last.release.set()
        for stop in stops:
            stop.join(DUE)
            assert not stop.is_alive()
        assert log == ["last", "first", "parent"]
        assert runner.state == State.STOPPED

    def test_a_second_shorter_stop_forces_the_child_stopping_within_it(
        self, rt: Runtime
    ) -> None:
        """A stop of the parent under a long timeout waits on its isolated
        child, which ignores its stop: a second stop with a short timeout
        forces the child within that, as it would a childless service."""
        parent = IsolatesItsKids("parent", [], kids=(IgnoresItsStop(),))
        runner = started(rt, parent)
        kid = parent.runners[0]
        task = kid.task
        assert task is not None and task.process is not None
        stopping = threading.Event()
        kid.on_state_change(
            lambda _name, _old, new: new == State.STOPPING and stopping.set()
        )
        first = threading.Thread(target=rt.stop_service, args=(runner, 60.0))
        first.start()
        assert stopping.wait(DUE)

        rt.stop_service(runner, timeout=0.2)
        first.join(DUE)
        assert not first.is_alive()
        assert task.process.detail().exitcode == -signal.SIGTERM
        assert runner.state == State.STOPPED

    def test_a_child_stopped_alone_leaves_its_parent(self, rt: Runtime) -> None:
        parent = Parent("parent", [], kids=(Leaf("kid", []),))
        runner = started(rt, parent)
        rt.stop_service(parent.runners[0])
        assert runner.children == ()
        assert runner.state == State.RUNNING
