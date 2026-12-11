# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime's own spawner: where a spawn lands with one, without one, and once
it has ended."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    NotRunningError,
    Pool,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerLoad,
    SchedulerPolicy,
    Scope,
    Spawner,
    Target,
    Task,
    TaskKind,
    this_task,
    uninterrupted,
)
from appinfra.runtime.scheduler.worker import work
from tests.helpers.lg import quiet_lg
from tests.helpers.wait import wait_until

# Seconds a step expected now may take: the failure path, not a wait
DUE = 30.0

# One shared worker, so that its pid is known once a task has run on it
ONE_WORKER = SchedulerPolicy(min_workers=1, max_workers=1, sync_slots=2)

# What a task of a chain says, with its id; and the targets of those below it
Said = tuple[str, int]
Targets = tuple[Target | None, ...]

# Whose worker this process is: "spawner", "other", or None if no worker
_home: str | None = None


def _spawner_work(*args: Any) -> None:
    global _home
    _home = "spawner"
    work(*args)


def _other_work(*args: Any) -> None:
    global _home
    _home = "other"
    work(*args)


class _Spawner(Scheduler):
    _worker = staticmethod(_spawner_work)  # Private: what each worker runs


class _Other(Scheduler):
    _worker = staticmethod(_other_work)  # Private: what each worker runs


def make_spawner(rt: Runtime) -> Scheduler:
    return _Spawner(rt, ONE_WORKER)


def other(rt: Runtime) -> Scheduler:
    """A Scheduler that is not the runtime's spawner."""
    return _Other(rt, ONE_WORKER, name="other")


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a spawner."""
    with Runtime(quiet_lg(), make_spawner=make_spawner) as runtime:
        yield runtime


# -- what the tasks call: module level, so a child imports them ----------------


def where() -> tuple[int, str | None]:
    """The process the task runs in, and whose worker that is."""
    return os.getpid(), _home


def serves(asks: Chan[Target | None], answers: Chan[tuple[Any, ...]]) -> None:
    """Send the pid; then spawn where() with each target asked for, and answer
    where it ran, or what raised and at which step."""
    answers.send(("up", os.getpid()))
    for target in asks:
        step = "spawn"
        try:
            task = this_task().spawn(where, target=target)
            step = "wait"
            answers.send(("ran", *task.wait(DUE)))
        except Exception as e:
            answers.send(("raised", step, e))


def held(gate: Chan[None]) -> tuple[int, str | None]:
    """where(), once *gate* has a value."""
    gate.recv(timeout=DUE)
    return where()


def starts(said: Chan[Said], targets: Targets) -> None:
    """Spawn chained(), and end."""
    this_task().spawn(chained, said, targets[1:], target=targets[0])


def chained(said: Chan[Said], targets: Targets) -> None:
    """Spawn this again with the first of *targets*, and so on; say that it
    runs, and that it was stopped."""
    me = this_task()
    if targets:
        starts(said, targets)
    said.send(("up", me.id), timeout=DUE)
    if me.stop.wait(DUE):
        said.send(("stopped", me.id), timeout=DUE)


def starts_once_told(gate: Chan[None], said: Chan[Said]) -> None:
    gate.recv(timeout=DUE)
    starts(said, (Target.LOCAL,))


@uninterrupted
async def ignores_its_stop(said: Chan[Said]) -> None:
    await said.asend(("up", this_task().id), timeout=DUE)
    await asyncio.sleep(DUE)  # until killed


def starts_one_that_ignores_its_stop(said: Chan[Said]) -> None:
    this_task().spawn(ignores_its_stop, said, target=Target.LOCAL)


def dies() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def fans_out(count: int) -> list[str | None]:
    """Whose worker each of *count* tasks it spawns ran in."""
    tasks = [this_task().spawn(where) for _ in range(count)]
    return [task.wait(DUE)[1] for task in tasks]


def waits_for_a_process(gate: Chan[None]) -> None:
    """Wait for a task in a process of its own: it takes no slot."""
    this_task().spawn(held, gate, target=Target.ISOLATED).wait(DUE)


def spawns_a_lambda() -> str:
    """Where a spawn of what does not pickle raises."""
    try:
        this_task().spawn(lambda: None)
    except TypeError:
        return "spawn"
    return "nowhere"


# -- placement -----------------------------------------------------------------


@dataclass
class Caller:
    """A task that spawns as it is asked to."""

    asks: Chan[Target | None]
    answers: Chan[tuple[Any, ...]]
    pid: int

    def ask(self, target: Target | None) -> tuple[Any, ...]:
        self.asks.send(target)
        return self.answers.recv(timeout=DUE)


@dataclass
class Setup:
    """A runtime's callers, with its spawner "none", "set" or "ended"."""

    spawner: str
    shared_pid: int | None  # the spawner's worker
    callers: dict[str, Caller]


