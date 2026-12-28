# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for tasks spawned with target=Target.ISOLATED: a call in a child process."""

from __future__ import annotations

import contextlib
import gc
import multiprocessing as mp
import os
import pickle
import queue
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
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
    Scope,
    StoppedError,
    StopSignal,
    Target,
    TaskDone,
    TaskKind,
    TaskLostError,
    this_task,
)
from appinfra.runtime.chan.link import Control, link, pack, unpack
from appinfra.runtime.core import process as process_module
from appinfra.runtime.core.cross import controls as controls_module
from appinfra.runtime.core.cross.controls import Report, Stop
from appinfra.runtime.core.ids import BLOCK_SIZE
from appinfra.runtime.relay import ThreadRelay
from tests.helpers.crash import crash
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import WIRE, as_rt_io, running_io
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a frame or a call expected now may take: the failure path
DUE = 10.0


# The child imports these by name: module level, as it finds them by name


def double(n: int) -> int:
    return n * 2


def fails(message: str) -> None:
    raise ValueError(message)


@dataclass(frozen=True)
class FrozenError(Exception):
    """Refuses to have any attribute set, __notes__ too."""


def fails_frozen() -> None:
    raise FrozenError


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


def pid_and_group() -> tuple[int, int]:
    return os.getpid(), os.getpgrp()


def pids_of_one_spawned_with_no_target() -> tuple[int, int]:
    """This process's pid, and that of a task it spawns with no target."""
    return os.getpid(), this_task().spawn(child_pid).wait(DUE)


def returns_on_stop(started: Any) -> int:
    """Waits for its stop, then returns its task id, as the child sees it."""
    started.set()
    this_task().stop.wait()
    return this_task().id


def raises_on_stop(started: Any) -> None:
    started.set()
    this_task().stop.wait()
    raise StoppedError()


