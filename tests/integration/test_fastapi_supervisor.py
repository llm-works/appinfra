# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Supervisor of a server's subprocess, on a real Runtime: its runs are
thread tasks standing in for the subprocess, each sending its port, then
ending as the test tells it."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.app.fastapi.errors import StartError
from appinfra.app.fastapi.runtime.supervisor import Restarts, Supervisor
from appinfra.runtime import Chan, Runtime, StoppedError, Task, TaskDone, this_task
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

NO_PORT = 0  # a run that fails before it serves
SILENT = -1  # a run that never serves, until stopped


def _run(events: Chan[Any], port: int, control: Chan[str]) -> None:
    """Serve on *port*, then fail or end as *control* says; a stop ends it."""
    if port == NO_PORT:
        raise RuntimeError("bind failed")
    if port != SILENT:
        events.send(port)
    if control.recv(DUE * 3, stop=this_task().stop) == "fail":
        raise RuntimeError("crashed")


class Runs:
    """Launches the runs on *rt*, the nth serving on the nth of *ports*;
    each launch's port is sent on *launched*."""

    def __init__(self, rt: Runtime, ports: list[int]) -> None:
        self._rt = rt
        self._ports = iter(ports)
        self.control: Chan[str] = Chan(None)
        self.launched: Chan[int] = Chan(None)

    def __call__(self, events: Chan[Any]) -> Task:
        port = next(self._ports)
        task = self._rt.spawn(_run, events, port, self.control, name="run", done=events)
        self.launched.send(port)
        return task


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), local_config()) as runtime:
        yield runtime


def _unwatched() -> None:
    """A run's end, which the test does not watch."""


def _supervisor(
    rt: Runtime, ports: list[int], restarts: Restarts = Restarts(True, 0, 0.0)
) -> tuple[Supervisor, Runs]:
    runs = Runs(rt, ports)
    return Supervisor(rt.lg, rt, "srv", runs, restarts, _unwatched), runs


def _wait(supervisor: Supervisor) -> None:
    """supervisor.wait(), once its watcher has ended: a watcher that does not
    end fails the test at DUE, where wait() would block for ever."""
    watcher = supervisor._watcher  # Private: the task wait() waits for
    assert watcher is not None and watcher.join(DUE), "the runs did not end"
    supervisor.wait()


