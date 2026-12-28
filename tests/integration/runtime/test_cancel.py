# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel's timeout: what each task it reaches is given, a level down per
owner, and the kill of one still running at its deadline."""

from __future__ import annotations

import dataclasses
import math
import threading
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    FlatTimeout,
    NotRunningError,
    Pool,
    ReducedTimeout,
    Runtime,
    Scope,
    ScopeCancel,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskState,
    TimeoutContext,
    TimeoutPolicy,
    this_task,
)
from appinfra.runtime.chan.io import Timer
from appinfra.runtime.core.cancel.reach import set_heights
from appinfra.runtime.core.cancel.tree import Tree
from appinfra.runtime.core.task import TaskContext, _Task
from tests.helpers.lg import quiet_lg
from tests.helpers.reach import seconds
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# The config's kill_timeout: what a cancel given none of its own carries
KILL = 1.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config(stop_timeout=3.0, kill_timeout=KILL))
    runtime.start()
    yield runtime
    runtime.cancel().join()


def nest(spawned: Chan[Task], depth: int) -> bool:
    """Spawn this again in a scope this task owns, *depth* levels down, each
    sent on *spawned*; then wait for the task's stop."""
    if depth > 1:
        me = this_task()
        spawned.send(me.spawn(nest, spawned, depth - 1, scope=Scope(me)))
    return this_task().stop.wait(DUE)


def a_chain(rt: Runtime, depth: int) -> list[Task]:
    """*depth* tasks, each the owner of the scope the next is in, waiting."""
    spawned: Chan[Task] = Chan(None)
    tasks = [rt.spawn(nest, spawned, depth)]
    tasks.extend(spawned.recv(DUE) for _ in range(depth - 1))
    return tasks


def stubborn(entered: threading.Event, release: threading.Event) -> str:
    """Signal *entered*, then wait for *release*, deaf to the task's stop."""
    entered.set()
    release.wait(DUE)
    return "released"


def ended_on_its_stop(task: Task) -> bool:
    """True once *task* has ended on its stop: its call returned True, or the
    stop came before the call began, which then never did."""
    try:
        return task.wait(DUE) is True
    except StoppedError:
        return True


