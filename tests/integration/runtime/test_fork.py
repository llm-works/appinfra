# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process forked while a runtime runs may not use the runtime."""

import multiprocessing as mp
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ChanReply, Runtime, StopSignal
from appinfra.runtime.chan import fork
from tests.helpers.runtime import local_config

DUE = 10.0  # seconds: the failure path, not a wait


def exitcode(fn: Callable[..., None], *args: Any) -> int | None:
    """The exit code of a forked child that calls *fn*(*args*); None if it hangs."""
    child = mp.get_context("fork").Process(target=fn, args=args, daemon=True)
    child.start()
    child.join(DUE)
    code = child.exitcode
    child.kill()
    return code


def is_refused(rt: Runtime) -> None:
    for use in (
        Runtime(MagicMock(), local_config()).start,
        lambda: rt.spawn(abs, -1),
        lambda: StopSignal().wait(0.1),
        lambda: ChanReply[int]().answer(1),
    ):
        with pytest.raises(RuntimeError, match="forked"):
            use()


def runs_its_own() -> None:
    with Runtime(MagicMock(), local_config()) as rt:
        assert rt.spawn(abs, -1).wait(DUE) == 1


def test_only_a_child_forked_while_one_runs_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fork, "_running", set())  # Private: other tests' runtimes
    with Runtime(MagicMock(), local_config()) as rt:
        assert exitcode(is_refused, rt) == 0
    assert exitcode(runs_its_own) == 0
