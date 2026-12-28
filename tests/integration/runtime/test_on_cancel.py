# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scope that says when each of its tasks is told of a cancel, by its
on_cancel(): the tasks it holds run as before until then, in whatever process,
and none outlives its timeout."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import itertools
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    FlatTimeout,
    NotRunningError,
    ReducedTimeout,
    Runtime,
    RuntimeFailedError,
    Scheduler,
    SchedulerPolicy,
    Scope,
    ScopeCancel,
    StoppedError,
    Target,
    Task,
    TaskContext,
    TaskKind,
    TimeoutContext,
    TimeoutPolicy,
    this_task,
)
from appinfra.runtime.core.cancel.reach import Reach
from appinfra.runtime.core.runtime import _Mirror
from tests.helpers.lg import quiet_lg
from tests.helpers.reach import a_chain, seconds
from tests.helpers.runtime import local_config
from tests.helpers.scheduler import HeldWorkers

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Seconds a task here waits for what a test owes it: so long that none ends of
# itself while a test still waits for what is to end it
LONG = 6 * DUE
KILL = 1.0  # the config's kill_timeout

LOCAL, SCHED, ISOLATED = Target.LOCAL, Target.SCHED, Target.ISOLATED
Said = Chan[str]


@pytest.fixture
def rt() -> Iterator[Runtime]:
    policy = SchedulerPolicy(min_workers=2, max_workers=3)
    config = local_config(stop_timeout=DUE, kill_timeout=KILL)
    with Runtime(
        quiet_lg(),
        config,
        spawner=lambda rt: Scheduler(rt, policy, kind=TaskKind.PROCESS),
    ) as runtime:
        yield runtime


class Ordered(Scope[Any]):
    """Holds each task of *order*, below those it is given with, and hands
    each cancel on to who is to tell them."""

    def __init__(self, owner: Any) -> None:
        super().__init__(owner)
        self.order: dict[Task, list[Task]] = {}
        self.cancels: Chan[ScopeCancel] = Chan(None)

    def on_cancel(self, cancel: ScopeCancel) -> None:
        for task, below in self.order.items():
            cancel.hold(task, below=below)
        self.cancels.post(cancel)


def waits(said: Said, name: str) -> None:
    """Say that it runs, and that its stop came."""
    said.send(f"{name} runs", timeout=DUE)
    this_task().stop.wait(LONG)
    said.send(f"{name} stopped", timeout=DUE)


def ignores_stop(said: Said, release: Chan[None]) -> None:
    """Run until *release*, whatever its stop says."""
    said.send("task runs", timeout=DUE)
    release.recv(LONG)


def serves(said: Said, asks: Chan[str], helper: Target) -> None:
    """The task told last: until its stop, spawn a task in a scope of its own
    for each of *asks*, which says so and then waits for its stop."""
    scope = Scope(this_task())
    said.send("server runs", timeout=DUE)
    try:
        while True:
            name = asks.recv(DUE, stop=this_task().stop)
            scope.spawn(waits, said, name, target=helper)
    except StoppedError:
        said.send("server stopped", timeout=DUE)


def holds(said: Said, go: Chan[None]) -> None:
    """The task told first: at its stop, wait for *go* before it ends."""
    waits(said, "user")
    go.recv(DUE)


def owns(
    said: Said, asks: Chan[str], go: Chan[None], member: Target, helper: Target
) -> bool:
    """Own a scope of a server, its user and one it does not hold; tell the
    user alone, as the runtime tells the server. True once all have ended."""
    scope = Ordered(this_task())
    server = scope.spawn(serves, said, asks, helper, target=member)
    user = scope.spawn(holds, said, go, target=member)
    scope.spawn(waits, said, "other", target=member)
    scope.order = {server: [], user: [server]}
    said.send("owner runs", timeout=DUE)  # last: a cancel may come now
    scope.cancels.recv(DUE).tell(user)
    return scope.join(DUE)


def take(said: Said, count: int) -> list[str]:
    return sorted(said.recv(DUE) for _ in range(count))


# Each LONG: none is told by its deadline while a test still waits for it
CANCELS: dict[str, Callable[[Runtime, Task], object]] = {
    "runtime": lambda rt, _: rt.cancel(LONG),
    "owner": lambda _, owner: owner.cancel(LONG),
}

# Where an owner and a task of its scope run, numbered: each case starts
# processes, so what else a test varies rotates over these, in place of a
# product. Each owner and each member still meets every value
PLACES = [(i, *places) for i, places in enumerate(itertools.product(Target, Target))]


