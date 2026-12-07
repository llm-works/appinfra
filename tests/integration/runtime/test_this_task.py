# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""this_task(): who the task the code runs in is, on a thread, on the loop and
in a process task's child; and spawn(derive_lg=...), a logger of a task's
own."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import Logger, LoggerExistsError
from appinfra.runtime import (
    Chan,
    Config,
    ProcessConfig,
    Runtime,
    Spawner,
    StopToken,
    Target,
    Task,
    TaskContext,
    TaskDone,
    this_task,
)
from tests.helpers.lg import quiet_lg

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 30.0


class Captured(logging.Handler):
    """Keeps the records it handles; *arrived* is set on each."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.arrived = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.arrived.set()


@pytest.fixture
def lg() -> Iterator[Logger]:
    """The runtime's logger, with a handler that keeps what reaches it."""
    lg = quiet_lg()
    lg.addHandler(Captured())
    yield lg


@pytest.fixture(params=["thread", "rt-io"], ids=["logs on a thread", "logs on rt-io"])
def rt(lg: Logger, request: pytest.FixtureRequest) -> Iterator[Runtime]:
    """A runtime on *lg*, handling its children's records on a log thread
    of its own, or on rt-io."""
    config = Config(process=ProcessConfig(logs=request.param))
    runtime = Runtime(lg, config)
    runtime.start()
    yield runtime
    runtime.shutdown()


def captured(lg: Logger) -> Captured:
    """The handler the lg fixture added."""
    return next(h for h in lg.handlers if isinstance(h, Captured))


# The children run these by name: module level, as they find them by name


def who_am_i() -> tuple[int, str | None, str, bool]:
    """This task as it sees itself: id, name, its logger's name, and whether
    its token still runs."""
    me = this_task()
    return me.id, me.name, me.lg.name, not me.token.is_set()


async def who_am_i_async() -> tuple[int, str | None, str, bool]:
    return who_am_i()


def logs(message: str) -> str:
    """Logs *message* as a warning through this task's logger; returns the
    logger's name."""
    me = this_task()
    me.lg.warning(message)
    return me.lg.name


def logs_and_sends(message: str, out: Chan[str]) -> None:
    """Logs *message*, then sends it: the logger and a Chan both cross."""
    this_task().lg.warning(message)
    out.send(message, timeout=DUE)


def echoes(*args: Any) -> tuple[Any, ...]:
    return args


def logs_many(count: int) -> None:
    """Logs *count* numbered warnings through this task's logger."""
    lg = this_task().lg
    for i in range(count):
        lg.warning(f"record {i}")


def sends(message: str, out: Chan[str]) -> None:
    """Sends *message* on *out*, logging nothing."""
    out.send(message, timeout=DUE)


class Held(logging.Handler):
    """Holds the thread handling its first record until *release* is set."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.entered.set()
        self.release.wait(DUE)


def spawn_in_child() -> tuple[int, tuple[Any, ...]]:
    """In a child: the context answers, and this_task().spawn() runs a task
    there: its id, and its result."""
    me = this_task()
    assert me.id and me.lg and not me.token.is_set()
    spawned = me.spawn(echoes, 1, 2)
    return spawned.id, spawned.wait(timeout=DUE)


def stops_with_its_spawner(started: threading.Event) -> bool:
    """Sets *started* once running, then: True once this task's token is
    stopped; False if DUE passes first. A task whose token is stopped before
    its thread runs skips its call: the tests stop the spawner only once
    *started* is set."""
    started.set()
    return this_task().token.wait(DUE)


def notes_its_token(tokens: list[StopToken], started: threading.Event) -> bool:
    """stops_with_its_spawner(), leaving the task's token in *tokens* first."""
    tokens.append(this_task().token)
    return stops_with_its_spawner(started)


def spawn_through(spawner: Spawner) -> Task:
    """Spawn through anything that spawns: typed, so mypy checks that both a
    Runtime and this_task() are a Spawner."""
    return spawner.spawn(echoes, "spawned")


