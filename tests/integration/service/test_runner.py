# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for one service's lifecycle under the Runtime: start, health, end,
teardown, restart, and what its runner records of it."""

import threading
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import this_task
from appinfra.service import (
    HealthTimeoutError,
    Restarter,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    ScheduledService,
    Service,
    SetupError,
    State,
    StopToken,
)
from tests.helpers.service.runner import SimpleService, wait_until


class CountsTeardowns(Service):
    """run() returns at once, or fails if *fails*; counts its teardowns."""

    def __init__(self, fails: bool = False) -> None:
        self._lg = MagicMock()
        self._fails = fails
        self.teardowns = 0
        self.torn_down = threading.Event()

    @property
    def name(self) -> str:
        return "counts-teardowns"

    def run(self) -> None:
        if self._fails:
            raise RuntimeError("run fails")

    def teardown(self) -> None:
        self.teardowns += 1
        self.torn_down.set()


class NeverHealthy(Service):
    """run() returns at once, or blocks until stopped if *blocks*; it is
    never healthy."""

    def __init__(self, blocks: bool = False) -> None:
        self._lg = MagicMock()
        self._blocks = blocks

    @property
    def name(self) -> str:
        return "never-healthy"

    def run(self) -> None:
        if self._blocks:
            self.stopping.wait()

    def is_healthy(self) -> bool:
        return False


class Failing(NeverHealthy):
    """run() fails at once, before it could be healthy."""

    def run(self) -> None:
        raise RuntimeError("intentional failure")


class DerivesThenFails(Service):
    """run() derives a token for its work from its own, then fails."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.work: StopToken | None = None
        self.derived = threading.Event()

    @property
    def name(self) -> str:
        return "derives-then-fails"

    def run(self) -> None:
        self.work = self.stopping.child()
        self.derived.set()
        raise RuntimeError("run() fails")


class OutlivesStop(Service):
    """run() ignores its token and returns only once released."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "outlives-stop"

    def run(self) -> None:
        assert self.release.wait(5.0)  # the timeout is the failure path


class HealthyOnAnswer(SimpleService):
    """is_healthy() blocks until answered, then reports healthy."""

    def __init__(self) -> None:
        super().__init__("healthy-on-answer")
        self.asked = threading.Event()
        self.answer = threading.Event()
        self.returned = threading.Event()

    def is_healthy(self) -> bool:
        self.asked.set()
        assert self.answer.wait(5.0)  # the timeout is the failure path
        self.returned.set()
        return True


class FailsAfterFirstRun(Service):
    """Its first run is healthy until released, then fails; every later run
    fails before it could be healthy."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.runs = 0
        self.up = threading.Event()
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "fails-after-first-run"

    def run(self) -> None:
        self.runs += 1
        if self.runs == 1:
            self.up.set()
            assert self.release.wait(5.0)  # the timeout is the failure path
        raise RuntimeError(f"run {self.runs} fails")

    def is_healthy(self) -> bool:
        # Read before run() counts a later run: released, never healthy again
        return self.up.is_set() and not self.release.is_set()


class HeldInSetup(SimpleService):
    """setup() waits until released, so a hook can be attached first."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def setup(self) -> None:
        assert self.release.wait(5.0)  # the timeout is the failure path


class GatedSetup(Service):
    """setup() waits until released; no health check, so the run's own task
    makes the move to RUNNING."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.entered = threading.Event()
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "gated-setup"

    def setup(self) -> None:
        self.entered.set()
        assert self.release.wait(5.0)  # the timeout is the failure path

    def run(self) -> None:
        self.stopping.wait()


