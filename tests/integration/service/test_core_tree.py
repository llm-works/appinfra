# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: services a run spawns, child tasks of the run's own task.

Each test runs with the services on the runtime itself, and on a Scheduler,
where a parent and its children share a worker. Services report what happens
to them on a process Chan, as lines."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import os
import signal
import sys
import threading
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    NotRunningError,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
)
from appinfra.service import AsyncService, Service, Services, WorkerHooks, running
from appinfra.service.errors import DependencyNotRunningError
from appinfra.service.manager import Manager
from appinfra.service.registry import Record
from appinfra.service.state import State
from tests.helpers.service.probes import AsyncProbe, Deaf, Probe, within_due
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take, a worker's start included
DUE = 30.0


class Node(Service):
    """Spawns *kids* from its run and waits until they are up; then returns
    "done" if *returns*, else parks until stopped. Logs "<name> up" and
    "<name> torn"."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        log: Chan[str],
        kids: tuple[Service, ...] = (),
        returns: bool = False,
        deps: tuple[str, ...] = (),
    ) -> None:
        self._lg, self._name, self._log = lg, name, log
        self._kids, self._returns, self._deps = kids, returns, deps

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return list(self._deps)

    def run(self) -> Any:
        children = [self.spawn(kid) for kid in self._kids]
        for child in children:
            child.healthy(DUE)
        self._log.send(f"{self._name} up")
        if self._returns:
            return "done"
        self.stopping.wait()
        return None

    def teardown(self) -> None:
        self._log.send(f"{self._name} torn")


class AsyncNode(AsyncService):
    """Node, on the loop: aspawn() and ahealthy()."""

    def __init__(
        self, lg: Logger, name: str, log: Chan[str], kids: tuple[Service, ...]
    ) -> None:
        self._lg, self._name, self._log, self._kids = lg, name, log, kids

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        for kid in self._kids:
            child = await self.aspawn(kid)
            await child.ahealthy(DUE)
        await self._log.asend(f"{self._name} up")
        await asyncio.Event().wait()

    async def teardown(self) -> None:
        await self._log.asend(f"{self._name} torn")


class Fails(Service):
    """Its run raises *error*."""

    def __init__(
        self, lg: Logger, name: str, error: Exception = RuntimeError("kid broke")
    ) -> None:
        self._lg, self._name, self._error = lg, name, error

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        raise self._error


class Watches(Service):
    """Spawns *kid*, then acts on it: waits for its result, or stops it; logs
    what came of it, then parks until stopped."""

    def __init__(self, lg: Logger, name: str, log: Chan[str], kid: Service, act: str):
        self._lg, self._name, self._log, self._kid, self._act = lg, name, log, kid, act

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        child = self.spawn(self._kid)
        if self._act == "stop":
            child.healthy(DUE)
            child.stop(DUE)
            self._log.send(f"kid {child.state.value}")
        elif self._act in ("wait", "stop waiting"):
            try:
                child.healthy(0)
            except DependencyNotRunningError:
                self._log.send("kid waits")
            if self._act == "wait":
                child.healthy(DUE)
            else:
                child.stop(DUE)
            self._log.send(f"kid {child.state.value}")
        else:
            try:
                child.result(DUE)
            except RuntimeError as e:
                self._log.send(f"kid raised {e}")
        self.stopping.wait()


class SpawnsLate(Node):
    """Tries to spawn once its run is told to stop; logs what that raised."""

    def run(self) -> None:
        self._log.send(f"{self._name} up")
        self.stopping.wait()
        try:
            self.spawn(leaf(self._lg, "never", self._log))
        except StoppedError:
            # In an empty context, off the stopped token, which ends a Chan wait
            contextvars.Context().run(self._log.send, "stopped run refused")


class SpawnsFromAThread(Node):
    """Tries to spawn from a plain thread its run starts; logs what that raised."""

    def run(self) -> None:
        def spawn() -> None:
            try:
                self.spawn(leaf(self._lg, "never", self._log))
            except RuntimeError as e:
                self._log.send(f"thread refused: {'not running here' in str(e)}")

        thread = threading.Thread(target=spawn)
        thread.start()
        thread.join(DUE)
        self.stopping.wait()


class SpawnsBlockingOnTheLoop(AsyncNode):
    """Calls the blocking spawn() on the loop; logs whether the error names
    aspawn(), the call to make there."""

    async def run(self) -> None:
        try:
            self.spawn(leaf(self._lg, "never", self._log))
        except RuntimeError as e:
            await self._log.asend(f"loop refused: {'aspawn' in str(e)}")
        await asyncio.Event().wait()


class AwaitsItsKids(AsyncService):
    """Awaits one kid's result, then stops another: aresult() and astop()."""

    def __init__(self, lg: Logger, log: Chan[str]) -> None:
        self._lg, self._log = lg, log

    @property
    def name(self) -> str:
        return "awaits"

    async def run(self) -> None:
        done = await self.aspawn(Node(self._lg, "done", self._log, returns=True))
        await self._log.asend(f"result {await done.aresult(DUE)}")
        parked = await self.aspawn(leaf(self._lg, "parked", self._log))
        await parked.ahealthy(DUE)
        await parked.astop(DUE)  # returns once the kid has left
        await self._log.asend("parked stopped")
        await asyncio.Event().wait()


