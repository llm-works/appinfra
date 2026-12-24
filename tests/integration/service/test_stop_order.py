# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A stop goes down the services' dependency graph: one is stopped only once
those depending on it have ended, and has the time its place there gives it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ChanReply,
    Promise,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskKind,
    TaskState,
    TimeoutContext,
    TimeoutPolicy,
    this_task,
)
from appinfra.service import Config, RestartPolicy, Services, ServiceTask
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, Tier

# What stops the services, given their runtime and them
Stop = Callable[[Runtime, Services], object]


class Held(Tier):
    """Tier that reports "<name> stopped" at its stop, then runs until *held*
    is settled, if given."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        steps: Chan[str],
        depends_on: tuple[str, ...] = (),
        held: Promise[None] | None = None,
    ) -> None:
        super().__init__(lg, name, steps, depends_on)
        self._held = held

    def run(self) -> None:
        super().run()
        assert self.stopping.is_set()
        self._steps.send(f"{self._name} stopped", timeout=DUE)
        if self._held is not None:
            self._held.wait(DUE)


class AtOnce(TimeoutPolicy):
    """Kills what is *level* 3 at once, and gives the rest the whole time."""

    def give(self, ctx: TimeoutContext) -> float:
        return 0.0 if ctx.level == 3 else ctx.requested


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: a worker for each of the services."""
    policy = SchedulerPolicy(min_workers=3, max_workers=3, sync_slots=1)
    return Scheduler(rt, policy, kind=TaskKind.PROCESS)


def take(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


def stopped(task: Task) -> bool:
    return task._t.stop.is_set()  # Private


@pytest.fixture
def steps() -> Chan[str]:
    return Chan(None)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), spawner=workers) as runtime:
        yield runtime


def tiers(
    lg: Logger, services: Services, steps: Chan[str], held: Promise[None]
) -> dict[str, ServiceTask]:
    """web -> api -> db, all ready, six steps reported; web runs on after its
    stop until *held* is settled."""
    tasks = {
        "web": services.spawn(Held(lg, "web", steps, ("api",), held)),
        "api": services.spawn(Held(lg, "api", steps, ("db",))),
        "db": services.spawn(Held(lg, "db", steps)),
    }
    tasks["web"].wait_ready(DUE)
    return tasks


# What tiers() report once *held* is settled
IN_ORDER = [
    *("web finalize", "api stopped", "api finalize"),
    *("db stopped", "db finalize"),
]


@pytest.mark.parametrize("target", list(Target))
@pytest.mark.parametrize(
    "stop",
    [lambda rt, _: rt.cancel(DUE), lambda _, services: services.cancel(DUE)],
    ids=["runtime", "services"],
)
def test_one_is_stopped_once_those_depending_on_it_have_ended(
    rt: Runtime, steps: Chan[str], stop: Stop, target: Target
) -> None:
    """Whatever stops the services, the runtime with its workers too."""
    held: Promise[None] = Promise()
    services = Services.start(rt, Config(target=target))
    tasks = tiers(rt.lg, services, steps, held)
    take(steps, 6)
    stop(rt, services)
    assert take(steps, 1) == ["web stopped"]
    assert not stopped(tasks["api"]) and not stopped(tasks["db"])
    held.settle(None)
    assert take(steps, 5) == IN_ORDER
    assert services.join(DUE)


def test_one_waits_for_all_that_depend_on_it_and_holds_no_other(
    rt: Runtime, steps: Chan[str]
) -> None:
    """Two on db, one of which hangs on; one that nothing depends on."""
    held: Promise[None] = Promise()
    lg, services = rt.lg, Services.start(rt, Config(target=Target.LOCAL))
    services.spawn(Held(lg, "alone", steps)).wait_ready(DUE)
    db = services.spawn(Held(lg, "db", steps))
    services.spawn(Held(lg, "slow", steps, ("db",), held)).wait_ready(DUE)
    services.spawn(Held(lg, "quick", steps, ("db",))).wait_ready(DUE)
    take(steps, 8)
    services.cancel(DUE)
    assert sorted(take(steps, 5)) == [
        *("alone finalize", "alone stopped"),
        *("quick finalize", "quick stopped", "slow stopped"),
    ]
    assert not stopped(db)
    held.settle(None)
    assert take(steps, 3) == ["slow finalize", "db stopped", "db finalize"]
    assert services.join(DUE)