@pytest.mark.parametrize(
    ("owner", "member", "helper", "cancel"),
    [
        (owner, member, (LOCAL, ISOLATED)[i % 2], ("runtime", "owner")[i // 2 % 2])
        for i, owner, member in PLACES
    ]
    # The main process is asked for the helper of a task it was never told of
    + [(ISOLATED, LOCAL, helper, "runtime") for helper in (SCHED, ISOLATED)],
)
def test_one_held_runs_and_spawns_until_it_is_told(
    rt: Runtime, owner: Target, member: Target, helper: Target, cancel: str
) -> None:
    """What the server has in a scope of its own is told with it, not before."""
    said, asks, go = Said(None), Chan[str](None), Chan[None](None)
    task = rt.spawn(owns, said, asks, go, member, helper, target=owner)
    assert take(said, 4) == ["other runs", "owner runs", "server runs", "user runs"]
    asks.send("early", timeout=DUE)
    assert take(said, 1) == ["early runs"]
    CANCELS[cancel](rt, task)
    assert take(said, 2) == ["other stopped", "user stopped"]
    asks.send("late", timeout=DUE)
    assert take(said, 1) == ["late runs"]
    go.send(None, timeout=DUE)
    assert take(said, 3) == ["early stopped", "late stopped", "server stopped"]
    assert task.wait(DUE) is True


@contextlib.contextmanager
def one_worker() -> Iterator[Runtime]:
    """A runtime whose jobs all run in one worker: an owner is then in the
    process that runs what it holds."""
    policy = SchedulerPolicy(min_workers=1, max_workers=1)
    config = local_config(stop_timeout=DUE, kill_timeout=KILL)
    jobs = functools.partial(Scheduler, policy=policy, kind=TaskKind.PROCESS)
    with Runtime(quiet_lg(), config, spawner=jobs) as runtime:
        yield runtime


def test_one_held_in_its_owners_worker_runs_until_it_is_told() -> None:
    """That process has both its handle and its run, each a task there."""
    said, asks, go = Said(None), Chan[str](None), Chan[None](None)
    with one_worker() as rt:
        task = rt.spawn(owns, said, asks, go, SCHED, LOCAL, target=SCHED)
        take(said, 4)
        rt.cancel(LONG)
        assert take(said, 2) == ["other stopped", "user stopped"]
        asks.send("late", timeout=DUE)
        assert take(said, 1) == ["late runs"]
        go.send(None, timeout=DUE)
        assert take(said, 2) == ["late stopped", "server stopped"]
        assert task.wait(DUE) is True


def holds_one_starting(said: Said, go: Chan[None]) -> bool:
    """Hold two tasks, the second's worker not ready: tell the first, at *go*
    the second."""
    scope = Ordered(this_task())
    first = scope.spawn(waits, said, "first", target=SCHED)
    first.wait_accepted(DUE)  # its worker is the one let go
    second = scope.spawn(waits, said, "second", target=SCHED)
    scope.order = {first: [], second: []}
    said.send("owner runs", timeout=DUE)
    cancel = scope.cancels.recv(DUE)
    cancel.tell(first)
    go.recv(DUE)
    cancel.tell(second)
    return scope.join(DUE)


def test_one_held_still_starts_after_the_cancel() -> None:
    """Its worker was not ready as that came: held, it is a task like any other
    until told."""
    said, go, starts = Said(None), Chan[None](None), Chan[None](None)
    policy = SchedulerPolicy(max_workers=2)
    jobs = functools.partial(
        HeldWorkers, policy=policy, gate=starts, kind=TaskKind.PROCESS
    )
    config = local_config(stop_timeout=DUE, kill_timeout=KILL)
    with Runtime(quiet_lg(), config, spawner=jobs) as rt:
        starts.send(None)
        task = rt.spawn(holds_one_starting, said, go, target=LOCAL)
        assert take(said, 2) == ["first runs", "owner runs"]
        rt.cancel(LONG)
        assert said.recv(DUE) == "first stopped"
        starts.send(None)
        assert said.recv(DUE) == "second runs"
        go.send(None, timeout=DUE)
        assert take(said, 1) == ["second stopped"]
        assert task.wait(DUE) is True


def test_a_scope_around_leaves_what_is_held(rt: Runtime) -> None:
    """The outer scope has them too, and cancels what its tree misses."""
    said, asks, go = Said(None), Chan[str](None), Chan[None](None)
    outer: Scope = Scope(rt)
    task = outer.spawn(owns, said, asks, go, LOCAL, LOCAL)
    take(said, 4)
    outer.cancel(LONG)
    assert take(said, 2) == ["other stopped", "user stopped"]
    asks.send("late", timeout=DUE)
    assert take(said, 1) == ["late runs"]
    go.send(None, timeout=DUE)
    assert take(said, 2) == ["late stopped", "server stopped"]
    assert task.wait(DUE) is True and outer.join(DUE)


class Pipeline(Scope[Any]):
    """A feeder, told at once, and workers, told once its queue is closed and
    empty: no order of tasks, and no owner that tells them."""

    def __init__(self, owner: Any, queue: Chan[int], done: Chan[int]) -> None:
        super().__init__(owner)
        self.queue, self.done = queue, done
        self.workers = [self.spawn(self.work) for _ in range(2)]
        self.spawn(self.feed)

    def on_cancel(self, cancel: ScopeCancel) -> None:
        for worker in self.workers:
            cancel.hold(worker)

    def feed(self) -> None:
        this_task().stop.wait(DUE)
        for i in range(20):  # what was under way
            self.queue.send(i, timeout=DUE)
        self.queue.close()

    def work(self) -> None:
        with contextlib.suppress(ChanClosedError):
            while True:
                self.done.send(self.queue.recv(DUE, stop=this_task().stop))


def test_a_pipeline_drains_at_its_cancel(rt: Runtime) -> None:
    """Held to their own end: the workers need not be told at all."""
    done: Chan[int] = Chan(None)
    pipeline = Pipeline(rt, Chan(1), done)
    assert pipeline.cancel(LONG).join(DUE)
    assert sorted(done.recv(DUE) for _ in range(20)) == list(range(20))


@contextlib.contextmanager
def owned(
    rt: Runtime, *targets: Target, nested: bool = False
) -> Iterator[tuple[Ordered, Callable[[], Any]]]:
    """An Ordered of a task here that runs on through its stop, or *nested* in
    a Scope of that one, and a waiting task on each of *targets*, held; and
    what ends its owner, as the block's end does."""
    contexts: Chan[TaskContext] = Chan(None)
    over = threading.Event()

    def owner() -> None:
        contexts.send(this_task())
        over.wait(LONG)

    rt.spawn(owner)
    said, context = Said(None), contexts.recv(DUE)
    scope = Ordered(Scope(context) if nested else context)
    for target in targets:
        scope.order[scope.spawn(waits, said, "task", target=target)] = []
    take(said, len(targets))
    try:
        yield scope, over.set
    finally:
        over.set()


def test_one_is_a_level_below_those_it_is_held_with(rt: Runtime) -> None:
    """The owner is level 0: the times of a chain of the same depth."""
    with owned(rt, LOCAL, LOCAL, LOCAL) as (scope, _):
        base, side, top = scope.order
        scope.order[top] = [base, side]
        rt.cancel(ReducedTimeout(5.0))
        cancel = scope.cancels.recv(DUE)
        assert not any(task._t.stop.is_set() for task in scope.order)
        for task in (top, side, base):
            cancel.tell(task)
            assert task.join(DUE)
    given = [task._t.cancelled for task in (base, side, top)]  # Private
    assert [ctx.level for ctx in given] == [1, 1, 2]
    assert [ctx.height for ctx in given] == [2, 2, 1]
    assert given[2].owners == (given[0], given[1])
    chain = a_chain(ReducedTimeout(5.0, kill_timeout=KILL), 3)
    for ctx, like in zip(given, (chain[1], chain[1], chain[2])):
        assert seconds(ctx) == pytest.approx(seconds(like))


@dataclasses.dataclass(frozen=True)
class Heights(TimeoutPolicy):
    """Gives each task the cancel's own time, and keeps the height it has as it
    is asked for."""

    seen: list[tuple[str | None, int]] = dataclasses.field(default_factory=list)

    def give(self, ctx: TimeoutContext) -> float:
        self.seen.append((ctx.name, ctx.height))
        return ctx.requested


def nests(said: Said, scope_type: type[Scope[Any]]) -> None:
    """Own a scope, a *scope_type*, of one task."""
    scope_type(this_task()).spawn(waits, said, "inner", name="inner")
    said.send("top runs", timeout=DUE)  # last: a cancel may come now
    this_task().stop.wait(LONG)


def test_the_height_of_one_held_counts_what_it_owns(rt: Runtime) -> None:
    said, scope = Said(None), Ordered(rt)
    base = scope.spawn(waits, said, "base", name="base")
    top = scope.spawn(nests, said, Scope, name="top")
    scope.order = {base: [], top: [base]}
    assert take(said, 3) == ["base runs", "inner runs", "top runs"]
    policy = Heights(LONG)
    scope.cancel(policy).cancels.recv(DUE).tell(top)
    assert scope.join(DUE)
    assert policy.seen == [("base", 3), ("top", 2), ("inner", 1)]


@pytest.mark.parametrize("scope_type", [Scope, Ordered])
def test_the_height_of_an_owner_counts_its_scopes_tasks(
    rt: Runtime, scope_type: type[Scope[Any]]
) -> None:
    """Also of a scope that is asked only once its owner has its time."""
    said, policy = Said(None), Heights(LONG)
    task = rt.spawn(nests, said, scope_type, name="top")
    assert take(said, 2) == ["inner runs", "top runs"]
    assert task.cancel(policy).join(DUE)
    assert take(said, 1) == ["inner stopped"]
    assert policy.seen == [("top", 2), ("inner", 1)]


def test_one_is_told_once_all_below_it_have_ended(rt: Runtime) -> None:
    """By the runtime, not as the first of them ends."""
    with owned(rt, LOCAL, LOCAL, LOCAL) as (scope, _):
        base, left, right = scope.order
        scope.order = {base: [], left: [base], right: [base]}
        cancel = scope.cancel(LONG).cancels.recv(DUE)
        # Called after the runtime's own hook, so rt-io calls *passed* after
        # what that one had it do
        passed = threading.Event()
        left._when_ended(lambda: rt._call_at(time.monotonic(), passed.set))
        cancel.tell(left)
        assert passed.wait(DUE) and not base._t.stop.is_set()
        cancel.tell(right)
        assert base.join(DUE)


class Site(Scope[Any]):
    """A database and what uses it, stopped in on_cancel() alone."""

    def __init__(self, owner: Any, said: Said) -> None:
        super().__init__(owner)
        self.db = self.spawn(waits, said, "db")
        self.web = self.spawn(waits, said, "web")

    def on_cancel(self, cancel: ScopeCancel) -> None:
        cancel.hold(self.db)
        cancel.hold(self.web, below=[self.db])
        cancel.tell(self.web)


def leaves_a_block(said: Said) -> None:
    with Site(this_task(), said):
        take(said, 2)


def test_a_block_left_ends_its_tasks_in_order() -> None:
    """Its owner is in the block's own join() by then, and can tell none."""
    said = Said(None)
    config = local_config(stop_timeout=LONG, kill_timeout=KILL)
    with Runtime(quiet_lg(), config) as rt:
        ended = rt.spawn(leaves_a_block, said).join(DUE)
        rt.kill()
    assert ended
    assert [said.recv(DUE) for _ in range(2)] == ["web stopped", "db stopped"]


@pytest.mark.parametrize("target", list(Target))
def test_one_never_told_is_killed_at_its_deadline(rt: Runtime, target: Target) -> None:
    """The owner forgets it, or hangs: a join() still ends."""
    said, release = Said(None), Chan[None](None)
    with owned(rt) as (scope, _):
        task = scope.spawn(ignores_stop, said, release, target=target)
        scope.order = {task: []}
        take(said, 1)
        # Not the owner, whose own end would tell it
        scope.cancel(FlatTimeout(0.01, kill_timeout=0.01))
        assert scope.join(DUE)
        assert task._t.stop.is_set() and len(scope.cancels) == 1
        release.send(None, timeout=DUE)  # a thread runs on, lost


def leaves_one(said: Said, go: Chan[None], target: Target) -> None:
    """End at *go*, a task left in a scope of its own."""
    Scope(this_task()).spawn(waits, said, "left", target=target)
    go.recv(LONG)


@pytest.mark.parametrize("target", list(Target))
def test_what_one_held_leaves_is_told_as_it_ends(rt: Runtime, target: Target) -> None:
    """Not at its deadline, too late to stop in order; nor is the cancel kept
    until then."""
    said, go, freed = Said(None), Chan[None](None), threading.Event()
    scope = Ordered(rt)
    task = scope.spawn(leaves_one, said, go, target, target=LOCAL)
    scope.order = {task: []}
    take(said, 1)
    scope.cancel(LONG)
    weakref.finalize(scope.cancels.recv(DUE), freed.set)
    go.send(None, timeout=DUE)
    assert take(said, 1) == ["left stopped"]
    assert freed.wait(DUE)


@pytest.mark.parametrize("nested", [False, True])
def test_one_held_is_told_as_the_owner_ends(rt: Runtime, nested: bool) -> None:
    with owned(rt, LOCAL, nested=nested) as (scope, end):
        (task,) = scope.order
        rt.cancel(LONG)  # not told by its deadline before the join() is over
        assert not task._t.stop.is_set()
        end()
        assert task.join(DUE) and not task.lost


def test_the_owner_keeps_no_cancel_whose_tasks_are_all_told(rt: Runtime) -> None:
    """It may run for long, and cancel many a scope."""
    freed = threading.Event()
    with owned(rt, LOCAL) as (scope, _):
        (task,) = scope.order
        cancel = scope.cancel(LONG).cancels.recv(DUE)
        weakref.finalize(cancel, freed.set)
        cancel.tell(task)
        del cancel
        assert task.join(DUE) and freed.wait(DUE)


@pytest.mark.parametrize("nested", [False, True])
def test_once_the_owner_has_ended_none_is_held(rt: Runtime, nested: bool) -> None:
    """None is left to tell them: on_cancel() is not called."""
    with owned(rt, LOCAL, nested=nested) as (scope, end):
        (task,) = scope.order
        end()
        of = scope._outer() or scope  # Private
        owner = of._owner_task()  # None: it ended and is gone
        assert owner is None or rt._ends_within(owner, DUE)
        rt.cancel(LONG)
        assert task.join(DUE) and len(scope.cancels) == 0


def leaves(said: Said, go: Chan[None], member: Target) -> None:
    """Own a scope that would hold its task; at *go* end, that one running."""
    scope = Ordered(this_task())
    scope.order = {scope.spawn(waits, said, "left", target=member): []}
    go.recv(DUE)


def cancel_ends_all(rt: Runtime) -> bool:
    """Whether every task ends at a cancel, long before its deadline; those
    that do not are killed, for the test to end."""
    ended = rt.cancel(LONG).join(DUE)
    rt.kill()
    return ended


@pytest.mark.parametrize(("owner", "member"), list(itertools.product(Target, Target)))
def test_what_an_ended_owner_left_is_told(
    rt: Runtime, owner: Target, member: Target
) -> None:
    """A worker, which runs on, hears of a cancel through its jobs alone; a
    process task's child stops what is left itself, as its function returns."""
    said, go = Said(None), Chan[None](None)
    task = rt.spawn(leaves, said, go, member, target=owner)
    assert take(said, 1) == ["left runs"]
    go.send(None, timeout=DUE)
    assert task.join(DUE)
    assert cancel_ends_all(rt)


def test_what_a_job_leaves_as_the_cancel_comes_is_told(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Left to its worker while it ran, which then has no job to tell."""
    said, go = Said(None), Chan[None](None)
    job = rt.spawn(leaves, said, go, SCHED, target=SCHED)
    assert take(said, 1) == ["left runs"]
    pass_on = _Mirror._pass_on

    def then_ends(self: _Mirror, cancel: Reach) -> None:
        pass_on(self, cancel)
        go.send(None, timeout=DUE)
        assert job.join(DUE)

    monkeypatch.setattr(_Mirror, "_pass_on", then_ends)
    assert cancel_ends_all(rt)


def hands_over(said: Said, scopes: list[Ordered]) -> None:
    """Make a scope with a task, hand it over, and end."""
    scope = Ordered(this_task())
    scope.spawn(waits, said, "first", target=LOCAL)
    scopes.append(scope)


def spawns_into_one_left(said: Said) -> None:
    """Spawn into a scope whose owner has ended."""
    scopes: list[Ordered] = []
    assert this_task().spawn(hands_over, said, scopes, target=LOCAL).join(DUE)
    scopes[0].spawn(waits, said, "late", target=SCHED)


def test_one_spawned_once_the_owner_had_ended_is_told(rt: Runtime) -> None:
    """The main process has no task of the owner's id any more."""
    said = Said(None)
    job = rt.spawn(spawns_into_one_left, said, target=SCHED)
    assert take(said, 2) == ["first runs", "late runs"]
    assert job.join(DUE)
    assert cancel_ends_all(rt)


def runs_inside(fn: Callable[..., Any], *args: Any) -> Any:
    """What *fn* returns as a LOCAL task of this one: of a child's, the main
    process is not told."""
    return this_task().spawn(fn, *args, target=LOCAL).wait(LONG)


def test_one_whose_owner_the_main_process_does_not_know_is_held(rt: Runtime) -> None:
    """Its child was cancelled, and tells it: it is not told from here first."""
    said, asks, go = Said(None), Chan[str](None), Chan[None](None)
    task = rt.spawn(runs_inside, owns, said, asks, go, SCHED, LOCAL, target=ISOLATED)
    take(said, 4)
    rt.cancel(LONG)
    assert take(said, 2) == ["other stopped", "user stopped"]
    asks.send("late", timeout=DUE)
    assert take(said, 1) == ["late runs"]
    go.send(None, timeout=DUE)
    assert take(said, 2) == ["late stopped", "server stopped"]
    assert task.wait(DUE) is True


def adds_one(said: Said) -> None:
    """Add a task to the scope this one is in, and end."""
    this_task().spawn(waits, said, "added", target=ISOLATED)


def cancels_one_added(said: Said, go: Chan[None], held: bool) -> bool:
    """At *go*, cancel a nested scope whose one task was added from another
    process; with *held*, tell it only once it has been seen to run on. True
    once it has ended."""
    scope = Ordered(Scope(this_task()))
    assert scope.spawn(adds_one, said, target=ISOLATED).join(DUE)
    (added,) = scope.tasks
    scope.order = {added: []} if held else {}
    go.recv(DUE)
    cancel = scope.cancel(LONG).cancels.recv(DUE)
    if held:
        assert not added._t.stop.is_set()  # Private
        cancel.tell(added)
    return scope.join(LONG)


@pytest.mark.parametrize(("maker", "held"), [(ISOLATED, False), (SCHED, True)])
def test_one_added_from_another_process_is_a_nested_scopes_own(
    rt: Runtime, maker: Target, held: bool
) -> None:
    """Told as on_cancel() returns, or held: the scope has no owner itself."""
    said, go = Said(None), Chan[None](None)
    task = rt.spawn(runs_inside, cancels_one_added, said, go, held, target=maker)
    assert take(said, 1) == ["added runs"]
    go.send(None, timeout=DUE)
    assert take(said, 1) == ["added stopped"]
    assert task.wait(DUE) is True


def test_each_cancel_holds_anew_and_the_earliest_deadline_holds(rt: Runtime) -> None:
    said, release = Said(None), Chan[None](None)
    with owned(rt) as (scope, _):
        task = scope.spawn(ignores_stop, said, release, target=LOCAL)
        scope.order = {task: []}
        take(said, 1)
        for timeout in (LONG, DUE, LONG):
            rt.cancel(timeout)
        deadlines = []
        for _ in range(3):
            scope.cancels.recv(DUE).tell(task)
            deadlines.append(task._t.deadline)  # Private
        release.send(None, timeout=DUE)
        assert deadlines[0] > deadlines[1] == deadlines[2]
        assert task.join(DUE)


@pytest.mark.parametrize("target", list(Target))
def test_a_kill_reaches_one_held(rt: Runtime, target: Target) -> None:
    """on_cancel() is not asked."""
    with owned(rt, target) as (scope, _):
        rt.kill()
        assert scope.join(DUE) and len(scope.cancels) == 0


def die() -> None:
    """End the thread this is called on, rt-io here."""
    raise SystemExit


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("held", [False, True], ids=["before", "after"])
def test_one_held_is_told_if_rt_io_dies(held: bool) -> None:
    """Its timer is gone; *held*: the cancel came first."""
    told = False
    with (
        pytest.raises(RuntimeFailedError),
        Runtime(quiet_lg(), local_config()) as rt,
        owned(rt, LOCAL) as (scope, _),
    ):
        (task,) = scope.order
        if held:
            rt.cancel(LONG)
            scope.cancels.recv(DUE)
        assert rt._io is not None  # Private
        rt._io.call_soon(die)
        told = task._t.stop.wait(DUE)
    assert told


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_join_waiting_for_one_held_ends_if_rt_io_dies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure gives it its deadline once the join() has looked for one."""
    said, release = Said(None), Chan[None](None)
    rt = Runtime(quiet_lg(), local_config())
    rt.start()
    scope = Ordered(rt)
    task = scope.spawn(ignores_stop, said, release, target=LOCAL)
    scope.order = {task: []}
    take(said, 1)
    rt.cancel(LONG)
    wait, io = rt._ends_within, rt._io  # Private
    assert io is not None

    def dies_meanwhile(t: Any, timeout: float | None) -> bool:
        io.call_soon(die)
        return wait(t, timeout)

    monkeypatch.setattr(rt, "_ends_within", dies_meanwhile)
    monkeypatch.setattr(rt, "_end_policy", FlatTimeout(0.0, kill_timeout=0.0))
    try:
        with pytest.raises(RuntimeFailedError):
            rt.join(DUE)
        assert task._t.lost
    finally:
        release.send(None, timeout=DUE)  # its thread still runs


class Fails(Ordered):
    """Raises *error* once it has held its tasks."""

    error: BaseException = RuntimeError("no idea")

    def on_cancel(self, cancel: ScopeCancel) -> None:
        super().on_cancel(cancel)
        raise self.error


def test_an_on_cancel_that_fails_holds_none(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt.lg, "warning", warning := MagicMock())
    scope = Fails(rt)
    task = scope.spawn(waits, Said(None), "task", target=LOCAL)
    scope.order = {task: []}
    rt.cancel(LONG)
    assert task.join(DUE)
    warning.assert_called_once()
    assert warning.call_args.args == ("on_cancel failed",)
    scope.cancels.recv(DUE).tell(task)  # told already: nothing


def test_an_interrupt_in_on_cancel_leaves_none_uncancelled(rt: Runtime) -> None:
    scope = Fails(rt)
    scope.error = KeyboardInterrupt()
    task = scope.spawn(waits, Said(None), "task", target=LOCAL)
    scope.order = {task: []}
    beside = rt.spawn(waits, Said(None), "beside", target=LOCAL)
    with pytest.raises(KeyboardInterrupt):
        rt.cancel(LONG)
    assert task.join(DUE) and beside.join(DUE)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_one_held_is_told_if_an_on_cancel_raises_as_rt_io_dies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another scope's, past Exception: both that and the failure are logged."""
    rt = Runtime(quiet_lg(), local_config())
    monkeypatch.setattr(rt.lg, "warning", warning := MagicMock())
    monkeypatch.setattr(rt.lg, "error", error := MagicMock())
    rt.start()
    fails, scope = Fails(rt), Ordered(rt)
    fails.error = SystemExit()
    for each in (fails, scope):
        each.order = {each.spawn(waits, Said(None), "task", target=LOCAL): []}
    assert rt._io is not None  # Private
    rt._io.call_soon(die)
    try:
        with pytest.raises(RuntimeFailedError):
            rt.join(DUE)
        warning.assert_called_once()
        assert warning.call_args.kwargs["extra"] == {"exception": fails.error}
        error.assert_called_once()
        assert error.call_args.args == ("runtime failed",)
    finally:
        rt.kill()


class Asks(Scope[Any]):
    """Calls *ask* with its cancel."""

    ask: Callable[[ScopeCancel], object]

    def on_cancel(self, cancel: ScopeCancel) -> None:
        self.ask(cancel)


def test_what_cannot_be_held_is_refused(rt: Runtime) -> None:
    scope, said = Asks(rt), Said(None)
    kept: list[ScopeCancel] = []
    one, two = (scope.spawn(waits, said, "own", target=LOCAL) for _ in range(2))
    other = rt.spawn(waits, said, "other", target=LOCAL)

    def ask(cancel: ScopeCancel) -> None:
        kept.append(cancel)
        cancel.hold(one)
        for task, below, why in (
            (other, [], "is not one of the scope's own tasks"),
            (one, [], "is held already"),
            (two, [other], "given as below=, is not held"),
            (two, [two], "given as below=, is not held"),
        ):
            with pytest.raises(ValueError, match=why):
                cancel.hold(task, below=below)
        cancel.tell(one)  # once this returns

    scope.ask = ask
    assert scope.cancel(LONG).join(DUE)
    # on_cancel() did not raise: that would be logged, and hold none
    assert len(kept) == 1 and list(kept[0]._held) == [one]  # Private
    with pytest.raises(RuntimeError, match="has returned"):
        kept[0].hold(two)


@pytest.mark.parametrize("empty", [False, True])
def test_a_cancelled_scope_takes_no_more_tasks(rt: Runtime, empty: bool) -> None:
    """Though those it holds run on, and one with none to hold was not asked."""
    scope = Ordered(rt)
    if not empty:
        scope.order = {scope.spawn(waits, Said(None), "task", target=LOCAL): []}
    rt.cancel(LONG)
    with pytest.raises((StoppedError, NotRunningError)):
        scope.spawn(waits, Said(None), "late", target=LOCAL)
    for task in scope.order:
        assert not task._t.stop.is_set()
        scope.cancels.recv(DUE).tell(task)


def spawns_beside(said: Said, go: Chan[None]) -> None:
    """At *go*, spawn a task into the scope this one is in; say if refused."""
    said.send("spawner runs", timeout=DUE)
    go.recv(LONG)
    try:
        this_task().spawn(waits, said, "sibling", target=LOCAL)
    except (StoppedError, NotRunningError):
        said.send("refused", timeout=DUE)
    this_task().stop.wait(LONG)
    said.send("spawner stopped", timeout=DUE)


def owns_a_spawner(
    said: Said, go: Chan[None], tell: Chan[None], member: Target, cancels: bool
) -> bool:
    """Hold a task that spawns beside itself until *tell*; with *cancels*,
    cancel its scope here."""
    scope = Ordered(this_task())
    task = scope.spawn(spawns_beside, said, go, target=member)
    scope.order = {task: []}
    said.send("owner runs", timeout=DUE)  # a cancel may come now
    if cancels:
        scope.cancel(LONG)
    cancel = scope.cancels.recv(LONG)
    said.send("cancelled", timeout=DUE)
    tell.recv(LONG)
    cancel.tell(task)
    return scope.join(DUE)


# An ISOLATED owner's LOCAL member is to meet a cancel from outside: there, only
# the tree's mark on the scope (Tree.close()) has the spawn refused
@pytest.mark.parametrize(
    ("owner", "member", "by"),
    [
        (owner, member, ("runtime", "owner", "scope")[(i - i // 3) % 3])
        for i, owner, member in PLACES
    ],
)
def test_one_held_adds_none_to_its_scope(
    rt: Runtime, owner: Target, member: Target, by: str
) -> None:
    """Refused, or told at once: only what it owns may still come."""
    said, go, tell = Said(None), Chan[None](None), Chan[None](None)
    args = (said, go, tell, member, by == "scope")
    task = rt.spawn(owns_a_spawner, *args, target=owner)
    started = ["owner runs", "spawner runs"]
    if by == "scope":
        assert take(said, 3) == ["cancelled", *started]
    else:
        assert take(said, 2) == started
        (rt if by == "runtime" else task).cancel(LONG)
        assert take(said, 1) == ["cancelled"]
    go.send(None, timeout=DUE)
    heard = [said.recv(DUE)]
    while heard[-1] not in ("refused", "sibling stopped"):
        heard.append(said.recv(DUE))
    assert "spawner stopped" not in heard
    tell.send(None, timeout=DUE)
    while said.recv(DUE) != "spawner stopped":
        pass
    assert task.wait(DUE) is True


def test_one_spawned_as_the_cancel_comes_is_told(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """on_cancel() did not see it, and the cancel's walk was over."""
    with owned(rt, LOCAL) as (scope, _):
        (held,) = scope.order
        check, owner = scope._check_open, scope._owner_task()  # Private
        assert owner is not None

        def passes_then_cancelled() -> None:
            check()
            rt._cancel_below(owner, rt._new_cancel(LONG))

        monkeypatch.setattr(scope, "_check_open", passes_then_cancelled)
        late = scope.spawn(waits, Said(None), "late", target=LOCAL)
        assert late.join(DUE) and not held._t.stop.is_set()
        scope.cancels.recv(DUE).tell(held)
        assert held.join(DUE)


def test_a_join_does_not_tell_one_held(rt: Runtime) -> None:
    """It cancels what no cancel reached, which this one is not."""
    with owned(rt, LOCAL) as (scope, _):
        (task,) = scope.order
        rt.cancel(LONG)
        assert not rt.join(0.0)
        assert not task._t.stop.is_set()
        scope.cancels.recv(DUE).tell(task)
        assert task.join(DUE)


@pytest.mark.parametrize("member", list(Target))
def test_what_a_task_owns_is_a_level_below_it_in_any_process(
    rt: Runtime, member: Target
) -> None:
    """As the runtime has it, which holds the scope a task made in a child."""
    said, asks = Said(None), Chan[str](None)
    scope: Scope = Scope(rt)
    scope.spawn(serves, said, asks, ISOLATED, target=member)
    asks.send("owned", timeout=DUE)
    assert take(said, 2) == ["owned runs", "server runs"]
    server, owned = scope.tasks
    scope.cancel(ReducedTimeout(5.0))
    assert scope.join(DUE)
    assert [t._t.cancelled.level for t in (server, owned)] == [0, 1]