class AwaitsWithTimeouts(AsyncService):
    """aresult() with no timeout and with one of 0, on a kid still running
    and on one that has left."""

    def __init__(self, lg: Logger, log: Chan[str]) -> None:
        self._lg, self._log = lg, log

    @property
    def name(self) -> str:
        return "awaits"

    async def run(self) -> None:
        parked = await self.aspawn(leaf(self._lg, "parked", self._log))
        try:
            await parked.aresult(0)
        except TimeoutError as e:
            await self._log.asend(f"parked: {e}")
        done = await self.aspawn(Node(self._lg, "done", self._log, returns=True))
        await self._log.asend(f"no timeout: {await done.aresult()}")
        await self._log.asend(f"at once: {await done.aresult(0)}")
        await asyncio.Event().wait()


class KeepsItsKidsHandle(Service):
    """Spawns *kid*, puts its handle in *kept*, waits for it to end, and returns."""

    def __init__(self, lg: Logger, kid: Service, kept: list[Any]) -> None:
        self._lg, self._kid, self._kept = lg, kid, kept

    @property
    def name(self) -> str:
        return "keeps"

    def run(self) -> str:
        child = self.spawn(self._kid)
        self._kept.append(child)
        child.result(DUE)
        return "parent done"


class SpawnsInSetup(Node):
    """Tries to spawn from its setup(); logs what that raised."""

    def setup(self) -> None:
        try:
            self.spawn(Node(self._lg, "never", self._log))
        except RuntimeError:
            self._log.send("setup refused")


class SpawnsThroughAnother(Node):
    """Its run calls spawn() on a service that is not running; logs whether
    that was refused."""

    def run(self) -> Any:
        other = Node(self._lg, "other", self._log)
        try:
            other.spawn(Node(self._lg, "never", self._log))
        except RuntimeError as e:
            self._log.send(f"refused: {e}")
        else:
            self._log.send("spawned through another")
        return super().run()


class SpawnsInTeardown(Node):
    """Tries to spawn from its teardown(); logs what that raised."""

    def teardown(self) -> None:
        try:
            self.spawn(Node(self._lg, "never", self._log))
        except RuntimeError:
            self._log.send("teardown refused")


class HeldLeaf(Service):
    """Parks until stopped; its teardown logs "kid tearing", then waits for
    *release*, then logs "kid torn"."""

    def __init__(self, lg: Logger, log: Chan[str], release: Chan[Any]) -> None:
        self._lg, self._log, self._release = lg, log, release

    @property
    def name(self) -> str:
        return "kid"

    def run(self) -> None:
        self.stopping.wait()

    def teardown(self) -> None:
        self._log.send("kid tearing")
        # In an empty context, off the stopped token, which ends a Chan wait
        contextvars.Context().run(self._release.recv, DUE)
        self._log.send("kid torn")