@pytest.mark.parametrize("target", list(Target))
def test_one_that_hangs_is_killed_and_takes_no_other_with_it(
    rt: Runtime, steps: Chan[str], target: Target
) -> None:
    """Its time is that of its place, and a worker lost with it costs those in
    others nothing: each still ends of itself."""
    never: Promise[None] = Promise()
    services = Services.start(rt, Config(target=target))
    tasks = tiers(rt.lg, services, steps, never)
    take(steps, 6)
    rt.cancel(AtOnce(DUE))
    seen: list[str] = []
    while "db finalize" not in seen:
        seen += take(steps, 1)
    assert [step for step in seen if "web" not in step] == IN_ORDER[1:]
    assert services.join(DUE)
    never.settle(None)
    assert not tasks["api"].lost and not tasks["db"].lost


def test_a_further_cancel_goes_down_the_same_order(
    rt: Runtime, steps: Chan[str]
) -> None:
    """With less time, it reaches the one told already, then each in its turn."""
    never: Promise[None] = Promise()
    services = Services.start(rt, Config(target=Target.LOCAL))
    tasks = tiers(rt.lg, services, steps, never)
    take(steps, 6)
    services.cancel(DUE)
    assert take(steps, 1) == ["web stopped"]
    services.cancel(AtOnce(DUE))
    assert take(steps, 4) == IN_ORDER[1:]
    assert services.join(DUE)
    never.settle(None)
    assert [tasks[name].lost for name in ("web", "api", "db")] == [True, False, False]


def test_one_removed_during_the_stop_ends_at_once(
    rt: Runtime, steps: Chan[str]
) -> None:
    """Its removal is a cancel of its own, which waits for none depending on it."""
    held: Promise[None] = Promise()
    services = Services.start(rt, Config(target=Target.LOCAL))
    tasks = tiers(rt.lg, services, steps, held)
    take(steps, 6)
    services.cancel(DUE)
    assert take(steps, 1) == ["web stopped"]
    assert services.remove("db", timeout=DUE) is tasks["db"]
    assert take(steps, 2) == ["db stopped", "db finalize"]
    assert not stopped(tasks["api"])
    held.settle(None)
    assert take(steps, 3) == ["web finalize", "api stopped", "api finalize"]
    assert services.join(DUE)


class Asks(Tier):
    """Tier whose finalize() needs an answer on *asked* first."""

    def __init__(
        self, lg: Logger, steps: Chan[str], asked: Chan[ChanReply[str]]
    ) -> None:
        super().__init__(lg, "web", steps, ("db",))
        self._asked = asked

    def finalize(self) -> None:
        self._steps.send(self._asked.call(lambda reply: reply, DUE), timeout=DUE)
        super().finalize()


class Answers(Tier):
    """Tier that answers each on *asked*, in a task of its own scope."""

    def __init__(
        self, lg: Logger, steps: Chan[str], asked: Chan[ChanReply[str]]
    ) -> None:
        super().__init__(lg, "db", steps)
        self._asked = asked

    def run(self) -> None:
        with Scope(this_task()) as scope:
            while True:
                try:
                    reply = self._asked.recv(DUE, stop=self.stopping)
                except StoppedError:
                    return
                scope.spawn(answer, reply, target=Target.LOCAL)


def answer(reply: ChanReply[str]) -> None:
    """Answer *reply*."""
    reply.answer("db answered")


@pytest.mark.parametrize("target", list(Target))
def test_one_serves_those_depending_on_it_until_they_have_finalized(
    rt: Runtime, steps: Chan[str], target: Target
) -> None:
    """With tasks it spawns in a scope of its own after the cancel, too."""
    asked: Chan[ChanReply[str]] = Chan(None)
    services = Services.start(rt, Config(target=target))
    web = services.spawn(Asks(rt.lg, steps, asked))
    services.spawn(Answers(rt.lg, steps, asked))
    web.wait_ready(DUE)
    take(steps, 3)
    rt.cancel(DUE)
    assert take(steps, 3) == ["db answered", "web finalize", "db finalize"]
    assert services.join(DUE)


class Helped(Held):
    """Held that spawns a task beside it, which reports its own stop."""

    def run(self) -> None:
        this_task().spawn(helper, self._steps, target=Target.LOCAL)
        super().run()


def helper(steps: Chan[str]) -> None:
    """Report the stop on *steps*."""
    assert this_task().stop.wait(DUE)
    steps.send("helper stopped", timeout=DUE)


