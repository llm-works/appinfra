# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The public API of appinfra.runtime: what it exports, and nothing more. A
name added here is added to the API on purpose."""

import inspect

import pytest

import appinfra.runtime
import appinfra.runtime.chan
from appinfra.runtime import Task, TaskProcess


@pytest.mark.parametrize(
    ("cls", "maker"),
    [
        (Task, "spawn"),
        (TaskProcess, "Task.process"),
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
        "After",
        "BacklogError",
        "Chan",
        "ChanClosedError",
        "ChanRecv",
        "ChanReply",
        "ChanResponseError",
        "ChanSend",
        "Config",
        "Correlator",
        "Factory",
        "FlatTimeout",
        "Group",
        "Inbox",
        "InboxClient",
        "InboxConfig",
        "Latest",
        "Lazy",
        "NotRunningError",
        "Pool",
        "PoolFullError",
        "Promise",
        "ProcessConfig",
        "ProcessDetail",
        "ProcessExitError",
        "ReducedTimeout",
        "Runtime",
        "RuntimeFailedError",
        "Scheduler",
        "SchedulerConfig",
        "SchedulerFullError",
        "SchedulerLane",
        "SchedulerLoad",
        "SchedulerPolicy",
        "Scope",
        "ScopeCancel",
        "Shutdown",
        "Spawner",
        "StopSignal",
        "StoppedError",
        "Target",
        "Task",
        "TaskContext",
        "TaskDone",
        "TaskKind",
        "TaskLostError",
        "TaskProcess",
        "TaskState",
        "TimeoutContext",
        "TimeoutPolicy",
        "WorkerLoad",
        "WorkerNotReadyError",
        "aselect",
        "loop_closing",
        "process_context",
        "select",
        "sync_lane",
        "this_task",
        "uninterrupted",
    }
    for name in appinfra.runtime.__all__:
        assert hasattr(appinfra.runtime, name)


def test_the_chan_package_exports_its_api() -> None:
    assert set(appinfra.runtime.chan.__all__) == {
        "BacklogError",
        "Chan",
        "ClosedError",
        "Correlator",
        "Inbox",
        "InboxClient",
        "InboxConfig",
        "Latest",
        "Promise",
        "ResponseError",
        "Recv",
        "Reply",
        "Send",
        "StopSignal",
        "StoppedError",
        "aselect",
        "select",
    }
    for name in appinfra.runtime.chan.__all__:
        assert hasattr(appinfra.runtime.chan, name)