class ReturnsWithAKid(AsyncService):
    """Spawns *kid*, then returns "done" once *go* has a value: its end waits
    for the kid. Logs "parent up" and "parent torn"."""

    def __init__(self, lg: Logger, log: Chan[str], kid: Service, go: Chan[Any]) -> None:
        self._lg, self._log, self._kid, self._go = lg, log, kid, go

    @property
    def name(self) -> str:
        return "parent"

    async def run(self) -> str:
        child = await self.aspawn(self._kid)
        await child.ahealthy(DUE)
        await self._log.asend("parent up")
        await self._go.arecv(DUE)
        return "done"

    async def teardown(self) -> None:
        await self._log.asend("parent torn")


class LooksAtItsKid(AsyncNode):
    """Spawns its one kid, and logs the state it reads once the kid is up."""

    async def run(self) -> None:
        child = await self.aspawn(self._kids[0])
        await child.ahealthy(DUE)
        await self._log.asend(f"kid {(await child.astate()).value}")
        await asyncio.Event().wait()


class StopsBlockingOnTheLoop(AsyncNode):
    """Calls its one kid's blocking stop() on the loop; logs whether the kid
    was told to stop."""

    async def run(self) -> None:
        kid = self._kids[0]
        child = await self.aspawn(kid)
        await child.ahealthy(DUE)
        try:
            child.stop(DUE)
        except RuntimeError:
            await self._log.asend(f"refused, kid told: {kid.stopping.is_set()}")
        await asyncio.Event().wait()


class LosesItsKid(Service):
    """Spawns *kid*, gives up on it at once, then spawns it again; logs what
    that came to, then parks until stopped."""

    def __init__(self, lg: Logger, name: str, log: Chan[str], kid: Service) -> None:
        self._lg, self._name, self._log, self._kid = lg, name, log, kid

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        child = self.spawn(self._kid)
        child.healthy(DUE)
        with contextlib.suppress(TimeoutError):
            child.stop(0)
        try:
            self.spawn(self._kid)
        except ValueError as e:
            self._log.send(f"refused: {e}")
        else:
            self._log.send("spawned again")
        self.stopping.wait()


STILL_RUNS = "refused: service 'kid' still runs: its earlier run has not ended"


class RunsKidsThatFail(Service):
    """Spawns *count* kids one after another, each failing; logs "kids gone",
    then parks until stopped."""

    def __init__(self, lg: Logger, log: Chan[str], count: int) -> None:
        self._lg, self._log, self._count = lg, log, count

    @property
    def name(self) -> str:
        return "p"

    def run(self) -> None:
        for _ in range(self._count):
            child = self.spawn(Fails(self._lg, "kid"))
            with contextlib.suppress(RuntimeError):
                child.result(DUE)
        self._log.send("kids gone")
        self.stopping.wait()


class SaysItsPid(Node):
    """Logs the id of the process it runs in first."""

    def run(self) -> Any:
        self._log.send(str(os.getpid()))
        return super().run()


