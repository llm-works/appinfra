# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task on a Scheduler's process workers: setup(), run(),
finalize(), and its readiness."""

from __future__ import annotations

import contextvars
import functools
import threading
from collections.abc import Callable, Iterator
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    Target,
    TaskKind,
    TaskLostError,
    TaskState,
    this_task,
)
from appinfra.runtime import Config as RuntimeConfig
from appinfra.service import (
    NotReadyError,
    RestartPolicy,
    Service,
    Services,
    SetupError,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.service import DUE, AsyncProbe, Probe, Ticks


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def services(lg: Logger) -> Iterator[Services]:
    """Services on a runtime whose tasks run in workers."""
    config = RuntimeConfig(default_target=Target.SCHED)
    with Runtime(lg, config, spawner=workers) as rt:
        services = Services.start(rt)
        yield services
        assert services.cancel().join(DUE)


def recv_all(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


def test_a_service_runs_until_stopped_then_finalizes(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, value=7, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    # Its worker's acceptance comes on another path than the steps and readiness
    task.wait_accepted(DUE)
    assert task.name == "svc" and task.state is TaskState.RUNNING
    task.cancel()
    # Its run returns on the stop, and the stop ends the task, as it ends an
    # async service's
    with pytest.raises(StoppedError):
        task.wait(DUE)
    assert steps.recv(timeout=DUE) == "finalize"


def test_one_that_announces_is_ready_once_it_says_so(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, announces=True, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)


def test_one_stopped_during_setup_never_runs(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, setup_waits=True))
    assert steps.recv(timeout=DUE) == "setup"
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    with pytest.raises(NotReadyError):
        task.wait_ready(DUE)
    assert steps.recv(timeout=DUE) == "finalize"  # setup() returned


def test_a_failed_setup_fails_the_task_and_skips_the_finalize(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, setup_error=OSError("no db")))
    with pytest.raises(SetupError, match="svc: setup failed: no db"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, SetupError)
    assert steps.recv(timeout=DUE) == "setup"
    assert len(steps) == 0


def test_a_run_that_fails_before_it_is_ready_fails_its_readiness(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, announces=True, value=ValueError("bad"))
    task = services.spawn(probe)
    with pytest.raises(ValueError, match="bad"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, ValueError)
    assert recv_all(steps, 3) == ["setup", "run", "finalize"]


def test_a_failed_finalize_leaves_the_outcome(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, value=3, finalize_error=OSError())
    task = services.spawn(probe)
    assert task.wait(DUE) == 3
    assert task.state is TaskState.SUCCEEDED


@pytest.mark.parametrize("target", list(Target))
def test_an_error_run_raises_once_stopped_is_the_task_s(
    services: Services, lg: Logger, target: Target
) -> None:
    """finalize() is called under the stop's cancel, which does not replace it."""
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, value=OSError("not flushed"), park=True)
    task = services.spawn(probe, target=target)
    task.wait_ready(DUE)
    task.cancel()
    with pytest.raises(OSError, match="not flushed"):
        task.wait(DUE)
    assert task.state is TaskState.FAILED
    assert recv_all(steps, 3) == ["setup", "run", "finalize"]


class _Tells:
    """A service's logger that tells its warnings on *steps*, from any process."""

    def __init__(self, steps: Chan[str]) -> None:
        self._steps = steps

    def warning(self, msg: str, extra: dict[str, Any]) -> None:
        # Not send(), which an event loop's thread may not call
        self._steps.post(f"{msg}: {extra['exception']}")


class _InCall(AsyncProbe):
    """AsyncProbe that waits for its stop in a plain function it calls, and
    whose finalize() fails."""

    async def run(self) -> Any:
        await this_task().call(self._park)
        if isinstance(self._value, Exception):
            raise self._value
        return self._value

    def _park(self) -> None:
        self._steps.send("run", timeout=DUE)
        self.stopping.wait(DUE)

    async def finalize(self) -> None:  # type: ignore[override]
        await super().finalize()
        raise OSError("not closed")


_FAILS = functools.partial(Probe, park=True, finalize_error=OSError("not closed"))


@pytest.mark.parametrize("target", list(Target))
@pytest.mark.parametrize("make", [_FAILS, _InCall], ids=["sync", "async in a call"])
@pytest.mark.parametrize(
    ("value", "state"),
    [(None, TaskState.STOPPED), (OSError("not flushed"), TaskState.FAILED)],
    ids=["returns", "raises"],
)
def test_a_failed_finalize_is_logged_once_stopped_too(
    services: Services,
    value: Any,
    state: TaskState,
    make: Callable[..., Service],
    target: Target,
) -> None:
    """The stop's cancel, raised after finalize(), does not take its error along."""
    steps: Chan[str] = Chan(None)
    task = services.spawn(make(_Tells(steps), "svc", steps, value=value), target=target)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)
    assert task.state is state
    assert recv_all(steps, 2) == ["finalize", "finalize failed: not closed"]


