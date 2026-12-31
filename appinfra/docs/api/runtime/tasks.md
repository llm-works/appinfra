# Runtime: Tasks

Part of the [Runtime](../runtime.md) reference.

## Spawning

```python
t = rt.spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)
```

What `spawn()` is called on says where and when the task runs; `scope=`, a
[`Scope`](scopes.md#scope), says whose it is: what it is stopped and waited for with. Every
spawner's `spawn()` takes it, and `scope.spawn(fn)` is short for the `spawn()` of the scope's owner
with it.

`target` says where the task runs:

| `Target` | The task runs |
|----------|---------------|
| `LOCAL` | in the caller's process |
| `SCHED` | in a worker of a [`Scheduler`](scheduler.md#scheduler), which picks the worker; the default of a `Scheduler`. With no `Scheduler` to place it, `spawn()` raises `ValueError` |
| `ISOLATED` | in a process of its own |

`None` is the spawner's default: on a `Runtime` and through `this_task()`, the runtime's
`default_target`, [in its config](../runtime.md#configuration), `LOCAL` unless set there; on a
`Scheduler`, `SCHED`. What is neither a `Target` nor `None` raises `TypeError`. A runtime with [a
spawner of its own](scheduler.md#the-runtimes-spawner) has that place every task spawned on it or
through `this_task()` with `SCHED`. For each target in each process, see
[What a child spawns](processes.md#what-a-child-spawns).

Whether it is a coroutine or a thread there is the function's:

| Function | Runs as |
|----------|---------|
| `async def` | a task on the runtime's event loop, shared by every async task; its thread starts with the first |
| any other callable | a daemon thread of its own |
| any callable, `Target.ISOLATED` | a child process of its own; an `async def` runs on an event loop of the child's |

An async generator function has no result to wait for: `spawn()` raises `TypeError` for one,
whatever the target, and a coroutine function that iterates it is spawned instead.

`spawn()` raises `NotRunningError`, a `RuntimeError`, once the runtime is not running;
`RuntimeFailedError`, a `NotRunningError`, once it has failed (see
[When a thread of the runtime's dies](threads.md#when-a-thread-of-the-runtimes-dies)).
`derive_lg` gives the task a logger of its own (see [Inside a task](#inside-a-task)); a suffix
that is not a string raises `TypeError`, an empty one `ValueError`.

## Spawn options

**`name=`** names the task: its thread, asyncio task or child process (`appinfra-rt-7-db`),
the `task_name` field of its log records, and its `TaskDone`.

**`done=`** takes a `Chan`, local or process. The task's end is sent there as a `TaskDone`, so one
receiver learns of the ends of many tasks; the task is waited for as any, and a failure sent there
is not logged, also once the task is detached:

```python
done = Chan[TaskDone](len(urls))
for url in urls:
    rt.spawn(fetch, url, name=url, done=done)
for _ in urls:
    end = done.recv()  # TaskDone(task_id, name, result, error, overdue, cancelled)
    if end.error is not None:
        lg.warning("fetch failed", extra={"url": end.name, "exception": end.error})
```

`error` is what `wait()` would raise: the exception, or `StoppedError` for a stop. Each task
sends one end. A [lost](#lost-tasks) task's carries a `TaskLostError`, and one more follows
if its function returns after all. That one alone has `overdue` set, the seconds since the loss,
so that a loop over tasks that may be lost does not count it:

```python
left = len(urls)
while left:
    end = done.recv()
    if end.overdue is not None:  # a lost task's second end
        continue
    left -= 1
```

`cancelled` is `True` if a cancel or a kill reached the task before it ended, the runtime's own stop
included. It says nothing of the outcome, unlike asyncio's `cancelled()`: a function that sees its
stop and returns, or that raises its own error on the way out, has its `result` or `error` as ever.
A cancel made while the handle is `alive()` counts; one of a task that has ended does not. One that
crosses with the end, made in one process while the other's word that the task ended is on its way,
may count only in the process it was made in: the `TaskDone` of the two then differ, and a `done`
Chan gets that of the process that sends the end. A lost task's is always `True`, and so is that of
one its `Scheduler` still has, its worker starting or running it, as the `Scheduler` stops or fails.

The ending task never waits for room: an end that finds the channel full is sent from the loop once
there is room, and an end on a closed channel is dropped. `join()` waits for the ends still on their
way, once its tasks have ended, as one stage of its [close](stopping.md#stopping-a-runtime); one
still waiting then is dropped, with a warning, unless the event loop is still running past its own
stage (also logged), when that end may still arrive. A Chan in the runtime's own process gets the
end as is, its result the object the task returned. A Chan homed in another process, through a
child's proxy of it, gets the end as it was when the task ended; an end that does not survive a
pickle round trip arrives with a `RuntimeError` naming why, in place of its result and error. A
child's own runtime can report its tasks' ends this way on a Chan of the parent.

In a process task's child or a worker, the main process sends the end of a task spawned with a
`done` Chan homed in another process, so the end is told even if the spawning process dies: a task
spawned with the `SCHED` or `ISOLATED` target, and a `LOCAL` one spawned by a task in a `Scope` of
the main process or by a `Scheduler`'s task. One of these that ran in the spawning process and died
with it ends stopped. Any other `LOCAL` task sends its own end, which is lost with its process. Nor
is the end told of a `LOCAL` task that the main process refuses to hold because its runtime is
ending.

## The Task handle

| Member | Meaning |
|--------|---------|
| `t.id` | the id the runtime assigned, never reused |
| `t.name` | the name given to `spawn()`, or `None` |
| `t.wait(timeout=None)` | block until the task ends; return its result or raise its error |
| `await t` | the same in a coroutine, on any event loop |
| `t.join(timeout=None, stop=None)` | block until the task ends; `True` once it has, `False` if it is still running after *timeout*; never raises its outcome. With `stop=`, such as `this_task().stop`, the wait ends with `StoppedError` once it is set, and the task runs on. With a *timeout* of 0 it answers at once, on an event loop as well |
| `await t.ajoin(timeout=None)` | the same in a coroutine, on any event loop, without `stop=`: a loop task's own stop cancels it at the `await`; with a *timeout* of 0 it answers at once |
| `t.wait_accepted(timeout=None, stop=None)` | block until the task is placed where it runs; raises `TimeoutError` if it is not after *timeout*, and what the task ended with if it ended before. With a *timeout* of 0 it answers at once, on an event loop as well |
| `await t.accepted` | the same in a coroutine, on any event loop |
| `with t.ended() as end` | `end`, a `Promise` settled with the task's `TaskDone`, the one a `done=` channel gets, for a [select](channels.md#select) of the end with other waits; one the task has not ended by the block's end fails with `ChanClosedError` |
| `t.cancel(timeout=None)` | stop the task: sets its `stop`, cancels a loop task unless its function is `@uninterrupted`, and tells a process task's child; kills it if it still runs once `timeout` has run out (see [A cancel's timeout](stopping.md#a-cancels-timeout)). The tasks of the scopes it owns are cancelled too, also once it has ended. Returns the task at once |
| `t.kill()` | the hard stop, for a function that did not comply with its stop: sets its `stop`, then SIGKILL for a process task (to its process group, so what it started in it too, unless `process.own_process_group` is `false`), an interruption for an async function (also one that is `@uninterrupted` or handling a cancel). A function on a thread is told. One still running the config's `kill_timeout` later, a second, is declared lost, a thread at once; one whose function was not called yet ends as stopped. The tasks of the scopes it owns are killed too. Returns the task |
| `t.lost` | `True` for a task still running after its hard stop, by `kill()` or a cancel past its timeout: it has ended for the runtime, with a `TaskLostError`, and its function is left running |
| `t.alive()` | `True` until the task has ended |
| `t.state` | where the task is, as this handle reads it: a `TaskState` (see below) |
| `t.detach()` | give up waiting: a failure is logged instead, unless it has a `done=` channel: its end goes there, and nowhere once that channel is closed |
| `t.kind` | what the task runs as: `TaskKind.LOOP`, `THREAD` or `PROCESS`; one a `Scheduler` places, what its function runs as in the worker: `LOOP` or `THREAD`, also with `target=Target.ISOLATED` |
| `t.process` | the child of a process task (see [Processes](processes.md#process-tasks)), else `None` |

The outcome stays on the handle: `wait()` and `await` can be repeated, and each raises the
task's error from the task's own traceback. The runtime drops a task as it ends. Two handles of
one task are equal and hash alike: a `Scheduler` made with `scope=scope` equals the `Task` the
scope holds for it.

```python
t = rt.spawn(fetch, url)
try:
    page = t.wait(timeout=5.0)
except TimeoutError:
    t.cancel()  # still running
```

## How a task ends

How a wait ends:

| The task | `wait()` / `await` |
|----------|--------------------|
| returned | returns the result |
| raised | raises that exception |
| was stopped before it returned | raises `StoppedError` |
| is lost (`t.lost`) | raises `TaskLostError` |
| is still running after `timeout` | raises `TimeoutError` (`asyncio.wait_for` bounds an `await`) |

A function that sees its stop and returns ends with its result. A `StopIteration` from a task
becomes a `RuntimeError` caused by it, as in a coroutine.

`t.state` says where the task is without waiting: `TaskState.PENDING` until it is placed (see
below), `RUNNING`, `STOPPING` once its stop is set and until it has ended (told to stop, or ending:
a task's stop is set as its function ends), then how it ended: `SUCCEEDED`, `FAILED`, `STOPPED` or
`LOST`. `STOPPED` is a task its own stop ended, or the refusal of a spawn by a scope or the runtime,
its own spawn or that of a task it waited for, for a cancel or kill that is about to stop it too.
Any other error is `FAILED`. So is a stopped `Scheduler`'s refusal of a spawn, also when one cancel
stops both, and the `StoppedError` it fails a task no worker has with as it ends, unless a cancel
has reached that task. A process task whose spawn the main process refuses before the cancel has
reached its child can still read `FAILED`. A function that sees its stop and returns has succeeded.
A kill reads as a cancel does, `STOPPING`, until the task ends or is lost. Each process reads its
own handle: a stop set through another process's handle of the task, such as the main process
cancelling a task a process task's child asked for, shows on this one only as the task's end, its
`TaskDone` then `cancelled`. A handle that is not told the outcome, a `Scheduler` worker's own task
in a scope of the main process (see [Scope](scopes.md#scope)), reads `ENDED`, or `STOPPED`.

### When a task is placed

A task is accepted once it is placed where it runs. A task spawned on a `Runtime` is placed as it
is spawned. A `Scheduler`'s task is placed once a worker has it, and a task a process task's child
asked the main runtime for, once that runtime has placed it. One spawned through a `Pool`, an
`After` or a `Group` with a limit is placed once it passes the gate, then as above.
`wait_accepted()` and `await t.accepted` wait for that and for nothing after it; a task that ended
before it was placed raises what it ended with, a `StoppedError` for one that was cancelled and a
`TaskLostError` for one that was lost:

```python
t = sched.spawn(render, path)
t.wait_accepted(5.0)  # a worker has it, or TimeoutError
```

### Waiting for the end

`join()` and `ajoin()` wait for the end alone and say whether it came, which makes a deadline of
them. They also wait for a detached task, or one whose outcome is not told in this process, which
`wait()` and `await` refuse:

```python
if not t.cancel().join(5.0):
    t.kill().join(1.0)  # told to stop 5 s ago, and still running
```

`ended()` makes the end one wait among others, for any holder of the handle: a `done=` channel
is the spawner's alone, fixed at the spawn. Its `Promise` is made in the caller's process, so
`select()` takes it, and it is settled with the end as a `done=` channel gets it, the first one
for a lost task: `select()` returns, and the `TaskDone` carries the error rather than raising it.
Each block makes its own, and leaving it unregisters it: one not settled by then fails with
`ChanClosedError`, so a wait on it past the block raises rather than hangs:

```python
with t.ended() as end:
    i, got = select(ChanRecv(replies), ChanRecv(end), timeout=5.0)
if i == 1:
    raise RuntimeError(f"task {t.id} ended first") from got.wait(0).error
```

### Lost tasks

Nothing interrupts a function on a thread: the runtime raises nothing in it, so `with` and
`try`/`finally` are all its cleanup needs. It is expected to look at its stop more often than
that stop is given time, to give it to its channel waits, `recv(stop=this_task().stop)`, and to
keep every other blocking call shorter than that. One that does not is
left running and declared lost: for the runtime it has ended, with a `TaskLostError`, which
`wait()` raises and its `TaskDone` carries; `t.lost` is `True`, and a `task lost` warning is
logged. The runtime is done with it then. If its function returns after all, a `done` channel
gets a second `TaskDone` for it, with what it returned or raised; nothing else hears of that. A
function that must be killable for certain is spawned with `target=Target.ISOLATED`.

A task of another kind is lost the same way if it is still running its `kill_timeout` after its hard
stop: its cancel's (see [A cancel's timeout](stopping.md#a-cancels-timeout)), else the config's, 1
second unless set: an async function that swallows every interruption, or a process task whose child
is still starting, which is killed once it has.

A task killed before its function is called is never lost: it ends as stopped at once, and its
function is never called. That covers a thread task whose thread has not run yet, an async function
behind a held loop, a process task whose child is not being started yet, and a
[`Scheduler`](scheduler.md#scheduler) job no worker has. A job sent to a scheduler in another
process is that process's to drop.

### Refused waits

Refused with `RuntimeError`:
- `wait()` or `join()` in a coroutine while the task runs, on the runtime's loop or any other:
  it would block that loop (`await t` and `await t.ajoin()` are for there). A task that has ended
  is still collected there. The calls that may block refuse the same way, each with an async
  form: `Chan.recv()` and a bounded channel's `send()` with a timeout other than 0,
  `Runtime.join()`. An unbounded channel's `send()` never waits, and is not
  refused
- a task waiting for itself, also from a worker it handed its context to
  (`asyncio.to_thread`)
- `wait()` or `await` on a detached task

## Inside a task

```python
from appinfra.runtime import this_task


def worker(jobs: Chan[int]) -> None:
    me = this_task()  # TaskContext: id, name, lg, stop
    me.lg.info("started", extra={"task": me.id, "task_name": me.name})
    while True:
        job = jobs.recv(stop=me.stop)  # a stop ends the wait with StoppedError
        handle(job)


rt.spawn(worker, jobs)  # me.lg is the runtime's logger
rt.spawn(worker, jobs, derive_lg="worker")  # me.lg is <runtime lg>/worker
```

`this_task()` returns the `TaskContext` of the task the caller runs in, wherever below the task's
function the call is made; outside a task it raises `RuntimeError`.

| `TaskContext` | Meaning |
|---------------|---------|
| `id` | the id the runtime assigned, as on the `Task` handle |
| `name` | the name given to `spawn()`, or `None` |
| `lg` | the task's logger: the runtime's own, shared by every task, or one derived with `derive_lg`; a `Scheduler`'s task logs below its worker, `<runtime lg>/worker-<id>` (see [Scheduler](scheduler.md#scheduler)) |
| `stop` | the task's `StopSignal` |
| `call(fn, *args, uninterrupted=False)` | awaited in an async task: calls *fn* as part of this task, a plain function on a thread, an async one in the task itself (see [Calling either kind](#calling-either-kind)) |
| `spawn()` | spawns a task on the runtime this one runs on, as `Runtime.spawn()`: the new task is a peer, which this task's end or stop does not stop. One spawned in a `Scope` this task owns, `scope=Scope(this_task())`, is cancelled with this task, also once it has ended, and waited for as the scope's `with` block is left. With no `scope=`, the new task of a task in a `Scope` is in that [scope](scopes.md#scope) too. In a process task's child or a `Scheduler`'s worker, [What a child spawns](processes.md#what-a-child-spawns) says where the new task runs |

`TaskContext` exposes only `spawn()` of its runtime, never `cancel()`, `join()` or `start()`: a
task cannot end the runtime it runs on through it. `Spawner` is the protocol a `Runtime`,
`this_task()`, a `Scheduler`, a `Pool` and an `After` satisfy; code that only starts tasks takes a
`Spawner`, and the `Scope` they are to be in:

```python
from appinfra.runtime import Chan, Scope, Spawner, Task, this_task


def start_workers(
    spawner: Spawner, jobs: Chan[int], scope: Scope | None = None
) -> list[Task]:
    return [
        spawner.spawn(worker, jobs, name=f"worker-{i}", scope=scope) for i in range(4)
    ]


start_workers(rt, jobs)  # they stop with the runtime

with Scope(this_task()) as scope:  # in a task: they stop with it
    start_workers(rt, jobs, scope)
    feed(jobs)  # the task's own work; leaving the block stops the workers
```

`spawn(..., derive_lg="worker")` derives a logger named `<runtime lg>/worker` for the task, and
`<runtime lg>/worker-<id>/worker` for a `Scheduler`'s, below the worker that runs it. The
logger factory keeps every derived logger: a suffix tasks share is one logger however many use it,
a suffix of each task's own (its id, say) adds one per task. The caller picks the suffix, and owns
a clash with another logger's name. A process task derives it in its child.

A task on a thread or the loop runs in a copy of its spawner's `contextvars`, as
`asyncio.create_task()` and `asyncio.to_thread()` do: it sees the spawner's values, and what it sets
stays its own. A process task's child starts with a fresh context (see
[Processes](processes.md#process-tasks)).

A thread or a process that a task starts itself, with `threading.Thread`, `run_in_executor()` or
`multiprocessing`, is not part of the task: `this_task()` raises `RuntimeError` there, and no
cancel reaches it. A spawn there through the task's own `TaskContext`, handed to it, is not in the
task's `Scope` if the task is a `SCHED` or an `ISOLATED` one: a cancel of that scope misses the new
task. A `LOCAL` task in the thread's place is part of both, or the thread posts to a `Chan` what
the task is to spawn.

## StopSignal

A task sees its stop on `this_task().stop`, a `StopSignal`:

| Member | Meaning |
|--------|---------|
| `is_set()` | `True` once set |
| `wait(timeout=None)` | block until set; `False` on timeout. On an event loop's thread it takes only a *timeout* of 0, and raises `RuntimeError` otherwise |
| `await stopped(timeout=None)` | the same in a coroutine, on any event loop; with a *timeout* of 0 it answers at once |
| `set()` | set it, for good; for a signal made by hand |
| `on_set(wake)` | call *wake* once set, and return what takes that back: what a wait given the signal as `stop=` uses, in the runtime or [outside it](../utilities.md#ending-a-wait) |

**A channel wait ends with a stop only when given it.** `jobs.recv(stop=this_task().stop)` raises
`StoppedError` once the task is stopped. Without `stop=` the wait goes on past the stop, until a
value, its timeout or the channel's close: a thread task parked in a plain `recv()`, or in
`for job in jobs:`, outlasts its `cancel()`, and its deadline declares it lost.

A thread task cannot be interrupted: it checks its stop, waits on it, or gives it to its channel
waits. A loop task is also cancelled, with `CancelledError` at the `await` it is parked on, once,
so its plain `await jobs.arecv()` ends all the same.

- `set()` ends the waits on the signal and does nothing else. `cancel()` is what stops a task,
  and a `Scope` what stops several together
- a task pending for a slot, in a `Pool` or a `Group` with a limit, ends without its call and
  without waiting for a slot, as its or the runtime's `cancel()` or `kill()` stops it: a
  thread or process task before the call returns, a loop, remote or scheduler task on its next
  loop or io turn
- a wait for a task: `join(stop=)` ends with the stop given, and the task runs on. `wait()` takes
  no `stop=`: its `StoppedError` says the task waited for was stopped. `await t` and `ajoin()`
  take none either; in a loop task, its own stop cancels them at the `await`. `Group.wait()`
  takes none
- a task's signal is also set as the task ends, so work it handed the signal to is told
- a `StopSignal` made by hand, `StopSignal()`, ends a wait for another reason than the task's own
  stop, given to it as `stop=`. So does a [`StopEvent`](../utilities.md#ending-a-wait)
- a signal stays in its process: pickling one raises `TypeError`. A
  [`Promise`](channels.md#promise) or a `Chan` tells another process

`@uninterrupted` marks an async function that a stop does not cancel. It is told as a plain
function is, by its stop signal alone, and returns at a point it chooses, so a step it has begun
is finished:

```python
from appinfra.runtime import Chan, StoppedError, this_task, uninterrupted

Batch = list[bytes]


async def store(batch: Batch) -> None:  # one step: all of a batch, or none
    ...


@uninterrupted
async def writer(batches: Chan[Batch]) -> None:
    stop = this_task().stop
    while not stop.is_set():
        try:
            batch = await batches.arecv(stop=stop)  # the stop ends the wait
        except StoppedError:
            return
        await store(batch)  # not cut off partway
```

- it must look at its signal often enough to return within the time its stop is given: `is_set()`,
  `await stop.stopped()`, or a channel wait given `stop=`
- the mark belongs to the function, which the decorator returns unwrapped. A callable made from it
  (`functools.partial`, another decorator's wrapper, also one made with `functools.wraps`) is not
  marked: a stop cancels it. For a decorated function, `@uninterrupted` goes outermost
- a function that has not begun when its task is stopped is not called, marked or not
- it is for async functions only, and raises `TypeError` for any other: nothing interrupts a plain
  function
- a cancel with a timeout still ends it: one that has not returned by its deadline is
  interrupted, as by `kill()`

## Calling either kind

`await this_task().call(fn, *args)` calls *fn* as part of the task, whatever its kind. Code that
runs callables of either kind writes its sequence once, as async code:

```python
from collections.abc import Callable
from typing import Any

from appinfra.runtime import this_task


async def run_hooks(hooks: list[Callable[[Any], Any]], item: Any) -> Any:
    me = this_task()
    for hook in hooks:  # each a plain or an async function
        item = await me.call(hook, item)
    return item
```

- an async *fn* is awaited in the task itself. With `uninterrupted=True`, or marked
  `@uninterrupted`, it runs to its end through a cancel
- a plain *fn* runs on a thread, never on the event loop, in a copy of the calling task's
  context: `this_task()` there is the calling task's, with its stop, and a `ContextVar` *fn* sets
  is seen neither by the caller nor by the next call. It runs to its end: the task's stop is what
  *fn* sees, and the call waits for it to return through any cancel
- a stop that came while *fn* ran to its end is not lost: the call returns *fn*'s outcome, and
  the cancel is raised at the task's next await. A task that returns before one ends stopped
- any other cancel, of the task's own asyncio code (`asyncio.timeout()`, a `TaskGroup`), is raised
  by the call once *fn* has ended, its outcome dropped: the scope that asked for it sees its own
  cancel, and `asyncio.timeout()` raises `TimeoutError`. With a stop that came too, the call
  raises all the same, and the stop's cancel, still counted, goes past the scope
- `kill()` interrupts no plain function: its task is declared lost the config's `kill_timeout`
  later if *fn* has not returned (see [Lost tasks](#lost-tasks)). The runtime's shutdown
  does not wait for it: *fn* is left to run on its thread
- the threads are appinfra's, shared by every runtime in the process: daemon threads kept for a
  while between calls, one for each plain call running at once, as a thread task has one, and not
  stopped by the runtime's end. A plain call costs a hand-over each way, about 15 µs on one desktop
  machine, against under 1 µs for an async one
- a task whose function is marked [`@sync_lane`](#sync_lane) holds one of those threads while it
  runs, and its plain calls run there, one after another, as a plain function's steps do on its
  thread: state a call leaves bound to its thread is there for the next
- in a process task's child, the plain calls of the child's own task run on the child's main
  thread, as a plain function given to the process task does: signal handlers, as a server
  installs them, need it
- a call made while the task's own thread is busy, or by a task spawned in the child, runs on
  another of the call threads
- on a `Scheduler`, a plain call counts toward no limit: an async function that does its work in
  plain calls is marked `@sync_lane` to count toward `max_threads`
- an async generator function raises `TypeError`

### `@sync_lane`

`@sync_lane` marks an async function whose work is done in plain calls, through
[`this_task().call()`](#calling-either-kind): its task takes the sync lane, counting toward
`max_threads` for its whole run. Its plain calls run on one thread the task holds while it runs,
on any runtime. The mark
belongs to the function, as `@uninterrupted`'s does: a callable made from it is not marked. For
any other than an async function it raises `TypeError`.