class Equal(Node):
    """Equal to every other of its kind, and so not hashable."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Equal)

    __hash__ = None  # type: ignore[assignment]


def lines(log: Chan[str], n: int) -> list[str]:
    """The next *n* lines on *log*."""
    return [log.recv(DUE) for _ in range(n)]


def leaf(lg: Logger, name: str, log: Chan[str]) -> Node:
    """A Node with no kids."""
    return Node(lg, name, log)


class TestTree:
    def test_stopping_a_parent_stops_its_children_first(self, services, lg, log):
        """Both kids are torn down before their parent."""
        kids = (leaf(lg, "k1", log), leaf(lg, "k2", log))
        parent = services.spawn(Node(lg, "p", log, kids))
        assert sorted(lines(log, 3)) == ["k1 up", "k2 up", "p up"]
        parent.stop(DUE)
        torn = lines(log, 3)
        assert sorted(torn[:2]) == ["k1 torn", "k2 torn"] and torn[2] == "p torn"
        assert parent.state == State.STOPPED

    def test_a_run_that_returns_stops_its_children_first(self, services, lg, log):
        """The kid is torn down before the parent; the parent is DONE."""
        parent = services.spawn(Node(lg, "p", log, (leaf(lg, "k", log),), returns=True))
        assert parent.result(DUE) == "done"
        seen = lines(log, 4)
        assert sorted(seen[:2]) == ["k up", "p up"]
        assert seen[2:] == ["k torn", "p torn"]
        assert parent.state == State.DONE

    def test_shutdown_stops_a_child_before_a_root_it_depends_on(
        self, services, lg, log
    ):
        """The provider started after the parent: last started, it would stop
        first, while the parent's child still uses it."""
        kid = Node(lg, "kid", log, deps=("provider",))
        services.spawn(Node(lg, "parent", log, kids=(kid,)))
        services.spawn(leaf(lg, "provider", log))
        assert sorted(lines(log, 3)) == ["kid up", "parent up", "provider up"]
        services.close()
        assert lines(log, 3) == ["kid torn", "parent torn", "provider torn"]

    def test_shutdown_stops_a_root_before_the_parent_of_a_child_it_depends_on(
        self, services, lg, log
    ):
        services.spawn(Node(lg, "p", log, kids=(leaf(lg, "k", log),)))
        services.spawn(Node(lg, "user", log, deps=("k",)))
        assert sorted(lines(log, 3)) == ["k up", "p up", "user up"]
        services.close()
        assert lines(log, 3) == ["user torn", "k torn", "p torn"]

    def test_shutdown_orders_a_parent_its_own_child_depends_on(self, services, lg, log):
        """The child's dependency on its parent does not hold the parent up."""
        services.spawn(leaf(lg, "db", log))
        kid = Node(lg, "k", log, deps=("p",))
        services.spawn(Node(lg, "p", log, kids=(kid,), deps=("db",)))
        assert sorted(lines(log, 3)) == ["db up", "k up", "p up"]
        within_due(services.close)
        assert lines(log, 3) == ["k torn", "p torn", "db torn"]

    def test_shutdown_stops_trees_that_depend_on_each_other(self, services, lg, log):
        """The provider needs the parent, whose child needs the provider: no
        order fits, and all of them stop."""
        kid = Node(lg, "k", log, deps=("provider",))
        services.spawn(Node(lg, "p", log, kids=(kid,)))
        services.spawn(Node(lg, "provider", log, deps=("p",)))
        assert sorted(lines(log, 3)) == ["k up", "p up", "provider up"]
        within_due(services.close)
        torn = lines(log, 3)
        assert sorted(torn) == ["k torn", "p torn", "provider torn"]
        assert torn.index("k torn") < torn.index("p torn")

    def test_grandchildren_stop_before_their_parent(self, services, lg, log):
        """Torn down from the leaf up, as close() stops the root."""
        kid = Node(lg, "k", log, (leaf(lg, "g", log),))
        services.spawn(Node(lg, "p", log, (kid,)))
        assert sorted(lines(log, 3)) == ["g up", "k up", "p up"]
        services.close()
        assert lines(log, 3) == ["g torn", "k torn", "p torn"]

    def test_an_async_parent_spawns_through_aspawn(self, services, lg, log):
        """aspawn() on the loop; its kid is torn down before it."""
        parent = services.spawn(AsyncNode(lg, "p", log, (leaf(lg, "k", log),)))
        assert sorted(lines(log, 2)) == ["k up", "p up"]
        parent.stop(DUE)
        assert lines(log, 2) == ["k torn", "p torn"]

    def test_a_service_that_defines_equality_runs_as_any_other(self, services, lg, log):
        """Not hashable: a service is told apart by what it is, at the top and
        as a child."""
        parent = services.spawn(Equal(lg, "p", log, (Equal(lg, "k", log),)))
        assert sorted(lines(log, 2)) == ["k up", "p up"]
        parent.stop(DUE)
        assert parent.state == State.STOPPED

    def test_a_failing_child_leaves_its_parent_running(self, services, lg, log):
        """The parent sees the kid's error; it runs on."""
        parent = services.spawn(Watches(lg, "p", log, Fails(lg, "k"), "result"))
        assert lines(log, 1) == ["kid raised kid broke"]
        assert parent.state == State.RUNNING

    def test_a_childs_own_not_running_error_is_the_one_raised(self, services, lg, log):
        """What the kid's run raised, not a report that the services closed."""
        kid = Fails(lg, "k", NotRunningError("mine"))
        services.spawn(Watches(lg, "p", log, kid, "result"))
        assert lines(log, 1) == ["kid raised mine"]

    def test_an_async_parent_awaits_results_with_and_without_a_timeout(
        self, services, lg, log
    ):
        services.spawn(AwaitsWithTimeouts(lg, log))
        seen = lines(log, 6)
        assert "parked: service 'parked' has not ended" in seen
        assert seen[-2:] == ["no timeout: done", "at once: done"]

    def test_a_child_stopped_alone_leaves_its_parent_running(self, services, lg, log):
        """The kid is STOPPED; the parent runs on."""
        parent = services.spawn(Watches(lg, "p", log, leaf(lg, "k", log), "stop"))
        assert lines(log, 3) == ["k up", "k torn", "kid stopped"]
        assert parent.state == State.RUNNING

    def test_setup_cannot_spawn(self, services, lg, log):
        """Service.spawn() in setup() raises RuntimeError."""
        services.spawn(SpawnsInSetup(lg, "p", log)).healthy(DUE)
        assert lines(log, 2) == ["setup refused", "p up"]

    def test_a_childs_setup_cannot_spawn(self, services, lg, log):
        """Its parent's run is not its own: RuntimeError, as at the top."""
        kid = SpawnsInSetup(lg, "k", log)
        services.spawn(Node(lg, "p", log, (kid,))).healthy(DUE)
        assert sorted(lines(log, 3)) == ["k up", "p up", "setup refused"]

    def test_a_run_spawns_through_its_own_service_only(self, services, lg, log):
        """spawn() on a service that is not the one running here is refused:
        the child would be the caller's, not that service's."""
        services.spawn(SpawnsThroughAnother(lg, "p", log)).healthy(DUE)
        refused = "refused: service 'other' is not running here"
        assert lines(log, 1)[0].startswith(refused)

    def test_teardown_cannot_spawn(self, services, lg, log):
        """Its run has ended: RuntimeError, and the service leaves DONE."""
        handle = services.spawn(SpawnsInTeardown(lg, "p", log, returns=True))
        assert handle.result(DUE) == "done"
        assert lines(log, 2) == ["p up", "teardown refused"]

    def test_a_run_told_to_stop_cannot_spawn(self, services, lg, log):
        """StoppedError, as from its other waits."""
        parent = services.spawn(SpawnsLate(lg, "p", log))
        assert lines(log, 1) == ["p up"]
        parent.stop(DUE)
        assert lines(log, 1) == ["stopped run refused"]

    def test_a_plain_thread_the_run_started_cannot_spawn(self, services, lg, log):
        """It has no spawner: RuntimeError, saying the service is not running there."""
        services.spawn(SpawnsFromAThread(lg, "p", log))
        assert lines(log, 1) == ["thread refused: True"]

    def test_the_blocking_spawn_is_refused_on_the_loop(self, services, lg, log):
        """RuntimeError, naming aspawn(), the call to await there."""
        services.spawn(SpawnsBlockingOnTheLoop(lg, "p", log, ()))
        assert lines(log, 1) == ["loop refused: True"]

    def test_a_stop_refused_on_the_loop_stops_nothing(self, services, lg, log):
        kid = Probe(lg, "k", park=True)
        services.spawn(StopsBlockingOnTheLoop(lg, "p", log, (kid,)))
        assert lines(log, 1) == ["refused, kid told: False"]

    def test_an_async_parent_awaits_a_kids_result_and_stops_another(
        self, services, lg, log
    ):
        services.spawn(AwaitsItsKids(lg, log))
        assert lines(log, 6) == [
            "done up",
            "done torn",  # torn down before it leaves, and its result is read
            "result done",
            "parked up",
            "parked torn",
            "parked stopped",
        ]

    def test_a_childs_name_must_be_free(self, services, lg, log):
        """A kid named as a live service is refused; its parent's run fails."""
        services.spawn(leaf(lg, "k", log)).healthy(DUE)
        parent = services.spawn(Node(lg, "p", log, (leaf(lg, "k", log),)))
        with pytest.raises(ValueError, match="'k' is running already"):
            parent.result(DUE)

    def test_a_child_waits_for_its_dependencies(self, services, lg, log):
        """Spawned before what it depends on runs, a kid starts once that does."""
        kid = Node(lg, "k", log, deps=("db",))
        services.spawn(Watches(lg, "p", log, kid, "wait"))
        assert lines(log, 1) == ["kid waits"]
        services.spawn(leaf(lg, "db", log))
        # "db" is RUNNING before its run logs: the kid may log first
        assert sorted(lines(log, 3)) == ["db up", "k up", "kid running"]

    def test_a_child_stopped_while_it_waits_never_starts(self, services, lg, log):
        """It leaves STOPPED with no setup and no teardown; its parent runs on."""
        kid = Node(lg, "k", log, deps=("db",))
        parent = services.spawn(Watches(lg, "p", log, kid, "stop waiting"))
        assert lines(log, 2) == ["kid waits", "kid stopped"]
        assert parent.state == State.RUNNING

    def test_an_async_child_waits_for_its_dependencies(self, services, lg, log):
        kid = AsyncProbe(lg, "k", park=True, deps=("db",), steps=log)
        services.spawn(Watches(lg, "p", log, kid, "wait"))
        assert lines(log, 1) == ["kid waits"]
        services.spawn(leaf(lg, "db", log))
        assert sorted(lines(log, 4)) == ["db up", "k run", "k setup", "kid running"]

    def test_an_async_child_stopped_while_it_waits_never_starts(
        self, services, lg, log
    ):
        kid = AsyncProbe(lg, "k", park=True, deps=("db",), steps=log)
        parent = services.spawn(Watches(lg, "p", log, kid, "stop waiting"))
        assert lines(log, 2) == ["kid waits", "kid stopped"]
        assert parent.state == State.RUNNING

    @pytest.mark.parametrize("probe", [Probe, AsyncProbe], ids=["thread", "async"])
    def test_close_ends_a_child_still_waiting(self, services, lg, log, probe):
        """It never starts, and its parent, waiting for it, leaves."""
        kid = probe(lg, "k", park=True, deps=("db",), steps=log)
        parent = services.spawn(Watches(lg, "p", log, kid, "wait"))
        assert lines(log, 1) == ["kid waits"]
        services.close()
        assert parent.state in (State.STOPPED, State.FAILED)
        with pytest.raises(TimeoutError):
            log.recv(timeout=0)  # no step of the kid's

    def test_a_stop_of_an_async_parent_waiting_on_its_kid_is_answered(
        self, services, lg, log
    ):
        """Its run returned by itself and its end waits for its kid: a stop
        landing then is answered once the kid has left, and the parent is
        torn down."""
        release: Chan[Any] = Chan(1)
        go: Chan[Any] = Chan(1)
        kid = HeldLeaf(lg, log, release)
        parent = services.spawn(ReturnsWithAKid(lg, log, kid, go))
        assert lines(log, 1) == ["parent up"]
        go.send(None)
        assert lines(log, 1) == ["kid tearing"]  # the parent's end waits for it
        stop = threading.Thread(target=parent.stop, args=(DUE,))
        stop.start()
        assert wait_until(lambda: parent.state == State.STOPPING, DUE)
        release.send(None)
        stop.join(DUE)
        assert not stop.is_alive()
        assert lines(log, 2) == ["kid torn", "parent torn"]
        assert parent.state == State.STOPPED

    def test_an_async_parent_reads_its_childs_state(self, services, lg, log):
        """astate(), where the state property would block the loop."""
        services.spawn(LooksAtItsKid(lg, "p", log, (leaf(lg, "k", log),)))
        assert sorted(lines(log, 2)) == ["k up", "kid running"]

    def test_a_running_parent_keeps_nothing_of_a_child_that_left(
        self, services, lg, log
    ):
        """A parent that spawns a child per job does not grow with them."""
        kid = Probe(lg, "kid", park=True)
        parent = services.spawn(Watches(lg, "p", log, kid, "stop"))
        assert lines(log, 1) == ["kid stopped"]
        assert parent.state == State.RUNNING
        gc.collect()
        records = (o for o in gc.get_objects() if isinstance(o, Record))
        assert [r.name for r in records if r.name == "kid"] == []

    def test_a_lost_child_does_not_hold_its_parent_up(self, services, lg, log):
        """The parent complies with its stop, its lost child still running."""
        release: Chan[Any] = Chan(2)
        parent = services.spawn(LosesItsKid(lg, "p", log, Deaf(lg, "kid", release)))
        try:
            assert lines(log, 1) == [STILL_RUNS]
            parent.stop(DUE / 3)  # well before the kid gives up by itself
            assert parent.state == State.STOPPED
        finally:
            release.send(None)

    def test_a_lost_child_is_not_spawned_again_while_it_runs(self, services, lg, log):
        """Two runs of one object would share its token and its state."""
        release: Chan[Any] = Chan(2)
        services.spawn(LosesItsKid(lg, "p", log, Deaf(lg, "kid", release)))
        try:
            assert lines(log, 1) == [STILL_RUNS]
        finally:
            release.send(None)
            release.send(None)


