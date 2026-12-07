# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tasks, and the runtime that runs them: an async function as a task on the
runtime's event loop, any other function on a thread of its own.

What is exported here is the whole API: Runtime and Task are final, and
layers above compose spawn(), Chan and StopToken."""

from .chan import Chan, Correlator, Promise, aselect, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import Reply as ChanReply
from .chan import ResponseError as ChanResponseError
from .chan import Send as ChanSend
from .config import Config, ProcessConfig
from .core.loop import was_killed
from .core.runtime import Runtime, process_context
from .core.task import (
    ProcessDetail,
    Spawner,
    Task,
    TaskContext,
    TaskDone,
    TaskKind,
    TaskProcess,
    TaskStopError,
    this_task,
)
from .core.uninterrupted import is_uninterrupted, uninterrupted
from .errors import NotRunningError, ProcessExitError, StoppedError
from .factory import Factory
from .group import Group
from .lazy import Lazy
from .pool import Pool
from .scheduler import Hooks as SchedulerHooks
from .scheduler import Lane as SchedulerLane
from .scheduler import Load as SchedulerLoad
from .scheduler import Policy as SchedulerPolicy
from .scheduler import Scheduler, WorkerInfo, WorkerLoad
from .scope import Scope
from .stop import StopToken

__all__ = [
    "Chan",
    "ChanClosedError",
    "ChanRecv",
    "ChanReply",
    "ChanResponseError",
    "ChanSend",
    "Config",
    "Correlator",
    "Factory",
    "Group",
    "Lazy",
    "Pool",
    "Promise",
    "ProcessConfig",
    "ProcessDetail",
    "Runtime",
    "Scheduler",
    "SchedulerHooks",
    "SchedulerLane",
    "SchedulerLoad",
    "SchedulerPolicy",
    "Scope",
    "StopToken",
    "WorkerInfo",
    "WorkerLoad",
    "NotRunningError",
    "ProcessExitError",
    "Spawner",
    "StoppedError",
    "Task",
    "TaskContext",
    "TaskDone",
    "TaskKind",
    "TaskProcess",
    "TaskStopError",
    "aselect",
    "is_uninterrupted",
    "process_context",
    "select",
    "this_task",
    "uninterrupted",
    "was_killed",
]