def test_each_level_down_gets_its_share(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(ReducedTimeout(10.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    given = [seconds(task._t.cancelled) for task in tasks]  # Private
    # A level's timeout and kill_timeout together are 0.7 of its owner's
    # timeout, split 10:1 as the cancel's are: 7/11 of each
    step = 0.7 * 10.0 / (10.0 + KILL)
    timeouts, kills = zip(*given)
    assert timeouts == pytest.approx([10.0, 10.0 * step, 10.0 * step**2])
    assert kills == pytest.approx([KILL, KILL * step, KILL * step**2])
    deadlines = [task._t.deadline for task in tasks]  # Private
    assert deadlines[0] - deadlines[1] == pytest.approx(10.0 * (1 - step))
    assert deadlines[0] - deadlines[2] == pytest.approx(10.0 * (1 - step**2))


def test_a_flat_policy_gives_every_level_the_same(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(FlatTimeout(2.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    given = [seconds(task._t.cancelled) for task in tasks]  # Private
    assert given == [(2.0, KILL)] * 3


@dataclasses.dataclass(frozen=True)
class Asked(TimeoutPolicy):
    """Gives each task the cancel's own time, and keeps what it was asked, with
    the height then; *first* is called as it is first asked."""

    asked: ClassVar[list[TimeoutContext]] = []
    heights: ClassVar[list[int]] = []
    lock: ClassVar[Any] = None
    first: ClassVar[list[Callable[[], object]]] = []

    def give(self, ctx: TimeoutContext) -> float:
        assert self.lock.acquire(timeout=DUE), "asked under the runtime's lock"
        self.lock.release()
        self.asked.append(ctx)
        self.heights.append(ctx.height)
        if self.first:
            self.first.pop()()
        return ctx.requested


@pytest.fixture
def asked(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> type[Asked]:
    """Asked, none asked yet, for the lock of *rt*."""
    for kept in ("asked", "heights", "first"):
        monkeypatch.setattr(Asked, kept, [])
    monkeypatch.setattr(Asked, "lock", rt._lock)  # Private
    return Asked


def test_a_policy_is_asked_for_each_task_an_owner_first(
    rt: Runtime, asked: type[Asked]
) -> None:
    """With where each is, and off the runtime's lock: it is anyone's code."""
    tasks = a_chain(rt, 3)
    tasks[0].cancel(asked(5.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    assert [ctx.level for ctx in asked.asked] == [0, 1, 2]
    assert asked.heights == [3, 2, 1]
    assert [ctx.name for ctx in asked.asked] == [task.name for task in tasks]
    assert {ctx.kind for ctx in asked.asked} == {TaskKind.THREAD}
    assert asked.asked[2].owners[0] is asked.asked[1]


def joins(rt: Runtime, task: Task) -> Task:
    """Another task in the scope *task* is in, its spawn past the scope's
    check as a cancel comes: held all the same."""
    scope = task._t.held_by  # Private, as the two next
    assert isinstance(scope, Scope)

    def spawn(name: str | None) -> Task:
        return rt._spawn_for(scope, nest, (Chan(None), 1), name, None, None, None)

    return scope._hold(spawn, None, spawned=True)


def test_an_owner_is_asked_with_its_height_whatever_joins_it(
    rt: Runtime, asked: type[Asked], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that joins between the walk and the heights is cancelled too."""
    tasks = a_chain(rt, 2)
    late: list[Task] = []

    def heights(contexts: list[TimeoutContext]) -> None:
        if not late:
            late.append(joins(rt, tasks[1]))
        set_heights(contexts)

    monkeypatch.setattr("appinfra.runtime.core.cancel.tree.set_heights", heights)
    tasks[0].cancel(asked(5.0))
    assert all(ended_on_its_stop(task) for task in [*tasks, *late])
    assert [h for ctx, h in zip(asked.asked, asked.heights) if not ctx.level] == [2]
    assert given_time(late[0]) == (1, (5.0, KILL))


def test_a_task_spawned_as_the_policy_is_asked_is_cancelled(
    rt: Runtime, asked: type[Asked]
) -> None:
    """The scope takes tasks until the cancel has reached it."""
    tasks = a_chain(rt, 2)
    scope = tasks[1]._t.held_by  # Private
    late: list[Task] = []
    asked.first.append(lambda: late.append(scope.spawn(nest, Chan(None), 1)))
    tasks[0].cancel(asked(5.0))
    assert late, "the spawn was refused"
    assert all(ended_on_its_stop(task) for task in [*tasks, *late])
    assert given_time(late[0]) == (1, (5.0, KILL))


def test_a_runtimes_cancel_refuses_a_spawn_once_it_has_reached_the_owner(
    rt: Runtime, asked: type[Asked]
) -> None:
    """The runtime's own at once; one in a task's scope once that task is
    cancelled, and what came before is cancelled with it."""
    tasks = a_chain(rt, 2)
    scope = tasks[1]._t.held_by  # Private
    late: list[Task] = []

    def meanwhile() -> None:
        with pytest.raises(NotRunningError):
            rt.spawn(nest, Chan(None), 1)
        late.append(scope.spawn(nest, Chan(None), 1))

    asked.first.append(meanwhile)
    rt.cancel(asked(5.0))
    assert late, "the spawn was refused"
    with pytest.raises(StoppedError):
        scope.spawn(nest, Chan(None), 1)
    assert all(ended_on_its_stop(task) for task in [*tasks, *late])
    assert given_time(late[0]) == (1, (5.0, KILL))


class Pauses(Scope[Any]):
    """Calls *pause* as a cancel has come to it, and has told no task yet."""

    pause: Callable[[ScopeCancel], object] = staticmethod(lambda _: None)

    def on_cancel(self, cancel: ScopeCancel) -> None:
        self.pause(cancel)


class Refused:
    """The call of a task that spawns another as a cancel is under way."""

    def __init__(self) -> None:
        self.owns: Chan[Pauses] = Chan(None)
        self.go = threading.Event()
        self.ended = False

    def __call__(self, on: Runtime | Scope | None, own: bool = False) -> None:
        """Spawn through *on*, else into a scope of the task's own if *own*,
        else beside the task."""
        me = this_task()
        scope = Pauses(me)
        scope.spawn(nest, Chan(None), 1)  # its on_cancel() is called for a task
        self.owns.send(scope)
        assert self.go.wait(DUE) and not me.stop.is_set()
        (scope if own else on or me).spawn(nest, Chan(None), 1)

    def meanwhile(self, task: Task) -> None:
        """Have it spawn, and *task*, itself or one that waits for it, end."""
        self.go.set()
        self.ended = task.join(DUE)


def waits_for(refused: Refused) -> None:
    this_task().spawn(refused, None).wait(DUE)


@pytest.mark.parametrize(
    ("cancels", "waits"),
    [("task", False), ("scope", False), ("scope", True)]
    + [("runtime", False), ("runtime", True)],
)
def test_one_refused_a_spawn_before_its_stop_is_set_is_stopped(
    rt: Runtime, asked: type[Asked], cancels: str, waits: bool
) -> None:
    """And cancelled, for its TaskDone. So is one that waits for it, by what
    cancels them both."""
    scope, refused, done = Scope(rt), Refused(), Chan[TaskDone](1)
    call = (waits_for, refused) if waits else (refused, None, cancels == "task")
    task = scope.spawn(*call, done=done)
    own = refused.owns.recv(DUE)
    if cancels == "task":  # its scope is open until the policy has answered
        own.pause = lambda _: refused.meanwhile(task)
    else:
        asked.first.append(lambda: refused.meanwhile(task))
    {"task": task, "scope": scope, "runtime": rt}[cancels].cancel(asked(5.0))
    assert refused.ended and task.state is TaskState.STOPPED
    assert done.recv(DUE).cancelled


def owns_two(scopes: Chan[Scope]) -> bool:
    me = this_task()
    for _ in range(2):
        scopes.send(Scope(me))
    return me.stop.wait(DUE)


@pytest.mark.parametrize("cancels", ["owner", "runtime"])
def test_so_is_one_that_came_once_the_cancel_had_begun(
    rt: Runtime, asked: type[Asked], cancels: str
) -> None:
    """Refused by the runtime, before its cancel has reached the owner of the
    task's scope, or by another scope of that owner, which has been reached."""
    scopes: Chan[Scope] = Chan(None)
    refused, late = Refused(), list[Task]()
    owner = rt.spawn(owns_two, scopes)
    scope, other = scopes.recv(DUE), scopes.recv(DUE)
    scope.spawn(nest, Chan(None), 1)

    def comes() -> None:
        late.append(scope.spawn(refused, rt if cancels == "runtime" else other))
        refused.owns.recv(DUE)
        if cancels == "runtime":
            refused.meanwhile(late[0])

    # Asked for the owner and its task, the last first here, then for this one
    asked.first[:] = [lambda: None, comes]
    if cancels == "owner":
        asked.first.insert(0, lambda: refused.meanwhile(late[0]))
    {"owner": owner, "runtime": rt}[cancels].cancel(asked(5.0))
    assert refused.ended and late[0].state is TaskState.STOPPED


def cancels_around() -> tuple[bool, TaskState]:
    """Cancel a scope that holds a task in a nested scope alone."""
    scope, refused = Scope(this_task()), Refused()
    task = Scope(scope).spawn(refused, None, target=Target.LOCAL)
    refused.owns.recv(DUE)
    Asked.lock = threading.Lock()  # in this child alone
    Asked.first.append(lambda: refused.meanwhile(task))
    scope.cancel(Asked(5.0))
    return refused.ended, task.state


def test_so_is_one_in_a_nested_scope_of_a_child(rt: Runtime) -> None:
    ended = rt.spawn(cancels_around, target=Target.ISOLATED).wait(DUE)
    assert ended == (True, TaskState.STOPPED)


@pytest.mark.parametrize("kills", ["scope", "runtime"])
def test_so_is_one_a_kill_is_to_reach_that_no_on_cancel_holds_up(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch, kills: str
) -> None:
    scope, refused, marked = Pauses(rt), Refused(), Tree._killed
    task = scope.spawn(refused, None)
    refused.owns.recv(DUE)

    def killed(tree: Tree, walk: Any) -> Any:
        if not refused.ended:
            refused.meanwhile(task)
        return marked(tree, walk)

    monkeypatch.setattr(Tree, "_killed", killed)
    {"scope": scope, "runtime": rt}[kills].kill()
    assert refused.ended and task.state is TaskState.STOPPED


@pytest.mark.parametrize("held", [False, True], ids=["elsewhere", "held"])
def test_one_no_stop_comes_to_fails_when_refused_a_spawn(
    rt: Runtime, held: bool
) -> None:
    """By another runtime, cancelled, or by a scope whose cancel it is held from."""
    if held:
        scope, refused = Pauses(rt), Refused()
        task = scope.spawn(refused, None)
        refused.owns.recv(DUE)
        scope.pause = lambda cancel: (cancel.hold(task), refused.meanwhile(task))
        scope.cancel(5.0)
        assert refused.ended
    else:
        with Runtime(rt.lg, local_config()) as other:
            other.cancel()
            task = rt.spawn(other.spawn, nest, Chan(None), 1)
            assert task.join(DUE)
    assert task.state is TaskState.FAILED


def test_an_owner_is_asked_once_whatever_joins_it_meanwhile(
    rt: Runtime, asked: type[Asked]
) -> None:
    tasks = a_chain(rt, 2)
    late: list[Task] = []
    asked.first.append(lambda: late.append(joins(rt, tasks[1])))
    tasks[0].cancel(asked(5.0))
    assert all(ended_on_its_stop(task) for task in [*tasks, *late])
    assert given_time(late[0]) == (1, (5.0, KILL))
    assert [ctx.level for ctx in asked.asked] == [0, 1, 1]


def test_a_scopes_cancel_began_once_for_a_task_that_joins_later(rt: Runtime) -> None:
    scope: Scope = Scope(rt)
    first = scope.spawn(nest, Chan(None), 1)
    scope.cancel(FlatTimeout(5.0))
    late = joins(rt, first)
    assert ended_on_its_stop(first) and ended_on_its_stop(late)
    assert late._t.cancelled.began == first._t.cancelled.began  # Private


@pytest.mark.parametrize("emptied", [False, True], ids=["held", "emptied"])
def test_a_task_that_joins_late_is_due_with_its_owner(
    rt: Runtime, emptied: bool
) -> None:
    """Also in a scope the owner's cancel did not find, as it held no task."""
    owner, first = a_chain(rt, 2)
    if emptied:
        assert first.cancel().join(DUE)
    owner.cancel(FlatTimeout(100.0))
    late = joins(rt, first)
    assert ended_on_its_stop(owner) and ended_on_its_stop(late)
    assert late._t.deadline == owner._t.deadline  # Private


def test_a_task_that_joins_late_is_due_with_its_scope(rt: Runtime) -> None:
    scope: Scope = Scope(rt)
    first = scope.spawn(nest, Chan(None), 1)
    scope.cancel(FlatTimeout(100.0))
    late = joins(rt, first)
    assert ended_on_its_stop(first) and ended_on_its_stop(late)
    assert late._t.deadline == first._t.deadline  # Private


def test_a_task_that_joins_past_the_deadline_is_due_at_once(rt: Runtime) -> None:
    """Not before: a join would count its kill_timeout from then."""
    scope: Scope = Scope(rt)
    first = scope.spawn(nest, Chan(None), 1)
    scope.cancel(FlatTimeout(0.0))
    assert first.join(DUE)
    joined = time.monotonic()
    late = joins(rt, first)
    assert late.join(DUE)
    assert joined <= late._t.deadline <= time.monotonic()  # Private


@pytest.mark.parametrize("scoped", [False, True], ids=["task", "scope"])
def test_a_deadline_past_once_the_policy_answers_is_now(
    rt: Runtime, asked: type[Asked], scoped: bool
) -> None:
    """Not before the policy was asked, however long it took."""
    scope: Scope = Scope(rt)
    task = scope.spawn(nest, Chan(None), 1)
    at: list[float] = []
    asked.first.append(lambda: at.append(time.monotonic()))
    (scope if scoped else task).cancel(asked(0.0, kill_timeout=0.0))
    assert task.join(DUE)
    assert at[0] <= task._t.deadline <= time.monotonic()  # Private


def test_leaving_a_cancelled_scope_goes_on_with_its_cancel(
    rt: Runtime, asked: type[Asked]
) -> None:
    entered, release = threading.Event(), threading.Event()
    with Scope(rt) as scope:
        scope.spawn(stubborn, entered, release)
        assert entered.wait(DUE)
        scope.cancel(asked(5.0))
        asked.first.append(release.set)  # as the block is left
    first, again = asked.asked
    assert again.began == first.began


def given_time(task: Task) -> tuple[int, tuple[float, float]]:
    """The level the first cancel reached *task* at, and the time it gave."""
    ctx = task._t.cancelled  # Private
    assert ctx is not None
    return ctx.level, seconds(ctx)


def test_a_policy_is_asked_off_the_lock_for_a_task_that_owns_nothing(
    rt: Runtime, asked: type[Asked]
) -> None:
    task = a_chain(rt, 1)[0]
    task.cancel(asked(math.inf))  # no deadline: a kill would set its stop too
    assert ended_on_its_stop(task)
    assert [ctx.level for ctx in asked.asked] == [0]


def test_a_task_has_no_cancel_before_it_has_its_deadline(
    rt: Runtime, asked: type[Asked]
) -> None:
    """Another cancel, as the policy is asked, would send its process the one
    it has, without the seconds left."""
    scope: Scope = Scope(rt)
    task = scope.spawn(nest, Chan(None), 1)
    t = task._t  # Private
    seen: list[object] = []
    asked.first.append(lambda: seen.extend([t.cancelled, t.cancel_to_send()]))
    scope.cancel(asked(5.0))
    assert seen == [None, None]
    assert ended_on_its_stop(task)
    assert t.cancelled is not None and t.cancel_to_send().timeout <= 5.0


def interrupt() -> None:
    raise KeyboardInterrupt


@pytest.mark.parametrize("depth", [1, 2], ids=["alone", "owner"])
def test_an_interrupt_as_its_policy_is_asked_leaves_no_task_uncancelled(
    rt: Runtime, asked: type[Asked], depth: int
) -> None:
    """The policy is asked no more, and the interrupt raised at the end."""
    tasks = a_chain(rt, depth)
    asked.first.append(interrupt)
    with pytest.raises(KeyboardInterrupt):
        tasks[0].cancel(asked(math.inf))
    assert all(ended_on_its_stop(task) for task in tasks)
    assert len(asked.asked) == 1


@pytest.mark.parametrize("joining", [False, True], ids=["held", "joins"])
def test_an_interrupt_as_a_scopes_policy_is_asked_leaves_no_task_uncancelled(
    rt: Runtime, asked: type[Asked], joining: bool
) -> None:
    """As the policy is asked for the second task: one held already, or one
    that joined as it was asked for the first."""
    scope: Scope = Scope(rt)
    tasks = [scope.spawn(nest, Chan(None), 1) for _ in range(1 if joining else 3)]

    def join() -> None:
        if joining:
            tasks.append(joins(rt, tasks[0]))

    asked.first.extend([interrupt, join])  # the last first
    with pytest.raises(KeyboardInterrupt):
        scope.cancel(asked(math.inf))
    assert all(ended_on_its_stop(task) for task in tasks)


@dataclasses.dataclass(frozen=True)
class Broken(TimeoutPolicy):
    """Fails for every task."""

    def give(self, ctx: TimeoutContext) -> float:
        raise RuntimeError("no idea")


def test_a_cancel_whose_policy_fails_still_stops_every_task(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the cancel's own time, within each owner's; logged once."""
    warning = MagicMock()
    monkeypatch.setattr(rt.lg, "warning", warning)
    tasks = a_chain(rt, 3)
    tasks[0].cancel(Broken(5.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    totals = [sum(seconds(task._t.cancelled)) for task in tasks]  # Private
    assert totals == pytest.approx([6.0, 5.0, 25 / 6])
    warning.assert_called_once()
    assert warning.call_args.args == ("timeout policy failed",)
    assert str(warning.call_args.kwargs["extra"]["exception"]) == "no idea"


def given_by(task: Task) -> TimeoutPolicy:
    """The policy of the first cancel to reach *task*, which got its time."""
    ctx = task._t.cancelled  # Private
    assert ctx is not None and ctx.level == 0
    assert seconds(ctx) == (ctx.policy.timeout, ctx.policy.kill_timeout)
    return ctx.policy


def test_seconds_and_none_are_reduced(rt: Runtime) -> None:
    given, default = a_chain(rt, 1)[0], a_chain(rt, 1)[0]
    given.cancel(2.0)
    default.cancel()
    assert given_by(given) == ReducedTimeout(2.0, kill_timeout=KILL)
    # The config's stop_timeout; either way with its kill_timeout
    assert given_by(default) == ReducedTimeout(3.0, kill_timeout=KILL)


def test_a_context_tells_what_the_cancel_overrides(rt: Runtime) -> None:
    """The policy of a cancel() given nothing, next to the cancel's own."""
    tasks = a_chain(rt, 2)
    tasks[0].cancel(FlatTimeout(10.0))
    for task in tasks:
        ctx = task._t.cancelled  # Private
        assert ctx is not None and ctx.policy == FlatTimeout(10.0, kill_timeout=KILL)
        assert ctx.default == ReducedTimeout(3.0, kill_timeout=KILL)


def test_seconds_and_none_take_the_configs_share() -> None:
    config = local_config(stop_timeout=3.0, stop_share=0.5, kill_timeout=KILL)
    with Runtime(quiet_lg(), config) as rt:
        given, default = a_chain(rt, 1)[0], a_chain(rt, 1)[0]
        given.cancel(2.0)
        default.cancel()
        assert given_by(given) == ReducedTimeout(2.0, 0.5, kill_timeout=KILL)
        assert given_by(default) == ReducedTimeout(3.0, 0.5, kill_timeout=KILL)


def test_one_still_running_at_its_deadline_is_killed(rt: Runtime) -> None:
    """A thread, which nothing ends, is lost by the kill."""
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    try:
        assert entered.wait(DUE)
        assert task.cancel(0).join(DUE)
        assert task.lost
    finally:
        release.set()


def test_no_deadline_never_kills(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    assert entered.wait(DUE)
    task.cancel(math.inf)
    assert task._t.deadline == math.inf  # Private: no timer was set
    release.set()
    assert task.wait(DUE) == "released"


def test_the_earliest_deadline_holds(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    try:
        assert entered.wait(DUE)
        task.cancel(100.0)
        first = task._t.deadline  # Private
        task.cancel(1000.0)
        assert task._t.deadline == first
        # The first kept
        assert given_by(task) == ReducedTimeout(100.0, kill_timeout=KILL)
        task.cancel(0)
        assert task.join(DUE) and task.lost
    finally:
        release.set()


def test_cancels_with_one_timeout_arm_one_timer(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each a later deadline than the one armed: none wakes rt-io again."""
    entered, release = threading.Event(), threading.Event()
    tasks = [rt.spawn(stubborn, entered, release) for _ in range(20)]
    io = rt._io  # Private
    assert io is not None
    armed: list[float] = []
    call_at = io.call_at

    def counted(at: float, fn: Callable[[], None]) -> Timer:
        armed.append(at)
        return call_at(at, fn)

    monkeypatch.setattr(io, "call_at", counted)
    try:
        for task in tasks:
            task.cancel(100.0)
        assert len(armed) == 1
    finally:
        release.set()
    assert all(task.join(DUE) for task in tasks)


def test_a_spawn_racing_its_owners_cancel_is_reached(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task held in a scope of the owner as the owner's cancel begins: the
    cancel reaches it, or its spawn sees the cancel."""
    contexts: Chan[TaskContext] = Chan(1)

    def owner() -> bool:
        contexts.send(this_task())
        return this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    context = contexts.recv(DUE)
    spawned: list[Task] = []
    cancel_one = Tree._cancel_one

    def spawn_first(self: Tree, t: _Task, cancel: Any) -> bool:
        if not spawned:  # another thread's spawn, as the cancel begins
            spawned.append(rt.spawn(nest, Chan(None), 1, scope=Scope(context)))
        return cancel_one(self, t, cancel)

    monkeypatch.setattr(Tree, "_cancel_one", spawn_first)  # Private
    owning.cancel()
    assert owning.wait(DUE) is True
    assert ended_on_its_stop(spawned[0])


def test_an_interrupt_in_a_cancel_leaves_none_beneath_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interrupt is raised once every task reached is cancelled."""
    spawned: Chan[Task] = Chan(None)

    def owner() -> bool:
        scope = Scope(this_task())
        for _ in range(2):
            spawned.send(rt.spawn(nest, Chan(None), 1, scope=scope))
        return this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    tasks = [spawned.recv(DUE) for _ in range(2)]
    cancel = Tree._cancel

    def interrupted(self: Tree, t: _Task) -> None:
        if t is owning._t:  # Private
            raise KeyboardInterrupt
        cancel(self, t)

    monkeypatch.setattr(Tree, "_cancel", interrupted)  # Private
    try:
        with pytest.raises(KeyboardInterrupt):
            owning.cancel(math.inf)
        assert all(ended_on_its_stop(task) for task in tasks)
    finally:
        monkeypatch.undo()
        owning.cancel(0)
    assert owning.join(DUE)


def test_a_pending_task_a_cancel_reached_is_never_called(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's slot, freed as its cancel runs, ends the owner's pending
    task without its call: the cancel reached that task first."""
    called = threading.Event()
    spawned: Chan[Task] = Chan(1)
    pool = Pool(rt, 1)

    def owner() -> bool:
        spawned.send(pool.spawn(called.set, scope=Scope(this_task())))
        return this_task().stop.wait(DUE)

    owning = pool.spawn(owner)
    pending = spawned.recv(DUE)
    cancel = Tree._cancel

    def slot_passed_first(self: Tree, t: _Task) -> None:
        cancel(self, t)
        if t is owning._t:  # Private: before the pending task's own cancel
            assert wait_until(lambda: pending._t.id not in rt._pending, DUE)

    monkeypatch.setattr(Tree, "_cancel", slot_passed_first)  # Private
    owning.cancel()
    with pytest.raises(StoppedError):
        pending.wait(DUE)
    assert not called.is_set()


def held_outside_its_tree(rt: Runtime, scope: Scope) -> Task:
    """nest(), held by *scope* as it is, spawned on *rt* outside its tree."""

    def spawn(name: str | None) -> Task:
        return rt.spawn(nest, Chan(None), 1, name=name)

    return scope._hold(spawn, None)  # Private


def test_an_interrupt_in_a_scopes_cancel_leaves_none_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks the tree does not hold too: the interrupt is raised once each
    is cancelled."""
    scope = Scope(rt)
    first, second = (held_outside_its_tree(rt, scope) for _ in range(2))
    cancel_as = Task._cancel_as

    def interrupted(self: Task, cancel: Any) -> None:
        if self is second:  # the latest: cancelled first
            raise KeyboardInterrupt
        cancel_as(self, cancel)

    monkeypatch.setattr(Task, "_cancel_as", interrupted)  # Private
    try:
        with pytest.raises(KeyboardInterrupt):
            scope.cancel()
        assert ended_on_its_stop(first)
    finally:
        monkeypatch.undo()
        second.cancel(0)
    assert second.join(DUE)


def test_an_interrupt_in_a_scopes_cancel_of_its_tree_leaves_none_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tasks the tree holds too: one whose cancel raises still lets the
    cancel reach those the tree does not hold."""
    scope = Scope(rt)
    in_tree = rt.spawn(nest, Chan(None), 1, scope=scope)
    outside = held_outside_its_tree(rt, scope)
    cancel = Tree._cancel

    def interrupted(self: Tree, t: Any) -> None:
        if t is in_tree._t:  # Private
            raise KeyboardInterrupt
        cancel(self, t)

    monkeypatch.setattr(Tree, "_cancel", interrupted)  # Private
    try:
        with pytest.raises(KeyboardInterrupt):
            scope.cancel()
        assert ended_on_its_stop(outside)
    finally:
        monkeypatch.undo()
        in_tree.cancel(0)
    assert in_tree.join(DUE)


def test_a_kill_of_an_ended_owner_kills_its_tasks(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()

    def owner() -> Task:
        return rt.spawn(stubborn, entered, release, scope=Scope(this_task()))

    owning = rt.spawn(owner)
    try:
        task = owning.wait(DUE)
        assert entered.wait(DUE)
        owning.kill()
        assert task.join(DUE) and task.lost
        assert not owning.lost  # it had ended: the kill reached only its tasks
    finally:
        release.set()


def test_a_scopes_cancel_gives_its_tasks_the_timeout_itself(rt: Runtime) -> None:
    """A scope is no level: its tasks get the cancel's own time, and what they
    own a level down of it."""
    scope = Scope(rt)
    spawned: Chan[Task] = Chan(None)
    first = rt.spawn(nest, spawned, 2, scope=scope)
    owned = spawned.recv(DUE)
    assert scope.alive()
    assert scope.cancel(ReducedTimeout(10.0)).join(DUE)
    assert given_by(first) == ReducedTimeout(10.0, kill_timeout=KILL)
    below = owned._t.cancelled  # Private
    assert below is not None and below.level == 1
    assert sum(seconds(below)) == pytest.approx(7.0)
    assert not scope.alive()


def test_a_task_held_after_a_scopes_cancel_gets_its_timeout(rt: Runtime) -> None:
    scope = Scope(rt)
    scope.cancel(FlatTimeout(2.0))

    def running(name: str | None) -> Task:
        return rt.spawn(nest, Chan(None), 1, name=name)

    late = scope._hold(running, None, spawned=True)  # Private: runs already
    assert ended_on_its_stop(late)
    assert given_by(late) == FlatTimeout(2.0, kill_timeout=KILL)


def test_leaving_the_block_keeps_a_cancel_given_in_it(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A longer timeout than the config's stop_timeout holds past the exit."""
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(Scope, "join", lambda self, timeout=None: True)  # no wait
    try:
        with Scope(rt) as scope:
            task = rt.spawn(stubborn, entered, release, scope=scope)
            assert entered.wait(DUE)
            scope.cancel(FlatTimeout(100.0))
            given = task._t.deadline  # Private
        assert task._t.deadline == given
    finally:
        release.set()
    assert task.join(DUE)


def test_leaving_the_block_keeps_the_owners_cancel(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exit of a scope its owner's cancel reached gives no shorter one."""
    entered, release = threading.Event(), threading.Event()
    spawned: Chan[Task] = Chan(1)
    monkeypatch.setattr(Scope, "join", lambda self, timeout=None: True)  # no wait

    def owner() -> float:
        with Scope(this_task()) as scope:
            task = rt.spawn(stubborn, entered, release, scope=scope)
            spawned.send(task)
            this_task().stop.wait(DUE)
        return task._t.deadline  # Private

    owning = rt.spawn(owner)
    try:
        task = spawned.recv(DUE)
        assert entered.wait(DUE)
        before = time.monotonic()
        owning.cancel(FlatTimeout(100.0))
        assert owning.wait(DUE) >= before + 100.0
    finally:
        release.set()
    assert task.join(DUE)


def test_a_spawn_racing_the_last_task_of_an_ended_owner_is_cancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner is let go between the scope's check and the spawn: the task
    is cancelled, as one racing a cancel."""
    entered, release = threading.Event(), threading.Event()

    def owner() -> Scope:
        scope = Scope(this_task())
        rt.spawn(stubborn, entered, release, scope=scope)
        return scope

    owning = rt.spawn(owner)
    scope = owning.wait(DUE)
    assert entered.wait(DUE)
    check_open = Scope._check_open

    def then_let_go(self: Scope) -> None:
        check_open(self)  # passes: the ended owner still holds the scope
        release.set()  # its last task ends
        assert wait_until(lambda: owning._t.held_in is None, DUE)  # Private

    monkeypatch.setattr(Scope, "_check_open", then_let_go)  # Private
    late = rt.spawn(nest, Chan(None), 1, scope=scope)
    assert ended_on_its_stop(late)


@pytest.mark.parametrize("timeout", [-1.0, 10**400], ids=["negative", "too-large"])
def test_a_scope_refusing_a_timeout_is_left_as_it_was(
    rt: Runtime, timeout: float
) -> None:
    scope = Scope(rt)
    first = rt.spawn(nest, Chan(None), 1, scope=scope)
    with pytest.raises(ValueError, match="0 or more"):
        scope.cancel(timeout)
    second = rt.spawn(nest, Chan(None), 1, scope=scope)  # still takes tasks
    assert scope.cancel().join(DUE)
    assert ended_on_its_stop(first) and ended_on_its_stop(second)


def test_a_scope_takes_a_timeout_of_another_number_type(rt: Runtime) -> None:
    scope = Scope(rt)
    task = rt.spawn(nest, Chan(None), 1, scope=scope)
    scope.cancel(Decimal(5))  # type: ignore[arg-type]
    assert ended_on_its_stop(task)


def test_a_scopes_kill_kills_every_task(rt: Runtime) -> None:
    entered, release = [threading.Event(), threading.Event()], threading.Event()
    scope = Scope(rt)
    tasks = [rt.spawn(stubborn, each, release, scope=scope) for each in entered]
    try:
        assert all(each.wait(DUE) for each in entered)  # each call has begun
        assert scope.kill() is scope
        assert all(task.lost for task in tasks)  # threads: lost at once
        assert not scope.alive()
        with pytest.raises(StoppedError, match="scope was cancelled"):
            rt.spawn(nest, Chan(None), 1, scope=scope)
    finally:
        release.set()


def test_a_scopes_ajoin_waits_on_the_loop(rt: Runtime) -> None:
    scope = Scope(rt)
    task = rt.spawn(nest, Chan(None), 1, scope=scope)

    async def joins() -> bool:
        return await scope.cancel().ajoin(DUE)

    assert rt.spawn(joins).wait(DUE) is True
    assert ended_on_its_stop(task)


def test_a_scope_a_cancel_reached_takes_no_more_tasks(rt: Runtime) -> None:
    scopes: Chan[Scope] = Chan(1)

    def owner() -> None:
        scope = Scope(this_task())
        rt.spawn(nest, Chan(None), 1, scope=scope)
        scopes.send(scope)
        this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    scope = scopes.recv(DUE)
    owning.cancel().join(DUE)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        rt.spawn(nest, Chan(None), 1, scope=scope)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        rt.spawn(nest, Chan(None), 1, scope=Scope(scope))  # nested in it