def test_a_lost_child_is_not_spawned_at_the_top_while_it_runs(lg, log):
    """On the runtime, where the manager would run the very object."""
    release: Chan[Any] = Chan(2)
    kid = Deaf(lg, "kid", release)
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        services.spawn(LosesItsKid(lg, "p", log, kid))
        try:
            assert lines(log, 1) == [STILL_RUNS]
            with pytest.raises(ValueError, match="'kid' still runs"):
                services.spawn(kid)
        finally:
            release.send(None)
            release.send(None)


def test_a_childs_handle_works_after_its_parent_left(lg, log):
    """On the runtime, where the handle can be kept: how the child left is the
    handle's to read, whatever the manager still holds of it."""
    kept: list[Any] = []
    kid = Node(lg, "kid", log, returns=True)

    def check(handle: Any) -> None:
        assert handle.result(DUE) == "done"
        assert handle.healthy(DUE) == State.RUNNING
        assert handle.state == asyncio.run(handle.astate()) == State.DONE
        handle.stop(DUE)
        asyncio.run(handle.astop(DUE))

    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        parent = services.spawn(KeepsItsKidsHandle(lg, kid, kept))
        assert parent.result(DUE) == "parent done"
        del parent
        gc.collect()  # the manager's records of both, held by nothing else
        check(kept[0])
    check(kept[0])  # and once the services have closed


