# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services spawning children: Service.spawn() and aspawn(), who may spawn,
and the lifetime of a child within its parent's run."""

from __future__ import annotations

import asyncio
import functools
import signal
import threading
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import StoppedError, TaskStopError, this_task
from appinfra.service import (
    AsyncService,
    Restarter,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    Service,
    SetupError,
    State,
)
from tests.helpers.service.runner import counts_waits, wait_until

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


class NotesItsKids(Parent):
    """A Parent that notes, as its teardown runs, the state of each child."""

    kids_at_teardown: list[State]

    def teardown(self) -> None:
        self.kids_at_teardown = [kid.state for kid in self.runners]
        super().teardown()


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


class LeavesARestarterHelper(LeavesAHelper):
    """LeavesAHelper whose leftover task spawns its child through a
    Restarter it makes then, once the next run is under way."""

    def _helper(self) -> None:
        self.entered.set()
        assert self.go.wait(DUE)  # deaf to its token, as a leftover can be
        try:
            Restarter(self, RestartPolicy()).spawn(Leaf("late", []))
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


class ReturnsWithAKid(AsyncService):
    """Spawns *kid*, then returns by itself once *go* is set: its end waits
    for the kid to leave. Notes its teardown in *log*."""

    def __init__(self, kid: Service, log: list[str]) -> None:
        self._lg = MagicMock()
        self._kid = kid
        self._log = log
        self.go = threading.Event()
        self.runners: list[Runner] = []

    @property
    def name(self) -> str:
        return "returns"

    async def run(self) -> None:
        self.runners.append(await self.aspawn(self._kid))
        assert await asyncio.to_thread(self.go.wait, DUE)

    def teardown(self) -> None:
        self._log.append("returns")


class HeldLeaf(GatedLeaf):
    """A GatedLeaf with no deadline of its own: it stays STOPPING until the
    test, in its finally, sets *release*."""

    def teardown(self) -> None:
        self.tearing.set()
        self.release.wait()
        self._log.append(self._name)


class Spins(Leaf):
    """Never ends by itself, in its run or its teardown: only a hard stop
    ends it."""

    def __init__(self, name: str, log: list[str], in_teardown: bool) -> None:
        super().__init__(name, log)
        self._in_teardown = in_teardown
        self.tearing = threading.Event()

    def run(self) -> None:
        while not self._in_teardown:
            pass
        self.stopping.wait()

    def teardown(self) -> None:
        self.tearing.set()
        while self._in_teardown:
            pass


