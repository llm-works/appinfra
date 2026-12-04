# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for tasks spawned with process=True: a call in a child process."""

from __future__ import annotations

import gc
import multiprocessing as mp
import os
import pickle
import queue
import select
import signal
import sys
import threading
import time
import types
import weakref
from collections.abc import Callable, Iterator
from multiprocessing.context import SpawnProcess
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    Config,
    ProcessConfig,
    ProcessDetail,
    ProcessExitError,
    Runtime,
    StoppedError,
    StopToken,
    TaskDone,
    TaskKind,
    TaskStopError,
    this_task,
)
from appinfra.runtime.chan import ClosedError
from appinfra.runtime.chan import crossing as crossing_module
from appinfra.runtime.chan.link import Report, Stop, link
from appinfra.runtime.core import process as process_module
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import running_io

# Seconds a frame or a call expected now may take: the failure path
DUE = 10.0

# A runtime whose forced children get a short grace after SIGTERM and SIGKILL
QUICK_GRACE = Config(process=ProcessConfig(grace=0.1))

# The child imports these by name: module level, as it finds them by name


def double(n: int) -> int:
    return n * 2


def fails(message: str) -> None:
    raise ValueError(message)


def returns_unpicklable() -> Any:
    return threading.Lock()


def returns_a_child_only_class() -> Any:
    """Returns an instance of a class only the child can import: it pickles and
    unpickles there, not in the parent."""
    module = types.ModuleType("child_only")
    exec("class Thing:\n    pass\n", module.__dict__)  # noqa: S102
    sys.modules["child_only"] = module
    return module.Thing()


def exits_hard(code: int) -> None:
    os._exit(code)


class Held:
    """A call's argument, its release in the parent seen through a weakref."""


def exits_hard_holding(_held: Held) -> None:
    os._exit(3)


def killed() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def child_pid() -> int:
    return os.getpid()


def returns_on_stop(started: Any) -> int:
    """Waits for its stop, then returns its task id, as the child sees it."""
    started.set()
    this_task().token.wait()
    return this_task().id


def raises_on_stop(started: Any) -> None:
    started.set()
    this_task().token.wait()
    raise StoppedError()


def ignores_everything(started: Any = None) -> None:
    """Ignores its stop and SIGTERM: only a kill ends it. Sets *started*, if
    given, once SIGTERM is ignored."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if started is not None:
        started.set()
    threading.Event().wait()


def holds_its_argument(_: Any) -> None:
    """Takes an argument, then ignores its stop and SIGTERM as
    ignores_everything() does."""
    ignores_everything()


class HeldAfterStart(SpawnProcess):
    """A child process whose start() returns only once released: it holds the
    parent thread between the child's start and its publication. At module
    level, as the child unpickles it; the events are the class's, so they are
    not pickled with it."""

    held = threading.Event()
    release = threading.Event()

    def start(self) -> None:
        super().start()
        HeldAfterStart.held.set()
        HeldAfterStart.release.wait(30.0)


class SlowToPickle:
    """An argument whose pickling, inside Process.start() in the parent, waits
    until released: it holds a child between spawn() and its start."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __reduce__(self) -> tuple[Any, ...]:
        self.entered.set()
        self.release.wait(30.0)
        return (int, (0,))


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg())
    runtime.start()
    yield runtime
    runtime.shutdown()


