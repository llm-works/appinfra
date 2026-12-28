# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tasks, and the runtime that runs them: an async function as a task on the
runtime's event loop, any other function on a thread of its own.

What is exported here is the whole API: Runtime is final, a Task subclass
other than Scheduler is a Scope's task_type, and layers above compose
spawn(), Chan and Scope."""

# Lock order: chan/'s, in chan/__init__.py. The runtime's locks that rt-io
# takes are leaves under it, under which no other lock is taken but IO's
# through a post: core/cross/controls.py's _ChildControls._lock and
# _once()'s; core/cross/frames.py's Receivers._lock, also taken under the
# runtime's lock, and core/cross/runner.py's Runner._lock, nothing called
# while either is held; core/task.py's _ACCEPTING, which rt-io takes as a
# task is accepted, nothing called while it is held; and scheduler/job.py's
# _SETTLING and Room._lock, nothing called while either is held.

# Faults and shutdown, for runtime/.
#
# A fault is answered where it happens: each wait on what it broke gets a
# definite error at once. Nothing is retried; a caller that wants to try
# again does.
#
# A wait with no timeout of its caller's ends on its answer or an error.
# Whoever owes the answer keeps that debt until it pays it, with the answer
# or with an error; the end of a process, link or thread pays all it owes.
# A debt is never dropped while its waiter lives. A value or a call dropped
# once no one waits for it any more says so where it is dropped.
#
# A fault nothing can recover from fails the runtime, as an exception ends a
# function: nothing restarts what broke. A thread of its own, rt-io or the
# log thread, ending unasked is one (IO.died). The runtime cancels its tasks
# as cancel() does, and spawn() and every join() raise RuntimeFailedError,
# the thread's exception its cause; its owner decides what follows. In a
# child, rt-io's end ends the link, and the task fails in the parent.
#
# A runtime's end, its cancel() then join(), runs in stages, each once the
# one before has gone:
#
#   1. tasks       the cancel's timeout, then kill_timeout; a task still
#                  running then is lost, and not waited for
#   2. workers     the runtime's spawner and its workers
#   3. drain       the TaskDones still on their way
#   4. loop        2 to 6: a flat time each, whatever the caller's timeout
#   5. rt-io       (core/shutdown.py); with the tasks gone, they take ms
#   6. relay
#
# Each of 2 to 6 has, on top of its own time, what those before it left of
# theirs; one that overran takes nothing from the next. One still running at
# its end is logged, and not waited for further: as an error for rt-io, where
# only runtime/ code runs. A call into a stage that has gone raises at once.

from .after import After
from .chan import (
    BacklogError,
    Chan,
    Correlator,
    Inbox,
    InboxClient,
    InboxConfig,
    Latest,
    Promise,
    aselect,
    select,
)
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import Reply as ChanReply
from .chan import ResponseError as ChanResponseError
from .chan import Send as ChanSend
from .chan.stop import StopSignal
from .config import Config, ProcessConfig
from .core.calls import loop_closing
from .core.cancel.scope_cancel import ScopeCancel
from .core.cancel.timeout import (
    FlatTimeout,
    ReducedTimeout,
    TimeoutContext,
    TimeoutPolicy,
)
from .core.kind import TaskKind
from .core.runtime import Runtime, process_context
from .core.task import (
    ProcessDetail,
    Shutdown,
    Spawner,
    Target,
    Task,
    TaskContext,
    TaskDone,
    TaskProcess,
    TaskState,
    this_task,
)
from .core.uninterrupted import uninterrupted
from .errors import (
    NotRunningError,
    PoolFullError,
    ProcessExitError,
    RuntimeFailedError,
    SchedulerFullError,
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
    "Pool",
    "Promise",
    "ProcessConfig",
    "ProcessDetail",
    "ReducedTimeout",
    "Runtime",
    "Scheduler",
    "SchedulerConfig",
    "SchedulerLane",
    "SchedulerLoad",
    "SchedulerPolicy",
    "Scope",
    "ScopeCancel",
    "StopSignal",
    "WorkerLoad",
    "NotRunningError",
    "PoolFullError",
    "ProcessExitError",
    "RuntimeFailedError",
    "SchedulerFullError",
    "Shutdown",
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
    "TimeoutContext",
    "TimeoutPolicy",
    "WorkerNotReadyError",
    "aselect",
    "loop_closing",
    "process_context",
    "select",
    "sync_lane",
    "this_task",
    "uninterrupted",
]