class ReturnsThenSpins(Leaf):
    """Its run returns by itself; its teardown ends only on a hard stop."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.tearing = threading.Event()

    def run(self) -> int:  # type: ignore[override]
        return 42

    def teardown(self) -> None:
        self.tearing.set()
        while True:
            pass


class FailsThenSpins(ReturnsThenSpins):
    """Its run fails; its teardown ends only on a hard stop."""

    def run(self) -> int:  # type: ignore[override]
        raise ValueError("the run's")


class SpinsInSetup(Leaf):
    """Never leaves its setup by itself: only a hard stop ends it."""

    def __init__(self, name: str, log: list[str]) -> None:
        super().__init__(name, log)
        self.setting_up = threading.Event()

    def setup(self) -> None:
        self.setting_up.set()
        while True:
            pass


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


class Stopping(threading.Thread):
    """stop_service(*runner*) on a thread of its own; result() answers how
    it ended."""

    def __init__(self, rt: Runtime, runner: Runner, timeout: float) -> None:
        super().__init__(daemon=True)
        self._call = functools.partial(rt.stop_service, runner, timeout)
        self._error: BaseException | None = None

    def run(self) -> None:
        try:
            self._call()
        except BaseException as e:
            self._error = e

    def result(self) -> None:
        """Join it: raises what the stop raised, or if it has not returned
        within DUE."""
        self.join(DUE)
        assert not self.is_alive(), "the stop has not returned"
        if self._error is not None:
            raise self._error


def stopping_in_background(
    rt: Runtime, runner: Runner, timeout: float = DUE
) -> Stopping:
    """stop_service(*runner*, *timeout*) on a thread of its own, started."""
    stopping = Stopping(rt, runner, timeout)
    stopping.start()
    return stopping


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
    """Spawns each of *kids* on its first run only, then blocks until
    stopped; counts its runs."""

    def __init__(self, name: str, kids: tuple[Service, ...]) -> None:
        super().__init__(name, [], kids=kids)
        self.runs = 0

    def run(self) -> None:
        self.runs += 1
        if self.runs == 1:
            self.runners.extend(self.spawn(kid) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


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
        runner = rt.spawn(SpawnsIsolated(), isolate=True)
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
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        rt.ready(restarter.spawn(svc))
        assert svc.entered.wait(DUE)
        svc.fail.set()
        assert svc.second.wait(DUE)
        restart = restarter.runner
        assert restart is not None
        rt.ready(restart)
        svc.go.set()
        assert svc.tried.wait(DUE)
        assert isinstance(svc.error, StoppedError)
        assert "late" not in rt.services
        assert restart.children == ()

    def test_work_left_by_an_ended_run_cannot_restart_into_the_next(
        self, rt: Runtime
    ) -> None:
        """As above, through a Restarter the leftover task makes once the
        next run is under way: refused as Service.spawn() refuses it."""
        svc = LeavesARestarterHelper()
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        rt.ready(restarter.spawn(svc))
        assert svc.entered.wait(DUE)
        svc.fail.set()
        assert svc.second.wait(DUE)
        restart = restarter.runner
        assert restart is not None
        rt.ready(restart)
        svc.go.set()
        assert svc.tried.wait(DUE)
        assert isinstance(svc.error, StoppedError)
        assert "late" not in rt.services
        assert restart.children == ()

    def test_a_service_told_to_stop_cannot_spawn(self, rt: Runtime) -> None:
        svc = SpawnsOnceStopped([])
        runner = rt.spawn(svc)
        rt.ready(runner)
        rt.stop_service(runner)
        assert isinstance(svc.error, StoppedError)
        assert "late" not in rt.services


class TestLifetime:
    def test_stopping_a_parent_stops_its_children_first(self, rt: Runtime) -> None:
        """Its children are stopped together, and it is torn down after them."""
        log: list[str] = []
        kids = (Leaf("a", log), Leaf("b", log), Leaf("c", log))
        parent = Parent("parent", log, kids=kids)
        runner = started(rt, parent)
        rt.stop_service(runner)
        assert sorted(log[:3]) == ["a", "b", "c"] and log[3:] == ["parent"]
        assert all(k.state == State.STOPPED for k in parent.runners)
        assert runner.state == State.STOPPED
        assert rt.services == {}

    def test_stopping_the_runtime_stops_each_tree_children_first(self) -> None:
        """The later tree first, each parent after its children. Siblings
        set up on threads of their own, so their order is not defined."""
        log: list[str] = []
        first = Parent("first", log, kids=(Leaf("a", log), Leaf("b", log)))
        second = Parent("second", log, kids=(Leaf("c", log),))
        with Runtime(MagicMock()) as rt:
            started(rt, first)
            started(rt, second)
        assert log[:2] == ["c", "second"]
        assert sorted(log[2:4]) == ["a", "b"]
        assert log[4:] == ["first"]

    def test_children_are_listed_in_spawn_order_and_stop_before_it(
        self, rt: Runtime
    ) -> None:
        """A child waiting for a dependency starts after a sibling spawned
        later: both are listed as spawned, and both stop before the parent."""
        log: list[str] = []
        kids = (Dependent("waits", log, ["provider"]), Leaf("starts", log))
        parent = Parent("parent", log, kids=kids)
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        waits, starts = parent.runners
        rt.ready(starts)
        rt.ready(rt.spawn(Leaf("provider", log)), waits)
        assert runner.children == (waits, starts)
        rt.stop_service(runner)
        assert sorted(log[:2]) == ["starts", "waits"] and log[2:] == ["parent"]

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
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        rt.ready(restarter.spawn(svc))
        assert wait_until(lambda: len(svc.runners) == 1, DUE)
        first = svc.runners[0]
        svc.release.set()
        assert wait_until(lambda: len(svc.runners) == 2, DUE)
        restart = restarter.runner
        assert restart is not None
        rt.ready(restart, svc.runners[1])
        assert first.state == State.STOPPED
        assert restart.children == (svc.runners[1],)

    def test_grandchildren_stop_before_their_parent(self, rt: Runtime) -> None:
        log: list[str] = []
        middle = Parent("middle", log, kids=(Leaf("grandchild", log),))
        top = Parent("top", log, kids=(middle, Leaf("last", log)))
        runner = started(rt, top)
        assert middle.spawned.wait(DUE)
        rt.ready(*middle.runners)
        rt.stop_service(runner)
        assert log.index("grandchild") < log.index("middle") < log.index("top")
        assert log.index("last") < log.index("top")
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
        assert [k.state for k in parent.runners] == [State.STOPPED] * 2
        assert runner.state == State.FAILED

    def test_a_stop_of_an_async_parent_waiting_on_its_kids_is_answered(
        self, rt: Runtime
    ) -> None:
        """Its run returned by itself and its end waits for its kid to leave:
        a stop landing then is answered once the kid has left, and the
        parent is torn down and leaves as its end says."""
        log: list[str] = []
        kid = GatedLeaf("kid", log)
        parent = ReturnsWithAKid(kid, log)
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert wait_until(lambda: len(parent.runners) == 1, DUE)
        rt.ready(*parent.runners)
        parent.go.set()
        assert kid.tearing.wait(DUE)
        # Private: the parent's await on the loop for the kid's leaving, the
        # only one awaited on the runtime's condition here
        assert wait_until(lambda: len(rt._cond._awaited) == 1, DUE)

        stop = stopping_in_background(rt, runner)
        assert wait_until(lambda: runner.state == State.STOPPING, DUE)
        kid.release.set()

        stop.result()
        assert log == ["kid", "returns"]
        assert runner.state == State.STOPPED  # the stop came before it left
        assert "returns" not in rt.services

    def test_a_second_stop_of_a_parent_waits_on_the_same_children(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stop while its children leave already: both stops are answered
        once the parent has stopped after them."""
        log: list[str] = []
        last = GatedLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        runner = started(rt, parent)
        waits = counts_waits(monkeypatch, runner, runner._left)
        first = stopping_in_background(rt, runner)
        assert last.tearing.wait(DUE)
        second = stopping_in_background(rt, runner)
        # Both stops wait on the parent's leaving, which last still holds up
        assert wait_until(lambda: len(waits) == 2, DUE)
        last.release.set()
        first.result()
        second.result()
        assert sorted(log[:2]) == ["first", "last"] and log[2:] == ["parent"]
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
        first = stopping_in_background(rt, runner, 60.0)
        assert stopping.wait(DUE)

        rt.stop_service(runner, timeout=0.2)
        first.result()
        assert task.process.detail().exitcode == -signal.SIGKILL
        assert runner.state == State.STOPPED

    def test_a_child_not_stopping_in_time_holds_only_its_parent(
        self, rt: Runtime
    ) -> None:
        """A stop of the parent reaches every child at once: one that does not
        leave holds no other child, but keeps the parent STOPPING, its
        teardown after the last child's."""
        log: list[str] = []
        last = HeldLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        runner = started(rt, parent)
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            assert wait_until(lambda: log == ["first"], DUE)
            assert runner.state == State.STOPPING
            assert wait_until(lambda: runner.children == (parent.runners[1],), DUE)
        finally:
            last.release.set()
        assert wait_until(lambda: rt.services == {}, DUE)
        assert log == ["first", "last", "parent"]
        assert runner.state == State.STOPPED

    def test_the_runtime_stop_gives_up_on_a_child_not_stopping_in_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stop() gives up on the child as on any service, and so on its
        parent, which waits for it, and raises for both: they leave once it
        does."""
        monkeypatch.setattr("appinfra.runtime.core.base.KILL_SETTLE", 0.05)
        log: list[str] = []
        last = HeldLeaf("last", log)
        parent = Parent("parent", log, kids=(Leaf("first", log), last))
        with Runtime(MagicMock()) as rt:
            runner = started(rt, parent)
            try:
                with pytest.raises(TaskStopError, match="parent.*last"):
                    rt.stop(timeout=0.0)  # asks every stop, waits for none
                assert wait_until(lambda: "first" in log, DUE)  # not held by last
                assert "parent" not in log  # held by last
            finally:
                last.release.set()
            assert wait_until(lambda: runner.state == State.STOPPED, DUE)
            # last's own teardown may be cut short: its hard stop lands as its
            # wait returns, on the interpreters that raise it there
            assert log[0] == "first" and log[-1] == "parent"

    def test_a_hard_stopped_parent_tears_down_after_its_children_left(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its hard stop, raised as one child leaves, does not bring its
        teardown ahead of the other's leaving."""
        monkeypatch.setattr("appinfra.runtime.core.base.KILL_SETTLE", 0.05)
        one, other = HeldLeaf("one", []), HeldLeaf("other", [])
        parent = NotesItsKids("parent", [], kids=(one, other))
        with Runtime(MagicMock()) as rt:
            runner = started(rt, parent)
            try:
                with pytest.raises(TaskStopError):
                    rt.stop(timeout=0.0)
                one.release.set()
                left = parent.runners[0]
                assert wait_until(lambda: left.state == State.STOPPED, DUE)
            finally:
                one.release.set()
                other.release.set()
            assert wait_until(lambda: runner.state == State.STOPPED, DUE)
        assert parent.kids_at_teardown == [State.STOPPED, State.STOPPED]

    def test_a_block_left_by_an_error_raises_that_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A service not stopping in time is logged, not raised for, when the
        block is left by an error of its own."""
        monkeypatch.setattr("appinfra.runtime.core.base.KILL_SETTLE", 0.05)
        monkeypatch.setattr(Runtime.stop, "__defaults__", (0.0,))
        last = HeldLeaf("last", [])
        try:
            with (
                pytest.raises(ValueError, match="the body's"),
                Runtime(MagicMock()) as rt,
            ):
                rt.ready(rt.spawn(last))
                raise ValueError("the body's")
        finally:
            last.release.set()

    def test_a_service_hard_stopped_in_its_run_ends_stopped(self) -> None:
        """The runtime's stop hard-stops a run that ignores it: a stop, not a
        failure."""
        leaf = Spins("leaf", [], in_teardown=False)
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            rt.ready(runner)
            rt.stop(timeout=0.0)
        assert runner.state == State.STOPPED
        assert runner.exception is None

    def test_a_service_whose_task_is_killed_ends_stopped(self) -> None:
        """Killed by its task, no stop asked: stopped, as by a stop."""
        leaf = Spins("leaf", [], in_teardown=False)
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            rt.ready(runner)
            task = runner.task
            assert task is not None
            task.kill()
            with pytest.raises(StoppedError):
                runner.result(DUE)
        assert runner.state == State.STOPPED

    def test_a_service_killed_in_its_teardown_ends_stopped(self) -> None:
        """Its run returned by itself: the hard stop is still what it ends as."""
        leaf = ReturnsThenSpins("leaf", [])
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            assert leaf.tearing.wait(DUE)
            task = runner.task
            assert task is not None
            task.kill()
            with pytest.raises(StoppedError):
                runner.result(DUE)
        assert runner.state == State.STOPPED

    def test_a_parent_killed_awaiting_its_children_ends_stopped(self) -> None:
        """Its run returned by itself: the hard stop is still what it ends as."""
        end = threading.Event()
        kid = HeldLeaf("kid", [])
        parent = Parent("parent", [], kids=(kid,), end=end)
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(parent)
            try:
                assert parent.spawned.wait(DUE)
                end.set()
                assert kid.tearing.wait(DUE)  # the parent waits for it by now
                task = runner.task
                assert task is not None
                task.kill()
            finally:
                kid.release.set()
            with pytest.raises(StoppedError):
                runner.result(DUE)
        assert runner.state == State.STOPPED

    def test_a_failed_service_killed_in_its_teardown_stays_failed(self) -> None:
        """The run's error is what result() raises, not the hard stop."""
        leaf = FailsThenSpins("leaf", [])
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            assert leaf.tearing.wait(DUE)
            task = runner.task
            assert task is not None
            task.kill()
            with pytest.raises(ValueError, match="the run's"):
                runner.result(DUE)
        assert runner.state == State.FAILED

    def test_a_service_hard_stopped_in_its_setup_leaves(self) -> None:
        leaf = SpinsInSetup("leaf", [])
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            assert leaf.setting_up.wait(DUE)
            rt.stop(timeout=0.0)
        assert runner.state == State.STOPPED

    def test_a_service_hard_stopped_in_its_teardown_leaves(self) -> None:
        leaf = Spins("leaf", [], in_teardown=True)
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(leaf)
            rt.ready(runner)
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            assert leaf.tearing.wait(DUE)
            rt.stop(timeout=0.0)
        assert runner.state == State.STOPPED

    def test_a_child_stopped_alone_leaves_its_parent(self, rt: Runtime) -> None:
        parent = Parent("parent", [], kids=(Leaf("kid", []),))
        runner = started(rt, parent)
        rt.stop_service(parent.runners[0])
        assert runner.children == ()
        assert runner.state == State.RUNNING


