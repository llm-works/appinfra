# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The public API of appinfra.runtime: what it exports, and nothing more. A
name added here is added to the API on purpose."""

import inspect

import pytest

import appinfra.runtime
import appinfra.runtime.chan
from appinfra.runtime import Task, TaskProcess
from appinfra.runtime.chan import PipeRecvEnd, PipeSendEnd, Receiver, Sender


@pytest.mark.parametrize(
    ("cls", "maker"),
    [
        (Task, "spawn"),
        (TaskProcess, "Task.process"),
        (PipeSendEnd, "pipe"),
        (PipeRecvEnd, "pipe"),
        (Sender, "open"),
        (Receiver, "open"),
    ],
)
def test_what_the_api_makes_cannot_be_constructed(cls: type, maker: str) -> None:
    """As re.Match: its constructor takes nothing, and refuses, naming
    where one comes from."""
    assert not inspect.signature(cls).parameters
    with pytest.raises(TypeError, match=maker):
        cls()


def test_the_runtime_exports_its_api() -> None:
    assert set(appinfra.runtime.__all__) == {
        "Chan",
        "ChanClosedError",
        "ChanRecv",
        "ChanResponseError",
        "ChanSend",
        "Config",
        "Correlator",
        "Factory",
        "ProcessConfig",
        "ProcessDetail",
        "ProcessExitError",
        "Runtime",
        "Spawner",
        "StopToken",
        "StoppedError",
        "Task",
        "TaskContext",
        "TaskDone",
        "TaskKind",
        "TaskProcess",
        "aselect",
        "process_context",
        "select",
        "this_task",
    }
    for name in appinfra.runtime.__all__:
        assert hasattr(appinfra.runtime, name)


def test_the_chan_package_exports_its_api() -> None:
    assert set(appinfra.runtime.chan.__all__) == {
        "Chan",
        "ClosedError",
        "Correlator",
        "PipeRecvEnd",
        "ResponseError",
        "PipeSendEnd",
        "Receiver",
        "Recv",
        "Send",
        "Sender",
        "aselect",
        "pipe",
        "select",
    }
    for name in appinfra.runtime.chan.__all__:
        assert hasattr(appinfra.runtime.chan, name)
