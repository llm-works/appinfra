# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tasks, and the runtime that runs them: an async function as a task on the
runtime's event loop, any other function on a thread of its own.

What is exported here is the whole API: Runtime is final, a Task subclass
other than Scheduler is a Scope's task_type, and layers above compose
spawn(), Chan and Scope."""

from .chan import Chan, Correlator, Latest, Promise, aselect, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import Reply as ChanReply
from .chan import ResponseError as ChanResponseError
from .chan import Send as ChanSend
from .chan.stop import StopSignal
from .config import Config, ProcessConfig
from .core.runtime import Runtime, process_context
from .core.task import (
    ProcessDetail,
    Spawner,
    Target,
    Task,
    TaskContext,
    TaskDone,
    TaskKind,
    TaskProcess,
    TaskState,
    this_task,
)
from .core.uninterrupted import uninterrupted
from .errors import (
    NotRunningError,
    ProcessExitError,
    StoppedError,
    TaskLostError,
    WorkerNotReadyError,
)
from .factory import Factory
from .group import Group
from .lazy import Lazy
from .pool import Pool
from .scheduler import Config as SchedulerConfig
from .scheduler import Lane as SchedulerLane
from .scheduler import Load as SchedulerLoad
from .scheduler import Policy as SchedulerPolicy
from .scheduler import Scheduler, WorkerLoad
from .scope import Scope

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
    "Latest",
    "Lazy",
    "Pool",
    "Promise",
    "ProcessConfig",
    "ProcessDetail",
    "Runtime",
    "Scheduler",
    "SchedulerConfig",
    "SchedulerLane",
    "SchedulerLoad",
    "SchedulerPolicy",
    "Scope",
    "StopSignal",
    "WorkerLoad",
    "NotRunningError",
    "ProcessExitError",
    "Spawner",
    "StoppedError",
    "Target",
    "Task",
    "TaskContext",
    "TaskDone",
    "TaskKind",
    "TaskLostError",
    "TaskProcess",
    "TaskState",
    "WorkerNotReadyError",
    "aselect",
    "process_context",
    "select",
    "this_task",
    "uninterrupted",
]