class TestFailure:
    """A child's failure is its own, as any service's: it leaves FAILED, and
    its parent runs on unless its run acts on it."""

    def test_a_failing_child_leaves_its_parent_running(self, rt: Runtime) -> None:
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,))
        runner = started(rt, parent)
        child = parent.runners[0]
        kid.fail.set()
        with pytest.raises(RuntimeError, match="told to fail"):
            child.result(timeout=DUE)
        assert child.state == State.FAILED
        assert runner.state == State.RUNNING
        assert runner.exception is None
        assert runner.children == ()

    def test_a_child_whose_start_fails_leaves_its_parent_running(
        self, rt: Runtime
    ) -> None:
        parent = SpawnsOnFirstRun("parent", (FailsSetup("kid", []),))
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        with pytest.raises(SetupError):
            parent.runners[0].result(timeout=DUE)
        assert runner.state == State.RUNNING

    def test_a_failed_run_is_logged(self, rt: Runtime) -> None:
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,))
        started(rt, parent)
        child = parent.runners[0]
        kid.fail.set()
        assert wait_until(lambda: child.state == State.FAILED, DUE)
        logged = [
            c.kwargs["extra"]
            for c in kid.lg.warning.call_args_list
            if c.args == ("service failed",)
        ]
        assert logged == [{"service": "kid", "exception": child.exception}]

    def test_a_parent_waiting_on_its_child_fails_with_the_childs_error(
        self, rt: Runtime
    ) -> None:
        """The parent's run waits on the child's result, which raises the
        child's error out of it: the run fails with it, as it chose to."""
        kid = FailsWhenTold("kid", [])

        class Waits(Service):
            _lg = MagicMock()

            @property
            def name(self) -> str:
                return "parent"

            def run(self) -> None:
                self.spawn(kid).result(timeout=DUE)

        runner = rt.spawn(Waits())
        rt.ready(runner)
        kid.fail.set()
        assert wait_until(lambda: runner.state == State.FAILED, DUE)
        error = runner.exception
        assert isinstance(error, RuntimeError), repr(error)
        assert "told to fail" in str(error)

    def test_a_child_failing_as_its_parent_stops_leaves_it_stopped(
        self, rt: Runtime
    ) -> None:
        """The child ignores its stop and fails during it: the parent ends as
        its stop says."""
        kid = FailsWhenTold("kid", [])
        parent = SpawnsOnFirstRun("parent", (kid,))
        runner = rt.spawn(parent)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        rt.ready(*parent.runners)  # the child runs: it is the one ignoring the stop
        stopping = stopping_in_background(rt, runner, 5.0)
        assert wait_until(lambda: runner.state == State.STOPPING, DUE)
        kid.fail.set()
        stopping.result()
        assert runner.state == State.STOPPED
        assert runner.exception is None