class _PlainFinalize(AsyncProbe):
    """AsyncProbe whose finalize() is a plain function, and blocks."""

    def finalize(self) -> None:  # type: ignore[override]
        # In a worker, refused on an event loop's thread
        self._steps.send("finalize", timeout=DUE)


@pytest.mark.parametrize("target", list(Target))
def test_a_plain_finalize_of_an_async_service_runs_off_the_loop(
    services: Services, target: Target
) -> None:
    steps: Chan[str] = Chan(None)
    lg = cast(Logger, _Tells(steps))
    task = services.spawn(_PlainFinalize(lg, "svc", steps, value=1), target=target)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)
    assert steps.recv(timeout=DUE) == "finalize"
    assert len(steps) == 0  # no warning


@pytest.mark.parametrize("target", list(Target))
@pytest.mark.parametrize("error", [StoppedError("a child's"), TaskLostError(99)])
def test_another_task_s_stop_or_loss_run_raises_fails_it_for_good(
    services: Services,
    lg: Logger,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    target: Target,
) -> None:
    """Raised by a wait on a task it spawned, say: logged, and not restarted."""
    probe = Probe(lg, "svc", Chan(None), value=error)
    unlimited = RestartPolicy(max_restarts=None)
    task = services.spawn(probe, target=target, restart=unlimited)
    with pytest.raises(type(error), match=str(error)):
        task.wait(DUE)
    assert task.state is TaskState.FAILED
    # Answered once the manager has taken the end: no run follows it
    assert services.current("svc", after=task, timeout=DUE) is None
    assert caplog.messages.count("service failed") == 1


@pytest.mark.parametrize("target", list(Target))
def test_a_stop_during_finalize_is_logged_as_one_whatever_run_raised(
    services: Services, lg: Logger, caplog: pytest.LogCaptureFixture, target: Target
) -> None:
    """In a worker too, which its stop may not have reached as the run ends."""
    steps: Chan[str] = Chan(None)
    hold: Chan[None] = Chan(None)
    probe = Probe(lg, "svc", steps, value=StoppedError("a child's"), hold=hold)
    task = services.spawn(probe, target=target)
    assert recv_all(steps, 3) == ["setup", "run", "finalize"]
    task.cancel()
    hold.send(None, timeout=DUE)
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    # Answered once the manager has taken the end, and logged it
    assert services.current("svc", after=task, timeout=DUE) is None
    assert "service failed" not in caplog.messages


_set_up: contextvars.ContextVar[str] = contextvars.ContextVar("set_up", default="no")


class _SetsUp(Service):
    """Sets a ContextVar in setup(); run() returns what it reads."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "svc"

    def setup(self) -> None:
        _set_up.set("yes")

    def run(self) -> str:
        return _set_up.get()


def test_a_sync_service_s_steps_share_one_context(
    services: Services, lg: Logger
) -> None:
    assert services.spawn(_SetsUp(lg)).wait(DUE) == "yes"


class _Deaf(Service):
    """A run() that ignores its stop; a finalize() that says it ran."""

    def __init__(self, lg: Logger, release: threading.Event) -> None:
        self._lg, self._release = lg, release
        self.running, self.finalized = threading.Event(), False

    @property
    def name(self) -> str:
        return "deaf"

    def run(self) -> None:
        self.running.set()
        self._release.wait()

    def finalize(self) -> None:
        self.finalized = True


def test_a_run_the_runtime_closes_under_skips_its_finalize() -> None:
    """Lost, its run() still running as the loop closes: finalize() is not
    called beside it, and the log says so."""
    lg = MagicMock(spec=Logger)
    release = threading.Event()
    deaf = _Deaf(lg, release)
    rt = Runtime(quiet_lg(), local_config(kill_timeout=0))
    rt.start()
    try:
        services = Services.start(rt)
        services.spawn(deaf)
        assert deaf.running.wait(DUE)
        assert services.cancel(0.01).join(DUE)
        rt.cancel(DUE).join()
    finally:
        release.set()
        rt.cancel(DUE).join()
    assert not deaf.finalized
    logged = [c.args[0] for c in lg.warning.call_args_list]
    assert "finalize failed" not in logged
    assert "finalize skipped: the runtime closed during run()" in logged


def test_an_async_service_runs_on_the_loop(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(AsyncProbe(lg, "svc", steps, value=5))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    assert steps.recv(timeout=DUE) == "finalize"


def test_a_scheduled_service_ticks_until_stopped(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(1)
    task = services.spawn(Ticks(lg, "svc", steps, interval=0))
    assert recv_all(steps, 2) == ["tick", "tick"]
    task.cancel()
    assert task.join(DUE)
