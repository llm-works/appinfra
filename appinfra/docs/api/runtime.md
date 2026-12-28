# Runtime Module

Tasks, and the runtime that runs them; channels between tasks, in one process or across processes.

| Page | Covers |
|------|--------|
| This one | overview, [rules](#rules), [which piece to use](#which-piece-to-use), [configuration](#configuration), [API reference](#api-reference), [known issues](#known-issues) |
| [Tasks](runtime/tasks.md) | spawning, the `Task` handle, how a task ends, `this_task()`, `StopSignal` |
| [Stopping](runtime/stopping.md) | a cancel's timeout, stopping a runtime, Ctrl-C and SIGTERM |
| [Processes](runtime/processes.md) | process tasks, what a child spawns, `Lazy` |
| [Channels](runtime/channels.md) | `Chan`, `select`, `Latest`, `Promise`, channels across processes, `ChanReply`, `Inbox`, `Correlator` |
| [Scopes, groups and pools](runtime/scopes.md) | `Scope`, `Group`, `Pool`, `After` |
| [Scheduler](runtime/scheduler.md) | `Scheduler`, its policy, the runtime's spawner, logging |
| [Threads](runtime/threads.md) | what runs on which thread, the I/O thread, the GIL, a failed runtime, deadlocks |

## Overview

`appinfra.runtime` runs functions as tasks:
- **One entry point**: `Runtime.spawn(fn, *args)` calls a function once, as a task, from any
  thread, and returns its `Task`
- **Two kinds of task**, picked from the function: an async function runs on the runtime's
  shared event loop, any other function on a thread of its own
- **One stop**: a task is stopped with `cancel()`, or with its runtime, and sees it on a
  `StopSignal` of its own, `this_task().stop`. A channel wait ends with the stop only when given
  it: `jobs.recv(stop=this_task().stop)`. A spawned task is a peer of the task that spawned it:
  it stops with that task only in a `Scope` the task owns
- **Channels**: `Chan` connects tasks of either kind; `select` waits on several channel
  operations and completes one; a `Chan` handed to a process task crosses into it; an `Inbox`
  takes requests from any process, each answered by its key
- **Groups, scopes and pools**, built on the above: a `Group` waits for tasks spawned together,
  at most so many at once; a `Scope` holds tasks stopped together, with their owner's cancel too,
  and the tasks those spawn; a `Pool` is a gate in front of anything that spawns, letting so many
  of its tasks run at once
- **A scheduler**: a `Scheduler` runs tasks in worker processes, one core each, placed and scaled
  by a policy, the default one or a subclass of it
- **No callbacks**: what happens (a task's end, a value, a stop) is waited for, never delivered to a
  function of the caller's, but for a `Scope`'s
  [`on_cancel()`](runtime/scopes.md#when-each-task-is-told-to-stop). A task waits, on its own thread
  or in its coroutine; see [Threads](runtime/threads.md#threads) for which thread may wait, what
  happens where one may not, and what else of the caller's code the runtime runs

What the package exports is the whole API: `Runtime` is final, a `Task` subclass other than
`Scheduler` is a [`Scope`'s `task_type`](runtime/scopes.md#tasks-of-a-class-of-their-own), and the
handles `spawn()` returns cannot be constructed directly.

## Quick Start

```python
from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime


def produce(out: Chan[int]) -> None:
    for i in range(5):
        out.send(i)
    out.close()


async def double(n: int) -> int:
    return n * 2


lg = Logger(name="app")
with Runtime(lg) as rt:
    ch = Chan[int](0)  # unbuffered: a send waits for a receiver
    rt.spawn(produce, ch)  # a thread
    total = sum(ch)  # receive until closed

    t = rt.spawn(double, 21)  # on the loop
    assert t.wait(timeout=5.0) == 42
# Leaving the block cancels every task and waits for them
```

## Rules

1. **A thread task gives its stop to every channel wait**: `jobs.recv(stop=this_task().stop)`.
   Without it the wait goes on past a cancel ([StopSignal](runtime/tasks.md#stopsignal)).
2. **A task returns within its cancel's timeout**, 5 s by default. In a `Scope` that another task
   owns, it has less when that task is cancelled, by a stop of the runtime too: 2.9 s, and 1.7 s a
   level further down ([A cancel's timeout](runtime/stopping.md#a-cancels-timeout)). Nothing can
   interrupt a function on a thread: one that runs on is [lost](runtime/tasks.md#lost-tasks). Work
   that must be killable runs with `Target.ISOLATED`.
3. **A coroutine never blocks its event loop**, which every async task shares. It uses the `await`
   forms ([Refused waits](runtime/tasks.md#refused-waits)), and calls a plain function that blocks
   with `await this_task().call(fn)` ([Calling either kind](runtime/tasks.md#calling-either-kind)).
4. **A function for another process is defined at module level**, and the main script starts its
   runtime under `if __name__ == "__main__":` ([Processes](runtime/processes.md#process-tasks)).
5. **What must stop with a task is spawned in a `Scope` the task owns**
   ([Scope](runtime/scopes.md#scope)). Any other task it spawns is its peer, and runs on, but for a
   `LOCAL` one in a process task's child, which stops with that process task
   ([What a child spawns](runtime/processes.md#what-a-child-spawns)).
6. **A task of a `Pool` never waits for another task of that pool**: with every slot held by a
   waiting task, none ends ([Deadlocks](runtime/threads.md#deadlocks)).
7. **A pickle method, a log handler, an `on_cancel()` or a policy's method never blocks.** It may
   run on the I/O thread, which delivers everything between processes
   ([The I/O thread](runtime/threads.md#the-io-thread)).
8. **A finalizer calls nothing of `appinfra.runtime`**: not a `__del__`, a `weakref.finalize()`
   callback, or the cleanup of a dropped generator. It can hang the program
   ([Deadlocks](runtime/threads.md#deadlocks)).
9. **SIGTERM goes to the main process alone.** A child that gets it ends at once, with no cleanup.
   Under systemd that takes `KillMode=mixed`
   ([Ctrl-C and SIGTERM](runtime/stopping.md#ctrl-c-and-sigterm)).

## Which piece to use

To run something:

| Need | Use |
|------|-----|
| One function, on a thread or the event loop | [`rt.spawn()`](runtime/tasks.md#spawning) with `target=Target.LOCAL`, or `this_task().spawn()` with it in a task |
| One that can be killed, or may crash | the same with [`target=Target.ISOLATED`](runtime/processes.md#process-tasks) |
| CPU-bound Python on every core | a [`Scheduler`](runtime/scheduler.md#scheduler); a runtime from `Factory`, such as an App's, has one: `target=Target.SCHED` |
| Tasks that stop together, or with the task that spawned them | a [`Scope`](runtime/scopes.md#scope) |
| A batch: every result, or the first failure and the rest cancelled | a [`Group`](runtime/scopes.md#group) |
| At most N at once, for work that keeps coming | a [`Pool`](runtime/scopes.md#pool) |
| Tasks that start once something has happened | an [`After`](runtime/scopes.md#after) |
| Long-running services that depend on each other, with restarts | [`Services`](service.md) |

With no `target`, a task runs where the runtime's `default_target` says: in this process on a
`Runtime(lg)`, in a worker on one from `Factory`, such as an App's
([Configuration](#configuration)).

They combine: a `Group`, a `Pool` and an `After` each take what they spawn on, a `Runtime`,
`this_task()`, a `Scheduler`, a `Pool` or an `After`, and the `spawn()` of each takes `scope=`.

To pass something between tasks:

| Need | Use |
|------|-----|
| A stream of values, each taken by one receiver | a [`Chan`](runtime/channels.md#chan) |
| The newest value of a state, for any number of readers | a [`Latest`](runtime/channels.md#latest) |
| One value, settled once, for any number of waiters | a [`Promise`](runtime/channels.md#promise) |
| Whichever of several waits comes first | [`select()`](runtime/channels.md#select) |
| An answer to one request | [`chan.call()`](runtime/channels.md#request-and-reply) |
| Requests from any process, answered by key, in any order, with one value or a stream | an [`Inbox`](runtime/channels.md#inbox) |
| Replies matched to requests over a transport that carries no `Chan`, such as a socket | a [`Correlator`](runtime/channels.md#correlator) |
| A value that does not pickle, for a process task | a [`Lazy`](runtime/processes.md#lazy), which builds it there |

## Configuration

Every setting has a default; `Runtime(lg)` takes them all. `Config` overrides them in code, and
`Factory` builds by name what a runtime section, an app config's `runtime`, describes: a runtime
that starts with a [`Scheduler`](runtime/scheduler.md#scheduler) of its own for its
[spawner](runtime/scheduler.md#the-runtimes-spawner), and the Schedulers and Pools made on one:

```python
from appinfra.runtime import Config, Factory, ProcessConfig, Runtime

rt = Runtime(lg)  # forkserver, a 5 s stop, no scheduler
rt = Runtime(lg, Config(process=ProcessConfig(method="spawn"), stop_timeout=10.0))

# The defaults, logging as runtime: a task given no target runs in a worker
rt = Factory(lg).runtime()

# The section's compute entry, logging as runtime/compute
factory = Factory(lg, config.runtime)
with factory.runtime("compute") as rt:
    # At most 16 of the tasks spawned through it at once
    pool = factory.pool(rt, "compute")
    # Another scheduler on the same runtime, of the io entry, logging as
    # runtime/compute/sched-io; its max_workers is its own, on top of the first's
    io = factory.scheduler(rt, "io")
```

```yaml
runtime:
  default:            # what Factory.runtime() with no name builds; the defaults if left out
    process:
      method: forkserver
  compute:
    process:
      method: spawn   # forkserver or spawn
    stop_timeout: 30s # seconds, or a duration: 500ms, 2s, 1m30s
    stop_share: 0.8
    kill_timeout: 2s
    default_target: isolated  # local, sched or isolated
    scheduler:
      kind: thread    # loop, thread or process
      max_workers: 8  # and any other field of the policy
      idle_timeout: 1m
    pool:
      limit: 16
    inbox:
      max_unread: !size 4MB
      response_timeout: 2m
  io:
    scheduler:
      max_workers: 2
```

| Key | Default | Meaning |
|-----|---------|---------|
| `process.method` | `forkserver` | how a process task's child starts: `forkserver` forks it from a server that imported the runtime once; `spawn` starts a fresh interpreter. `fork` is refused: a running runtime has threads |
| `process.log_buffer` | `262144` | bytes of records a process task's child may log ahead of the handlers before its log calls wait: the buffer of its log socket, below 2 GiB, which the OS may round up or cap |
| `process.own_process_group` | `true` | each process task's child leads a process group of its own, out of the terminal's: its Ctrl-C reaches the main process alone (see [Ctrl-C and SIGTERM](runtime/stopping.md#ctrl-c-and-sigterm)). `false` keeps the children in the caller's group, for a program that handles the terminal's signals in them |
| `process.wire` | `fixed_len` | how values, pickled, travel through the sockets between the runtime's processes: `fixed_len` sends a fixed-length binary header and the value as it is; `pickle` pickles each again with its header, which is slower from about 16 KiB |
| `stop_timeout` | `5s` | how long a task has after a `cancel()` given no timeout, before it is killed (see [A cancel's timeout](runtime/stopping.md#a-cancels-timeout)): a task's, a scope's or the runtime's. The runtime's spawner and its workers, which end last, have a fixed time instead (see [Stopping](runtime/stopping.md#stopping-a-runtime)) |
| `stop_share` | `0.7` | what each level down gets of its owner's timeout, for its own timeout and `kill_timeout` together, when a cancel is given seconds or nothing: the share of its `ReducedTimeout`, in (0, 1] |
| `kill_timeout` | `1s` | how long a task has to end after its hard stop, before it is [lost](runtime/tasks.md#lost-tasks); `0` loses it at once. A thread is lost at once whatever it is. It comes on top of a stop's timeout |
| `default_target` | `sched` from `Factory`, `local` in `Config` | where a task spawned with no target runs, in every process of the runtime: `local`, `sched` or `isolated`, a [`Target`](runtime/tasks.md#spawning)'s value. `sched` needs [a spawner of its own](runtime/scheduler.md#the-runtimes-spawner), which a runtime from `Factory` has |
| `scheduler.kind` | `loop` | what the runtime's scheduler's own task runs as: `loop`, `thread` or `process` (see [Scheduler](runtime/scheduler.md#scheduler)) |
| `scheduler.<field>` | the policy's | a field of the scheduler's [policy](runtime/scheduler.md#policy): `max_workers`, `min_workers`, `max_threads`, `max_coroutines`, `idle_timeout`, `ready_timeout`, and a subclass's own, which may not be named `kind`; one annotated `float`, `float \| None` or `Optional[float]` in seconds or a duration |
| `pool.limit` | none | the slots of `Factory.pool()`'s Pool; an entry without it has no pool |
| `pool.capacity` | `null` | the most tasks that may wait for one of its slots: `0` for none, `null` for no bound |
| `inbox.max_unread` | `16777216` | bytes of one request's answer that the caller of `Factory.inbox()`'s Inbox may leave unread before the next value finds no room; `null` for no limit |
| `inbox.max_pending` | `100` | requests each client may have unanswered at once |
| `inbox.response_timeout` | `60s` | how long a caller waits for an answer, and between two values of a stream, unless it gives its own time; seconds or a duration |

- a key left out keeps its default; an unknown key raises `ValueError`, so a misspelt one is not
  silently ignored; a runtime name the section does not have raises `KeyError` naming the ones it
  has, but for `default`, which has the defaults when the section leaves it out
- `Factory.runtime(name, policy)` gives a runtime not started, which makes a `Scheduler` named
  `sched` its spawner as it starts. `Factory.scheduler(rt, name, policy)` makes another on a running
  runtime, named `sched-<name>`, `Factory.pool(spawner, name)` a `Pool` in front of any spawner, and
  `Factory.inbox(name, key)` an [`Inbox`](runtime/channels.md#inbox). Each scheduler has its own
  `max_workers`. The `policy` given, `SchedulerPolicy()` unless told, has the entry's `scheduler`
  fields set on it, so a policy of an application's own class keeps that class
- `Factory.runtime_config(name)`, `Factory.scheduler_config(name, policy)` and
  `Factory.inbox_config(name)` give what those are made with: a `Config`, a `SchedulerConfig` of
  `kind` and `policy`, and an `InboxConfig`;
  `SchedulerConfig.from_config(section, policy)` reads a scheduler section on its own
- the section is any mapping of names to runtime configs: a plain dict, or an app config's
  `runtime`; an app whose config may have none passes `config.get("runtime") or {}`
- `INFRA_RUNTIME_<NAME>_<KEY>` overrides a key the config declares, e.g.
  `INFRA_RUNTIME_COMPUTE_PROCESS_METHOD=forkserver`, when the section given to `Factory` is loaded
  through `appinfra.config.Config` (an App's, `Config.from_path()`, `Config.from_spec()`), which
  applies the overrides as it loads; a plain mapping gets none. appinfra's own `etc/runtime.yaml`,
  which `etc/infra.yaml` includes, declares a `default` runtime with every key but the policy's
  fields and `pool`, so
  `INFRA_RUNTIME_DEFAULT_...` works there out of the box; a policy field's default is the policy
  class's, so the application that overrides one declares it in its own config
- `rt.config` is what a runtime was configured with. An application that also uses
  `appinfra.config.Config` imports it under another name: `from appinfra.runtime import Config as
  RuntimeConfig`

## API Reference

| Name | Kind |
|------|------|
| [`Runtime`](#quick-start) | runs tasks: `start`, `spawn`, `cancel`, `kill`, `join`, `ajoin`, `config`, `lg`, `spawner`, `process_context`, context manager |
| [`Config`](#configuration), [`ProcessConfig`](#configuration) | what a runtime is configured with: start method, stop and kill timeouts, default target |
| [`NotRunningError`](runtime/tasks.md#spawning) | a `RuntimeError`: `spawn()` on a runtime that is not running |
| [`RuntimeFailedError`](runtime/threads.md#when-a-thread-of-the-runtimes-dies) | a `NotRunningError`: a thread of the runtime's own ended with an exception, its `__cause__`; raised by `spawn()`, by `join()` and on leaving `with Runtime(...)` |
| [`Factory`](#configuration) | what a runtime section describes, by name: `runtime(name, policy)`, which starts with a Scheduler for its spawner and logs as `runtime` or `runtime/<name>`; `scheduler(rt, name, policy)`; `pool(spawner, name)`; `inbox(name, key)`; `runtime_config(name)`, `scheduler_config(name, policy)`, `inbox_config(name)` |
| [`SchedulerConfig`](#configuration) | a Scheduler's `kind` and `policy`; `from_config(section, policy)` |
| [`Task`](runtime/tasks.md#the-task-handle) | the handle `spawn()` returns |
| [`Target`](runtime/tasks.md#spawning) | where `spawn()` runs a task: `LOCAL`, `SCHED`, `ISOLATED` |
| [`TaskKind`](runtime/tasks.md#the-task-handle) | what a task runs as: `LOOP`, `THREAD`, `PROCESS` |
| [`TaskState`](runtime/tasks.md#the-task-handle) | where a task is, `Task.state`: `PENDING`, `RUNNING`, `STOPPING`, `SUCCEEDED`, `FAILED`, `STOPPED`, `LOST`, and `ENDED` where the outcome is not told |
| [`TaskProcess`](runtime/processes.md#process-tasks), [`ProcessDetail`](runtime/processes.md#process-tasks) | a process task's child, and its `pid`, `exitcode`, `alive` |
| [`process_context()`](runtime/processes.md#process-tasks) | a multiprocessing context for what is shared with a child before any runtime exists |
| [`Lazy`](runtime/processes.md#lazy) | a value built in the child from a factory's name and a picklable config: `resolve()` |
| [`TaskDone`](runtime/tasks.md#spawn-options) | `(task_id, name, result, error, overdue, cancelled)`, sent on `done` |
| [`this_task()`](runtime/tasks.md#inside-a-task), [`TaskContext`](runtime/tasks.md#inside-a-task) | the current task: its `id`, `name`, `lg` and `stop`, and `spawn()` for tasks on its runtime |
| [`Spawner`](runtime/tasks.md#inside-a-task) | the protocol of what spawns tasks: a `Runtime`, `this_task()`, a `Scheduler`, a `Pool` or an `After` |
| [`StopSignal`](runtime/tasks.md#stopsignal), [`StoppedError`](runtime/tasks.md#stopsignal) | a task's stop, given to a wait as `stop=`, and the error it ends the wait with |
| [`uninterrupted`](runtime/tasks.md#stopsignal) | marks an async function that a stop is not to cancel: it sees its stop and returns |
| [`sync_lane`](runtime/tasks.md#sync_lane) | marks an async function whose work is done in plain calls: its task holds one thread for them, and on a `Scheduler` counts toward `max_threads` |
| `loop_closing()` | true on a runtime's event loop once it is closing and cancelling the tasks left on it: a task cancelled then calls nothing it would wait for, as the loop's last wait has no bound |
| [`Promise`](runtime/channels.md#promise) | a value settled one time and waited for by any number of callers, in any process |
| [`ProcessExitError`](runtime/processes.md#process-tasks) | a process task's child exited without an outcome; `exitcode` |
| [`TaskLostError`](runtime/tasks.md#lost-tasks) | a task was still running after its hard stop: what it ended with, for the runtime; `task_id` |
| [`SchedulerFullError`](runtime/scheduler.md#policy) | a `RuntimeError`: a task past the limits of a `Scheduler`'s policy, raised by `spawn()`, or by `wait()` for one launched later or one the policy's `place()` finds no worker for |
| [`PoolFullError`](runtime/scopes.md#pool) | a `RuntimeError`: a task past the `limit` and `capacity` of a `Pool`, raised by `spawn()`, or by `wait()` for one that came to the pool from a gate in front |
| [`WorkerNotReadyError`](runtime/scheduler.md#scheduler) | a `Scheduler` worker was not ready within its policy's `ready_timeout` |
| [`Chan`](runtime/channels.md#chan), [`ChanClosedError`](runtime/channels.md#chan) | a channel, which can cross into process tasks unless made with `process=False`, and the error a closed one raises |
| [`select`](runtime/channels.md#select), [`aselect`](runtime/channels.md#select), [`ChanRecv`](runtime/channels.md#select), [`ChanSend`](runtime/channels.md#select) | select and its cases |
| [`Latest`](runtime/channels.md#latest) | one value, the newest, read and waited on by any number of readers: `get`, `set`, `wait`, `awaited`, `follow`, `close` |
| [`ChanReply`](runtime/channels.md#request-and-reply) | the one answer to one request, carried with it: `answer`, `fail`, `wait`, awaitable; `Chan.call()` and `acall()` make one, send the request, and wait for its answer |
| [`Inbox`](runtime/channels.md#inbox) | requests from any process, each answered by its key: `recv`, `arecv`, iteration, `reply`, `areply`, `fail`, `gone`, `client`, `pending_count`, `close` |
| [`InboxClient`](runtime/channels.md#inbox) | makes requests of an `Inbox`, in any process: `submit`, `stream`, `asubmit`, `astream`, `config`, `pending_count` |
| [`InboxConfig`](runtime/channels.md#inbox), [`BacklogError`](runtime/channels.md#inbox) | an `Inbox`'s limits: `max_unread`, `max_pending`, `response_timeout`; and the error of a request ended as its caller left too much unread |
| [`Correlator`](runtime/channels.md#correlator), [`ChanResponseError`](runtime/channels.md#correlator) | request and reply by key over a caller's message stream, and a failed reply's error |
| [`Group`](runtime/scopes.md#group) | tasks spawned and waited for together, at most `limit` at once: `spawn`, `wait` |
| [`Scope`](runtime/scopes.md#scope) | tasks stopped together, with their owner's cancel too, each spawned by its `spawn` or with it as `scope=`: `spawn`, `tasks`, `task`, `cancel`, `kill`, `join`, `ajoin`, `alive`, `on_cancel`, context manager |
| [`ScopeCancel`](runtime/scopes.md#when-each-task-is-told-to-stop) | a cancel of a `Scope`, as its `on_cancel()` is given it, to say when each task is told: `hold`, `tell` |
| [`Shutdown`](runtime/stopping.md#stopping-a-runtime) | the protocol of what is stopped and waited for: `cancel(timeout)`, `kill()`, `join(timeout)`; a `Task`, a `Scope` or a `Runtime` |
| [`TimeoutPolicy`](runtime/stopping.md#a-cancels-timeout) | what a cancel gives each task it reaches, a timeout and a `kill_timeout`: `ReducedTimeout(timeout, share=0.7)`, the default, `FlatTimeout(timeout)`, or a subclass of one's own with its `give()` |
| [`TimeoutContext`](runtime/stopping.md#a-cancels-timeout) | a task a cancel reaches, as its policy's `give()` sees it: `policy`, `default`, `name`, `kind`, `level`, `height`, `owners`, `elapsed`, `requested`, `limit` |
| [`Pool`](runtime/scopes.md#pool) | a gate in front of a spawner, at most `limit` of its tasks at once, the rest, at most `capacity`, pending: `spawn` |
| [`After`](runtime/scopes.md#after) | a gate in front of a spawner, its tasks pending until a `Promise` is settled: `spawn` |
| [`Scheduler`](runtime/scheduler.md#scheduler) | tasks in worker processes: `spawn`, `load` |
| [`SchedulerPolicy`](runtime/scheduler.md#policy), [`SchedulerLane`](runtime/scheduler.md#policy), [`SchedulerLoad`](runtime/scheduler.md#policy), [`WorkerLoad`](runtime/scheduler.md#policy) | what a scheduler decides, and the snapshot it decides from: `lane`, `has_room`, `place`, `start`, `retire`, `next_check` |

## Known Issues

- **In very rare cases, a forked process hangs on a `StopSignal`.** It takes a signal waited on
  before the fork, and a fork within the microsecond or so that another thread holds that signal's
  lock, setting it or entering or leaving a wait. In the child, `set()`, and a wait on it with a
  `timeout` other than 0, then block for good. A signal first waited on in a child forked while a
  runtime ran raises `RuntimeError` instead (see [Processes](runtime/processes.md#process-tasks)).
  The `spawn` and `forkserver` start methods are not affected
- **Never in code that ends its event loops properly, and extremely rarely otherwise, a thread
  deadlocks collecting a dropped loop's task.** It takes a loop dropped with a task still waiting
  on a `Chan`, a `Latest` or a call to another process, a bug Python reports as "Task was
  destroyed but it is pending!", and that wait answered after the drop. The task's coroutine,
  closed as it is collected, takes the lock of what it waited on, on whichever thread collects it:
  one that holds that lock at that moment, for the microseconds of a queue operation, blocks for
  good. Cancel a loop's tasks before dropping it, as `asyncio.run()` and the runtime's own loops do
- **Rarely, the exit code of a crashed child is lost.** `ProcessExitError` and
  `t.process.detail()` then give 255, or `None` with the `spawn` start method; the task fails all
  the same. It takes a child that dies as another one starts: `multiprocessing` checks every child
  as it starts one, and a code can be read only once. With 32 children crashing at once, over and
  over, it was about 1% of them. So a 255 among many -9s is most likely a -9 too

## See Also

- [Runtime examples](../../examples/13_runtime/) - Tasks and channels, in one process and across
  processes, run as scripts
