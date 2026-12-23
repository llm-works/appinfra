# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime's own spawner: where a spawn lands with one, without one, and once
it has ended."""

from __future__ import annotations

import asyncio
import contextvars
import os
import signal
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from typing import Any
from unittest import mock

import pytest

from appinfra.runtime import (
    Chan,
    Config,
    NotRunningError,
    Pool,
    Runtime,
    RuntimeFailedError,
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
from appinfra.runtime.core import child
from appinfra.runtime.core.process import _ProcessTask
from appinfra.runtime.scheduler.worker import work
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a step expected now may take: the failure path, not a wait
DUE = 30.0

# A runtime whose spawner places what is spawned with no target
ROUTED = Config(default_target=Target.SCHED)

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


def routed(make: Callable[[Runtime], Scheduler] | None) -> Config:
    """ROUTED for a runtime with a spawner made by *make*, else the default."""
    return local_config() if make is None else ROUTED


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a spawner."""
    with Runtime(quiet_lg(), ROUTED, spawner=make_spawner) as runtime:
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


def fails_once_told(gate: Chan[None]) -> None:
    gate.recv(timeout=DUE)
    raise ValueError("boom")


def starts_one_that_fails(gate: Chan[None]) -> None:
    this_task().spawn(fails_once_told, gate, target=Target.LOCAL)


def starts_one_once_it_has_ended(gate: Chan[None], said: Chan[Said]) -> None:
    """Spawn chained() from a thread that outlives this task."""
    run = contextvars.copy_context().run
    threading.Thread(target=run, args=(starts_one_it_waits_for, gate, said)).start()


def starts_one_it_waits_for(gate: Chan[None], said: Chan[Said]) -> None:
    """Spawn chained(), and say that it has ended."""
    gate.recv(timeout=DUE)
    task = this_task().spawn(chained, said, (), target=Target.LOCAL)
    if task.join(DUE):
        said.send(("ended", task.id), timeout=DUE)


def starts_once_told(gate: Chan[None], said: Chan[Said]) -> int:
    """Say that it has started; once told, spawn chained(), and return its id."""
    said.send(("entered", this_task().id), timeout=DUE)
    gate.recv(timeout=DUE)
    return this_task().spawn(chained, said, (), target=Target.LOCAL).id


@uninterrupted
async def ignores_its_stop(said: Chan[Said], gate: Chan[None]) -> None:
    await said.asend(("up", this_task().id), timeout=DUE)
    await gate.arecv()  # until killed, or gate is closed


def starts_one_that_ignores_its_stop(said: Chan[Said], gate: Chan[None]) -> None:
    this_task().spawn(ignores_its_stop, said, gate, target=Target.LOCAL)


def dies() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def fans_out(count: int) -> list[str | None]:
    """Whose worker each of *count* tasks it spawns ran in."""
    tasks = [this_task().spawn(where) for _ in range(count)]
    return [task.wait(DUE)[1] for task in tasks]


def fans_out_in_a_process(depth: int) -> list[str | None]:
    """fans_out(), by a process task *depth* process tasks down."""
    call = (fans_out, 1) if depth == 1 else (fans_out_in_a_process, depth - 1)
    return this_task().spawn(*call, target=Target.ISOLATED).wait(DUE)


def waits_for_a_process(gate: Chan[None]) -> None:
    """Wait for a task in a process of its own: it takes no slot."""
    this_task().spawn(held, gate, target=Target.ISOLATED).wait(DUE)


async def ticks() -> AsyncIterator[int]:
    yield 1


def joins_refused_spawns() -> int:
    """How many of two LOCAL spawns that are refused the Scope was told of."""
    with mock.patch.object(child, "Joined", wraps=child.Joined) as joined:
        for fn, derive_lg in ((ticks, None), (os.getpid, "")):
            with pytest.raises((TypeError, ValueError)):
                this_task().spawn(fn, target=Target.LOCAL, derive_lg=derive_lg)
        return joined.call_count