@pytest.mark.parametrize("target", list(Target))
def test_a_task_a_service_spawned_beside_it_is_told_at_once(
    rt: Runtime, steps: Chan[str], target: Target
) -> None:
    """It has no place in the order, whatever its service waits for."""
    held: Promise[None] = Promise()
    services = Services.start(rt, Config(target=target))
    web = services.spawn(Held(rt.lg, "web", steps, ("db",), held))
    services.spawn(Helped(rt.lg, "db", steps))
    web.wait_ready(DUE)
    take(steps, 4)
    rt.cancel(DUE)
    assert sorted(take(steps, 2)) == ["helper stopped", "web stopped"]
    held.settle(None)
    assert take(steps, 3) == ["web finalize", "db stopped", "db finalize"]


class Waits(Tier):
    """Tier that waits on a task beside it, not in a scope of its own."""

    def run(self) -> None:
        self._steps.send(f"{self._name} run", timeout=DUE)
        this_task().spawn(idle, target=Target.LOCAL).wait(DUE)


async def idle() -> None:
    """Sleep on, until stopped."""
    await asyncio.sleep(DUE)


@pytest.mark.parametrize("target", list(Target))
def test_one_waiting_on_a_task_beside_it_fails_ahead_of_its_turn(
    rt: Runtime, steps: Chan[str], caplog: pytest.LogCaptureFixture, target: Target
) -> None:
    """With that task's stop as its error, which the log tells."""
    held: Promise[None] = Promise()
    services = Services.start(rt, Config(target=target))
    web = services.spawn(Held(rt.lg, "web", steps, ("db",), held))
    db = services.spawn(Waits(rt.lg, "db", steps))
    web.wait_ready(DUE)
    take(steps, 4)
    services.cancel(DUE)
    with pytest.raises(StoppedError):
        db.wait(DUE)
    assert db.state is TaskState.FAILED and web.alive()
    held.settle(None)
    assert services.join(DUE)
    assert caplog.messages.count("service failed") == 1


def test_none_starts_once_the_stop_has_come(rt: Runtime, steps: Chan[str]) -> None:
    """web waits for an api that waits for a db never ready: each just ends."""
    lg, services = rt.lg, Services.start(rt, Config(target=Target.LOCAL))
    waiting = [
        services.spawn(Held(lg, "web", steps, ("api",))),
        services.spawn(Held(lg, "api", steps, ("db",))),
    ]
    rt.cancel(DUE)
    assert services.join(DUE)
    for task in waiting:
        with pytest.raises(StoppedError):
            task.wait(0)
    assert len(steps) == 0


class Fails(Tier):
    """Tier whose run() raises once *failing* is settled."""

    def __init__(self, lg: Logger, steps: Chan[str], failing: Promise[None]) -> None:
        super().__init__(lg, "db", steps)
        self._failing = failing

    def run(self) -> None:
        self._steps.send("db run", timeout=DUE)
        self._failing.wait(DUE)
        raise RuntimeError("no disk")


def test_one_that_fails_before_its_turn_is_not_restarted(
    rt: Runtime, steps: Chan[str]
) -> None:
    held: Promise[None] = Promise()
    failing: Promise[None] = Promise()
    services = Services.start(rt, Config(target=Target.LOCAL))
    web = services.spawn(Held(rt.lg, "web", steps, ("db",), held))
    policy = RestartPolicy(delay=0.0)
    db = services.spawn(Fails(rt.lg, steps, failing), restart=policy)
    web.wait_ready(DUE)
    take(steps, 4)
    services.cancel(DUE)
    assert take(steps, 1) == ["web stopped"]
    failing.settle(None)
    assert take(steps, 1) == ["db finalize"] and db.join(DUE)
    assert services.current("db", timeout=DUE) is None
    held.settle(None)
    assert services.join(DUE)
    assert take(steps, 1) == ["web finalize"] and len(steps) == 0


def in_a_child(
    lg: Logger,
    steps: Chan[str],
    held: Promise[None],
    target: Target,
    up: Promise[None],
) -> None:
    """A process task's call: a Services of its own, until its end. *up* once
    its services are ready, or failed with what kept them from it."""
    services = Services.start(this_task(), Config(target=target))
    try:
        tiers(lg, services, steps, held)
    except Exception as e:
        up.fail(e)
        raise
    up.settle(None)
    services.join()


@pytest.mark.parametrize("target", list(Target))
def test_services_in_a_process_task_stop_in_order_too(
    rt: Runtime, steps: Chan[str], target: Target
) -> None:
    held: Promise[None] = Promise()
    up: Promise[None] = Promise()
    args = (rt.lg, steps, held, target, up)
    task = rt.spawn(in_a_child, *args, target=Target.ISOLATED)
    up.wait(DUE)
    take(steps, 6)
    rt.cancel(DUE)
    assert take(steps, 1) == ["web stopped"]
    held.settle(None)
    assert take(steps, 5) == IN_ORDER
    assert task.join(DUE)