def test_nothing_is_kept_of_children_that_have_ended(lg, log):
    """On the runtime, whose process the children's tasks are in: a run that
    spawns children for as long as it lives holds none that failed."""
    before = running.count()
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        services.spawn(RunsKidsThatFail(lg, log, 20))
        assert lines(log, 1) == ["kids gone"]
        assert running.count() == before


def test_a_worker_that_dies_takes_its_services_children_with_it(lg, log):
    """Nothing in the dead worker reports how they ended: they leave with
    their parent, and by the time it has, their names are free."""
    kid = Node(lg, "k", log, (SaysItsPid(lg, "g", log),))
    with Runtime(lg) as rt:
        on = Scheduler(rt, SchedulerPolicy(max_workers=1), hooks=WorkerHooks())
        with Services(lg, rt, on=on, stop_timeout=DUE) as services:
            parent = services.spawn(Node(lg, "p", log, (kid,)))
            pid, *up = sorted(lines(log, 4))
            assert up == ["g up", "k up", "p up"]
            os.kill(int(pid), signal.SIGKILL)
            with pytest.raises(ProcessExitError):
                parent.result(DUE)
            for name in ("g", "k", "p"):
                again = services.spawn(Node(lg, name, log, returns=True))
                assert again.result(DUE) == "done"