def says_its_name(names: Chan[str | None], gate: Chan[None]) -> None:
    names.send(this_task().name, timeout=DUE)
    gate.recv(timeout=DUE)


def spawns_one_unnamed_one_named(names: Chan[str | None], gate: Chan[None]) -> None:
    for name in (None, "own"):
        this_task().spawn(says_its_name, names, gate, name=name, target=Target.LOCAL)


def names_its_spawns(target: Target) -> list[str | None]:
    """The names of the handles, here, of two tasks spawned with *target*,
    one named."""
    spawn = this_task().spawn
    return [spawn(os.getpid, name=n, target=target).name for n in (None, "own")]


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
    """A runtime's callers, with its spawner "none", "set" or "ended"; or
    "local", set with the default config, which leaves no target LOCAL."""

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
    config = ROUTED if state in ("set", "ended") else local_config()
    with Runtime(quiet_lg(), config, spawner=make) as rt:
        shared = None if rt.spawner is None else rt.spawner.spawn(where).wait(DUE)[0]
        callers = {
            "main": caller(rt.spawn, Target.LOCAL),
            "child": caller(rt.spawn, Target.ISOLATED),
            "worker": caller(other(rt).spawn),
        }
        if state == "ended":
            assert rt.spawner is not None
            rt.spawner.cancel()
            assert rt.spawner.join(DUE)
        yield Setup(state, shared, callers)
        for each in callers.values():
            each.asks.close()


# Where a spawn without a target, SCHED, LOCAL and ISOLATED lands: in the
# "caller"'s process, the "main" one, the spawner's "worker", a "process" of its
# own, or an "other worker"; or it is "refused"
TARGETS = (None, Target.SCHED, Target.LOCAL, Target.ISOLATED)
WITHOUT = {
    "main": ("caller", "refused", "caller", "process"),
    "child": ("caller", "refused", "caller", "process"),
    # SCHED is its own Scheduler's, whose one worker is the caller's process
    "worker": ("caller", "caller", "caller", "other worker"),
}
WITH = ("worker", "worker", "caller", "process")
LOCAL_DEFAULT = ("caller", "worker", "caller", "process")
ENDED = ("refused", "refused", "caller", "process")