def caller(spawn: Callable[..., Task], target: Target | None = None) -> Caller:
    """A caller spawned with *spawn*, once it is up."""
    asks: Chan[Target | None] = Chan(None)
    answers: Chan[tuple[Any, ...]] = Chan(None)
    spawn(serves, asks, answers, target=target).detach()
    _, pid = answers.recv(timeout=DUE)
    return Caller(asks, answers, pid)


@pytest.fixture(scope="module")
def setup(request: pytest.FixtureRequest) -> Iterator[Setup]:
    """One runtime for all the cells of a state of the spawner."""
    state: str = request.param
    make = None if state == "none" else make_spawner
    with Runtime(quiet_lg(), make_spawner=make) as rt:
        shared = None if rt.spawner is None else rt.spawner.spawn(where).wait(DUE)[0]
        callers = {
            "main": caller(rt.spawn, Target.LOCAL),
            "child": caller(rt.spawn, Target.ISOLATED),
            "worker": caller(other(rt).spawn),
        }
        if state == "ended":
            assert isinstance(rt.spawner, Scheduler)
            rt.spawner.cancel()
            assert rt.spawner.join(DUE)
        yield Setup(state, shared, callers)
        for each in callers.values():
            each.asks.close()


# Where a spawn without a target, GLOBAL, LOCAL and ISOLATED lands: in the
# "caller"'s process, the "main" one, the spawner's "worker", a "process" of its
# own, or an "other worker"; or it is "refused"
TARGETS = (None, Target.GLOBAL, Target.LOCAL, Target.ISOLATED)
WITHOUT = {
    "main": ("caller", "caller", "caller", "process"),
    "child": ("caller", "main", "caller", "process"),
    # GLOBAL is its own Scheduler's, whose one worker is the caller's process
    "worker": ("caller", "caller", "caller", "other worker"),
}
WITH = ("worker", "worker", "caller", "process")
ENDED = ("refused", "refused", "caller", "process")

CELLS = [
    pytest.param(state, name, target, expected, id=f"{name}-{state}-{target}")
    for state in ("none", "set", "ended")
    for name, without in WITHOUT.items()
    for target, expected in zip(
        TARGETS, {"none": without, "set": WITH, "ended": ENDED}[state], strict=True
    )
]


def landed(setup: Setup, by: Caller, pid: int, home: str | None) -> str:
    """Where the task that ran in *pid* did."""
    if pid == by.pid:
        return "caller"
    if pid == os.getpid():
        return "main"
    if home == "spawner":
        return "worker" if pid == setup.shared_pid else "dedicated worker"
    return "process" if home is None else f"{home} worker"


class TestPlacement:
    @pytest.mark.parametrize(
        ("setup", "name", "target", "expected"), CELLS, indirect=["setup"]
    )
    def test_a_spawn_lands_where_its_target_and_the_spawner_say(
        self, setup: Setup, name: str, target: Target | None, expected: str
    ) -> None:
        by = setup.callers[name]
        kind, *answer = by.ask(target)
        if kind == "raised":
            step, error = answer
            assert isinstance(error, NotRunningError), repr(error)
            # From another process it is asked for without waiting
            assert step == ("spawn" if name == "main" else "wait")
        assert ("refused" if kind == "raised" else landed(setup, by, *answer)) == (
            expected
        )

    def test_an_explicit_scheduler_places_its_own_task(self, rt: Runtime) -> None:
        assert other(rt).spawn(where).wait(DUE)[1] == "other"

    @pytest.mark.parametrize("target", [Target.LOCAL, Target.ISOLATED])
    def test_a_spawn_that_goes_to_it_must_pickle(
        self, rt: Runtime, target: Target
    ) -> None:
        """Refused at spawn(), in a child as well."""
        assert rt.spawn(spawns_a_lambda, target=target).wait(DUE) == "spawn"