def test_a_stop_of_a_parent_is_a_stop_of_its_children(lg, log):
    """On the runtime, where the child's handle can be kept: the child, still
    in its teardown, is STOPPING as its parent is."""
    kept: list[Any] = []
    torn: Chan[str] = Chan(None)
    held: Chan[Any] = Chan(None)
    kid = Probe(lg, "kid", park=True, torn=torn, torn_waits=held)
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        parent = services.spawn(KeepsItsKidsHandle(lg, kid, kept))
        assert wait_until(lambda: bool(kept), DUE)
        assert kept[0].healthy(DUE) == State.RUNNING
        stop = threading.Thread(target=parent.stop, args=(DUE,))
        stop.start()
        assert torn.recv(DUE) == "kid"  # in its teardown, which waits
        assert (parent.state, kept[0].state) == (State.STOPPING, State.STOPPING)
        held.send(True)
        stop.join(DUE)
        assert (parent.state, kept[0].state) == (State.STOPPED, State.STOPPED)


@pytest.mark.parametrize("node", [Node, AsyncNode], ids=["thread", "async"])
def test_a_child_taken_in_as_its_parent_is_stopped_never_starts(
    lg, log, monkeypatch, node
):
    """The parent is stopped while its spawn() waits to be answered: the
    child, taken in all the same, is reported as never started by the run
    itself, and its name is free by the time the parent has ended."""
    admit = Manager.admit

    def stopping_first(manager, parent_key, service, reply):
        manager._registry.live(parent_key).task.cancel()
        admit(manager, parent_key, service, reply)

    monkeypatch.setattr(Manager, "admit", stopping_first)  # read as Services starts
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        parent = services.spawn(node(lg, "p", log, (leaf(lg, "k", log),)))
        with pytest.raises(StoppedError):
            parent.result(DUE)
        again = services.spawn(Node(lg, "k", log, returns=True))
        assert again.result(DUE) == "done"


