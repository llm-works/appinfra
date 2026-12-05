# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: services a run spawns, child tasks of the run's own task.

Each test runs with the services on the runtime itself, and on a Scheduler,
where a parent and its children share a worker. Services report what happens
to them on a process Chan, as lines."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, StoppedError
from appinfra.service import AsyncService, Service
from appinfra.service.errors import DependencyNotRunningError
from appinfra.service.state import State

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
            child.ready(DUE)
        self._log.send(f"{self._name} up")
        if self._returns:
            return "done"
        self.stopping.wait()
        return None

    def teardown(self) -> None:
        self._log.send(f"{self._name} torn")


class AsyncNode(AsyncService):
    """Node, on the loop: aspawn() and aready()."""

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
            await child.aready(DUE)
        await self._log.asend(f"{self._name} up")
        await asyncio.Event().wait()

    def teardown(self) -> None:
        self._log.send(f"{self._name} torn")


class Fails(Service):
    """Its run raises."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        raise RuntimeError("kid broke")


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
            child.ready(DUE)
            child.stop(DUE)
            self._log.send(f"kid {child.state.value}")
        elif self._act in ("wait", "stop waiting"):
            try:
                child.ready(0)
            except DependencyNotRunningError:
                self._log.send("kid waits")
            if self._act == "wait":
                child.ready(DUE)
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
                self._log.send(f"thread refused: {'not in a runtime' in str(e)}")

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
        await parked.aready(DUE)
        await parked.astop(DUE)  # returns once the kid has left
        await self._log.asend("parked stopped")
        await asyncio.Event().wait()


class SpawnsInSetup(Node):
    """Tries to spawn from its setup(); logs what that raised."""

    def setup(self) -> None:
        try:
            self.spawn(Node(self._lg, "never", self._log))
        except RuntimeError:
            self._log.send("setup refused")


class SpawnsInTeardown(Node):
    """Tries to spawn from its teardown(); logs what that raised."""

    def teardown(self) -> None:
        try:
            self.spawn(Node(self._lg, "never", self._log))
        except RuntimeError:
            self._log.send("teardown refused")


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

    def test_a_failing_child_leaves_its_parent_running(self, services, lg, log):
        """The parent sees the kid's error; it runs on."""
        parent = services.spawn(Watches(lg, "p", log, Fails(lg, "k"), "result"))
        assert lines(log, 1) == ["kid raised kid broke"]
        assert parent.state == State.RUNNING

    def test_a_child_stopped_alone_leaves_its_parent_running(self, services, lg, log):
        """The kid is STOPPED; the parent runs on."""
        parent = services.spawn(Watches(lg, "p", log, leaf(lg, "k", log), "stop"))
        assert lines(log, 3) == ["k up", "k torn", "kid stopped"]
        assert parent.state == State.RUNNING

    def test_setup_cannot_spawn(self, services, lg, log):
        """Service.spawn() in setup() raises RuntimeError."""
        services.spawn(SpawnsInSetup(lg, "p", log)).ready(DUE)
        assert lines(log, 2) == ["setup refused", "p up"]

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
        """It has no spawner: RuntimeError, saying the service is not in a runtime."""
        services.spawn(SpawnsFromAThread(lg, "p", log))
        assert lines(log, 1) == ["thread refused: True"]

    def test_the_blocking_spawn_is_refused_on_the_loop(self, services, lg, log):
        """RuntimeError, naming aspawn(), the call to await there."""
        services.spawn(SpawnsBlockingOnTheLoop(lg, "p", log, ()))
        assert lines(log, 1) == ["loop refused: True"]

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
        services.spawn(leaf(lg, "k", log)).ready(DUE)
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


def test_a_service_outside_a_runtime_cannot_spawn(lg: Logger) -> None:
    """Never spawned, it has no spawner: RuntimeError."""
    with pytest.raises(RuntimeError, match="not in a runtime"):
        leaf(lg, "p", Chan(None)).spawn(leaf(lg, "kid", Chan(None)))