CELLS = [
    pytest.param(state, name, target, expected, id=f"{name}-{state}-{target}")
    for state in ("none", "set", "local", "ended")
    for name, without in WITHOUT.items()
    for target, expected in zip(
        TARGETS,
        {"none": without, "set": WITH, "local": LOCAL_DEFAULT, "ended": ENDED}[state],
        strict=True,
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
            # SCHED without a spawner, or with one that has ended
            refusal = ValueError if setup.spawner == "none" else NotRunningError
            assert isinstance(error, refusal), repr(error)
            # SCHED with nowhere to go is refused at spawn(), in every process;
            # an ended spawner is known in the main process alone
            at_once = name == "main" or setup.spawner == "none"
            assert step == ("spawn" if at_once else "wait")
        assert ("refused" if kind == "raised" else landed(setup, by, *answer)) == (
            expected
        )

    def test_an_explicit_scheduler_places_its_own_task(self, rt: Runtime) -> None:
        assert other(rt).spawn(where).wait(DUE)[1] == "other"

    def test_sched_in_a_child_spawned_through_a_pool_is_refused_at_spawn(
        self,
    ) -> None:
        """Without a spawner: the Pool spawns on the runtime, no Scheduler."""
        with Runtime(quiet_lg(), local_config()) as bare:
            by = caller(Pool(bare, 1).spawn, Target.ISOLATED)
            kind, step, error = by.ask(Target.SCHED)
            by.asks.close()
        assert (kind, step, type(error)) == ("raised", "spawn", ValueError)

    @pytest.mark.parametrize("target", [Target.LOCAL, Target.ISOLATED])
    def test_a_spawn_that_goes_to_it_must_pickle(
        self, rt: Runtime, target: Target
    ) -> None:
        """Refused at spawn(), in a child as well."""
        assert rt.spawn(spawns_a_lambda, target=target).wait(DUE) == "spawn"

    @pytest.mark.parametrize("by_name", [False, True], ids=["runtime", "scheduler"])
    def test_a_spawn_that_goes_to_it_must_have_a_result(
        self, rt: Runtime, by_name: bool
    ) -> None:
        on: Spawner = other(rt) if by_name else rt
        with pytest.raises(TypeError, match="async generator"):
            on.spawn(ticks)


class TestSlots:
    @pytest.mark.parametrize("kind", [TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS])
    def test_a_task_that_waits_for_those_it_spawns_gives_its_slot_to_them(
        self, kind: TaskKind
    ) -> None:
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)

        def make(rt: Runtime) -> Scheduler:
            return _Spawner(rt, policy, kind=kind)

        with Runtime(quiet_lg(), ROUTED, spawner=make) as rt:
            assert rt.spawn(fans_out, 3).wait(DUE) == ["spawner"] * 3

    @pytest.mark.parametrize("depth", [1, 2])
    def test_one_given_back_is_for_what_its_tasks_process_spawns(
        self, depth: int
    ) -> None:
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)

        def make(rt: Runtime) -> Scheduler:
            return _Spawner(rt, policy)

        with Runtime(quiet_lg(), ROUTED, spawner=make) as rt:
            assert rt.spawn(fans_out_in_a_process, depth).wait(DUE) == ["spawner"]

    def test_one_given_back_is_not_for_what_another_process_spawns(self) -> None:
        """Only for what the spawner's own jobs do, which one may wait for."""
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)
        sync = SchedulerLane.SYNC
        with Runtime(
            quiet_lg(), ROUTED, spawner=lambda rt: Scheduler(rt, policy)
        ) as rt:
            assert rt.spawner is not None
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
        with Runtime(quiet_lg(), local_config()) as rt:
            assert rt.spawner is None

    def test_what_the_spawner_function_returns_is_it(self) -> None:
        made: list[Scheduler] = []

        def make(rt: Runtime) -> Scheduler:
            made.append(Scheduler(rt, ONE_WORKER))
            return made[0]

        with Runtime(quiet_lg(), ROUTED, spawner=make) as rt:
            assert [rt.spawner] == made

    def test_what_is_its_to_place_is_refused_while_it_is_made(self) -> None:
        refused: list[Target | None] = []
        ran: list[tuple[int, str | None]] = []

        def make(rt: Runtime) -> Scheduler:
            for target in (None, Target.SCHED):
                with pytest.raises(RuntimeError, match="still being made"):
                    rt.spawn(where, target=target)
                refused.append(target)
            ran.append(rt.spawn(where, target=Target.LOCAL).wait(DUE))
            return Scheduler(rt, ONE_WORKER)

        with Runtime(quiet_lg(), ROUTED, spawner=make):
            pass
        assert refused == [None, Target.SCHED]
        assert ran == [(os.getpid(), None)]

    def test_one_spawned_as_it_is_checked_is_refused_too(self) -> None:
        checked = Runtime._checked

        def spawning(rt: Runtime, made: object) -> Scheduler:
            with pytest.raises(RuntimeError, match="still being made"):
                rt.spawn(where)
            return checked(rt, made)

        with mock.patch.object(Runtime, "_checked", autospec=True) as patched:
            patched.side_effect = spawning
            with Runtime(quiet_lg(), ROUTED, spawner=make_spawner) as rt:
                assert rt.spawner is not None

    def test_one_spawned_once_started_before_it_is_made_is_refused_too(
        self,
    ) -> None:
        """Started, the runtime takes spawns: SCHED never runs here meanwhile."""
        set_spawner, seen = Runtime._set_spawner, list[str]()

        def spawning(rt: Runtime) -> None:
            try:
                rt.spawn(where, target=Target.SCHED).wait(DUE)
                seen.append("ran")
            except RuntimeError as e:
                seen.append(str(e))
            set_spawner(rt)

        with mock.patch.object(Runtime, "_set_spawner", autospec=True) as patched:
            patched.side_effect = spawning
            with Runtime(quiet_lg(), local_config(), spawner=make_spawner) as rt:
                assert rt.spawner is not None
        assert len(seen) == 1 and "still being made" in seen[0], seen

    def test_one_that_raises_fails_the_start(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            raise ValueError("no spawner")

        rt = Runtime(quiet_lg(), ROUTED, spawner=make)
        with pytest.raises(ValueError, match="no spawner"):
            rt.start()
        with pytest.raises(NotRunningError):  # ended, not left half-started
            rt.spawn(where)

    def test_sched_before_the_failed_starts_end_is_refused(self) -> None:
        """Its spawner not made, the runtime runs no SCHED task here meanwhile."""
        cancel, seen = Runtime.cancel, list[str]()

        def make(rt: Runtime) -> Scheduler:
            raise ValueError("no spawner")

        def spawning(rt: Runtime, *args: Any, **kwargs: Any) -> Runtime:
            if not seen:  # the rollback's, not those after it
                try:
                    rt.spawn(where, target=Target.SCHED).wait(DUE)
                    seen.append("ran")
                except RuntimeError as e:
                    seen.append(str(e))
            return cancel(rt, *args, **kwargs)

        rt = Runtime(quiet_lg(), local_config(), spawner=make)
        with mock.patch.object(Runtime, "cancel", autospec=True) as patched:
            patched.side_effect = spawning
            with pytest.raises(ValueError, match="no spawner"):
                rt.start()
        assert len(seen) == 1 and "still being made" in seen[0], seen

    def test_sched_asked_for_as_it_starts_is_refused(self) -> None:
        """Placed before the start, admitted after: never run here."""
        placer, seen = Runtime._placer, list[str]()
        rt = Runtime(quiet_lg(), local_config(), spawner=make_spawner)

        def starting(runtime: Runtime, target: Target) -> Scheduler | None:
            placed = placer(runtime, target)
            if not seen:
                seen.append("placed")
                runtime.start()  # between the placing and the admission
            return placed

        try:
            with mock.patch.object(Runtime, "_placer", autospec=True) as patched:
                patched.side_effect = starting
                with pytest.raises(NotRunningError):
                    rt.spawn(where, target=Target.SCHED).wait(DUE)
        finally:
            rt.cancel().join()
        assert seen == []  # refused as it was placed: the start never came

    def test_one_that_raises_fails_the_start_on_a_loop(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            raise ValueError("no spawner")

        async def main() -> None:
            async with Runtime(quiet_lg(), ROUTED, spawner=make):
                pass

        with pytest.raises(ValueError, match="no spawner"):
            asyncio.run(main())

    def test_one_that_fails_with_a_task_running_leaves_the_loop_to_run(self) -> None:
        released, tasks = threading.Event(), list[Task]()

        def make(rt: Runtime) -> Scheduler:
            tasks.append(rt.spawn(released.wait, DUE, target=Target.LOCAL))
            raise ValueError("no spawner")

        async def main() -> None:
            asyncio.get_running_loop().call_soon(released.set)
            async with Runtime(quiet_lg(), ROUTED, spawner=make):
                pass

        with pytest.raises(ValueError, match="no spawner"):
            asyncio.run(main())
        assert tasks[0].wait(DUE)  # not lost: the loop released it

    def test_start_on_a_loop_is_refused_before_it_is_made(self) -> None:
        """Its rollback would block the loop: async with rolls back on it."""
        make = mock.Mock()

        async def main() -> None:
            Runtime(quiet_lg(), ROUTED, spawner=make).start()

        with pytest.raises(RuntimeError, match="async with"):
            asyncio.run(main())
        make.assert_not_called()

    @pytest.mark.parametrize("made", [lambda rt: rt, Scope, lambda rt: Pool(rt, 1)])
    def test_only_a_scheduler_is_taken(self, made: Any) -> None:
        with pytest.raises(TypeError, match="Scheduler"):
            Runtime(quiet_lg(), ROUTED, spawner=made).start()

    def test_a_scheduler_of_another_runtime_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="another runtime"):
            Runtime(rt.lg, local_config(), spawner=lambda _: Scheduler(rt)).start()


class TestEnded:
    def test_a_spawn_is_refused_with_what_it_failed_with(self) -> None:
        def make(rt: Runtime) -> Scheduler:
            return Scheduler(rt, _PlacesNothing(max_workers=1))

        with Runtime(quiet_lg(), ROUTED, spawner=make) as rt:
            by = caller(rt.spawn, Target.ISOLATED)
            assert rt.spawner is not None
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
        with pytest.raises(NotRunningError) as refused:  # shut down: the same
            rt.spawn(where)
        assert str(refused.value.__cause__) == "place failed"


# -- a Scope keeps its tasks, whoever places them ------------------------------


CHAINS = [
    (Target.LOCAL,),
    (Target.SCHED,),
    (Target.ISOLATED,),
    (None, None),
    (Target.LOCAL, Target.LOCAL),
    (Target.LOCAL, Target.SCHED),
    (Target.LOCAL, Target.ISOLATED),
    (Target.SCHED, Target.LOCAL),
    (Target.ISOLATED, Target.SCHED),
    (Target.LOCAL, Target.SCHED, Target.LOCAL),
]


@pytest.fixture(params=["spawner", "scheduler", "scheduler process"])
def on(request: pytest.FixtureRequest) -> Iterator[Spawner]:
    """What a Scope's tasks are spawned on: a runtime with a spawner, or a
    Scheduler of one without."""
    policy = SchedulerPolicy(max_workers=1, sync_slots=4)
    kind = TaskKind.PROCESS if "process" in request.param else TaskKind.LOOP

    def make(rt: Runtime) -> Scheduler:
        return Scheduler(rt, policy, kind=kind)

    if request.param == "spawner":
        with Runtime(quiet_lg(), ROUTED, spawner=make) as rt:
            yield rt
    else:
        with Runtime(quiet_lg(), local_config()) as rt:
            yield make(rt)


@pytest.fixture
def home(on: Spawner) -> Runtime:
    """The runtime of *on*."""
    if isinstance(on, Runtime):
        return on
    assert isinstance(on, Scheduler)
    return on._runtime  # Private


class TestScope:
    def test_its_task_is_placed_by_the_spawner(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(None)
        with Scope(rt) as scope:
            task = rt.spawn(held, gate, scope=scope)
            assert task in scope.tasks
            gate.send(None)
            assert task.wait(DUE)[1] == "spawner"

    @pytest.mark.parametrize("targets", CHAINS)
    def test_what_its_task_spawns_is_in_it_too(
        self, on: Spawner, home: Runtime, targets: Targets
    ) -> None:
        """At any depth, in whichever process, with the task that spawned it
        ended: the scope's cancel stops it, and its join waits for it."""
        said: Chan[Said] = Chan(None)
        scope = Scope(home)
        on.spawn(starts, said, targets, scope=scope).wait(DUE)
        ups = {said.recv(timeout=DUE) for _ in targets}
        assert len(scope.tasks) == len(ups) == len(targets)
        assert scope.cancel().join(DUE)
        stops = {said.recv(timeout=0) for _ in targets}
        assert stops == {("stopped", task_id) for _, task_id in ups}

    def test_one_spawned_once_it_is_cancelled_is_stopped_and_waited_for(
        self, on: Spawner, home: Runtime
    ) -> None:
        """In a worker, where the cancel is not known of."""
        gate: Chan[None] = Chan(None)
        said: Chan[Said] = Chan(None)
        scope = Scope(home)
        job = on.spawn(starts_once_told, gate, said, scope=scope)
        assert said.recv(timeout=DUE)[0] == "entered"  # its call has started
        assert not scope.cancel().join(0)
        gate.send(None)
        assert scope.cancel().join(DUE)
        assert isinstance(job.wait(0), int)  # it spawned once the cancel came
        said.close()
        # Both, unless its stop came before its call
        assert [word for word, _ in said] in ([], ["up", "stopped"])

    def test_one_spawned_by_a_task_that_has_ended_is_stopped_with_a_warning(
        self, rt: Runtime, caplog: pytest.LogCaptureFixture
    ) -> None:
        gate: Chan[None] = Chan(None)
        said: Chan[Said] = Chan(None)
        job = rt.spawn(starts_one_once_it_has_ended, gate, said, scope=Scope(rt))
        job.wait(DUE)
        gate.send(None)

        def why() -> list[Any]:
            return [r.error for r in list(caplog.records) if hasattr(r, "error")]

        assert wait_until(lambda: bool(why()), DUE)
        (error,) = why()
        assert error.endswith(f"task {job.id} has ended: its scope takes no more of it")
        words = list(iter(lambda: said.recv(timeout=DUE)[0], "ended"))
        # Both, unless its stop came before its call
        assert words in ([], ["up", "stopped"])

    def test_one_that_ignores_its_stop_is_killed(
        self, on: Spawner, home: Runtime
    ) -> None:
        said: Chan[Said] = Chan(None)
        gate: Chan[None] = Chan(None)
        try:
            with Scope(home) as scope:
                call = (starts_one_that_ignores_its_stop, said, gate)
                on.spawn(*call, scope=scope).wait(DUE)
                said.recv(timeout=DUE)
                (left,) = scope.tasks
                scope.cancel(0)  # kills it: leaving waits for it
            assert left.join(DUE)
            assert not left.lost
        finally:
            gate.close()  # ends it if no kill did

    def test_a_local_spawn_refused_in_a_worker_is_never_told_to_it(
        self, on: Spawner, home: Runtime
    ) -> None:
        with Scope(home) as scope:
            assert on.spawn(joins_refused_spawns, scope=scope).wait(DUE) == 0

    def test_its_name_is_given_to_what_its_tasks_spawn_in_a_worker(
        self, on: Spawner, home: Runtime
    ) -> None:
        """There and in its tasks; a name given is kept."""
        names: Chan[str | None] = Chan(None)
        gate: Chan[None] = Chan(None)
        with Scope(home, name="request") as scope:
            job = on.spawn(spawns_one_unnamed_one_named, names, gate, scope=scope)
            job.wait(DUE)
            said = [names.recv(timeout=DUE) for _ in range(2)]
            held = [t.name for t in scope.tasks if t is not job]
            for _ in range(2):
                gate.send(None, timeout=DUE)
        assert sorted(said, key=str) == sorted(held, key=str) == ["own", "request"]

    def test_its_name_is_given_to_a_workers_handle_of_one_spawned_elsewhere(
        self, on: Spawner, home: Runtime
    ) -> None:
        with Scope(home, name="request") as scope:
            names = on.spawn(names_its_spawns, Target.SCHED, scope=scope).wait(DUE)
        assert names == ["request", "own"]

    @pytest.mark.parametrize("make", [None, make_spawner], ids=["none", "spawner"])
    def test_its_name_is_given_to_a_process_tasks_handle_of_one_spawned_elsewhere(
        self, make: Callable[[Runtime], Scheduler] | None
    ) -> None:
        """Without a spawner, only an ISOLATED task is spawned elsewhere."""
        target = Target.ISOLATED if make is None else Target.SCHED
        with (
            Runtime(quiet_lg(), routed(make), spawner=make) as rt,
            Scope(rt, name="request") as scope,
        ):
            call = (names_its_spawns, target)
            task = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            names = task.wait(DUE)
        assert names == ["request", "own"]

    def test_one_whose_outcome_stays_in_its_worker_refuses_a_wait(
        self, on: Spawner, home: Runtime
    ) -> None:
        """Waited for, it would seem to have succeeded."""
        gate: Chan[None] = Chan(None)
        with Scope(home) as scope:
            on.spawn(starts_one_that_fails, gate, scope=scope).wait(DUE)
            (local,) = scope.tasks
            gate.send(None)
            assert local.join(DUE)
            with pytest.raises(RuntimeError, match="outcome is not told"):
                local.wait(DUE)

    def test_one_in_a_worker_that_dies_has_ended(
        self, on: Spawner, home: Runtime
    ) -> None:
        said: Chan[Said] = Chan(None)
        with Scope(home) as scope:
            on.spawn(starts, said, (Target.LOCAL,), scope=scope).wait(DUE)
            said.recv(timeout=DUE)
            (left,) = scope.tasks
            on.spawn(dies).join(DUE)
            assert left.join(DUE)

    def test_one_on_another_scheduler_places_there(self, rt: Runtime) -> None:
        with Scope(rt) as scope:
            assert other(rt).spawn(where, scope=scope).wait(DUE)[1] == "other"


# -- the runtime ends its spawner last -----------------------------------------


def until_stopped(said: Chan[str]) -> None:
    """Say so as it runs, and once it is told to stop."""
    said.send("runs", timeout=DUE)
    if this_task().stop.wait(DUE):
        said.send("stopped", timeout=DUE)


def leaves(said: Chan[str], how: str) -> None:
    """Spawn until_stopped() here, in no Scope, and wait for it, or return; or
    from a plain thread, which runs in no task's context."""
    me = this_task()

    def spawn() -> Task:
        return me.spawn(until_stopped, said, target=Target.LOCAL)

    if how == "thread":
        thread = threading.Thread(target=spawn)
        thread.start()
        thread.join(DUE)
        return
    task = spawn()
    if how == "waits":
        task.join(DUE)


def _never_ready(*_: Any) -> None:
    """A worker that is still starting, deaf to its stop, until it is killed."""
    threading.Event().wait(DUE)


class _Starting(Scheduler):
    _worker = staticmethod(_never_ready)  # Private: what each worker runs


def system_tasks(rt: Runtime) -> list[Any]:
    """The spawner's task and its workers', as the runtime holds them."""
    with rt._lock:  # Private
        return list(rt._tree._last.tasks.values())


@pytest.mark.parametrize("kind", list(TaskKind))
class TestStoppedLast:
    def test_it_is_stopped_once_every_other_task_has_ended(
        self, kind: TaskKind, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its workers with it: meanwhile it may still start one, though the
        runtime takes no other task; at the end none of them is lost."""
        # Ample: a loaded machine's slow worker is not to be taken for a lost one
        monkeypatch.setattr("appinfra.runtime.core.base.STAGE_TIMEOUT", DUE)
        release = threading.Event()
        make = lambda rt: Scheduler(rt, ONE_WORKER, kind=kind)  # noqa: E731
        with Runtime(quiet_lg(), spawner=make) as rt:
            spawner = rt.spawner
            assert spawner is not None
            spawner.spawn(where).wait(DUE)
            rt.spawn(release.wait, DUE)
            rt.cancel(DUE)
            system = system_tasks(rt)
            assert spawner._t in system  # Private
            assert not any(t.stop.is_set() for t in system)
            with pytest.raises(NotRunningError):
                rt.spawn(where)
            call = (where, (), None, None, Target.ISOLATED, None)
            assert rt._spawn_for(spawner, *call).wait(DUE)  # Private
            release.set()
            assert rt.join(DUE)
        assert all(t.ended and not t.lost for t in system)

    def test_a_worker_still_starting_is_killed_without_a_warning(
        self,
        kind: TaskKind,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Ample, as above
        monkeypatch.setattr("appinfra.runtime.core.base.STAGE_TIMEOUT", DUE)
        make = lambda rt: _Starting(rt, ONE_WORKER, kind=kind)  # noqa: E731
        with Runtime(quiet_lg(), spawner=make) as rt:

            def started() -> bool:
                """Its process is there, and runs until it is killed."""
                workers = [t for t in system_tasks(rt) if "worker" in t.name]
                return any(t.process_detail().alive for t in workers)

            assert wait_until(started, DUE)
            system = system_tasks(rt)
            assert rt.cancel(DUE).join(DUE)
        assert all(t.ended and not t.lost for t in system)
        assert [r.message for r in caplog.records] == []

    def test_a_worker_whose_process_is_not_created_yet_logs_no_warning(
        self,
        kind: TaskKind,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """As the first, which waits for the fork server: it is killed once it
        is there, so the runtime does not wait for that."""
        starting, create = threading.Event(), threading.Event()
        start_child = _ProcessTask._start_child

        def held(task: _ProcessTask, *call: Any) -> None:
            starting.set()
            create.wait(DUE)
            start_child(task, *call)

        monkeypatch.setattr(_ProcessTask, "_start_child", held)
        make = lambda rt: Scheduler(rt, ONE_WORKER, kind=kind)  # noqa: E731
        try:
            with Runtime(quiet_lg(), spawner=make) as rt:
                assert starting.wait(DUE)
                system = system_tasks(rt)
                assert rt.cancel(DUE).join(DUE)
            assert all(t.ended for t in system)
            assert [r.message for r in caplog.records] == []
        finally:
            create.set()

    def test_a_kill_ends_it_with_the_tasks(self, kind: TaskKind) -> None:
        make = lambda rt: Scheduler(rt, ONE_WORKER, kind=kind)  # noqa: E731
        with Runtime(quiet_lg(), spawner=make) as rt:
            rt.spawn(where, target=Target.SCHED).wait(DUE)
            system = system_tasks(rt)
            rt.kill()
            assert all(t.stop.is_set() for t in system)
            assert rt.join(DUE)
        assert all(t.ended for t in system)

    def test_it_starts_no_worker_once_the_runtime_has_failed(
        self, kind: TaskKind
    ) -> None:
        make = lambda rt: Scheduler(rt, ONE_WORKER, kind=kind)  # noqa: E731
        with (
            pytest.raises(RuntimeFailedError),
            Runtime(quiet_lg(), spawner=make) as rt,
        ):
            rt.spawn(where, target=Target.SCHED).wait(DUE)
            rt._fail("a thread", ValueError("its end"))  # Private
            call = (where, (), None, None, Target.ISOLATED, None)
            with pytest.raises(RuntimeFailedError):
                rt._spawn_for(rt.spawner, *call)  # Private

    def test_one_in_a_scope_is_refused(self, kind: TaskKind) -> None:
        def make(rt: Runtime) -> Scheduler:
            return Scheduler(rt, ONE_WORKER, scope=Scope(rt), kind=kind)

        with pytest.raises(ValueError, match="in a Scope"):
            Runtime(quiet_lg(), spawner=make).start()


@pytest.mark.parametrize("how", ["waits", "returns", "thread"])
def test_a_cancel_reaches_what_a_job_spawned_in_its_worker(how: str) -> None:
    """At once, as any task, whether the job waits for it or has returned, and
    from any thread: the worker is stopped only once it has ended."""
    said: Chan[str] = Chan(None)
    release = threading.Event()
    with Runtime(quiet_lg(), spawner=make_spawner) as rt:
        job = rt.spawn(leaves, said, how, target=Target.SCHED)
        assert said.recv(timeout=DUE) == "runs"
        assert how == "waits" or job.join(DUE)
        rt.spawn(release.wait, DUE)
        rt.cancel(DUE)
        try:
            assert said.recv(timeout=DUE) == "stopped"
        finally:
            release.set()
        assert rt.join(DUE)
    assert not job.lost