class Deep(AsyncService):
    """The top of a tree *left* services deep below it, each the one child of
    the one above; the deepest says so on *log*."""

    def __init__(self, lg: Logger, left: int, log: Chan[str]) -> None:
        self._lg, self._left, self._log = lg, left, log

    @property
    def name(self) -> str:
        return f"deep-{self._left}"

    async def run(self) -> None:
        if self._left:
            await self.aspawn(Deep(self._lg, self._left - 1, self._log))
        else:
            await self._log.asend("bottom")
        await asyncio.Event().wait()


@pytest.mark.parametrize("given_up", [False, True], ids=["stopped", "given up"])
def test_a_tree_deeper_than_the_stack_ends_whole(lg, log, given_up):
    """On the runtime; more levels than Python's calls may nest."""
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
        top = services.spawn(Deep(lg, sys.getrecursionlimit() + 100, log))
        assert lines(log, 1) == ["bottom"]
        if given_up:
            with pytest.raises(TimeoutError):
                top.stop(0)
        else:
            top.stop(DUE)
        assert top.state == State.STOPPED
        # Every name is free: the deepest's too
        assert services.spawn(Probe(lg, "deep-0", value=42)).result(DUE) == 42


def test_a_service_outside_a_runtime_cannot_spawn(lg: Logger) -> None:
    """Never spawned, it has no spawner: RuntimeError."""
    with pytest.raises(RuntimeError, match="not running here"):
        leaf(lg, "p", Chan(None)).spawn(leaf(lg, "kid", Chan(None)))