class TestSlots:
    @pytest.mark.parametrize("kind", [TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS])
    def test_a_task_that_waits_for_those_it_spawns_gives_its_slot_to_them(
        self, kind: TaskKind
    ) -> None:
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)

        def make(rt: Runtime) -> Scheduler:
            return _Spawner(rt, policy, kind=kind)

        with Runtime(quiet_lg(), make_spawner=make) as rt:
            assert rt.spawn(fans_out, 3).wait(DUE) == ["spawner"] * 3

    def test_one_given_back_is_not_for_what_another_process_spawns(self) -> None:
        """Only for what the spawner's own jobs do, which one may wait for."""
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)
        sync = SchedulerLane.SYNC
        with Runtime(quiet_lg(), make_spawner=lambda rt: Scheduler(rt, policy)) as rt:
            assert isinstance(rt.spawner, Scheduler)
            load = rt.spawner.load
            by = caller(rt.spawn, Target.ISOLATED)
            gate: Chan[None] = Chan(None)
            job = rt.spawn(waits_for_a_process, gate)
            assert wait_until(lambda: any(w.waiting[sync] for w in load().workers), DUE)
            by.asks.send(None)
            assert wait_until(lambda: load().queued[sync] == 1, DUE)
            gate.send(None)
            job.wait(DUE)
            assert by.answers.recv(timeout=DUE)[0] == "ran"
            by.asks.close()


# -- made at start(), and ended ------------------------------------------------


class _PlacesNothing(SchedulerPolicy):
    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        raise ValueError("place failed")