def ignores_everything(started: Any = None) -> None:
    """Ignores its stop and SIGTERM: only a kill ends it. Sets *started*, if
    given, once SIGTERM is ignored."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if started is not None:
        started.set()
    threading.Event().wait()


def starts_a_subprocess(pids: Any) -> None:
    """Starts a subprocess and sends its pid on *pids*, then ignores its stop
    as ignores_everything() does: only a kill ends it."""
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    pids.put(sleeper.pid)
    ignores_everything()


def gone(pid: int) -> bool:
    """True once *pid* has ended, within 30 s."""

    def ended() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    return wait_until(ended, 30.0)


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
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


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
        assert rt.spawn(double, 21, target=Target.ISOLATED).wait(timeout=30.0) == 42

    def test_it_runs_in_another_process(self, rt: Runtime) -> None:
        assert (
            rt.spawn(child_pid, target=Target.ISOLATED).wait(timeout=30.0)
            != os.getpid()
        )

    def test_it_leads_a_process_group_of_its_own(self, rt: Runtime) -> None:
        """Out of the terminal's group: its Ctrl-C reaches the main process
        alone, whose stop reaches the child in order."""
        pid, group = rt.spawn(pid_and_group, target=Target.ISOLATED).wait(30.0)
        assert group == pid != os.getpgrp()

    def test_it_stays_in_the_callers_group_if_configured_so(self) -> None:
        """For a program that handles the terminal's signals in its children."""
        config = local_config(process=ProcessConfig(own_process_group=False))
        with Runtime(quiet_lg(), config) as rt:
            _, group = rt.spawn(pid_and_group, target=Target.ISOLATED).wait(30.0)
        assert group == os.getpgrp()

    def test_no_target_is_isolated_where_the_config_says(self) -> None:
        """In the main process and in a child alike."""
        config = Config(default_target=Target.ISOLATED)
        with Runtime(quiet_lg(), config) as rt:
            child, spawned = rt.spawn(pids_of_one_spawned_with_no_target).wait(DUE)
        assert len({os.getpid(), child, spawned}) == 3

    def test_an_exception_comes_back_with_the_childs_traceback(
        self, rt: Runtime
    ) -> None:
        t = rt.spawn(fails, "no", target=Target.ISOLATED)
        with pytest.raises(ValueError, match="no") as caught:
            t.wait(timeout=30.0)
        assert any("in fails" in note for note in caught.value.__notes__)

    def test_an_exception_that_takes_no_note_comes_back_without(
        self, rt: Runtime
    ) -> None:
        with pytest.raises(FrozenError):
            rt.spawn(fails_frozen, target=Target.ISOLATED).wait(timeout=30.0)

    def test_the_childs_traceback_reaches_a_done_chan(self, rt: Runtime) -> None:
        """The outcome comes back from the child pickled: the traceback, a
        note on the error, comes along to the end on the done Chan."""
        done: Chan[TaskDone] = Chan(1)
        rt.spawn(fails, "no", done=done, target=Target.ISOLATED)
        end = done.recv(timeout=30.0)
        assert isinstance(end.error, ValueError)
        assert any("in fails" in note for note in getattr(end.error, "__notes__", ()))

    def test_an_unpicklable_result_is_named(self, rt: Runtime) -> None:
        t = rt.spawn(returns_unpicklable, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="how the task ended could not be sent"):
            t.wait(timeout=30.0)

    def test_an_outcome_the_parent_cannot_unpickle_is_named(self, rt: Runtime) -> None:
        """The child's round trip passes, the parent's load fails: a RuntimeError
        naming the task, caused by the load's error."""
        t = rt.spawn(returns_a_child_only_class, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match=f"task {t.id}") as caught:
            t.wait(timeout=30.0)
        assert isinstance(caught.value.__cause__, ModuleNotFoundError)

    def test_an_exit_without_an_outcome_names_the_exit_code(self, rt: Runtime) -> None:
        t = rt.spawn(exits_hard, 3, target=Target.ISOLATED)
        with pytest.raises(ProcessExitError) as caught:
            t.wait(timeout=30.0)
        assert caught.value.exitcode == 3

    def test_a_killed_child_names_the_signal(self, rt: Runtime) -> None:
        t = rt.spawn(killed, target=Target.ISOLATED)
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
            rt.spawn(exits_hard_holding, held, done=done, target=Target.ISOLATED)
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
        rt.spawn(exits_hard, 3, done=done, target=Target.ISOLATED)
        end = done.recv(timeout=30.0)
        assert isinstance(end.error, ProcessExitError)
        assert end.error.exitcode == 3

    def test_a_link_that_fails_to_open_leaves_neither_end_open(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The run's endpoint cannot open: the task fails with its error, and
        both ends of its link are closed, not left to the collector."""
        made: list[Any] = []
        real_link = controls_module.link

        def recorded() -> Any:
            ends = real_link()
            made.extend(ends)
            return ends

        def refused(*_: Any) -> Any:
            raise OSError("no more descriptors")

        monkeypatch.setattr(controls_module, "link", recorded)
        monkeypatch.setattr(controls_module, "Endpoint", refused)
        with pytest.raises(OSError, match="no more descriptors"):
            rt.spawn(double, 1, target=Target.ISOLATED).wait(timeout=30.0)
        assert len(made) == 2
        assert all(end._sock is None for end in made)  # Private: released

    def test_a_reaped_childs_descriptors_close_once_nothing_uses_it(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A thread that starts another child polls this one meanwhile, through
        its Popen: its pipe stays open until then, and not longer. A late
        kill(), as a shutdown racing the end sends, does nothing."""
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
        t = rt.spawn(double, 2, target=Target.ISOLATED)
        assert t.wait(timeout=30.0) == 4
        polled = started.pop()._popen  # Private: as multiprocessing's poll has it
        assert polled is not None
        closes = polled.finalizer
        assert closes.still_active()
        del polled
        assert wait_until(lambda: not closes.still_active())
        assert t.kill().wait(0) == 4

    def test_its_end_is_sent_on_done(self, rt: Runtime) -> None:
        done: Chan[TaskDone] = Chan(1)
        t = rt.spawn(double, 4, name="d", done=done, target=Target.ISOLATED)
        end = done.recv(timeout=30.0)
        assert (end.task_id, end.name, end.result, end.error) == (t.id, "d", 8, None)


def reported(task: Any, report: tuple[Any, ...]) -> None:
    """*task*'s child exited with *report*, given to *task* as the child's
    Report frame gives it, and its outcome recorded from it."""
    with as_rt_io():
        task.control(Report(pickle.dumps(report)))
    task._record(0)


def process_task(on_end: Callable[[Any], None] = lambda _: None) -> Any:
    """A process task not launched, reporting its end to *on_end*: its
    outcome is recorded directly."""
    return process_module._ProcessTask(
        lg=MagicMock(),
        io=MagicMock(),  # no link is made
        relay=MagicMock(),  # no record comes
        peers=MagicMock(),  # no link is made
        answer=MagicMock(),  # no ask comes
        spawner=MagicMock(),  # no child starts
        config=ProcessConfig(),
        on_end=on_end,
        task_id=1,
        name=None,
        fn=double,
        args=(),
        stop=StopSignal(),
        derive_lg=None,
    )


def fails_to_report(_: Any) -> None:
    """An end hook that raises, as a log handler raising from emit() makes
    the runtime's failure log for a detached task raise."""
    raise RuntimeError("the handler failed")


class TestEnd:
    def test_a_log_watch_that_fails_leaves_no_child(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The relay cannot read the log socket, as when out of descriptors:
        the task fails with that error, and no child is left running."""

        def refuses(_: ThreadRelay, sock: socket.socket, *__: Any) -> None:
            sock.close()  # as watch() does with what it cannot serve
            raise OSError("no descriptors left")

        monkeypatch.setattr(ThreadRelay, "watch", refuses)
        try:
            task = rt.spawn(ignores_everything, target=Target.ISOLATED)
            with pytest.raises(OSError, match="no descriptors left"):
                task.wait(DUE)
            assert mp.active_children() == []
        finally:  # what a failure leaves: not watched, so killed here
            for child in mp.active_children():
                child.kill()
                child.join(DUE)

    def test_an_end_hook_that_raises_still_ends_the_task(self) -> None:
        """The error goes on to the caller; join() returns all the same."""
        task = process_task(fails_to_report)
        with pytest.raises(RuntimeError, match="the handler failed"):
            task._complete()
        assert task.join(0)


class TestReport:
    """The child's report decides the outcome; the parent's stop only counts
    when no report arrives."""

    def test_a_reported_stop_is_a_stop_with_the_parent_not_stopped(self) -> None:
        """The child set its own stop and ended on it."""
        task = process_task()
        reported(task, (None, None, True))
        assert (task.stopped, task.exception) == (True, None)

    def test_a_reported_failure_stays_one_with_the_parent_stopped(self) -> None:
        """The child raised StoppedError with its stop not set, a failure; the
        parent was cancelled before it read the report."""
        task = process_task()
        task.stop.set()
        reported(task, (None, StoppedError("its own"), False))
        assert task.stopped is False
        assert isinstance(task.exception, StoppedError)


async def returns_on_the_loop() -> int:
    return 1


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


class TestKill:
    def test_a_child_ignoring_sigterm_is_killed(self, rt: Runtime) -> None:
        """SIGKILL at once: the exit code says so."""
        started = rt.process_context.Event()
        task = rt.spawn(ignores_everything, started, target=Target.ISOLATED)
        assert task.process is not None
        assert started.wait(30.0)
        assert task.kill().join(30.0)
        with pytest.raises(StoppedError):
            task.wait(0)
        assert task.process.detail().exitcode == -signal.SIGKILL
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_a_kill_ends_what_the_child_started_too(self, rt: Runtime) -> None:
        """The child leads its group: a kill reaches the processes it started,
        which no terminal's Ctrl-C reaches any more."""
        pids = rt.process_context.Queue()
        task = rt.spawn(starts_a_subprocess, pids, target=Target.ISOLATED)
        pid = pids.get(timeout=30.0)
        try:
            assert task.kill().join(30.0)
            assert gone(pid)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        del pids

    def test_an_interrupt_in_a_with_blocks_stop_kills_the_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As a second Ctrl-C while leaving the with block: the child deaf to
        its stop gets SIGKILL, and has ended once the interrupt goes on."""
        with (
            pytest.raises(KeyboardInterrupt),
            Runtime(quiet_lg(), local_config()) as rt,
        ):
            started = rt.process_context.Event()
            task = rt.spawn(ignores_everything, started, target=Target.ISOLATED)
            assert started.wait(30.0)
            ends_within = rt._ends_within  # Private

            def interrupted_once(*args: Any) -> bool:
                monkeypatch.setattr(rt, "_ends_within", ends_within)
                raise KeyboardInterrupt

            monkeypatch.setattr(rt, "_ends_within", interrupted_once)
            raise KeyboardInterrupt  # the first
        assert task.process is not None
        assert task.process.detail().exitcode == -signal.SIGKILL
        del started


class TestKindAndDetail:
    """What a task tells about how it runs: its kind, and for a process task
    the child's pid, exit code and liveness."""

    @pytest.mark.parametrize(
        ("fn", "target", "kind"),
        [
            (double, Target.LOCAL, TaskKind.THREAD),
            (returns_on_the_loop, Target.LOCAL, TaskKind.LOOP),
            (double, None, TaskKind.THREAD),
            (double, Target.ISOLATED, TaskKind.PROCESS),
        ],
        ids=["thread", "loop", "default", "process"],
    )
    def test_a_task_tells_its_kind(
        self, rt: Runtime, fn: Any, target: Target | None, kind: TaskKind
    ) -> None:
        args = () if fn is returns_on_the_loop else (1,)
        task = rt.spawn(fn, *args, target=target)
        task.wait(timeout=30.0)
        assert task.kind is kind
        assert (task.process is not None) is (kind is TaskKind.PROCESS)

    def test_the_detail_follows_the_child(self, rt: Runtime) -> None:
        """While the child runs: its pid, alive, no exit code; once it has
        ended and been reaped: the same pid and its exit code."""
        started = rt.process_context.Event()
        task = rt.spawn(returns_on_stop, started, target=Target.ISOLATED)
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

    def test_a_child_a_signal_ended_fails_its_task(self, rt: Runtime) -> None:
        """Killed from outside, not by its task: its exit code names the
        signal."""
        started = rt.process_context.Event()
        task = rt.spawn(returns_on_stop, started, target=Target.ISOLATED)
        assert task.process is not None
        assert started.wait(30.0)

        crash(task.process)
        with pytest.raises(ProcessExitError):
            task.wait(timeout=30.0)
        assert task.process.detail().exitcode == -signal.SIGKILL
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_children_start_in_the_runtimes_context(self, rt: Runtime) -> None:
        assert rt.process_context.get_start_method() == "forkserver"

    def test_a_spawn_runtime_starts_its_children_by_spawn(self) -> None:
        config = local_config(process=ProcessConfig(method="spawn"))
        with Runtime(quiet_lg(), config) as rt:
            assert rt.process_context.get_start_method() == "spawn"
            assert rt.spawn(double, 3, target=Target.ISOLATED).wait(timeout=30.0) == 6


class TestStop:
    def test_cancel_stops_the_child(self, rt: Runtime) -> None:
        """The child sees its stop and returns: the task's result, with the
        task's id as the child knows it."""
        started = mp.get_context("spawn").Event()
        t = rt.spawn(returns_on_stop, started, target=Target.ISOLATED)
        assert started.wait(30.0)  # the timeout is the failure path
        t.cancel()
        assert t.wait(timeout=30.0) == t.id

    def test_a_child_ending_on_its_stop_is_stopped(self, rt: Runtime) -> None:
        started = mp.get_context("spawn").Event()
        t = rt.spawn(raises_on_stop, started, target=Target.ISOLATED)
        assert started.wait(30.0)
        t.cancel()
        with pytest.raises(StoppedError):
            t.wait(timeout=30.0)
        del started  # freed here: the error caught keeps this frame in a cycle

    def test_the_runtimes_stop_kills_a_child_that_ignores_it(self) -> None:
        """Past the stop's timeout the child is terminated, then killed: it
        ignores SIGTERM too. Without an outcome, the stopped task is stopped."""
        rt = Runtime(quiet_lg(), local_config())
        rt.start()
        started = mp.get_context("spawn").Event()
        t = rt.spawn(ignores_everything, started, target=Target.ISOLATED)
        assert started.wait(30.0)  # the timeout is the failure path
        rt.cancel(0.5).join()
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
        rt = Runtime(quiet_lg(), local_config(kill_timeout=0))
        rt.start()
        try:
            t = rt.spawn(ignores_everything, started, target=Target.ISOLATED)
            assert held.wait(30.0)  # the timeouts are the failure path
            assert started.wait(30.0)  # in its call, ignoring stop and SIGTERM
            rt.cancel(0.1).join()  # forces the task before it is published
            assert t.lost  # not published: nothing to kill yet
            with pytest.raises(TaskLostError):
                t.wait(0)
            release.set()
            assert t._t.join(10.0)  # Private: its child, killed once published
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
        rt = Runtime(quiet_lg(), local_config(kill_timeout=0))
        rt.start()
        try:
            t = rt.spawn(holds_its_argument, slow, target=Target.ISOLATED)
            assert slow.entered.wait(30.0)  # the timeout is the failure path
            rt.cancel(0.1).join()  # gives up while start() still pickles
            assert t.lost  # not started: nothing to kill yet
            slow.release.set()
            assert t._t.join(30.0)  # Private: its child, killed once started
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
        log, child_log = socket.socketpair()  # the run's log socket, unused
        called = threading.Event()
        frames: queue.SimpleQueue[Any] = queue.SimpleQueue()
        with running_io() as io, log, child_log:
            parent = near.open(io, lambda c, p: frames.put(unpack(p)), lambda c: None)
            if before == "stop":
                # As the task's cancel() does
                parent.send(pack(Control(Stop(None))))
                # Queued: rt-io writes it in its own time, which a busy machine
                # delays. In the child's socket before the child starts
                assert select.select([far._sock], [], [], DUE)[0]
            else:
                parent.close()
                assert parent.closed.wait(DUE)
            process_module._child(
                (1, None, None, called.set, ()),
                (MagicMock(), None),
                controls_module.Linked(far, MagicMock(), child_log, 0, 1, WIRE),
                MagicMock(),  # the call is skipped: nothing spawns
                False,  # this process: pytest keeps its group
            )
            if before == "stop":
                control = frames.get(timeout=DUE)
                assert isinstance(control, Control)
                report = control.frame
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
    monkeypatch.setattr(controls_module, "child_lg", lambda *_: MagicMock())
    for attr in ("lg", "sink", "io", "endpoint", "stop", "controls"):
        monkeypatch.setattr(controls_module._Child, attr, None)


def thread_names() -> list[str]:
    """The names of the threads running here, sorted."""
    return sorted(t.name for t in threading.enumerate())


def logs_then_thread_names() -> list[str]:
    """Logs a warning, then the names of the threads running here."""
    this_task().lg.warning("from the child")
    return thread_names()


def asks_for_nothing_known() -> str | None:
    """Ask the parent's runtime an op it does not serve; the answer's error."""
    answers: queue.SimpleQueue[Any] = queue.SimpleQueue()
    controls_module.ask("no-such-op", None, answers.put)
    answer = answers.get(timeout=DUE)
    return None if answer is None else answer.error


def spawns_where_asking_fails() -> tuple[str, str]:
    """In a child: have the main process spawn, twice, while its spawn handler
    raises; how each spawn ended."""
    came = []
    for _ in range(2):
        task = this_task().spawn(len, "abc", target=Target.ISOLATED)
        try:
            came.append(f"returned {task.wait(DUE)}")
        except Exception as e:
            came.append(f"{type(e).__name__}: {e}")
    return came[0], came[1]


def asks_left_by_spawns() -> tuple[int, int]:
    """In a child, its task in a Scope of the main process: the asks still
    unanswered as a joined spawn returns, then as one the main runtime makes."""
    controls = controls_module._Child.controls
    assert controls is not None  # in a child
    left = []
    for target in (Target.LOCAL, Target.ISOLATED):
        this_task().spawn(len, "abc", target=target)
        left.append(len(controls._asks))  # Private
    return left[0], left[1]


class TestAsk:
    """A child asks the parent's runtime over its link, without waiting: the
    answer comes to the function given."""

    def test_a_spawn_in_a_child_returns_once_the_main_runtime_answered(
        self, rt: Runtime
    ) -> None:
        """What the child does next, on any link, comes after the main runtime
        holds the task: its asker may end in the main process at once."""
        with Scope(rt) as scope:
            t = rt.spawn(asks_left_by_spawns, target=Target.ISOLATED, scope=scope)
            assert t.wait(timeout=30.0) == (0, 0)

    def test_a_handler_that_raises_answers_with_its_error(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The child's spawn fails with why, never waits for good, and the
        link serves the next ask the same."""

        def refuses(process: Any, data: Any) -> None:
            raise ValueError("refused by the handler")

        monkeypatch.setitem(rt._asked, "spawn", refuses)
        t = rt.spawn(spawns_where_asking_fails, target=Target.ISOLATED)
        for came in t.wait(timeout=30.0):
            assert came.startswith("RuntimeError") and "refused by" in came, came

    def test_an_op_the_parent_does_not_serve_is_answered_with_an_error(
        self, rt: Runtime
    ) -> None:
        t = rt.spawn(asks_for_nothing_known, target=Target.ISOLATED)
        assert "no-such-op" in t.wait(timeout=30.0)

    def test_an_ask_still_waiting_as_the_link_ends_is_answered_none(
        self, run_child_here: None
    ) -> None:
        """The parent's end closes before it answers. Run in this process: the
        link's parent end is the test's, which never answers."""
        near, far = link()
        log, child_log = socket.socketpair()  # the run's log socket, unused
        asked = threading.Event()
        answers: queue.SimpleQueue[Any] = queue.SimpleQueue()
        with running_io() as io, log, child_log:
            parent = near.open(io, lambda c, p: asked.set(), lambda c: None)
            linked = controls_module.Linked(far, MagicMock(), child_log, 0, 1, WIRE)
            controls_module.open_child(linked)
            try:
                controls_module.ask("spawn", None, answers.put)
                assert asked.wait(DUE)
                parent.close()
                assert answers.get(timeout=DUE) is None
            finally:
                child_io = controls_module._Child.io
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
    this_task().stop.wait()
    said.send("stopped", timeout=30.0)


def leaves_a_task_running(said: Chan[str]) -> None:
    """Returns with the task it spawned running, waiting for its stop: a task
    stopped before it starts skips its call."""
    started = threading.Event()
    this_task().spawn(tells_once_stopped, said, started)
    assert started.wait(30.0)  # the deadline is the failure path


def told_to_stop(up: Chan[None]) -> bool:
    """Reports on *up* once running, then: True once told to stop."""
    up.send(None)
    return this_task().stop.wait(DUE)


def waits_for_a_task(up: Chan[None]) -> bool:
    """What the told_to_stop() it spawns returns: a Task's wait does not end
    with this task's own stop."""
    told: bool = this_task().spawn(told_to_stop, up).wait(timeout=30.0)
    return told


def spawns_ids(count: int) -> list[int]:
    """The ids of *count* tasks it spawns here."""
    tasks = [this_task().spawn(int) for _ in range(count)]
    for t in tasks:
        t.wait(timeout=30.0)
    return [t.id for t in tasks]


class TestLocalRuntime:
    """A process task's child runs a runtime of its own on its first spawn:
    thread and async tasks live there, stop with the task, and take their ids
    from the parent's counter."""

    def test_thread_and_async_tasks_run_in_the_child(self, rt: Runtime) -> None:
        t = rt.spawn(spawns_a_thread_and_an_async_task, target=Target.ISOLATED)
        child, on_thread, on_loop, loop_thread = t.wait(timeout=30.0)
        assert child != os.getpid()
        assert on_thread == on_loop == child
        assert loop_thread == "appinfra-rt-loop"

    def test_a_task_still_running_is_stopped_and_waited_for(self, rt: Runtime) -> None:
        """The call returns: its tasks are told to stop and waited for before
        the child reports, so what they sent is here once the task ends."""
        said: Chan[str] = Chan(1)
        t = rt.spawn(leaves_a_task_running, said, target=Target.ISOLATED)
        t.wait(timeout=30.0)
        assert said.recv(timeout=0) == "stopped"

    def test_a_cancel_of_the_task_tells_the_childs_tasks(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        t = rt.spawn(waits_for_a_task, up, target=Target.ISOLATED)
        up.recv(timeout=30.0)
        assert t.cancel().wait(timeout=30.0) is True

    def test_the_runtimes_stop_tells_the_childs_tasks(self) -> None:
        with Runtime(quiet_lg(), local_config()) as rt:
            up: Chan[None] = Chan(None)
            t = rt.spawn(waits_for_a_task, up, target=Target.ISOLATED)
            up.recv(timeout=30.0)
            rt.cancel(30.0).join()
            assert t.wait(timeout=0) is True

    def test_ids_are_unique_across_children(self, rt: Runtime) -> None:
        """Each child numbers its tasks in a block of its own, asking nothing."""
        children = [rt.spawn(spawns_ids, 10, target=Target.ISOLATED) for _ in range(2)]
        here = [rt.spawn(int) for _ in range(3)]
        theirs = [c.wait(timeout=30.0) for c in children]
        ids = [i for each in theirs for i in each]
        ids += [c.id for c in children] + [t.id for t in here]
        assert len(ids) == len(set(ids)) == 25
        blocks = [{i // BLOCK_SIZE for i in each} for each in theirs]
        assert all(len(block) == 1 for block in blocks) and blocks[0] != blocks[1]
        assert all(t.id < BLOCK_SIZE for t in [*children, *here])

    def test_a_childs_id_on_its_links_is_its_block(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One number per child, though a task stopped before its child starts
        takes a block and makes no link."""
        start, held = process_module._ProcessTask._start, threading.Event()
        started: list[Any] = []

        def held_start(t: Any) -> None:
            if t.name == "never":
                assert held.wait(DUE)
            started.append(t)
            start(t)

        monkeypatch.setattr(process_module._ProcessTask, "_start", held_start)
        never = rt.spawn(double, 1, name="never", target=Target.ISOLATED)
        never.cancel()
        held.set()
        with pytest.raises(StoppedError):
            never.wait(timeout=DUE)
        assert rt.spawn(double, 2, target=Target.ISOLATED).wait(timeout=DUE) == 4
        task = started[-1]  # Private: the second's, made into a link
        assert task._crossing.linked.me == task._spawner._block

    def test_a_child_that_spawns_nothing_runs_no_runtime(self, rt: Runtime) -> None:
        """Its main runs the call; rt-io serves the link, nothing more."""
        t = rt.spawn(thread_names, target=Target.ISOLATED)
        assert t.wait(timeout=30.0) == ["MainThread", "appinfra-rt-io"]


class TestThreads:
    def test_a_child_runs_main_and_rt_io_alone(self, rt: Runtime) -> None:
        """The stop signal and the outcome are frames on the child's link,
        served by rt-io: no thread waits for either. The task runs inline on
        main; it logs nothing, so the log queue starts no feeder."""
        names = rt.spawn(thread_names, target=Target.ISOLATED).wait(timeout=30.0)
        assert names == ["MainThread", "appinfra-rt-io"]

    def test_a_child_that_logs_runs_main_and_rt_io_alone(self, rt: Runtime) -> None:
        """Its records are frames on the link too: no feeder thread."""
        names = rt.spawn(logs_then_thread_names, target=Target.ISOLATED).wait(
            timeout=30.0
        )
        assert names == ["MainThread", "appinfra-rt-io"]

    def test_idle_process_tasks_hold_no_thread_here(self, rt: Runtime) -> None:
        """32 children running, idle: rt-io waits for every one of them, the
        log thread reads all their log sockets, and the threads that started
        them are gone. Polled: a starting thread ends once it has handed its
        child to rt-io, which nothing signals."""
        ready: Chan[int] = Chan(IDLE)
        before = set(thread_names()) | {"appinfra-rt-log"}
        tasks = [
            rt.spawn(idle_until_stopped, ready, target=Target.ISOLATED)
            for _ in range(IDLE)
        ]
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
    this_task().stop.wait()
    raise StoppedError()
