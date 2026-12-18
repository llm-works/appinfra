# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tasks, and the runtime that runs them: an async function as a task on the
runtime's event loop, any other function on a thread of its own.

What is exported here is the whole API: Runtime is final, a Task subclass
other than Scheduler is a Scope's task_type, and layers above compose
spawn(), Chan and Scope."""

# Lock order: chan/'s, in chan/__init__.py. The runtime's locks that rt-io
# takes are leaves under it, under which no other lock is taken but IO's
# through a post: core/cross/controls.py's _Sink._lock, _ChildControls._lock
# and _once()'s; core/cross/frames.py's Receivers._lock, also taken under the
# runtime's lock, and core/cross/runner.py's Runner._lock, nothing called
# while either is held; core/task.py's _ACCEPTING, which rt-io takes as a
# task is accepted, nothing called while it is held; and Slot._lock, of
# scheduler/slot.py, which rt-io takes as a task ends: a frame is posted under
# it. It is reentrant, as a garbage collection may take it where it is held.

from .after import After
from .chan import Chan, Correlator, Latest, Promise, aselect, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import Reply as ChanReply
from .chan import ResponseError as ChanResponseError
from .chan import Send as ChanSend
from .chan.stop import StopSignal
from .config import Config, ProcessConfig
from .core.calls import CLOSING as LOOP_CLOSING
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
from .scheduler import Scheduler, WorkerLoad, sync_lane
from .scope import Scope

__all__ = [
    "After",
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
    "LOOP_CLOSING",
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
    "sync_lane",
    "this_task",
    "uninterrupted",
]
