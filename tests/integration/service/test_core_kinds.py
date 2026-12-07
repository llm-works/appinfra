# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""One lifecycle for every kind of service: a run on a thread, a coroutine on
the loop, and a ScheduledService's ticks. On the runtime and on a Scheduler."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime, StoppedError
from appinfra.service import AsyncService, Service, Services, State
from appinfra.service.errors import (
    HealthCheckError,
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
)
from appinfra.service.messages import Op, ask
from tests.helpers.service.probes import (
    DUE,
    AsyncGated,
    AsyncProbe,
    AsyncSick,
    AsyncSickToTheEnd,
    DeafSick,
    Gated,
    Probe,
    Sick,
    SickToTheEnd,
    Ticker,
    drain,
    off_token,
)
from tests.helpers.wait import wait_until

KINDS = [Probe, AsyncProbe]


class Boom(BaseException):
    """Not an Exception: what a run may still raise."""


class TellsItsToken(Service):
    """Its run returns, or raises *error*, by itself; its teardown sends whether
    its token, and one derived from it, were stopped by then."""

    def __init__(self, lg: Logger, log: Chan[str], error: Exception | None) -> None:
        self._lg, self._log, self._error = lg, log, error

    @property
    def name(self) -> str:
        return "a"

    def setup(self) -> None:
        self._work = self.stopping.child()

    def run(self) -> int:
        if self._error is not None:
            raise self._error
        return 42

    def teardown(self) -> None:
        stopped = self.stopping.is_set() and self._work.is_set()
        self._log.send("stopped" if stopped else "not stopped")


class AsyncTellsItsToken(AsyncService):
    """TellsItsToken, its run() a coroutine."""

    def __init__(self, lg: Logger, log: Chan[str], error: Exception | None) -> None:
        self._lg, self._log, self._error = lg, log, error

    @property
    def name(self) -> str:
        return "a"

    async def setup(self) -> None:
        self._work = self.stopping.child()

    async def run(self) -> int:
        if self._error is not None:
            raise self._error
        return 42

    async def teardown(self) -> None:
        stopped = self.stopping.is_set() and self._work.is_set()
        await self._log.asend("stopped" if stopped else "not stopped")


@pytest.mark.parametrize(
    "kind", [TellsItsToken, AsyncTellsItsToken], ids=["thread", "async"]
)
class TestTheToken:
    """A run that ends by itself stops its token before its teardown, which may
    join work that waits on it."""

    def test_a_run_that_returns_stops_it_and_keeps_its_result(
        self, services, lg, log, kind
    ):
        handle = services.spawn(kind(lg, log, None))
        assert handle.result(DUE) == 42
        assert handle.state == State.DONE
        assert drain(log, 1) == ["stopped"]

    def test_a_run_that_raises_stops_it_and_fails(self, services, lg, log, kind):
        handle = services.spawn(kind(lg, log, OSError("broke")))
        with pytest.raises(OSError, match="broke"):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 1) == ["stopped"]


def nothing_more(log: Chan[str]) -> bool:
    """True if *log* holds no further line: every one was sent before the
    outcome the test read."""
    try:
        log.recv(timeout=0)
    except TimeoutError:
        return True
    return False


