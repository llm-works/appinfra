# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Waits made on an event loop hold no thread of its shared executor.

An async service's lifecycle runs setup() and teardown() on the loop's default
executor, at most min(32, cpus + 4) threads. A wait with no bound held there (for a
dependency, for children, for a result) can take every thread while what it waits
for needs one: more waiters than threads, and nothing moves. These run more waiters
than any executor has threads."""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.service import AsyncService, Runner, Runtime, Service, State
from tests.helpers.service.runner import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

# Threads the loop's default executor has at most here
POOL = min(32, (os.cpu_count() or 1) + 4)

# More waiters than any default executor has threads
WAITERS = 40


class Parked(AsyncService):
    """Parks on the loop until stopped."""

    def __init__(self, name: str, depends: tuple[str, ...] = ()) -> None:
        self._lg = MagicMock()
        self._name = name
        self._depends = list(depends)

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    async def run(self) -> None:
        await asyncio.Event().wait()


class Gate:
    """Opened from a thread, awaited on the runtime's loop by many: holds no
    thread while closed."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None

    async def wait(self) -> None:
        if self._event is None:
            self._loop, self._event = asyncio.get_running_loop(), asyncio.Event()
        await self._event.wait()

    def open(self) -> None:
        assert self._loop is not None and self._event is not None
        self._loop.call_soon_threadsafe(self._event.set)


class SpawnsThenReturns(AsyncService):
    """Spawns a parked child, then returns 1 once *gate* opens: its end waits
    for the child."""

    def __init__(self, name: str, gate: Gate) -> None:
        self._lg = MagicMock()
        self._name = name
        self._gate = gate

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> int:
        await self.aspawn(Parked(f"{self._name}-child"))
        await self._gate.wait()
        return 1


class Fatal(BaseException):
    """Derived from BaseException alone, as Exception handlers miss it."""


class RaisesFatal(AsyncService):
    """Its run raises Fatal; notes its teardown."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.torn_down = threading.Event()

    @property
    def name(self) -> str:
        return "raises-fatal"

    async def run(self) -> None:
        raise Fatal("not an Exception")

    def teardown(self) -> None:
        self.torn_down.set()


class GatedSetup(Service):
    """Its setup() holds until *gate* is set; notes that it ran in *set_up*."""

    def __init__(
        self,
        name: str,
        depends: tuple[str, ...] = (),
        gate: threading.Event | None = None,
    ) -> None:
        self._lg = MagicMock()
        self._name = name
        self._depends = list(depends)
        self._gate = gate
        self.set_up = threading.Event()

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    def setup(self) -> None:
        self.set_up.set()
        if self._gate is not None:
            assert self._gate.wait(DUE)

    def run(self) -> None:
        self.stopping.wait()


class TestLoopWaits:
    def test_more_dependency_waiters_than_threads_let_the_dependency_start(
        self, rt: Runtime
    ) -> None:
        waiters = [rt.spawn(Parked(f"w{i}", ("base",))) for i in range(WAITERS)]
        # As many as the executor has threads wait, whatever holds them
        assert wait_until(
            lambda: sum(w._waiting_on == "base" for w in waiters) >= POOL, DUE
        )
        base = rt.spawn(Parked("base"))
        rt.ready(base, timeout=DUE)
        rt.ready(*waiters, timeout=DUE)

    def test_more_parents_ending_than_threads_let_their_children_leave(
        self, rt: Runtime
    ) -> None:
        """Each parent's end waits for its child to leave, and an async child's
        end needs a thread of the executor too: every parent ends at once."""
        gate = Gate()
        parents = [rt.spawn(SpawnsThenReturns(f"p{i}", gate)) for i in range(WAITERS)]
        assert wait_until(lambda: len(rt.services) == 2 * WAITERS, DUE)
        rt.ready(*rt.services.values(), timeout=DUE)
        gate.open()
        assert wait_until(lambda: not any(p.is_alive() for p in parents), DUE)
        assert [p.result(timeout=0) for p in parents] == [1] * WAITERS

    def test_cancelled_aresult_waits_hold_no_thread(self, rt: Runtime) -> None:
        """The waits are cancelled before the service ends: none holds a thread
        of the caller's executor, which then runs other work."""
        runner = rt.spawn(Parked("busy"))
        rt.ready(runner, timeout=DUE)
        outcome: list[Any] = []

        async def wait_then_cancel() -> str:
            waits = [asyncio.create_task(runner.aresult()) for _ in range(WAITERS)]
            await asyncio.sleep(0)  # each wait begins
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
            return await asyncio.wait_for(asyncio.to_thread(lambda: "free"), DUE)

        def call() -> None:
            try:
                outcome.append(asyncio.run(wait_then_cancel()))
            except BaseException as e:
                outcome.append(e)

        caller = threading.Thread(target=call)
        caller.start()
        try:
            caller.join(DUE * 2)
            assert outcome == ["free"], outcome
        finally:
            rt.stop_service(runner, timeout=DUE)  # frees any wait still held
            caller.join(DUE)

    def test_an_async_run_raising_a_base_exception_ends_torn_down(
        self, rt: Runtime
    ) -> None:
        """As a plain service's: it fails with it, and is torn down."""
        svc = RaisesFatal()
        runner = rt.spawn(svc)
        with pytest.raises(Fatal):
            runner.result(timeout=DUE)
        assert svc.torn_down.is_set()
        assert runner.state == State.FAILED

    def test_the_dependency_verdict_is_read_once(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its dependency runs when the wait ends, and moves on right after:
        the wait's verdict stands, as the blocking wait's does. Private: the
        move is made inside the verdict's own check, at the window's start."""
        db = rt.spawn(Parked("db"))
        rt.ready(db, timeout=DUE)
        verdict = rt._deps_ready
        moved: list[bool] = []

        def then_db_moves(runner: Runner) -> bool | None:
            ready = verdict(runner)
            if ready and runner.name == "waiter" and not moved:
                moved.append(db._move_if((State.RUNNING,), State.STOPPING))
            return ready

        monkeypatch.setattr(rt, "_deps_ready", then_db_moves)
        waiter = rt.spawn(Parked("waiter", ("db",)))
        rt.ready(waiter, timeout=DUE)
        assert moved == [True]
        # STOPPING by hand, db's run was never cancelled: cancel it here
        assert db.task is not None
        db.task.cancel()
        assert wait_until(lambda: not db.is_alive(), DUE)

    def test_a_waiter_never_sets_up_once_the_runtime_stops(self) -> None:
        """Its dependency comes up after stop() has begun: it is stopped first,
        never set up. Private: closing is set as stop() sets it first."""
        gate = threading.Event()
        db, waiter = GatedSetup("db", gate=gate), GatedSetup("waiter", ("db",))
        rt = Runtime(MagicMock())
        rt.start()
        try:
            rt.spawn(db)
            runner: Runner = rt.spawn(waiter)
            assert wait_until(lambda: runner._waiting_on == "db", DUE)
            with rt._cond:
                rt._closing = True
            gate.set()  # db sets up, and runs
            assert wait_until(lambda: runner.state == State.STOPPED, DUE), runner.state
            assert not waiter.set_up.is_set()
        finally:
            gate.set()
            with rt._cond:
                rt._closing = False
            rt.shutdown(timeout=DUE)
