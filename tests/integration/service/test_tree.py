# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services spawning children: Service.spawn() and aspawn(), who may spawn,
and the lifetime of a child within its parent's run."""

from __future__ import annotations

import asyncio
import signal
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, StoppedError, this_task
from appinfra.service import (
    AsyncService,
    ChildFailedError,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    Service,
    State,
)
from appinfra.service.runtime.owner import MAX_DEPTH, StopService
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


class Dependent(Leaf):
    """A Leaf that depends on the services named in *deps*."""

    def __init__(self, name: str, log: list[str], deps: list[str]) -> None:
        super().__init__(name, log)
        self._deps = deps

    @property
    def depends_on(self) -> list[str]:
        return self._deps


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


class LeavesAHelper(Service):
    """Its first run starts a task (this_task().spawn()) and fails once *fail*
    is set; the task outlives it, and spawns a child once *go* is set."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.runs = 0
        self.fail = threading.Event()
        self.entered = threading.Event()
        self.second = threading.Event()
        self.go = threading.Event()
        self.tried = threading.Event()
        self.error: BaseException | None = None

    @property
    def name(self) -> str:
        return "leaves-a-helper"

    def run(self) -> None:
        self.runs += 1
        if self.runs == 1:
            this_task().spawn(self._helper, name="helper")
            assert self.fail.wait(DUE)
            raise RuntimeError("first run fails")
        self.second.set()
        self.stopping.wait()

    def _helper(self) -> None:
        # A task started once its token is stopped is not called: the test
        # ends the first run only once this one runs
        self.entered.set()
        assert self.go.wait(DUE)  # deaf to its token, as a leftover can be
        try:
            self.spawn(Leaf("late", []))
        except StoppedError as e:
            self.error = e
        self.tried.set()


class FailsWhenTold(Leaf):
    """Its run fails once *fail* is set."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.fail = threading.Event()

    def run(self) -> None:
        assert self.fail.wait(DUE)
        raise RuntimeError("told to fail")