@pytest.mark.parametrize("kind", KINDS, ids=["thread", "async"])
class TestEveryKind:
    def test_a_run_that_returns_is_done_with_its_result(self, services, lg, kind):
        handle = services.spawn(kind(lg, "a", value=42))
        assert handle.result(DUE) == 42
        assert handle.state == State.DONE

    def test_a_run_that_raises_fails_and_is_torn_down(self, services, lg, log, kind):
        handle = services.spawn(kind(lg, "a", value=ValueError("boom"), steps=log))
        with pytest.raises(ValueError, match="boom"):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 3) == ["a setup", "a run", "a torn"]

    def test_a_cancel_it_was_not_given_fails_it_as_an_error(self, services, lg, kind):
        """Something the run waited for was cancelled, not the run: what waits
        for the service sees a failure, not a cancel of its own."""
        handle = services.spawn(kind(lg, "a", value=asyncio.CancelledError("theirs")))
        with pytest.raises(RunError, match="a: raised a cancel it was not given") as e:
            handle.result(DUE)
        assert isinstance(e.value.__cause__, asyncio.CancelledError)
        assert handle.state == State.FAILED

    def test_a_failed_setup_fails_the_start_and_never_runs(
        self, services, lg, log, kind
    ):
        error = OSError("no disk")
        handle = services.spawn(kind(lg, "a", setup_error=error, steps=log))
        with pytest.raises(SetupError, match="a: setup failed: no disk"):
            handle.healthy(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 1) == ["a setup"]
        assert nothing_more(log)

    def test_a_stop_during_setup_stops_it_before_its_run(self, services, lg, log, kind):
        """setup() sees the stop and returns: run() is never called, and
        teardown() runs; the service leaves STOPPED."""
        handle = services.spawn(kind(lg, "a", park=True, setup_waits=True, steps=log))
        assert drain(log, 1) == ["a setup"]
        handle.stop(DUE)
        assert handle.state == State.STOPPED
        assert drain(log, 1) == ["a torn"]
        assert nothing_more(log)

    def test_a_stop_ending_a_wait_in_setup_stops_it(self, services, lg, log, kind):
        """The wait raises the stop out of setup(): the service leaves STOPPED,
        neither run nor torn down, as after any setup() that raises."""
        waits = kind(lg, "a", park=True, setup_takes=Chan(None), steps=log)
        handle = services.spawn(waits)
        assert drain(log, 1) == ["a setup"]
        handle.stop(DUE)
        assert handle.state == State.STOPPED
        with pytest.raises(StoppedError):
            handle.result(0)
        assert nothing_more(log)

    def test_a_stop_it_was_not_given_fails_its_setup(self, services, lg, kind):
        handle = services.spawn(kind(lg, "a", setup_error=StoppedError("theirs")))
        with pytest.raises(SetupError, match="a: setup failed: theirs"):
            handle.result(DUE)
        assert handle.state == State.FAILED

    def test_a_service_in_its_setup_has_not_started(self, services, lg, log, kind):
        """Started is setup() complete: until then it is CREATED, and healthy()
        says so."""
        handle = services.spawn(kind(lg, "a", park=True, setup_waits=True, steps=log))
        assert drain(log, 1) == ["a setup"]
        assert handle.state == State.CREATED
        with pytest.raises(NotStartedError, match="a: not started"):
            handle.healthy(0)
        handle.stop(DUE)


@pytest.mark.parametrize(
    ("gated", "sick"), [(Gated, Sick), (AsyncGated, AsyncSick)], ids=["thread", "async"]
)
class TestEveryKindsHealth:
    def test_running_waits_for_the_health_check(self, services, lg, gated, sick):
        gate: Chan[Any] = Chan(None)
        handle = services.spawn(gated(lg, "a", gate))
        assert wait_until(lambda: handle.state == State.STARTING, DUE)  # it began
        with pytest.raises(HealthTimeoutError):
            handle.healthy(0)
        gate.send(True)
        assert handle.healthy(DUE) == State.RUNNING

    def test_a_health_check_that_raises_fails_it(self, services, lg, gated, sick):
        handle = services.spawn(sick(lg, "a", Chan(None)))
        with pytest.raises(HealthCheckError, match="probe down"):
            handle.healthy(DUE)
        with pytest.raises(HealthCheckError, match="probe down") as failed:
            handle.result(DUE)
        assert isinstance(failed.value.__cause__, RuntimeError)
        assert handle.state == State.FAILED