class RestartsItsKid(Parent):
    """Spawns *kid* through a Restarter of its run, then blocks until
    stopped."""

    def __init__(self, kid: Service, policy: RestartPolicy) -> None:
        super().__init__("parent", [])
        self._kid = kid
        self._policy = policy
        self.restarter: Restarter | None = None

    def run(self) -> None:
        self.restarter = Restarter(self, self._policy)
        self.runners.append(self.restarter.spawn(self._kid))
        self.spawned.set()
        self.stopping.wait()


class TestChildRestart:
    """A Restarter made in a run restarts a child of that run, under it."""

    def test_a_failed_child_comes_back_under_its_parent(self, rt: Runtime) -> None:
        kid = FailsFirstRun("kid", [])
        parent = RestartsItsKid(kid, RestartPolicy(backoff=0.0))
        runner = started(rt, parent)
        restarter = parent.restarter
        assert restarter is not None
        first = parent.runners[0]
        kid.fail.set()
        assert wait_until(lambda: restarter.runner is not first, DUE)
        restart = restarter.runner
        assert restart is not None
        rt.ready(restart)
        assert restart.parent is runner
        assert runner.children == (restart,)
        assert runner.state == State.RUNNING
        assert wait_until(lambda: kid.runs == 2, DUE)  # RUNNING comes before run()

    def test_stopping_the_parent_calls_off_its_childs_restart(
        self, rt: Runtime
    ) -> None:
        """The restart waits out a long backoff: the parent's stop ends the
        wait, and no restart is made."""
        kid = FailsFirstRun("kid", [])
        parent = RestartsItsKid(kid, RestartPolicy(backoff=60.0))
        runner = started(rt, parent)
        restarter = parent.restarter
        assert restarter is not None
        first = parent.runners[0]
        kid.fail.set()
        # Private: the child's restart decided, its backoff under way
        assert wait_until(lambda: restarter._attempts == 1, DUE)
        rt.stop_service(runner)
        with pytest.raises(StoppedError):
            restarter.wait(DUE)
        assert kid.runs == 1
        assert rt.services == {}
