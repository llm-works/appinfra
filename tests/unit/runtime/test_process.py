# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn(target=Target.ISOLATED) refusals, checked before any task or process
exists, and the errors a process task ends with."""

import pickle
import signal
from collections.abc import AsyncIterator
from multiprocessing.process import BaseProcess
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    ProcessConfig,
    ProcessDetail,
    ProcessExitError,
    Runtime,
    StopSignal,
    Target,
)
from appinfra.runtime.core import process as process_module
from appinfra.runtime.core.process import _payload, _preload, _ProcessTask
from tests.helpers.runtime import local_config


async def ticks() -> AsyncIterator[int]:
    """An async generator function: no task runs one, a process's least."""
    yield 1


def test_an_async_generator_function_is_refused_a_process() -> None:
    """Refused by spawn() itself: the runtime here is not even running."""
    with pytest.raises(TypeError, match="async generator"):
        Runtime(MagicMock(), local_config()).spawn(ticks, target=Target.ISOLATED)


class LockChecking:
    """A child's Process that records, per call, whether its task's lock was
    held: its publication and a signal must not interleave."""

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

    def kill(self) -> None:
        self._note("kill")


def process_task() -> Any:
    """A process task not launched."""
    return _ProcessTask(
        MagicMock(),
        MagicMock(),  # its rt-io: no link is made
        MagicMock(),  # its relay: no record comes
        MagicMock(),  # its peers: no link is made
        MagicMock(),  # its asks' answer: no ask comes
        MagicMock(),  # its child's spawner: no child starts
        ProcessConfig(),
        lambda _: None,
        1,
        None,
        abs,
        (),
        StopSignal(),
        None,
    )


def test_a_published_child_is_signalled_under_the_lock() -> None:
    task = process_task()
    child = LockChecking(task)
    task._process = child
    task.hard_stop()
    assert child.held == {"is_alive": True, "kill": True}


def test_a_child_killed_before_its_publication_is_signalled_under_the_lock() -> None:
    task = process_task()
    task.hard_stop()  # nothing published yet: recorded
    child = LockChecking(task)
    task._publish(child)
    assert child.held == {"is_alive": True, "kill": True}


@pytest.mark.parametrize(
    ("real", "pid", "group"),
    [
        (False, 4321, 4321),  # not a process started here
        (True, MagicMock(), 1),  # a mock's pid is 1 as an int
        (True, 0, 0),
        (True, 1, 1),
        (True, 4321, 4320),  # not leading a group of its own
    ],
    ids=["mock_process", "mock_pid", "zero", "one", "not_leading"],
)
def test_a_group_is_killed_only_for_a_real_child_leading_one(
    monkeypatch: pytest.MonkeyPatch, real: bool, pid: Any, group: int
) -> None:
    """killpg(1) or killpg(0) would reach every process the user may signal,
    or this one's group: anything but a leading child is sent its own kill()."""
    killpg = MagicMock()
    monkeypatch.setattr(process_module.os, "killpg", killpg)
    monkeypatch.setattr(process_module.os, "getpgid", MagicMock(return_value=group))
    child = MagicMock(spec=BaseProcess if real else None, pid=pid)
    child.is_alive.return_value = True
    process_module._kill(child, own_group=True)
    killpg.assert_not_called()
    child.kill.assert_called_once()


@pytest.mark.parametrize("no_group", [False, True], ids=["group", "no_group"])
def test_a_child_leading_its_group_is_killed_by_it(
    monkeypatch: pytest.MonkeyPatch, no_group: bool
) -> None:
    """A child leading its group is killed by it; its own kill() follows if
    the group is gone."""
    killpg = MagicMock(side_effect=ProcessLookupError if no_group else None)
    monkeypatch.setattr(process_module.os, "killpg", killpg)
    monkeypatch.setattr(process_module.os, "getpgid", MagicMock(return_value=4321))
    child = MagicMock(spec=BaseProcess, pid=4321)
    child.is_alive.return_value = True
    process_module._kill(child, own_group=True)
    killpg.assert_called_once_with(4321, signal.SIGKILL)
    assert child.kill.call_count == (1 if no_group else 0)


def test_an_interrupt_as_its_stop_is_set_still_kills_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl-C in the hard stop, raised once the child is sent its SIGKILL."""
    task = process_task()
    child = LockChecking(task)
    task._process = child
    monkeypatch.setattr(StopSignal, "set", MagicMock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        task.hard_stop()
    assert "kill" in child.held


def test_a_reaped_child_is_let_go_and_no_longer_signalled() -> None:
    task = process_task()
    child = LockChecking(task)
    task._process = child
    task._release(child)
    task.hard_stop()
    assert child.held == {}
    assert task.process_detail() == ProcessDetail(4321, 0, alive=False)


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
        payload = _payload(MagicMock(), self.ended(None, ValueError("x" * 10_000)))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert isinstance(failure, RuntimeError)
        assert "could not be sent" in str(failure)
        assert "exceed a frame" in str(failure)
        assert failure.__notes__[-1].endswith("more characters]")

    def test_a_result_failing_to_pickle_with_long_text_is_cut(self) -> None:
        """The pickling error's text is past the limit: the RuntimeError naming
        it carries it cut short."""
        payload = _payload(MagicMock(), self.ended(FailsToPickle("x" * 10_000), None))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert str(failure).startswith("how the task ended could not be sent")
        assert str(failure).endswith("more characters]")

    def test_the_note_gets_the_room_the_error_leaves(self) -> None:
        """Both the pickling error and the error's own text are long, in
        characters of 4 bytes: the note is cut to what still fits."""
        error = ValueError("😀" * 10_000)
        payload = _payload(MagicMock(), self.ended(FailsToPickle("😀" * 10_000), error))
        assert len(payload) <= 4096
        _, failure, _ = pickle.loads(payload)
        assert failure.__notes__[-1].endswith("more characters]")

    def test_an_error_that_takes_no_note_still_sends_its_trace(self) -> None:
        """Its __notes__ is no list, so the traceback is not added to it; the
        outcome does not pickle: the RuntimeError in its place carries it."""
        error = ValueError("boom")
        error.__notes__ = ("set by hand",)  # type: ignore[assignment]
        payload = _payload(MagicMock(), self.ended(FailsToPickle("x"), error))
        _, failure, _ = pickle.loads(payload)
        assert failure.__notes__[-1].startswith("Traceback in the process of task 7")

    def test_a_note_within_bounds_is_kept_whole(self) -> None:
        """A result past the limit, a small error: its note goes over as it
        is."""
        error = ValueError("small")
        payload = _payload(MagicMock(), self.ended(bytes(10_000), error))
        _, failure, _ = pickle.loads(payload)
        assert "exceed a frame" in str(failure)
        assert failure.__notes__ == error.__notes__
