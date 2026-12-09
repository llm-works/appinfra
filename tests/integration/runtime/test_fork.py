# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process forked while a runtime runs may not use the runtime: it has a copy
of each lock, held or not, and none of the threads that would release one."""

import multiprocessing as mp
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ChanReply, Runtime, StopSignal, fork
from appinfra.runtime import stop as stop_module
from appinfra.runtime.chan import chan as chan_module

pytestmark = pytest.mark.skipif(
    "fork" not in mp.get_all_start_methods(), reason="needs the fork start method"
)

# Seconds a child expected to end now may take: the failure path, not a wait
DUE = 10.0

# What a child may not do, given the runtime that ran as it was forked
USES: dict[str, Callable[[Runtime], Any]] = {
    "start": lambda rt: Runtime(MagicMock()).start(),
    "spawn": lambda rt: rt.spawn(abs, -1),
    "stop": lambda rt: StopSignal().wait(timeout=0.1),
    "reply": lambda rt: ChanReply[int]().answer(1),
}


def exitcode(fn: Callable[..., None], *args: Any) -> int | None:
    """The exit code of a forked child that calls *fn*(*args*); None if it hangs."""
    child = mp.get_context("fork").Process(target=fn, args=args, daemon=True)
    child.start()
    try:
        child.join(DUE)
        return child.exitcode
    finally:
        if child.is_alive():
            child.kill()
            child.join(DUE)


def is_refused(use: Callable[[Runtime], Any], rt: Runtime) -> None:
    """Child target: *use* raises."""
    with pytest.raises(RuntimeError, match="forked"):
        use(rt)


def runs_its_own() -> None:
    """Child target: a runtime of the child's own works."""
    with Runtime(MagicMock()) as rt:
        assert rt.spawn(abs, -1).wait(DUE) == 1


@pytest.mark.parametrize("use", USES.values(), ids=USES)
def test_a_child_forked_while_one_runs_is_refused(
    use: Callable[[Runtime], Any],
) -> None:
    with Runtime(MagicMock()) as rt:
        # Private: held as another thread may hold them at the fork
        with stop_module._making, chan_module._ANSWERING:
            assert exitcode(is_refused, use, rt) == 0
        assert rt.spawn(abs, -1).wait(DUE) == 1  # the parent's works on


def test_a_child_forked_once_none_runs_may_run_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fork, "_running", set())  # Private: another test's left running
    with Runtime(MagicMock()):
        pass
    assert exitcode(runs_its_own) == 0