class TestStart:
    def test_it_returns_once_the_first_run_serves(self, rt: Runtime) -> None:
        supervisor, _ = _supervisor(rt, [8001])
        supervisor.start(DUE)
        assert supervisor.port == 8001
        assert supervisor.task is not None and supervisor.running
        supervisor.stop(DUE)
        assert supervisor.task is None and supervisor.port == 0
        assert not supervisor.running

    def test_a_run_that_ends_before_it_serves_fails_it(self, rt: Runtime) -> None:
        """Not restarted: StartError, caused by what the run raised."""
        supervisor, runs = _supervisor(rt, [NO_PORT, 8002])
        with pytest.raises(StartError, match="srv: ended before it served") as raised:
            supervisor.start(DUE)
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert supervisor.task is None and not supervisor.running
        assert runs.launched.recv(DUE) == NO_PORT
        with pytest.raises(TimeoutError):
            runs.launched.recv(timeout=0)  # no second run

    def test_each_run_that_ends_is_reported_and_one_stopped_too(
        self, rt: Runtime
    ) -> None:
        ends: Chan[None] = Chan(None)
        runs = Runs(rt, [8001, 8002])
        restarts = Restarts(True, 0, 0.0)
        supervisor = Supervisor(
            rt.lg, rt, "srv", runs, restarts, lambda: ends.send(None)
        )
        supervisor.start(DUE)
        runs.control.send("fail")
        ends.recv(DUE)  # the first run's
        assert runs.launched.recv(DUE) == 8001
        assert runs.launched.recv(DUE) == 8002
        supervisor.stop(DUE)
        ends.recv(DUE)
        with pytest.raises(TimeoutError):  # each run reported once
            ends.recv(timeout=0)

    def test_the_end_of_a_run_stop_took_over_is_not_reported_again(
        self, rt: Runtime
    ) -> None:
        """A late report of it, from a watcher that outlived its stop, would
        end a later run's requests."""
        ends: list[None] = []
        runs = Runs(rt, [8001])
        restarts = Restarts(True, 0, 0.0)
        supervisor = Supervisor(
            rt.lg, rt, "srv", runs, restarts, lambda: ends.append(None)
        )
        supervisor.start(DUE)
        task = supervisor.task
        assert task is not None
        supervisor.stop(DUE)
        assert len(ends) == 1  # stop()'s own report

        supervisor._ended(TaskDone(task.id, "run", None, None))  # Private: the late one

        assert len(ends) == 1

    def test_a_run_that_does_not_serve_in_time_times_it_out(self, rt: Runtime) -> None:
        """A StartError, as any start that did not come up, and a TimeoutError."""
        supervisor, _ = _supervisor(rt, [SILENT])
        with pytest.raises(StartError, match="srv: not serving") as raised:
            supervisor.start(0)
        assert isinstance(raised.value, TimeoutError)
        supervisor.stop(DUE)
        assert supervisor.task is None

    def test_a_watcher_left_running_by_a_stop_is_logged(self, rt: Runtime) -> None:
        """Its join fails: the next start would say "already running"."""
        lg = MagicMock()
        runs = Runs(rt, [8001])
        supervisor = Supervisor(lg, rt, "srv", runs, Restarts(True, 0, 0.0), _unwatched)
        supervisor.start(DUE)
        watcher = supervisor._watcher  # Private: replaced by one that never ends
        supervisor._watcher = MagicMock()
        supervisor._watcher.join.return_value = False
        try:
            supervisor.stop(DUE)
        finally:
            assert watcher is not None
            watcher.cancel()
        lg.warning.assert_called_once_with(
            "server watcher did not stop", extra={"server": "srv"}
        )

    def test_a_stop_at_once_in_the_restart_delay_logs_no_hung_watcher(
        self, rt: Runtime
    ) -> None:
        """stop(0): the cancelled watcher still has to wake, and is let."""
        lg = MagicMock()
        runs = Runs(rt, [8001])
        supervisor = Supervisor(
            lg, rt, "srv", runs, Restarts(True, 0, 60.0), _unwatched
        )
        supervisor.start(DUE)
        runs.control.send("fail")
        assert wait_until(lambda: supervisor.task is None, DUE)
        supervisor.stop(0)
        _wait(supervisor)
        messages = [args[0] for args, _ in lg.warning.call_args_list]
        assert "server watcher did not stop" not in messages

    def test_a_stop_before_the_port_is_read_fails_the_start(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The port is queued, then stop() ends the run before start() reads
        it: the start fails, as any stopped start does, and nothing runs."""
        supervisor, _ = _supervisor(rt, [8001])
        run = supervisor._run  # Private: the first run's start, to stop after

        def run_then_stopped(events: Chan[Any]) -> None:
            run(events)
            assert wait_until(lambda: len(events) > 0, DUE)  # the port is queued
            supervisor.stop(DUE)

        monkeypatch.setattr(supervisor, "_run", run_then_stopped)
        with pytest.raises(StartError, match="stopped while starting"):
            supervisor.start(DUE)
        assert not supervisor.running

    def test_a_run_outlives_the_task_that_started_it(self, rt: Runtime) -> None:
        """The run and its watcher are peers of the task that called start():
        they run on once it returns, until stop()."""
        supervisor, _ = _supervisor(rt, [8001])
        assert rt.spawn(supervisor.start, DUE, name="starter").join(DUE)
        # Private: the task that follows the runs, and each task's stop
        watcher, run = supervisor._watcher, supervisor.task
        assert watcher is not None and not watcher._t.stop.is_set()
        assert run is not None and not run._t.stop.is_set()
        assert supervisor.running and supervisor.port == 8001
        supervisor.stop(DUE)
        assert not supervisor.running

    def test_a_stop_of_the_starting_task_ends_the_start(self, rt: Runtime) -> None:
        supervisor, runs = _supervisor(rt, [SILENT])
        starting = rt.spawn(supervisor.start, DUE * 3)
        assert runs.launched.recv(DUE) == SILENT
        try:
            with pytest.raises(StoppedError):
                starting.cancel().wait(DUE)
        finally:
            supervisor.stop(DUE)

    def test_a_stop_first_starts_no_run(self, rt: Runtime) -> None:
        supervisor, runs = _supervisor(rt, [8001])
        supervisor.stop(DUE)
        with pytest.raises(StartError, match="stopped while starting"):
            supervisor.start(DUE)
        with pytest.raises(TimeoutError):
            runs.launched.recv(timeout=0)


class TestWait:
    def test_a_stop_of_the_waiting_task_ends_it(self, rt: Runtime) -> None:
        """Nothing else does: the runs and their watcher are not that task's."""
        supervisor, _ = _supervisor(rt, [8001])

        def waits() -> None:
            supervisor.start(DUE)
            supervisor.wait()

        waiting = rt.spawn(waits)
        # Private: set once the first run serves, as start() returns
        assert wait_until(lambda: supervisor._watcher is not None, DUE)
        assert waiting.cancel().join(DUE), "wait() still blocks"
        with pytest.raises(StoppedError):
            waiting.wait(DUE)
        assert supervisor.running
        supervisor.stop(DUE)


class TestStop:
    @pytest.fixture
    def release(self) -> Iterator[threading.Event]:
        """Ends the test's deaf run."""
        event = threading.Event()
        yield event
        event.set()

    def test_a_run_lost_to_it_fails_it_once(
        self, rt: Runtime, release: threading.Event
    ) -> None:
        """Nothing is left to stop for a later one: the run was killed, and
        the runtime has given up on it."""

        def deaf(events: Chan[Any]) -> None:
            events.send(8001)
            release.wait(DUE)

        def launch(events: Chan[Any]) -> Task:
            return rt.spawn(deaf, events, name="run", done=events)

        restarts = Restarts(True, 0, 0.0)
        supervisor = Supervisor(rt.lg, rt, "srv", launch, restarts, _unwatched)
        supervisor.start(DUE)
        with pytest.raises(TimeoutError, match="run: still running after its kill"):
            supervisor.stop(0)
        supervisor.stop(DUE)
        assert supervisor.task is None and not supervisor.running


class TestRestarts:
    def test_a_failed_run_is_started_again(self, rt: Runtime) -> None:
        supervisor, runs = _supervisor(rt, [8001, 8002])
        supervisor.start(DUE)
        first = supervisor.task
        runs.control.send("fail")
        assert [runs.launched.recv(DUE) for _ in range(2)] == [8001, 8002]
        assert wait_until(lambda: supervisor.port == 8002, DUE)
        assert supervisor.task not in (None, first)
        supervisor.stop(DUE)

    def test_a_run_that_ends_cleanly_is_not_started_again(self, rt: Runtime) -> None:
        supervisor, runs = _supervisor(rt, [8001, 8002])
        supervisor.start(DUE)
        runs.control.send("end")
        _wait(supervisor)
        assert not supervisor.running and supervisor.task is None
        assert supervisor.port == 0

    def test_with_no_restart_left_wait_raises_the_failure(self, rt: Runtime) -> None:
        """The limit counts restarts in a row: one allowed, a restart that
        fails before it serves is final."""
        supervisor, runs = _supervisor(rt, [8001, NO_PORT], Restarts(True, 1, 0.0))
        supervisor.start(DUE)
        runs.control.send("fail")
        with pytest.raises(RuntimeError, match="bind failed"):
            _wait(supervisor)
        assert [runs.launched.recv(DUE) for _ in range(2)] == [8001, NO_PORT]
        assert not supervisor.running

    def test_a_run_that_served_counts_its_failures_afresh(self, rt: Runtime) -> None:
        """One restart allowed, yet two in all: each run served before it failed."""
        supervisor, runs = _supervisor(rt, [8001, 8002, 8003], Restarts(True, 1, 0.0))
        supervisor.start(DUE)
        runs.control.send("fail")
        assert wait_until(lambda: supervisor.port == 8002, DUE)
        runs.control.send("fail")
        assert wait_until(lambda: supervisor.port == 8003, DUE)
        supervisor.stop(DUE)

    def test_the_final_failure_is_logged(self, rt: Runtime) -> None:
        """No one may wait on it (start_subprocess()): the log says why it ended."""
        lg = MagicMock()
        runs = Runs(rt, [8001])
        supervisor = Supervisor(
            lg, rt, "srv", runs, Restarts(False, 0, 0.0), _unwatched
        )
        supervisor.start(DUE)
        runs.control.send("fail")
        with pytest.raises(RuntimeError, match="crashed"):
            _wait(supervisor)
        lg.warning.assert_called_once()
        (message,), kwargs = lg.warning.call_args
        assert message == "server failed, no restart left"
        assert str(kwargs["extra"]["exception"]) == "crashed"

    def test_with_restarts_off_the_first_failure_is_final(self, rt: Runtime) -> None:
        supervisor, runs = _supervisor(rt, [8001, 8002], Restarts(False, 0, 0.0))
        supervisor.start(DUE)
        runs.control.send("fail")
        with pytest.raises(RuntimeError, match="crashed"):
            _wait(supervisor)

    def test_a_stop_as_the_restart_delay_ends_is_a_stop(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stop() lands between the delay's end and the next run: wait()
        returns, as for any stop."""
        supervisor, runs = _supervisor(rt, [8001, 8002])
        supervisor.start(DUE)
        run = supervisor._run  # Private: the next run's start, to stop before

        def stopped_then_run(events: Chan[Any]) -> None:
            supervisor._stopped = True
            run(events)

        monkeypatch.setattr(supervisor, "_run", stopped_then_run)
        runs.control.send("fail")
        _wait(supervisor)

    def test_a_stop_in_the_restart_delay_ends_it(self, rt: Runtime) -> None:
        """No run starts after it, and wait() returns."""
        supervisor, runs = _supervisor(rt, [8001, 8002], Restarts(True, 0, 60.0))
        supervisor.start(DUE)
        runs.control.send("fail")
        assert wait_until(lambda: supervisor.task is None, DUE)
        assert supervisor.running  # waiting to restart
        supervisor.stop(DUE)
        _wait(supervisor)
        assert not supervisor.running
        assert runs.launched.recv(DUE) == 8001
        with pytest.raises(TimeoutError):
            runs.launched.recv(timeout=0)


class TestRestartsAllow:
    @pytest.mark.parametrize(
        ("restarts", "done", "allowed"),
        [
            (Restarts(True, 0, 0.0), 1000, True),  # 0: no limit
            (Restarts(True, 2, 0.0), 1, True),
            (Restarts(True, 2, 0.0), 2, False),
            (Restarts(False, 0, 0.0), 0, False),
        ],
    )
    def test_a_restart_follows_as_enabled_and_within_the_limit(
        self, restarts: Restarts, done: int, allowed: bool
    ) -> None:
        assert restarts.allow(done) is allowed