def spawns_a_logging_child(message: str) -> str:
    """In a child: a runtime of its own on this task's logger, and a process
    task on it that logs *message* under a derived name; returns that name."""
    with Runtime(this_task().lg) as rt:
        task = rt.spawn(logs, message, derive_lg="grand", target=Target.ISOLATED)
        name: str = task.wait(timeout=DUE)
        return name


class TestThisTask:
    def test_a_thread_task_knows_itself(self, rt: Runtime, lg: Logger) -> None:
        task = rt.spawn(who_am_i, name="thread")
        assert task.wait(timeout=DUE) == (task.id, "thread", lg.name, True)

    def test_a_loop_task_knows_itself(self, rt: Runtime, lg: Logger) -> None:
        task = rt.spawn(who_am_i_async, name="loop")
        assert task.wait(timeout=DUE) == (task.id, "loop", lg.name, True)

    def test_a_process_task_knows_itself(self, rt: Runtime, lg: Logger) -> None:
        task = rt.spawn(who_am_i, name="process", target=Target.ISOLATED)
        assert task.wait(timeout=DUE) == (task.id, "process", lg.name, True)

    def test_thread_tasks_share_the_runtimes_logger(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """No logger is made per task: each gets the runtime's own."""
        seen: list[Logger] = []
        tasks = [rt.spawn(lambda: seen.append(this_task().lg)) for _ in range(3)]
        for t in tasks:
            t.wait(timeout=DUE)
        assert all(s is lg for s in seen)

    def test_it_is_built_from_its_four_fields(self, lg: Logger) -> None:
        """A context made by hand, a test's fake say, takes the fields it
        shows; two alike compare equal; it has no runtime to spawn on."""
        token = StopToken()
        made = TaskContext(1, "fake", lg, token)
        assert made == TaskContext(1, "fake", lg, token)
        assert TaskContext.__match_args__ == ("id", "name", "lg", "token")
        with pytest.raises(RuntimeError, match="no runtime to spawn on"):
            made.spawn(echoes)

    def test_it_is_a_frozen_context(self, rt: Runtime) -> None:
        me = rt.spawn(this_task).wait(timeout=DUE)
        assert isinstance(me, TaskContext)
        with pytest.raises(AttributeError):
            me.id = 0  # type: ignore[misc]


class TestSpawner:
    def test_a_thread_task_spawns_through_its_context(self, rt: Runtime) -> None:
        inner = rt.spawn(lambda: spawn_through(this_task())).wait(timeout=DUE)
        assert inner.wait(timeout=DUE) == ("spawned",)

    def test_a_loop_task_spawns_through_its_context(self, rt: Runtime) -> None:
        async def spawns() -> Task:
            return spawn_through(this_task())

        inner = rt.spawn(spawns).wait(timeout=DUE)
        assert inner.wait(timeout=DUE) == ("spawned",)

    def test_a_runtime_is_a_spawner(self, rt: Runtime) -> None:
        assert spawn_through(rt).wait(timeout=DUE) == ("spawned",)

    def test_done_goes_through_a_spawner(self, rt: Runtime) -> None:
        """done is typed through the protocol: mypy checks it is a Chan of
        TaskDone."""
        ends: Chan[TaskDone] = Chan(1)

        def spawns_detached(spawner: Spawner) -> None:
            spawner.spawn(echoes, "detached", done=ends)

        rt.spawn(lambda: spawns_detached(this_task())).wait(timeout=DUE)
        assert ends.recv(timeout=DUE).result == ("detached",)

    def test_a_spawned_task_is_not_stopped_with_its_spawner(self, rt: Runtime) -> None:
        """A peer: cancelling the spawner leaves what it spawned running."""
        spawned: Chan[Task] = Chan(1)
        started = threading.Event()
        tokens: list[StopToken] = []

        def spawner() -> None:
            me = this_task()
            spawned.send(me.spawn(notes_its_token, tokens, started))
            me.token.wait()

        outer = rt.spawn(spawner)
        inner = spawned.recv(timeout=DUE)
        assert started.wait(DUE)
        assert outer.cancel().join(DUE)
        assert not tokens[0].is_set()
        assert inner.cancel().wait(timeout=DUE) is True

    def test_a_spawned_task_runs_on_when_its_spawner_returns(self, rt: Runtime) -> None:
        started = threading.Event()
        tokens: list[StopToken] = []

        def spawner() -> Task:
            inner = this_task().spawn(notes_its_token, tokens, started)
            assert started.wait(DUE)
            return inner

        inner = rt.spawn(spawner).wait(timeout=DUE)
        assert not tokens[0].is_set()
        assert inner.cancel().wait(timeout=DUE) is True

    def test_a_task_spawned_with_this_tasks_token_stops_with_it(
        self, rt: Runtime
    ) -> None:
        started = threading.Event()

        def spawner() -> Task:
            me = this_task()
            inner = me.spawn(stops_with_its_spawner, started, token=me.token)
            assert started.wait(DUE)
            return inner

        inner = rt.spawn(spawner).wait(timeout=DUE)
        assert inner.wait(timeout=DUE) is True

    def test_a_task_spawned_with_a_token_stops_with_that_token(
        self, rt: Runtime
    ) -> None:
        """Not with its spawner, which has returned by then."""
        token, started = StopToken(), threading.Event()
        tokens: list[StopToken] = []

        def spawner() -> Task:
            inner = this_task().spawn(notes_its_token, tokens, started, token=token)
            assert started.wait(DUE)
            return inner

        inner = rt.spawn(spawner).wait(timeout=DUE)
        assert not tokens[0].is_set()
        token.stop()
        assert inner.wait(timeout=DUE) is True

    def test_a_context_used_elsewhere_spawns_with_the_token_it_is_given(
        self, rt: Runtime
    ) -> None:
        """A context handed to a plain thread spawns on its task's runtime,
        and a task given the context's token stops with that task."""
        contexts: Chan[TaskContext] = Chan(1)

        def holder() -> None:
            me = this_task()
            contexts.send(me)
            me.token.wait()

        outer = rt.spawn(holder)
        context = contexts.recv(timeout=DUE)
        spawned: list[Task] = []
        started = threading.Event()
        caller = threading.Thread(
            target=lambda: spawned.append(
                context.spawn(stops_with_its_spawner, started, token=context.token)
            )
        )
        caller.start()
        caller.join(DUE)
        assert started.wait(DUE)
        outer.cancel()
        assert spawned[0].wait(timeout=DUE) is True

    def test_a_process_tasks_child_spawns_in_the_child(self, rt: Runtime) -> None:
        t = rt.spawn(spawn_in_child, target=Target.ISOLATED)
        spawned_id, result = t.wait(timeout=DUE)
        assert spawned_id > t.id
        assert result == (1, 2)

    def test_the_context_exposes_no_runtime(self, rt: Runtime) -> None:
        """Only spawn(): nothing that could stop or restart the runtime the
        task runs on."""
        me = rt.spawn(this_task).wait(timeout=DUE)
        for name in ("runtime", "stop", "start"):
            assert not hasattr(me, name)


class TestDeriveLg:
    def test_a_thread_task_gets_a_derived_logger(self, rt: Runtime, lg: Logger) -> None:
        name = rt.spawn(logs, "derived", derive_lg="worker").wait(timeout=DUE)
        assert name == f"{lg.name.rstrip('/')}/worker"

    def test_a_loop_task_gets_a_derived_logger(self, rt: Runtime, lg: Logger) -> None:
        async def name_of_its_logger() -> str:
            return this_task().lg.name

        name = rt.spawn(name_of_its_logger, derive_lg="loop").wait(timeout=DUE)
        assert name == f"{lg.name.rstrip('/')}/loop"

    def test_tasks_sharing_a_suffix_share_its_logger(self, rt: Runtime) -> None:
        """The factory keeps one logger per name, however many tasks use it."""
        first = rt.spawn(lambda: this_task().lg, derive_lg="shared")
        second = rt.spawn(lambda: this_task().lg, derive_lg="shared")
        assert first.wait(timeout=DUE) is second.wait(timeout=DUE)

    def test_a_process_tasks_records_reach_the_parents_handlers(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """Derived in the child; emitted here, under the derived name."""
        name = rt.spawn(
            logs, "from the child", derive_lg="proc", target=Target.ISOLATED
        )
        assert name.wait(timeout=DUE) == f"{lg.name.rstrip('/')}/proc"
        assert captured(lg).arrived.wait(DUE)
        record = captured(lg).records[0]
        assert (record.name, record.getMessage()) == (
            f"{lg.name.rstrip('/')}/proc",
            "from the child",
        )

    def test_without_one_a_process_task_logs_under_the_runtimes_name(
        self, rt: Runtime, lg: Logger
    ) -> None:
        rt.spawn(logs, "plain", target=Target.ISOLATED).wait(timeout=DUE)
        assert captured(lg).arrived.wait(DUE)
        assert captured(lg).records[0].name == lg.name

    def test_a_process_task_carries_the_runtime_loggers_extra(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """A field the runtime's logger adds to every record is on a process
        task's records too, as on a thread task's."""
        lg.set_extra({"service": "api"})
        rt.spawn(logs, "with extra", target=Target.ISOLATED).wait(timeout=DUE)
        assert captured(lg).arrived.wait(DUE)
        assert getattr(captured(lg).records[0], "service", None) == "api"

    def test_a_process_task_with_a_chan_logs_and_sends(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """The logger the Chan's link carries and the task's are one in the
        child: both its records and its sends arrive."""
        out: Chan[str] = Chan(1)
        rt.spawn(logs_and_sends, "both", out, derive_lg="chan", target=Target.ISOLATED)
        assert out.recv(timeout=DUE) == "both"
        assert captured(lg).arrived.wait(DUE)
        assert captured(lg).records[0].name == f"{lg.name.rstrip('/')}/chan"

    def test_a_grandchilds_records_reach_the_first_parents_handlers(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """A process task's runtime, built on its task's logger, carries that
        logger on: the grandchild's records cross both processes."""
        task = rt.spawn(spawns_a_logging_child, "two hops", target=Target.ISOLATED)
        name = task.wait(timeout=DUE)
        assert name == f"{lg.name.rstrip('/')}/grand"
        assert captured(lg).arrived.wait(DUE)
        record = captured(lg).records[0]
        assert (record.name, record.getMessage()) == (name, "two hops")

    def test_a_childs_records_are_all_handled_by_its_end(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """Every record the child logged is handled here, in order, by the
        time its task ends: they come before its Report on the link."""
        rt.spawn(logs_many, 50, target=Target.ISOLATED).wait(timeout=DUE)
        messages = [r.getMessage() for r in captured(lg).records]
        assert messages == [f"record {i}" for i in range(50)]

    def test_a_slow_handler_holds_no_other_childs_link(self) -> None:
        """With the log thread, a handler held on one child's record keeps
        rt-io free: another child's Chan send arrives meanwhile."""
        lg = quiet_lg()
        held = Held()
        lg.addHandler(held)
        with Runtime(lg) as rt:
            rt.spawn(logs, "held", target=Target.ISOLATED)
            assert held.entered.wait(DUE)  # the log thread is in the handler
            out: Chan[str] = Chan(1)
            try:
                rt.spawn(sends, "through", out, target=Target.ISOLATED)
                assert out.recv(timeout=DUE) == "through"
            finally:
                held.release.set()

    def test_a_clashing_name_is_refused_and_leaves_no_token(
        self, rt: Runtime, lg: Logger
    ) -> None:
        """A library's logger holds the derived name: spawn() raises, and the
        task's token does not stay among the runtime's."""
        logging.getLogger(f"{lg.name.rstrip('/')}/clash")
        children_before = set(rt._root._children or ())
        with pytest.raises(LoggerExistsError):
            rt.spawn(echoes, derive_lg="clash")
        assert set(rt._root._children or ()) == children_before

    def test_without_it_the_arguments_are_unchanged(self, rt: Runtime) -> None:
        assert rt.spawn(echoes, 1, "two").wait(timeout=DUE) == (1, "two")
        assert rt.spawn(echoes, 1, target=Target.ISOLATED).wait(timeout=DUE) == (1,)