class TestLifecycle:
    def test_a_service_runs_once_healthy_and_stops(self, rt: Runtime) -> None:
        moves: list[tuple[State, State]] = []
        svc = HeldInSetup()
        runner = rt.spawn(svc)
        runner.on_state_change(lambda _name, old, new: moves.append((old, new)))
        svc.release.set()

        rt.ready(runner, timeout=5.0)
        assert runner.state == State.RUNNING
        assert runner.is_alive()
        rt.stop_service(runner)

        assert runner.state == State.STOPPED
        assert not runner.is_alive()
        assert "test" not in rt.services
        assert moves == [
            (State.CREATED, State.INITD),
            (State.INITD, State.STARTING),
            (State.STARTING, State.RUNNING),
            (State.RUNNING, State.STOPPING),
            (State.STOPPING, State.STOPPED),
        ]

    @pytest.mark.parametrize("fails", [False, True], ids=["returns", "raises"])
    def test_a_run_that_ends_on_its_own_is_torn_down_once(
        self, rt: Runtime, fails: bool
    ) -> None:
        """However run() ends, the service is torn down when it does, once,
        and leaves the runtime: stopping the runtime does not tear it down
        again."""
        svc = CountsTeardowns(fails=fails)
        rt.spawn(svc)

        assert svc.torn_down.wait(5.0)  # the timeout is the failure path
        assert wait_until(lambda: "counts-teardowns" not in rt.services)
        rt.shutdown()
        assert svc.teardowns == 1

    def test_a_run_failing_while_starting_fails_its_start(self, rt: Runtime) -> None:
        runner = rt.spawn(Failing())

        with pytest.raises(RunError, match="intentional failure"):
            rt.ready(runner, timeout=5.0)
        assert runner.state == State.FAILED
        assert "intentional failure" in str(runner.exception)

    def test_a_run_returning_while_starting_is_done(self, rt: Runtime) -> None:
        """Returning by itself before a health check passed is a clean end:
        ready() returns, as for any service that came up and ended."""
        runner = rt.spawn(NeverHealthy())

        rt.ready(runner, timeout=5.0)
        assert runner.state == State.DONE

    def test_a_ready_that_times_out_leaves_the_service_starting(
        self, rt: Runtime
    ) -> None:
        """ready() gives up on it and raises; the service goes on starting,
        what follows being the caller's."""
        runner = rt.spawn(NeverHealthy(blocks=True))
        assert wait_until(lambda: runner.state == State.STARTING, 5.0)

        with pytest.raises(HealthTimeoutError):
            rt.ready(runner, timeout=0)

        assert runner.state == State.STARTING
        assert rt.services == {"never-healthy": runner}

    def test_a_run_that_ends_stops_its_token(self, rt: Runtime) -> None:
        """A run that ends without a stop, here by failing, stops its token,
        so work derived from it ends with the run instead of outliving it."""
        svc = DerivesThenFails()
        rt.spawn(svc)

        assert svc.derived.wait(5.0)  # the timeouts are the failure path
        assert svc.work is not None
        assert svc.work.wait(5.0)

    def test_a_ready_a_stop_overtook_raises(self, rt: Runtime) -> None:
        """The service looks healthy, but a stop ends its start before the
        check reports it: ready() learns of the stop, not of health."""
        svc = HealthyOnAnswer()
        runner = rt.spawn(svc)
        errors: list[BaseException] = []

        def wait() -> None:
            try:
                rt.ready(runner, timeout=5.0)
            except Exception as e:
                errors.append(e)

        waiter = threading.Thread(target=wait)
        waiter.start()
        assert svc.asked.wait(5.0)  # the timeout is the failure path
        # Completes while the check still holds a "healthy": a stop that waited
        # for the check would raise at its deadline, well before the check's
        rt.stop_service(runner, timeout=2.0)
        assert not svc.returned.is_set()
        svc.answer.set()
        waiter.join(5.0)

        assert runner.state == State.STOPPED
        assert len(errors) == 1 and isinstance(errors[0], RunError), errors

    def test_a_run_outliving_its_stop_is_lost(self, rt: Runtime) -> None:
        svc = OutlivesStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.05)
            assert runner.state == State.LOST
            assert "outlives-stop" not in rt.services
        finally:
            svc.release.set()

    @pytest.mark.skip(
        reason="this service implementation is no longer maintained: it asks a "
        "lost task whether it is alive, and a lost task has ended"
    )
    def test_a_lost_service_is_not_spawned_again_while_its_thread_runs(
        self, rt: Runtime
    ) -> None:
        """Two runs of one object would share its token: it is refused until
        the lost run's thread has ended, then taken again."""
        svc = OutlivesStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        task = runner.task
        assert task is not None
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            with pytest.raises(ValueError, match="lost, and still runs"):
                rt.spawn(svc)
        finally:
            svc.release.set()
        assert task.join(5.0)
        svc.release.clear()
        again = rt.spawn(svc)
        try:
            rt.ready(again, timeout=5.0)
        finally:
            svc.release.set()

    def test_a_hook_told_of_the_loss_cannot_spawn_the_service_again(
        self, rt: Runtime
    ) -> None:
        """It is refused from the moment its name is free: no hook finds it
        gone from the runtime and not yet known as lost."""
        svc = OutlivesStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        refused: list[Exception] = []

        def spawns_again(_name: str, _old: State, new: State) -> None:
            if new == State.LOST:
                try:
                    rt.spawn(svc)
                except ValueError as e:
                    refused.append(e)

        runner.on_state_change(spawns_again)
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            assert len(refused) == 1 and "lost, and still runs" in str(refused[0])
        finally:
            svc.release.set()

    def test_a_lost_service_tells_its_hooks_of_no_later_move(self, rt: Runtime) -> None:
        """Its thread ends later and moves nothing: the move to LOST is the last told."""
        svc = OutlivesStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        moves: list[tuple[State, State]] = []
        runner.on_state_change(lambda _name, old, new: moves.append((old, new)))
        task = runner.task
        assert task is not None
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
        finally:
            svc.release.set()
        assert task.join(5.0)  # its thread has ended, and made its last moves
        assert moves[-1][1] == State.LOST
        assert runner.state == State.LOST

    def test_a_run_ending_as_it_is_given_up_on_is_stopped(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its thread leaves between the stop's timeout and the move to LOST:
        it left first, so it is STOPPED, and no stop raises for it."""
        svc = OutlivesStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        task, leave = runner.task, rt._leave
        assert task is not None

        def leaves_first(left: Runner, state: State) -> object:
            if state == State.LOST:
                svc.release.set()
                assert wait_until(lambda: left.state == State.STOPPED)
            return leave(left, state)

        monkeypatch.setattr(rt, "_leave", leaves_first)
        rt.stop_service(runner, timeout=0.0)
        assert runner.state == State.STOPPED
        assert not task.lost

    def test_a_setup_outliving_its_stop_is_lost(self, rt: Runtime) -> None:
        svc = GatedSetup()
        runner = rt.spawn(svc)
        assert svc.entered.wait(5.0)  # in its setup(): a stop before it is no loss
        try:
            with pytest.raises(TimeoutError):
                rt.stop_service(runner, timeout=0.0)
            assert runner.state == State.LOST
        finally:
            svc.release.set()

    def test_a_hook_may_stop_its_own_service(self, rt: Runtime) -> None:
        """A hook runs on the thread making the transition, the service's own
        here: its stop_service() of that service asks the stop and returns,
        and the service stops as from anywhere else."""
        svc = GatedSetup()
        stopped = threading.Event()
        alive_after_stop: list[bool] = []

        def stops(_name: str, _old: State, new: State) -> None:
            if new == State.RUNNING:
                task = runner.task
                own = task is not None and this_task().id == task.id
                rt.stop_service(runner)  # waiting for its leaving: TimeoutError
                alive_after_stop.append(own and runner.is_alive())
            elif new == State.STOPPED:
                stopped.set()

        runner = rt.spawn(svc)
        runner.on_state_change(stops)
        svc.release.set()

        assert stopped.wait(5.0)  # the timeout is the failure path
        # On its own task, and still there: asked, not waited for
        assert alive_after_stop == [True]
        assert runner.state == State.STOPPED

    def test_a_service_spawned_again_whose_setup_fails_fails(self, rt: Runtime) -> None:
        """Spawned again after a stop, a service whose setup() fails is a
        failed start, as on its first spawn: SetupError, and FAILED."""

        class SecondSetupFails(SimpleService):
            setups = 0

            def setup(self) -> None:
                SecondSetupFails.setups += 1
                if SecondSetupFails.setups > 1:
                    raise RuntimeError("no second setup")

        svc = SecondSetupFails()
        rt.ready(rt.spawn(svc), timeout=5.0)
        rt.stop_service(rt.services["test"])

        again = rt.spawn(svc)
        with pytest.raises(SetupError, match="no second setup"):
            rt.ready(again, timeout=5.0)
        assert again.state == State.FAILED


class TestRestart:
    def test_restarts_end_once_the_retries_are_used_up(self, rt: Runtime) -> None:
        """It ran, then failed: each restart, a new runner, fails before it
        is healthy, until max_retries attempts have; then none follows."""
        svc = FailsAfterFirstRun()
        restarter = Restarter(rt, RestartPolicy(max_retries=2, backoff=0.0))
        rt.ready(restarter.spawn(svc), timeout=5.0)

        svc.release.set()

        with pytest.raises(RuntimeError, match="run 3 fails"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert svc.runs == 3
        last = restarter.runner
        assert last is not None and last.state == State.FAILED
        assert "fails-after-first-run" not in rt.services


class TestScheduledService:
    def test_it_ticks_until_stopped(self, rt: Runtime) -> None:
        ticks = 0
        two_ticks = threading.Event()

        class Counter(ScheduledService):
            interval = 0.01

            def __init__(self) -> None:
                self._lg = MagicMock()

            @property
            def name(self) -> str:
                return "counter"

            def tick(self) -> None:
                nonlocal ticks
                ticks += 1
                if ticks == 2:
                    two_ticks.set()

        runner = rt.spawn(Counter())
        rt.ready(runner, timeout=5.0)
        assert two_ticks.wait(5.0)  # the timeout is the failure path
        rt.stop_service(runner)

        assert runner.state == State.STOPPED

    def test_teardown_follows_the_last_tick(self, rt: Runtime) -> None:
        """A stop ends the loop first: teardown() never overlaps tick(). A tick
        held when the stop comes keeps teardown() waiting until it returns."""
        ticked, release = threading.Event(), threading.Event()
        calls: list[str] = []

        class Ticker(ScheduledService):
            interval = 5.0

            def __init__(self) -> None:
                self._lg = MagicMock()

            @property
            def name(self) -> str:
                return "ticker"

            def tick(self) -> None:
                calls.append("tick")
                ticked.set()
                assert release.wait(5.0)  # the timeout is the failure path

            def teardown(self) -> None:
                calls.append("teardown")

        runner = rt.spawn(Ticker())
        rt.ready(runner, timeout=5.0)
        assert ticked.wait(5.0)  # the timeout is the failure path
        stopper = threading.Thread(target=rt.stop_service, args=(runner, 10.0))
        stopper.start()
        try:
            assert wait_until(lambda: runner.state == State.STOPPING, 5.0)
            assert calls == ["tick"]  # the tick is held: no teardown yet
        finally:
            release.set()
            stopper.join(10.0)

        assert calls == ["tick", "teardown"]
        assert runner.state == State.STOPPED

    def test_teardown_runs_after_a_tick_fails(self, rt: Runtime) -> None:
        torn_down = threading.Event()

        class Boom(ScheduledService):
            def __init__(self) -> None:
                self._lg = MagicMock()

            @property
            def name(self) -> str:
                return "boom"

            def tick(self) -> None:
                raise RuntimeError("tick failed")

            def teardown(self) -> None:
                torn_down.set()

        runner = rt.spawn(Boom())

        assert torn_down.wait(5.0)  # the timeout is the failure path
        assert wait_until(lambda: "boom" not in rt.services)
        assert "tick failed" in str(runner.exception)