def _until(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll *condition* until it holds; False once *timeout* passes. For a
    change no event signals: an object's release."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


class TestOutcome:
    def test_the_result_comes_back(self, rt: Runtime) -> None:
        assert rt.spawn(double, 21, process=True).wait(timeout=30.0) == 42

    def test_it_runs_in_another_process(self, rt: Runtime) -> None:
        assert rt.spawn(child_pid, process=True).wait(timeout=30.0) != os.getpid()

    def test_an_exception_comes_back_with_the_childs_traceback(
        self, rt: Runtime
    ) -> None:
        t = rt.spawn(fails, "no", process=True)
        with pytest.raises(ValueError, match="no") as caught:
            t.wait(timeout=30.0)
        assert any("in fails" in note for note in caught.value.__notes__)

    def test_the_childs_traceback_reaches_a_done_chan(self, rt: Runtime) -> None:
        """The outcome comes back from the child pickled: the traceback, a
        note on the error, comes along to the end on the done Chan."""
        done: Chan[TaskDone] = Chan(1)
        rt.spawn(fails, "no", done=done, process=True)
        end = done.recv(timeout=30.0)
        assert isinstance(end.error, ValueError)
        assert any("in fails" in note for note in getattr(end.error, "__notes__", ()))

    def test_an_unpicklable_result_is_named(self, rt: Runtime) -> None:
        t = rt.spawn(returns_unpicklable, process=True)
        with pytest.raises(RuntimeError, match="unpicklable"):
            t.wait(timeout=30.0)

    def test_an_outcome_the_parent_cannot_unpickle_is_named(self, rt: Runtime) -> None:
        """The child's round trip passes, the parent's load fails: a RuntimeError
        naming the task, caused by the load's error."""
        t = rt.spawn(returns_a_child_only_class, process=True)
        with pytest.raises(RuntimeError, match=f"task {t.id}") as caught:
            t.wait(timeout=30.0)
        assert isinstance(caught.value.__cause__, ModuleNotFoundError)

    def test_an_exit_without_an_outcome_names_the_exit_code(self, rt: Runtime) -> None:
        t = rt.spawn(exits_hard, 3, process=True)
        with pytest.raises(ProcessExitError) as caught:
            t.wait(timeout=30.0)
        assert caught.value.exitcode == 3

    def test_a_killed_child_names_the_signal(self, rt: Runtime) -> None:
        t = rt.spawn(killed, process=True)
        with pytest.raises(ProcessExitError) as caught:
            t.wait(timeout=30.0)
        assert caught.value.exitcode == -signal.SIGKILL

    def test_an_exit_leaves_the_arguments_in_no_cycle(self, rt: Runtime) -> None:
        """The ProcessExitError the task keeps refers to none of the runtime's
        own frames, which hold the task: with its end taken, the call's
        arguments are freed at once in the parent, not whenever the cyclic GC
        next runs. Held by a cycle, a queue among them would be finalized at
        that moment, wherever it falls."""
        held = Held()
        freed = weakref.ref(held)
        done: Chan[TaskDone] = Chan(1)
        gc.disable()
        try:
            rt.spawn(exits_hard_holding, held, done=done, process=True)
            del held
            end = done.recv(timeout=30.0)
            assert isinstance(end.error, ProcessExitError)
            del end
            assert _until(lambda: freed() is None), "held by a cycle"
        finally:
            gc.enable()

    def test_an_exit_without_an_outcome_reaches_a_done_chan_as_itself(
        self, rt: Runtime
    ) -> None:
        """The receiver of the end gets the same ProcessExitError, with its
        exit code, as a waiter would."""
        done: Chan[TaskDone] = Chan(1)
        rt.spawn(exits_hard, 3, done=done, process=True)
        end = done.recv(timeout=30.0)
        assert isinstance(end.error, ProcessExitError)
        assert end.error.exitcode == 3

    def test_a_link_that_fails_to_open_leaves_neither_end_open(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The run's endpoint cannot open: the task fails with its error, and
        both ends of its link are closed, not left to the collector."""
        made: list[Any] = []
        real_link = crossing_module.link

        def recorded() -> Any:
            ends = real_link()
            made.extend(ends)
            return ends

        def refused(*_: Any) -> Any:
            raise OSError("no more descriptors")

        monkeypatch.setattr(crossing_module, "link", recorded)
        monkeypatch.setattr(crossing_module, "Endpoint", refused)
        with pytest.raises(OSError, match="no more descriptors"):
            rt.spawn(double, 1, process=True).wait(timeout=30.0)
        assert len(made) == 2
        assert all(end._sock is None for end in made)  # Private: released

    def test_a_reaped_child_is_closed_and_signals_after_it_are_harmless(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A finished task holds no Process descriptors, and a late terminate()
        or kill(), as a stop racing the end sends, does nothing."""
        real = mp.get_context("spawn")
        started: list[Any] = []

        class KeepsProcess:
            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

            def Process(self, *args: Any, **kwargs: Any) -> Any:  # noqa: N802
                process = real.Process(*args, **kwargs)
                started.append(process)
                return process

        monkeypatch.setattr(process_module.mp, "get_context", lambda _: KeepsProcess())
        t = rt.spawn(double, 2, process=True)
        assert t.wait(timeout=30.0) == 4
        with pytest.raises(ValueError, match="closed"):
            started[0].is_alive()
        t._t.terminate()  # Private: the runtime's stop calls these
        t._t.kill()

    def test_its_end_is_sent_on_done(self, rt: Runtime) -> None:
        done: Chan[TaskDone] = Chan(1)
        t = rt.spawn(double, 4, name="d", done=done, process=True)
        end = done.recv(timeout=30.0)
        assert (end.task_id, end.name, end.result, end.error) == (t.id, "d", 8, None)


def reported(task: Any, report: tuple[Any, ...]) -> None:
    """*task*'s child exited with *report*, given to *task* as the child's
    Report frame gives it, and its outcome recorded from it."""
    task.control(Report(pickle.dumps(report)))
    task._record(0)


def process_task(on_end: Callable[[Any], None] = lambda _: None) -> Any:
    """A process task not launched, reporting its end to *on_end*: its
    outcome is recorded directly."""
    return process_module._ProcessTask(
        MagicMock(),
        MagicMock(),  # its rt-io: no link is made
        MagicMock(),  # its relay: no record comes
        MagicMock(),  # its asks' answer: no ask comes
        MagicMock(),  # its child's spawner: no child starts
        ProcessConfig(),
        on_end,
        1,
        None,
        double,
        (),
        StopToken(),
        None,
    )


def fails_to_report(_: Any) -> None:
    """An end hook that raises, as a log handler raising from emit() makes
    the runtime's failure log for a detached task raise."""
    raise RuntimeError("the handler failed")


class TestEnd:
    def test_an_end_hook_that_raises_still_ends_the_task(self) -> None:
        """The error goes on to the caller; join() returns all the same."""
        task = process_task(fails_to_report)
        with pytest.raises(RuntimeError, match="the handler failed"):
            task._complete()
        assert task.join(0)


class TestReport:
    """The child's report decides the outcome; the parent's token only counts
    when no report arrives."""

    def test_a_reported_stop_is_a_stop_with_the_parents_token_running(self) -> None:
        """The child stopped its own token and ended on it."""
        task = process_task()
        reported(task, (None, None, True))
        assert (task.stopped, task.exception) == (True, None)

    def test_a_reported_failure_stays_one_with_the_parents_token_stopped(
        self,
    ) -> None:
        """The child raised StoppedError on its running token, a failure; the
        parent was cancelled before it read the report."""
        task = process_task()
        task.token.stop()
        reported(task, (None, StoppedError("its own"), False))
        assert task.stopped is False
        assert isinstance(task.exception, StoppedError)


async def returns_on_the_loop() -> int:
    return 1


async def holds_the_loop(entered: threading.Event, go: threading.Event) -> None:
    """Blocks the loop's thread until *go*: no other loop callback runs. No
    timeout: released before the task's wait gives up, the loop could run a
    forcing still on it in time. The test sets *go* in its finally."""
    entered.set()
    go.wait()


# A test that hands a process task a multiprocessing Event, and catches the
# task's error from wait(), deletes the Event once done. The error, kept on the
# task, has the test's frame in its traceback, and the frame holds the task:
# a cycle, holding the Event. Left to the cyclic collector, the Event's
# semaphores are freed wherever that runs, inside multiprocessing's resource
# tracker too, which refuses the reentrant call and fails whatever test runs.


def ignores_its_stop(started: Any) -> None:
    """Ignores its stop, not SIGTERM: a terminate() ends it."""
    started.set()
    threading.Event().wait()


class TestStopWithTimeout:
    """task.stop(timeout): the token stops at once; a process task still
    running *timeout* seconds on gets SIGTERM, then SIGKILL."""

    def test_a_child_ending_on_its_stop_is_not_signalled(self, rt: Runtime) -> None:
        started = rt.process_context.Event()
        task = rt.spawn(returns_on_stop, started, process=True)
        assert task.process is not None
        assert started.wait(30.0)

        task.stop(timeout=30.0)
        task.wait(timeout=30.0)  # returns: it ended on its stop
        assert task.process.detail().exitcode == 0

    def test_a_child_ignoring_its_stop_is_terminated(self, rt: Runtime) -> None:
        started = rt.process_context.Event()
        task = rt.spawn(ignores_its_stop, started, process=True)
        assert task.process is not None
        assert started.wait(30.0)

        task.stop(timeout=0.1)
        with pytest.raises(StoppedError):
            task.wait(timeout=30.0)
        assert task.process.detail().exitcode == -signal.SIGTERM
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_a_child_ignoring_sigterm_is_killed(self) -> None:
        """Killed the config's grace after its SIGTERM."""
        with Runtime(quiet_lg(), QUICK_GRACE) as rt:
            started = rt.process_context.Event()
            task = rt.spawn(ignores_everything, started, process=True)
            assert task.process is not None
            assert started.wait(30.0)

            task.stop(timeout=0.1)
            with pytest.raises(StoppedError):
                task.wait(timeout=30.0)
            assert task.process.detail().exitcode == -signal.SIGKILL
            del started  # freed here: the error caught keeps this frame in a cycle

    def test_a_held_loop_does_not_hold_the_forcing(self, rt: Runtime) -> None:
        """The SIGTERM is rt-io's timer: a loop task blocking the loop's
        thread does not delay it."""
        started = rt.process_context.Event()
        task = rt.spawn(ignores_its_stop, started, process=True)
        assert task.process is not None
        assert started.wait(30.0)
        entered, go = threading.Event(), threading.Event()
        holder = rt.spawn(holds_the_loop, entered, go)
        try:
            assert entered.wait(DUE)
            task.stop(timeout=0.1)
            with pytest.raises(StoppedError):  # not TimeoutError: forced
                task.wait(timeout=DUE)
            assert task.process.detail().exitcode == -signal.SIGTERM
        finally:
            go.set()
        holder.wait(timeout=DUE)
        del started  # freed here, as in the tests above

    def test_a_thread_task_is_stopped_as_cancel_stops_it(self, rt: Runtime) -> None:
        """Stopped once its call runs: stopped before, the call is skipped."""
        started = threading.Event()

        def waits_on_its_stop() -> None:
            started.set()
            this_task().token.wait()

        task = rt.spawn(waits_on_its_stop)
        assert started.wait(30.0)
        task.stop(timeout=0.1)
        task.wait(timeout=30.0)
        assert task.process is None


class TestKindAndDetail:
    """What a task tells about how it runs: its kind, and for a process task
    the child's pid, exit code and liveness."""

    @pytest.mark.parametrize(
        ("fn", "process", "kind"),
        [
            (double, False, TaskKind.THREAD),
            (returns_on_the_loop, False, TaskKind.LOOP),
            (double, True, TaskKind.PROCESS),
        ],
        ids=["thread", "loop", "process"],
    )
    def test_a_task_tells_its_kind(
        self, rt: Runtime, fn: Any, process: bool, kind: TaskKind
    ) -> None:
        args = () if fn is returns_on_the_loop else (1,)
        task = rt.spawn(fn, *args, process=process)
        task.wait(timeout=30.0)
        assert task.kind is kind
        assert (task.process is not None) is (kind is TaskKind.PROCESS)

    def test_the_detail_follows_the_child(self, rt: Runtime) -> None:
        """While the child runs: its pid, alive, no exit code; once it has
        ended and been reaped: the same pid and its exit code."""
        started = rt.process_context.Event()
        task = rt.spawn(returns_on_stop, started, process=True)
        assert task.process is not None
        assert started.wait(30.0)

        running = task.process.detail()
        assert running.pid is not None and running.pid != os.getpid()
        assert running.alive
        assert running.exitcode is None

        task.cancel()
        task.wait(timeout=30.0)
        ended = task.process.detail()
        assert ended == ProcessDetail(pid=running.pid, exitcode=0, alive=False)

    @pytest.mark.parametrize(
        ("end", "signum"),
        [("terminate", signal.SIGTERM), ("kill", signal.SIGKILL)],
    )
    def test_the_handle_ends_the_child(
        self, rt: Runtime, end: str, signum: int
    ) -> None:
        """terminate() and kill() reach the child; its exit code names the
        signal."""
        started = rt.process_context.Event()
        task = rt.spawn(returns_on_stop, started, process=True)
        assert task.process is not None
        assert started.wait(30.0)

        getattr(task.process, end)()
        with pytest.raises(ProcessExitError):
            task.wait(timeout=30.0)
        assert task.process.detail().exitcode == -signum
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_children_start_in_the_runtimes_context(self, rt: Runtime) -> None:
        assert rt.process_context.get_start_method() == "forkserver"

    def test_a_spawn_runtime_starts_its_children_by_spawn(self) -> None:
        config = Config(process=ProcessConfig(method="spawn"))
        with Runtime(quiet_lg(), config) as rt:
            assert rt.process_context.get_start_method() == "spawn"
            assert rt.spawn(double, 3, process=True).wait(timeout=30.0) == 6


class TestStop:
    def test_cancel_stops_the_childs_token(self, rt: Runtime) -> None:
        """The child sees its stop and returns: the task's result, with the
        task's id as the child knows it."""
        started = mp.get_context("spawn").Event()
        t = rt.spawn(returns_on_stop, started, process=True)
        assert started.wait(30.0)  # the timeout is the failure path
        t.cancel()
        assert t.wait(timeout=30.0) == t.id

    def test_a_child_ending_on_its_stop_is_stopped(self, rt: Runtime) -> None:
        started = mp.get_context("spawn").Event()
        t = rt.spawn(raises_on_stop, started, process=True)
        assert started.wait(30.0)
        t.cancel()
        with pytest.raises(StoppedError):
            t.wait(timeout=30.0)
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_the_runtimes_stop_kills_a_child_that_ignores_it(self) -> None:
        """Past the stop's timeout the child is terminated, then killed: it
        ignores SIGTERM too. Without an outcome, the stopped task is stopped."""
        rt = Runtime(quiet_lg(), QUICK_GRACE)
        rt.start()
        started = mp.get_context("spawn").Event()
        t = rt.spawn(ignores_everything, started, process=True)
        assert started.wait(30.0)  # the timeout is the failure path
        rt.shutdown(timeout=0.5)
        assert not t.alive()
        with pytest.raises(StoppedError):
            t.wait(timeout=0)
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_a_stop_forced_before_the_child_is_published_still_kills_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The child is running its call, ignoring its stop, but the parent
        thread has not published it yet when the runtime's stop forces the
        task: the force is recorded, and applied as the child is published."""
        real = mp.get_context("spawn")
        held, release = HeldAfterStart.held, HeldAfterStart.release
        held.clear()
        release.clear()

        class SpawnsHeld:
            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

            def Process(self, *args: Any, **kwargs: Any) -> Any:  # noqa: N802
                return HeldAfterStart(*args, **kwargs)

        monkeypatch.setattr(process_module.mp, "get_context", lambda _: SpawnsHeld())
        started = real.Event()
        rt = Runtime(quiet_lg(), QUICK_GRACE)
        rt.start()
        try:
            t = rt.spawn(ignores_everything, started, process=True)
            assert held.wait(30.0)  # the timeouts are the failure path
            assert started.wait(30.0)  # in its call, ignoring stop and SIGTERM
            with pytest.raises(TaskStopError):  # not published: nothing to kill yet
                rt.shutdown(timeout=0.1)  # forces the task before it is published
            release.set()
            with pytest.raises(StoppedError):
                t.wait(timeout=10.0)
        finally:
            release.set()
            for child in mp.active_children():  # a failing run leaves it running
                child.kill()
            del started  # freed here: the error caught keeps this frame in a cycle

    def test_a_child_still_starting_when_the_stop_gives_up_is_killed_once_started(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The runtime's stop forces a child whose start() is still pickling
        its arguments: once it starts, it is killed, not left running."""
        slow = SlowToPickle()
        rt = Runtime(quiet_lg(), QUICK_GRACE)
        rt.start()
        try:
            t = rt.spawn(holds_its_argument, slow, process=True)
            assert slow.entered.wait(30.0)  # the timeout is the failure path
            with pytest.raises(TaskStopError):  # not started: nothing to kill yet
                rt.shutdown(timeout=0.1)  # gives up while start() still pickles
            slow.release.set()
            with pytest.raises(StoppedError):
                t.wait(timeout=30.0)
        finally:
            slow.release.set()
            for child in mp.active_children():  # a failing run leaves it running
                child.kill()

    @pytest.mark.parametrize("before", ["stop", "parent gone"])
    def test_a_stop_before_the_call_skips_it(
        self, run_child_here: None, before: str
    ) -> None:
        """A Stop the parent sent before the child read anything, or the
        parent's end closed, as when it is gone: either is read before the
        call, which then never runs. Run in this process: _child() is the
        child's main; the parent's end of the link is the test's."""
        near, far = link()
        called = threading.Event()
        frames: queue.SimpleQueue[Any] = queue.SimpleQueue()
        with running_io() as io:
            parent = near.open(
                io, lambda c, p: frames.put(pickle.loads(p)), lambda c: None
            )
            if before == "stop":
                parent.send(pickle.dumps(Stop()))  # as the task's token stopping does
                # Queued: rt-io writes it in its own time, which a busy machine
                # delays. In the child's socket before the child starts
                assert select.select([far._sock], [], [], DUE)[0]
            else:
                parent.close()
                assert parent.closed.wait(DUE)
            process_module._child(
                (1, None, called.set, ()),
                (({}, "lg"), None),
                (far, {}, "lg"),
                MagicMock(),  # the call is skipped: nothing spawns
            )
            if before == "stop":
                report = frames.get(timeout=DUE)
                assert isinstance(report, Report)
                _, error, stopped = pickle.loads(report.payload)
                assert (stopped, error) == (True, None)
            parent.close()
        assert not called.is_set()


@pytest.fixture
def run_child_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """_child() run in this process: its loggers mocks, so this process keeps
    no child's logger, and the child state it sets restored after."""
    monkeypatch.setattr(process_module, "_task_lg", lambda *_: MagicMock())
    monkeypatch.setattr(process_module, "child_lg", lambda *_: MagicMock())
    monkeypatch.setattr(crossing_module, "child_lg", lambda *_: MagicMock())
    for attr in ("lg", "sink", "io", "endpoint", "token", "controls"):
        monkeypatch.setattr(crossing_module._Child, attr, None)


def thread_names() -> list[str]:
    """The names of the threads running here, sorted."""
    return sorted(t.name for t in threading.enumerate())


def logs_then_thread_names() -> list[str]:
    """Logs a warning, then the names of the threads running here."""
    this_task().lg.warning("from the child")
    return thread_names()


def asks_for_task_ids() -> list[int]:
    """The first ids of two ranges the parent's runtime reserves: of 3, of 1."""
    return [crossing_module.ask("task_id", 3), crossing_module.ask("task_id", 1)]


def asks_for_nothing_known() -> None:
    crossing_module.ask("no-such-op")


def asks_for_no_ids() -> None:
    crossing_module.ask("task_id", 0)


class TestAsk:
    """A child asks the parent's runtime over its link, and waits for the
    answer: its tasks' ids come from the parent's one counter."""

    def test_a_childs_task_ids_come_from_the_parents_counter(self, rt: Runtime) -> None:
        t = rt.spawn(asks_for_task_ids, process=True)
        ids = t.wait(timeout=30.0)
        after = rt.spawn(lambda: None)
        assert t.id < ids[0]
        assert ids[1] == ids[0] + 3  # the first range held 3
        assert after.id == ids[1] + 1

    def test_an_op_the_parent_does_not_serve_fails_in_the_child(
        self, rt: Runtime
    ) -> None:
        t = rt.spawn(asks_for_nothing_known, process=True)
        with pytest.raises(RuntimeError, match="no-such-op"):
            t.wait(timeout=30.0)

    def test_an_op_failing_in_the_parent_fails_in_the_child(self, rt: Runtime) -> None:
        """The parent's error is the answer: an empty range reserves nothing."""
        t = rt.spawn(asks_for_no_ids, process=True)
        with pytest.raises(RuntimeError, match="positive int, not 0"):
            t.wait(timeout=30.0)

    def test_an_ask_still_waiting_as_the_link_ends_fails(
        self, run_child_here: None
    ) -> None:
        """The parent's end closes before it answers: the wait ends with the
        link, not never. Run in this process: the link's parent end is the
        test's, which never answers."""
        near, far = link()
        asked = threading.Event()
        outcome: queue.SimpleQueue[Any] = queue.SimpleQueue()

        def asker() -> None:
            try:
                outcome.put(crossing_module.ask("task_id"))
            except Exception as e:
                outcome.put(e)

        with running_io() as io:
            parent = near.open(io, lambda c, p: asked.set(), lambda c: None)
            crossing_module.open_child((far, {}, "lg"))
            try:
                thread = threading.Thread(target=asker)
                thread.start()
                assert asked.wait(DUE)
                parent.close()
                assert isinstance(outcome.get(timeout=DUE), ClosedError)
                thread.join(DUE)
            finally:
                child_io = crossing_module._Child.io
                assert child_io is not None  # open_child() started it
                child_io.stop()


def pid() -> int:
    return os.getpid()


async def pid_on_the_loop() -> tuple[int, str]:
    return os.getpid(), threading.current_thread().name


def spawns_a_thread_and_an_async_task() -> tuple[int, int, int, str]:
    """Its own pid, and where the tasks it spawned ran."""
    on_thread = this_task().spawn(pid)
    on_loop = this_task().spawn(pid_on_the_loop)
    loop_pid, loop_thread = on_loop.wait(timeout=30.0)
    return os.getpid(), on_thread.wait(timeout=30.0), loop_pid, loop_thread


def tells_once_stopped(said: Chan[str], started: threading.Event) -> None:
    started.set()
    this_task().token.wait()
    said.send("stopped", timeout=30.0)


def leaves_a_task_running(said: Chan[str]) -> None:
    """Returns with the task it spawned running, waiting for its stop: a task
    whose token stops before it starts skips its call."""
    started = threading.Event()
    this_task().spawn(tells_once_stopped, said, started)
    assert started.wait(30.0)  # the deadline is the failure path


def spawns_ids(count: int) -> list[int]:
    """The ids of *count* tasks it spawns here."""
    tasks = [this_task().spawn(int) for _ in range(count)]
    for t in tasks:
        t.wait(timeout=30.0)
    return [t.id for t in tasks]


def spawns_a_process() -> None:
    this_task().spawn(int, process=True)


class TestLocalRuntime:
    """A process task's child runs a runtime of its own on its first spawn:
    thread and async tasks live there, stop with the task, and take their ids
    from the parent's counter."""

    def test_thread_and_async_tasks_run_in_the_child(self, rt: Runtime) -> None:
        t = rt.spawn(spawns_a_thread_and_an_async_task, process=True)
        child, on_thread, on_loop, loop_thread = t.wait(timeout=30.0)
        assert child != os.getpid()
        assert on_thread == on_loop == child
        assert loop_thread == "appinfra-rt-loop"

    def test_a_task_still_running_is_stopped_and_waited_for(self, rt: Runtime) -> None:
        """The call returns: its tasks are told to stop and waited for before
        the child reports, so what they sent is here once the task ends."""
        said: Chan[str] = Chan(1)
        t = rt.spawn(leaves_a_task_running, said, process=True)
        t.wait(timeout=30.0)
        assert said.recv(timeout=0) == "stopped"

    def test_ids_are_unique_across_children_and_ranges(self) -> None:
        """Ranges of 4: each child takes several, and no id repeats."""
        config = Config(process=ProcessConfig(task_ids=4))
        with Runtime(quiet_lg(), config) as rt:
            children = [rt.spawn(spawns_ids, 10, process=True) for _ in range(2)]
            here = [rt.spawn(int) for _ in range(3)]
            ids = [i for c in children for i in c.wait(timeout=30.0)]
            ids += [c.id for c in children] + [t.id for t in here]
        assert len(ids) == len(set(ids)) == 25

    def test_a_child_that_spawns_nothing_runs_no_runtime(self, rt: Runtime) -> None:
        """Its main runs the call; rt-io serves the link, nothing more."""
        t = rt.spawn(thread_names, process=True)
        assert t.wait(timeout=30.0) == ["MainThread", "appinfra-rt-io"]

    def test_a_child_starts_no_process(self, rt: Runtime) -> None:
        t = rt.spawn(spawns_a_process, process=True)
        with pytest.raises(RuntimeError, match="only the root runtime"):
            t.wait(timeout=30.0)


class TestThreads:
    def test_a_child_runs_main_and_rt_io_alone(self, rt: Runtime) -> None:
        """The stop signal and the outcome are frames on the child's link,
        served by rt-io: no thread waits for either. The task runs inline on
        main; it logs nothing, so the log queue starts no feeder."""
        names = rt.spawn(thread_names, process=True).wait(timeout=30.0)
        assert names == ["MainThread", "appinfra-rt-io"]

    def test_a_child_that_logs_runs_main_and_rt_io_alone(self, rt: Runtime) -> None:
        """Its records are frames on the link too: no feeder thread."""
        names = rt.spawn(logs_then_thread_names, process=True).wait(timeout=30.0)
        assert names == ["MainThread", "appinfra-rt-io"]

    def test_idle_process_tasks_hold_no_thread_here(self, rt: Runtime) -> None:
        """32 children running, idle: rt-io waits for every one of them, and
        the threads that started them are gone. Polled: a starting thread
        ends once it has handed its child to rt-io, which nothing signals."""
        ready: Chan[int] = Chan(IDLE)
        before = set(thread_names())
        tasks = [rt.spawn(idle_until_stopped, ready, process=True) for _ in range(IDLE)]
        for _ in range(IDLE):
            ready.recv(timeout=30.0)
        assert _until(lambda: set(thread_names()) <= before, timeout=30.0), sorted(
            set(thread_names()) - before
        )
        for t in tasks:
            t.cancel()
        for t in tasks:
            with pytest.raises(StoppedError):
                t.wait(timeout=30.0)


# Process tasks held idle at once
IDLE = 32


def idle_until_stopped(ready: Chan[int]) -> None:
    """Say it runs, then wait for the task's stop."""
    ready.send(1, timeout=30.0)
    this_task().token.wait()
    raise StoppedError()