@pytest.mark.parametrize(
    "kind", [SickToTheEnd, AsyncSickToTheEnd], ids=["thread", "async"]
)
def test_a_run_raising_as_its_failed_check_stops_it_fails_with_the_check(
    services, lg, kind
):
    """The check failed first, and is why the run was stopped."""
    handle = services.spawn(kind(lg, "a", Chan(None)))
    with pytest.raises(HealthCheckError, match="probe down"):
        handle.result(DUE)
    assert handle.state == State.FAILED


def test_a_failed_check_is_known_while_the_run_ignores_its_stop(services, lg):
    """healthy() raises it at once, and the service is STOPPING; it fails as
    the run ends."""
    release: Chan[Any] = Chan(1)
    handle = services.spawn(DeafSick(lg, "a", release))
    try:
        with pytest.raises(HealthCheckError, match="probe down"):
            handle.healthy(DUE / 2)  # less than the run takes to end by itself
        assert handle.state == State.STOPPING
    finally:
        release.send(None)
    with pytest.raises(HealthCheckError, match="probe down"):
        handle.result(DUE)
    assert handle.state == State.FAILED


class Meeting:
    """Where *count* coroutines wait until all are there, and the threads they
    were on."""

    def __init__(self, count: int) -> None:
        self.missing, self.threads = count, set[int]()
        self._complete = asyncio.Event()

    async def join(self) -> None:
        self.threads.add(threading.get_ident())
        self.missing -= 1
        if self.missing == 0:
            self._complete.set()
        await self._complete.wait()


class Meets(AsyncService):
    """Its setup() joins *starting*, its teardown() *ending*."""

    def __init__(
        self, lg: Logger, name: str, starting: Meeting, ending: Meeting
    ) -> None:
        self._lg, self._name = lg, name
        self._starting, self._ending = starting, ending

    @property
    def name(self) -> str:
        return self._name

    async def setup(self) -> None:
        await self._starting.join()

    async def run(self) -> None:
        await asyncio.Event().wait()

    async def teardown(self) -> None:
        await self._ending.join()


class TearsSlowly(AsyncService):
    """Its run returns at once. Its teardown logs "tearing", then "torn" once
    *release* has a value, or "cut short"."""

    def __init__(self, lg: Logger, log: Chan[str], release: Chan[Any]) -> None:
        self._lg, self._log, self._release = lg, log, release

    @property
    def name(self) -> str:
        return "a"

    async def run(self) -> None:
        """Returns."""

    async def teardown(self) -> None:
        await self._log.asend("tearing")
        try:
            await off_token(self._release.arecv(DUE))
        except asyncio.CancelledError:
            await self._log.asend("cut short")
            raise
        await self._log.asend("torn")


@pytest.mark.parametrize("kind", [Probe, AsyncProbe])
def test_a_cancel_setup_was_not_given_is_a_failed_setup(services, lg, kind):
    """Out of something it waited for, with the service never told to stop."""
    theirs = asyncio.CancelledError("theirs")
    handle = services.spawn(kind(lg, "a", setup_error=theirs))
    with pytest.raises(SetupError, match="theirs") as failed:
        handle.healthy(DUE)
    assert isinstance(failed.value.__cause__, asyncio.CancelledError)