class RestartsItsKids(Parent):
    """Spawns each of *kids* with a restart a minute after it fails, then
    blocks until stopped."""

    def run(self) -> None:
        policy = RestartPolicy(backoff=60.0)
        self.runners.extend(self.spawn(kid, policy) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


class Chain(Service):
    """Level *level* of a chain: its run spawns the next level, until that
    spawn is refused, which it notes in *refused* and signals on *done*."""

    def __init__(
        self,
        level: int,
        log: list[str],
        refused: dict[int, Exception],
        done: threading.Event,
    ) -> None:
        self._lg = MagicMock()
        self._level = level
        self._log = log
        self._refused = refused
        self._done = done

    @property
    def name(self) -> str:
        return f"level-{self._level}"

    def run(self) -> None:
        nxt = Chain(self._level + 1, self._log, self._refused, self._done)
        try:
            self.spawn(nxt)
        except RuntimeError as e:
            self._refused[self._level] = e
            self._done.set()
        self.stopping.wait()

    def teardown(self) -> None:
        self._log.append(self.name)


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


class HeldLeaf(GatedLeaf):
    """A GatedLeaf with no deadline of its own: it stays STOPPING until the
    test, in its finally, sets *release*."""

    def teardown(self) -> None:
        self.tearing.set()
        self.release.wait()
        self._log.append(self._name)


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


class FailsFirstRun(Leaf):
    """Its first run fails once *fail* is set; later runs block until
    stopped."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.fail = threading.Event()
        self.runs = 0

    def run(self) -> None:
        self.runs += 1
        if self.runs == 1:
            assert self.fail.wait(DUE)
            raise RuntimeError("first run fails")
        self.stopping.wait()


class FailsSetup(Leaf):
    """Its setup() raises."""

    def setup(self) -> None:
        raise RuntimeError("setup fails")


class SpawnsOnFirstRun(Parent):
    """Spawns each of *kids* with *policy* on its first run only, then blocks
    until stopped; counts its runs."""

    def __init__(
        self,
        name: str,
        kids: tuple[Service, ...],
        policy: RestartPolicy,
    ) -> None:
        super().__init__(name, [], kids=kids)
        self._policy = policy
        self.runs = 0

    def run(self) -> None:
        self.runs += 1
        if self.runs == 1:
            self.runners.extend(self.spawn(kid, self._policy) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


# A policy for a service that fails for good on its first failure
NO_RESTART = RestartPolicy(restart_on_failure=False)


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

    def test_work_left_by_an_ended_run_cannot_spawn_into_the_next(
        self, rt: Runtime
    ) -> None:
        """A task the first run left behind spawns once the restart runs: it
        is refused as from a run told to stop, not taken as the new run's."""
        svc = LeavesAHelper()
        runner = rt.spawn(svc, RestartPolicy(backoff=0.0))
        rt.ready(runner)
        assert svc.entered.wait(DUE)
        svc.fail.set()
        assert svc.second.wait(DUE)
        rt.ready(runner)
        svc.go.set()
        assert svc.tried.wait(DUE)
        assert isinstance(svc.error, StoppedError)
        assert "late" not in rt.services
        assert runner.children == ()

    def test_a_tree_grows_to_its_depth_limit_and_stops_from_there(
        self, rt: Runtime
    ) -> None:
        """Each level spawns the next: the one past MAX_DEPTH is refused at
        its spawn, and the full-depth tree stops cleanly, deepest first."""
        log: list[str] = []
        refused: dict[int, Exception] = {}
        done = threading.Event()
        root = rt.spawn(Chain(1, log, refused, done))
        assert done.wait(DUE)
        assert list(refused) == [MAX_DEPTH]
        assert "deeper than" in str(refused[MAX_DEPTH])
        assert len(rt.services) == MAX_DEPTH
        rt.stop_service(root)
        assert log == [f"level-{n}" for n in range(MAX_DEPTH, 0, -1)]
        assert rt.services == {}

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

    def test_children_are_in_start_order_and_stop_in_its_reverse(
        self, rt: Runtime
    ) -> None:
        """A child waiting for a dependency starts after a sibling spawned
        later: it is listed, and stopped, by when it started."""
        log: list[str] = []
        kids = (Dependent("waits", log, ["provider"]), Leaf("starts", log))
        parent = Parent("parent", log, kids=kids)
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        waits, starts = parent.runners
        rt.ready(starts)
        rt.ready(rt.spawn(Leaf("provider", log)), waits)
        assert runner.children == (starts, waits)
        rt.stop_service(runner)
        assert log == ["waits", "starts", "parent"]

    def test_the_runtime_stops_a_child_before_a_root_it_depends_on(self) -> None:
        """The child starts after the root it waits for, so it stops before
        it, though its parent started first."""
        log: list[str] = []
        parent = Parent("parent", log, kids=(Dependent("kid", log, ["provider"]),))
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(parent)
            rt.ready(runner)
            assert parent.spawned.wait(DUE)
            rt.ready(rt.spawn(Leaf("provider", log)), *parent.runners)
        assert log == ["kid", "provider", "parent"]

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
        # Unlinked after its DONE: once gone from the children, it is DONE
        assert wait_until(lambda: runner.children == (parent.runners[1],), DUE)
        assert parent.runners[0].state == State.DONE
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
        first = stopping_in_background(rt, runner)
        assert last.tearing.wait(DUE)
        # The second stop as stop_service() sends it: its first answer, the
        # stop's span, shows the owner took it while the child still leaves
        second: Chan[Any] = Chan(2)
        rt._inbox.send(StopService(runner, second, timeout=DUE))
        assert isinstance(second.recv(timeout=DUE), float)
        last.release.set()
        assert second.recv(timeout=DUE) is None
        first.join(DUE)
        assert not first.is_alive()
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

    def test_a_child_not_stopping_in_time_does_not_hold_the_others(
        self, rt: Runtime
    ) -> None:
        """A stop of the parent gives up on a child that does not leave within
        its timeout, as stop() gives up on a service: the earlier child and
        the parent are stopped regardless. The parent leaves only after it."""
        log: list[str] = []
        last = HeldLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        runner = started(rt, parent)
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            assert wait_until(lambda: log == ["first", "parent"], DUE)
            assert runner.state == State.STOPPING
            # The first child leaves the children once the runtime's task has
            # taken its teardown's end, after the teardown logged
            assert wait_until(lambda: runner.children == (parent.runners[1],), DUE)
        finally:
            last.release.set()
        assert wait_until(lambda: rt.services == {}, DUE)
        assert log == ["first", "parent", "last"]
        assert runner.state == State.STOPPED

    def test_the_runtime_stop_stops_the_parent_of_a_child_not_stopping_in_time(
        self,
    ) -> None:
        """stop() gives up on the child as on any service, then stops its
        parent: its teardown runs, though the child is still there."""
        log: list[str] = []
        last = HeldLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        with Runtime(MagicMock()) as rt:
            started(rt, parent)
            try:
                rt.stop(timeout=0.0)
                assert wait_until(lambda: log == ["first", "parent"], DUE)
            finally:
                last.release.set()

    def test_a_child_waiting_to_restart_leaves_with_its_parents_stop(
        self, rt: Runtime
    ) -> None:
        """The child failed and waits out its backoff when its parent is
        stopped: its restart is called off, it ends STOPPED and leaves, and
        the parent stops after it."""
        kid = FailsWhenTold("kid", [])
        parent = RestartsItsKids("parent", [], kids=(kid,))
        runner = started(rt, parent)
        child = parent.runners[0]
        failed = threading.Event()
        child.on_state_change(
            lambda _name, _old, new: new == State.FAILED and failed.set()
        )
        kid.fail.set()
        assert failed.wait(DUE)  # its backoff is armed in the same step
        rt.stop_service(runner)
        assert child.state == State.STOPPED
        assert runner.state == State.STOPPED
        assert rt.services == {}

    def test_a_child_stopped_alone_leaves_its_parent(self, rt: Runtime) -> None:
        parent = Parent("parent", [], kids=(Leaf("kid", []),))
        runner = started(rt, parent)
        rt.stop_service(parent.runners[0])
        assert runner.children == ()
        assert runner.state == State.RUNNING


def failed_states(runner: Runner) -> list[State]:
    """The FAILED states *runner* moves to from now on, recorded as they come."""
    seen: list[State] = []
    runner.on_state_change(
        lambda _name, _old, new: seen.append(new) if new == State.FAILED else None
    )
    return seen


class TestFailure:
    """A child that fails for good fails its parent's run, with
    ChildFailedError; the parent's own policy then decides."""

    def test_a_child_failing_for_good_fails_its_parent(self, rt: Runtime) -> None:
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,), NO_RESTART)
        runner = rt.spawn(parent, NO_RESTART)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        kid.fail.set()
        assert wait_until(lambda: runner.state == State.FAILED, DUE)
        error = runner.exception
        assert isinstance(error, ChildFailedError)
        assert error.child == "kid"
        assert isinstance(error.error, RuntimeError)
        assert "told to fail" in str(error)
        assert wait_until(lambda: rt.services == {}, DUE)

    def test_a_parent_its_policy_restarts_comes_back_without_children(
        self, rt: Runtime
    ) -> None:
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,), NO_RESTART)
        runner = rt.spawn(parent, RestartPolicy(backoff=0.0))
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        kid.fail.set()
        assert wait_until(lambda: parent.runs == 2, DUE)
        rt.ready(runner)
        assert runner.children == ()
        assert "kid" not in rt.services

    def test_a_child_its_own_policy_restarts_leaves_its_parent_running(
        self, rt: Runtime
    ) -> None:
        """Running first: a failed start is not restarted."""
        kid = FailsFirstRun("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,), RestartPolicy(backoff=0.0))
        runner = rt.spawn(parent, NO_RESTART)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        rt.ready(*parent.runners)
        kid.fail.set()
        assert wait_until(lambda: kid.runs == 2, DUE)
        rt.ready(*parent.runners)
        assert runner.state == State.RUNNING
        assert runner.exception is None

    def test_a_child_whose_start_fails_fails_its_parent(self, rt: Runtime) -> None:
        parent = SpawnsOnFirstRun("parent", (FailsSetup("kid", []),), NO_RESTART)
        runner = rt.spawn(parent, NO_RESTART)
        assert wait_until(lambda: runner.state == State.FAILED, DUE)
        error = runner.exception
        assert isinstance(error, ChildFailedError)
        assert error.child == "kid"

    def test_children_failing_together_fail_their_parent_once(
        self, rt: Runtime
    ) -> None:
        first, second = FailsWhenTold("first", []), FailsWhenTold("second", [])
        second.fail = first.fail  # one event releases both
        parent = SpawnsOnFirstRun("parent", (first, second), NO_RESTART)
        runner = rt.spawn(parent, NO_RESTART)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        seen = failed_states(runner)
        first.fail.set()
        assert wait_until(lambda: rt.services == {}, DUE)
        assert seen == [State.FAILED]
        error = runner.exception
        assert isinstance(error, ChildFailedError)
        assert error.child in ("first", "second")

    def test_a_parent_waiting_on_its_child_still_fails_with_child_failed(
        self, rt: Runtime
    ) -> None:
        """The parent's run waits on the child's result, which raises the
        child's error out of it: the run fails as the child failed it."""
        kid = FailsWhenTold("kid", [])

        class Waits(Service):
            _lg = MagicMock()

            @property
            def name(self) -> str:
                return "parent"

            def run(self) -> None:
                self.spawn(kid, NO_RESTART).result(timeout=DUE)

        runner = rt.spawn(Waits(), NO_RESTART)
        rt.ready(runner)
        kid.fail.set()
        assert wait_until(lambda: runner.state == State.FAILED, DUE)
        error = runner.exception
        assert isinstance(error, ChildFailedError), repr(error)
        assert error.child == "kid"

    def test_a_child_failing_as_its_parent_stops_leaves_it_stopped(
        self, rt: Runtime
    ) -> None:
        """The child ignores its stop and fails during it: the parent was
        being stopped, so its stop, not the child, decides how it ends."""
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,), NO_RESTART)
        runner = rt.spawn(parent, NO_RESTART)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        stopping = threading.Thread(target=rt.stop_service, args=(runner,))
        stopping.start()
        assert wait_until(lambda: runner.state == State.STOPPING, DUE)
        kid.fail.set()
        stopping.join(DUE)
        assert runner.state == State.STOPPED
        assert not isinstance(runner.exception, ChildFailedError)