class TestMade:
    def test_a_runtime_has_none_unless_told(self) -> None:
        with Runtime(quiet_lg()) as rt:
            assert rt.spawner is None

    def test_what_make_spawner_returns_is_it(self) -> None:
        made: list[Scheduler] = []

        def make(rt: Runtime) -> Scheduler:
            made.append(Scheduler(rt, ONE_WORKER))
            return made[0]

        with Runtime(quiet_lg(), make_spawner=make) as rt:
            assert [rt.spawner] == made

    def test_one_that_raises_fails_the_start(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            raise ValueError("no spawner")

        rt = Runtime(quiet_lg(), make_spawner=make)
        with pytest.raises(ValueError, match="no spawner"):
            rt.start()
        with pytest.raises(NotRunningError):  # shut down, not left half-started
            rt.spawn(where)

    def test_one_that_raises_fails_the_start_on_a_loop(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            raise ValueError("no spawner")

        async def main() -> None:
            async with Runtime(quiet_lg(), make_spawner=make):
                pass

        with pytest.raises(ValueError, match="no spawner"):
            asyncio.run(main())

    @pytest.mark.parametrize("made", [lambda rt: rt, Scope, lambda rt: Pool(rt, 1)])
    def test_only_a_scheduler_is_taken(self, made: Any) -> None:
        with pytest.raises(TypeError, match="Scheduler"):
            Runtime(quiet_lg(), make_spawner=made).start()

    def test_a_scheduler_of_another_runtime_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="another runtime"):
            Runtime(rt.lg, make_spawner=lambda _: Scheduler(rt)).start()


class TestEnded:
    def test_a_spawn_is_refused_with_what_it_failed_with(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            return Scheduler(rt, _PlacesNothing(max_workers=1))

        with Runtime(quiet_lg(), make_spawner=make) as rt:
            by = caller(rt.spawn, Target.ISOLATED)
            assert isinstance(rt.spawner, Scheduler)
            rt.spawn(where).join(DUE)  # its placing fails the spawner
            assert rt.spawner.join(DUE)
            with pytest.raises(NotRunningError) as refused:
                rt.spawn(where)
            assert str(refused.value.__cause__) == "place failed"
            # Between processes an error's cause is lost: its message names it
            _, _, error = by.ask(None)
            assert isinstance(error, NotRunningError)
            assert "place failed" in str(error)
            by.asks.close()


# -- a Scope keeps its tasks, whoever places them ------------------------------


CHAINS = [
    (Target.LOCAL,),
    (Target.GLOBAL,),
    (Target.ISOLATED,),
    (None, None),
    (Target.LOCAL, Target.LOCAL),
    (Target.LOCAL, Target.GLOBAL),
    (Target.LOCAL, Target.ISOLATED),
    (Target.GLOBAL, Target.LOCAL),
    (Target.ISOLATED, Target.GLOBAL),
    (Target.LOCAL, Target.GLOBAL, Target.LOCAL),
]


@pytest.fixture(params=["spawner", "scheduler", "scheduler process"])
def on(request: pytest.FixtureRequest) -> Iterator[Spawner]:
    """What a Scope spawns on: a runtime with a spawner, or a Scheduler of one
    without."""
    policy = SchedulerPolicy(max_workers=1, sync_slots=4)
    kind = TaskKind.PROCESS if "process" in request.param else TaskKind.LOOP

    def make(rt: Runtime) -> Scheduler:
        return Scheduler(rt, policy, kind=kind)

    if request.param == "spawner":
        with Runtime(quiet_lg(), make_spawner=make) as rt:
            yield rt
    else:
        with Runtime(quiet_lg()) as rt:
            yield make(rt)


class TestScope:
    def test_its_task_is_placed_by_the_spawner(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(None)
        with Scope(rt) as scope:
            task = scope.spawn(held, gate)
            assert task in scope.tasks
            gate.send(None)
            assert task.wait(DUE)[1] == "spawner"

    @pytest.mark.parametrize("targets", CHAINS)
    def test_what_its_task_spawns_is_in_it_too(
        self, on: Spawner, targets: Targets
    ) -> None:
        """At any depth, in whichever process, with the task that spawned it
        ended: a close stops it, and waits for it."""
        said: Chan[Said] = Chan(None)
        scope = Scope(on)
        scope.spawn(starts, said, targets).wait(DUE)
        ups = {said.recv(timeout=DUE) for _ in targets}
        assert ups == {("up", task.id) for task in scope.tasks}
        assert scope.close(DUE)
        stops = {said.recv(timeout=0) for _ in targets}
        assert stops == {("stopped", task_id) for _, task_id in ups}

    def test_one_spawned_once_it_closes_is_stopped_and_waited_for(
        self, on: Spawner
    ) -> None:
        """In a worker, where the close is not known of."""
        gate: Chan[None] = Chan(None)
        said: Chan[Said] = Chan(None)
        scope = Scope(on)
        job = scope.spawn(starts_once_told, gate, said)
        job.wait_accepted(DUE)
        assert not scope.close(0)
        gate.send(None)
        assert scope.close(DUE)
        said.close()
        # Both, unless its stop came before its call
        assert [word for word, _ in said] in ([], ["up", "stopped"])

    def test_one_that_ignores_its_stop_is_killed(self, on: Spawner) -> None:
        said: Chan[Said] = Chan(None)
        with Scope(on, timeout=0) as scope:
            scope.spawn(starts_one_that_ignores_its_stop, said).wait(DUE)
            said.recv(timeout=DUE)
            (left,) = scope.tasks
        assert left.join(DUE)
        assert not left.lost

    def test_one_in_a_worker_that_dies_has_ended(self, on: Spawner) -> None:
        said: Chan[Said] = Chan(None)
        with Scope(on) as scope:
            scope.spawn(starts, said, (Target.LOCAL,)).wait(DUE)
            said.recv(timeout=DUE)
            (left,) = scope.tasks
            on.spawn(dies).join(DUE)
            assert left.join(DUE)

    def test_one_on_another_scheduler_places_there(self, rt: Runtime) -> None:
        with Scope(other(rt)) as scope:
            assert scope.spawn(where).wait(DUE)[1] == "other"
