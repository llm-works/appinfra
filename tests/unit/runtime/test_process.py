# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn(process=True) refusals, checked before any task or process exists, and
the errors a process task ends with."""

import pickle
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ProcessConfig, ProcessExitError, Runtime, StopToken
from appinfra.runtime.core import process as process_module
from appinfra.runtime.core.process import _payload, _preload, _ProcessTask
from appinfra.runtime.core.shutdown import _still_running


async def parked() -> None:
    """An async function: it runs on the loop, which a child does not have."""


async def ticks() -> AsyncIterator[int]:
    """An async generator function: no task runs one, a process's least."""
    yield 1


class AsyncCallable:
    """An object whose __call__ is a coroutine function."""

    async def __call__(self) -> None:
        """Nothing to do."""


@pytest.mark.parametrize(
    ("fn", "why"),
    [
        (parked, "not in a process"),
        (AsyncCallable(), "not in a process"),
        (ticks, "async generator"),
    ],
)
def test_an_async_callable_is_refused_a_process(fn: Any, why: str) -> None:
    """Refused by spawn() itself: the runtime here is not even running."""
    with pytest.raises(TypeError, match=why):
        Runtime(MagicMock()).spawn(fn, process=True)


class Stubborn:
    """A task that never ends and can be ended by force, as a process task's;
    records what the runtime's stop does to it."""

    killable = True

    def __init__(self, name: str, log: list[tuple[str, str]]) -> None:
        self.name = name
        self._log = log

    def is_running(self) -> bool:
        return True

    def join(self, timeout: float | None = None) -> bool:
        self._log.append(("join", self.name))
        return False

    def terminate(self) -> None:
        self._log.append(("terminate", self.name))

    def kill(self) -> None:
        self._log.append(("kill", self.name))


def test_the_stop_escalates_every_late_task_before_waiting_on_one() -> None:
    """Every late task is terminated before the grace wait, and every survivor
    killed before the last wait: one shared budget, not one per task."""
    log: list[tuple[str, str]] = []
    tasks = [Stubborn("a", log), Stubborn("b", log)]
    grace = Runtime(MagicMock()).config.process.grace
    late = _still_running(tasks, time.monotonic(), grace)  # type: ignore[arg-type]
    assert late == tasks
    assert log == [
        ("join", "a"), ("join", "b"),            # the cooperative wait
        ("terminate", "a"), ("terminate", "b"),
        ("join", "a"), ("join", "b"),            # the grace
        ("kill", "a"), ("kill", "b"),
        ("join", "a"), ("join", "b"),
    ]  # fmt: skip


class LockChecking:
    """A child's Process that records, per call, whether its task's lock was
    held: a close and a signal must not interleave."""

    def __init__(self, task: Any) -> None:
        self._task = task
        self.held: dict[str, bool] = {}
        self.pid = 4321  # as a started child's
        self.exitcode = 0

    def _note(self, call: str) -> None:
        self.held[call] = self._task._lock.locked()

    def is_alive(self) -> bool:
        self._note("is_alive")
        return True

    def terminate(self) -> None:
        self._note("terminate")

    def kill(self) -> None:
        self._note("kill")

    def close(self) -> None:
        self._note("close")


def process_task() -> Any:
    """A process task not launched."""
    return _ProcessTask(
        MagicMock(),
        MagicMock(),  # its rt-io: no link is made
        MagicMock(),  # its relay: no record comes
        MagicMock(),  # its asks' answer: no ask comes
        MagicMock(),  # its child's spawner: no child starts
        ProcessConfig(),
        lambda _: None,
        1,
        None,
        abs,
        (),
        StopToken(),
        None,
    )


def test_a_published_child_is_signalled_under_the_lock() -> None:
    task = process_task()
    child = LockChecking(task)
    task._process = child
    task.terminate()
    task.kill()
    assert child.held == {"is_alive": True, "terminate": True, "kill": True}


def test_a_child_forced_before_its_publication_is_signalled_under_the_lock() -> None:
    task = process_task()
    task.terminate()  # nothing published yet: recorded
    child = LockChecking(task)
    task._publish(child)
    assert child.held == {"is_alive": True, "terminate": True}


def test_a_reaped_child_is_released_under_the_lock() -> None:
    task = process_task()
    child = LockChecking(task)
    task._process = child
    task._release(child)
    assert child.held == {"close": True}
    assert task._process is None


def test_the_fork_server_preloads_the_main_module_and_appinfras_imports() -> None:
    """Every appinfra module imported by now, the runtime among them, and the
    main module first; nothing outside appinfra."""
    ctx = MagicMock()
    _preload.__wrapped__(ctx)
    (preload,), _ = ctx.set_forkserver_preload.call_args
    assert preload[0] == "__main__"
    assert "appinfra.runtime.core.process" in preload
    assert all(m == "appinfra" or m.startswith("appinfra.") for m in preload[1:])


def test_a_process_exit_error_survives_a_pickle_round_trip() -> None:
    """A done process channel pickles the end again: the error comes back
    whole."""
    error = pickle.loads(pickle.dumps(ProcessExitError(7, -9)))
    assert (error.task_id, error.exitcode) == (7, -9)
    assert str(error) == "task 7's process exited with code -9"


class FailsToPickle:
    """A result whose pickling raises an error carrying *text*."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __reduce__(self) -> Any:
        raise ValueError(self.text)


class TestPayload:
    """_payload(): a child's outcome, pickled to fit a frame; a RuntimeError in
    its place when it does not. Payloads made small here (4 KiB)."""

    @pytest.fixture(autouse=True)
    def small_payloads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(process_module, "MAX_PAYLOAD", 4096)

    @staticmethod
    def ended(result: Any, error: BaseException | None) -> Any:
        """A task that ended with *result* or *error*, as _payload() reads it."""
        return SimpleNamespace(id=7, result=result, exception=error, stopped=False)

    def test_an_error_too_long_is_replaced_and_its_note_cut(self) -> None:
        """The error's own text is past the limit, so is its traceback note:
        the RuntimeError in its place carries the note cut short."""
        payload = _payload(self.ended(None, ValueError("x" * 10_000)))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert isinstance(failure, RuntimeError)
        assert "exceeds" in str(failure)
        assert failure.__notes__[-1].endswith("more characters]")

    def test_a_result_failing_to_pickle_with_long_text_is_cut(self) -> None:
        """The pickling error's text is past the limit: the RuntimeError naming
        it carries it cut short."""
        payload = _payload(self.ended(FailsToPickle("x" * 10_000), None))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert "unpicklable" in str(failure)
        assert str(failure).endswith("more characters]")

    def test_the_note_gets_the_room_the_error_leaves(self) -> None:
        """Both the pickling error and the error's own text are long, in
        characters of 4 bytes: the note is cut to what still fits."""
        error = ValueError("😀" * 10_000)
        payload = _payload(self.ended(FailsToPickle("😀" * 10_000), error))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert failure.__notes__[-1].endswith("more characters]")

    def test_a_note_within_bounds_is_kept_whole(self) -> None:
        """A result past the limit, a small error: its note goes over as it
        is."""
        error = ValueError("small")
        payload = _payload(self.ended(bytes(10_000), error))
        _, failure, _ = pickle.loads(payload)
        assert "exceeds" in str(failure)
        assert failure.__notes__ == error.__notes__