class AbsorbsItsStop(TearsSlowly):
    """TearsSlowly, its run parked until its stop, whose cancel it absorbs."""

    async def run(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            running = asyncio.current_task()
            assert running is not None
            running.uncancel()


class IgnoresItsStop(TearsSlowly):
    """TearsSlowly, its run logging "ignored" at its stop, and ended by its kill
    alone."""

    async def run(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await self._log.asend("ignored")
        await asyncio.Event().wait()


class TestAsyncSteps:
    """An AsyncService's setup() and teardown() run on the loop, as its run()."""

    def test_no_thread_is_started_for_them(self, lg):
        """As many at once as there are services, all on the loop's thread."""
        starting, ending = Meeting(20), Meeting(20)
        with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
            made = (Meets(lg, f"a{i}", starting, ending) for i in range(20))
            handles = [services.spawn(service) for service in made]
            services.healthy(*handles, timeout=DUE)
        assert starting.missing == ending.missing == 0
        assert len(starting.threads | ending.threads) == 1

    def test_a_stop_does_not_cut_a_teardown_short(self, services, lg, log):
        release: Chan[Any] = Chan(1)
        handle = services.spawn(TearsSlowly(lg, log, release))
        assert drain(log, 1) == ["tearing"]
        stopper = threading.Thread(target=handle.stop, args=(DUE,), daemon=True)
        stopper.start()
        assert wait_until(lambda: handle.state == State.STOPPING, DUE)
        with pytest.raises(TypeError):  # answered once the manager's stop is done
            services.spawn(None)
        release.send(None)
        assert drain(log, 1) == ["torn"]
        stopper.join(DUE)
        assert handle.state == State.STOPPED

    def test_giving_up_on_it_cuts_a_teardown_short(self, services, lg, log):
        handle = services.spawn(TearsSlowly(lg, log, Chan(1)))
        assert drain(log, 1) == ["tearing"]
        with pytest.raises(TimeoutError):
            handle.stop(0)
        assert drain(log, 1) == ["cut short"]

    def test_giving_up_cuts_it_short_after_a_run_that_absorbed_its_stop(
        self, services, lg, log
    ):
        """However many cancels the run left counted on its task."""
        handle = services.spawn(AbsorbsItsStop(lg, log, Chan(1)))
        handle.healthy(DUE)
        ask(handle._inbox, Op.STOP, handle._facts.key)  # told, and not waited for
        assert drain(log, 1) == ["tearing"]
        with pytest.raises(TimeoutError):
            handle.stop(0)
        assert drain(log, 1) == ["cut short"]

    def test_giving_up_before_it_began_leaves_a_teardown_whole(self, services, lg, log):
        """The run was killed; what it leaves behind is cleaned up all the same."""
        release: Chan[Any] = Chan(1)
        handle = services.spawn(IgnoresItsStop(lg, log, release))
        handle.healthy(DUE)
        ask(handle._inbox, Op.STOP, handle._facts.key)  # told, and not waited for
        assert drain(log, 1) == ["ignored"]
        with pytest.raises(TimeoutError):
            handle.stop(0)
        assert log.recv(5) == "tearing"
        release.send(None)
        assert log.recv(5) == "torn"

    @pytest.mark.parametrize(
        "error", [OSError("no disk"), asyncio.CancelledError("theirs")]
    )
    def test_a_failed_teardown_leaves_the_runs_outcome(self, services, lg, error):
        handle = services.spawn(AsyncProbe(lg, "a", value=42, teardown_error=error))
        assert handle.result(DUE) == 42


class TestAsync:
    def test_a_base_exception_from_the_run_fails_it_torn_down(self, services, lg, log):
        """Not an Exception, but the run's failure all the same."""
        handle = services.spawn(AsyncProbe(lg, "a", value=Boom("down"), steps=log))
        with pytest.raises(Boom):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 3) == ["a setup", "a run", "a torn"]


class TestScheduled:
    def test_it_ticks_until_stopped(self, services, lg):
        ticks: Chan[int] = Chan(1)  # a tick waits for the test to take the last
        handle = services.spawn(Ticker(lg, ticks))
        assert [ticks.recv(DUE) for _ in range(3)] == [1, 2, 3]
        handle.stop(DUE)
        assert handle.state == State.STOPPED

    def test_a_tick_that_raises_fails_it_torn_down(self, services, lg, log):
        ticks: Chan[int] = Chan(None)
        handle = services.spawn(Ticker(lg, ticks, fail_at=2, steps=log))
        with pytest.raises(RuntimeError, match="tick broke"):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert ticks.recv(DUE) == 1
        assert drain(log, 1) == ["ticker torn"]
