# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tasks, and the runtime that runs them: an async function as a task on the
runtime's event loop, any other function on a thread of its own. Imports
nothing from appinfra.service.

Built on, not extended: what is exported here is the whole API. Runtime and
Task are final, and the kinds of task are the runtime's own; layers above
compose spawn(), Chan and StopToken."""

from .chan import Chan, Correlator, aselect, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import ResponseError as ChanResponseError
from .chan import Send as ChanSend
from .config import Config, ProcessConfig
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
from .core.uninterrupted import uninterrupted
from .errors import ProcessExitError, StoppedError, TaskKilled
from .factory import Factory
from .group import Group
from .lazy import Lazy
from .pool import Pool
from .scheduler import Lane as SchedulerLane
from .scheduler import Load as SchedulerLoad
from .scheduler import Policy as SchedulerPolicy
from .scheduler import Scheduler, WorkerLoad
from .stop import StopToken

__all__ = [
    "Chan",
    "ChanClosedError",
    "ChanRecv",
    "ChanResponseError",
    "ChanSend",
    "Config",
    "Correlator",
    "Factory",
    "Group",
    "Lazy",
    "Pool",
    "ProcessConfig",
    "ProcessDetail",
    "Runtime",
    "Scheduler",
    "SchedulerLane",
    "SchedulerLoad",
    "SchedulerPolicy",
    "StopToken",
    "WorkerLoad",
    "ProcessExitError",
    "Spawner",
    "StoppedError",
    "Task",
    "TaskContext",
    "TaskDone",
    "TaskKilled",
    "TaskKind",
    "TaskProcess",
    "TaskStopError",
    "aselect",
    "process_context",
    "select",
    "this_task",
    "uninterrupted",
]
