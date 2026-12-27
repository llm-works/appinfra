# Runtime Module

Tasks, and the runtime that runs them; channels between tasks, in one process or across processes.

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
- **No callbacks**: what happens (a task's end, a value, a stop) is waited for, never delivered
  to a function of the caller's. A task waits, on its own thread or in its coroutine; see
  [Threads](#threads) for which thread may wait, what happens where one may not, and what else of
  the caller's code the runtime runs

What the package exports is the whole API: `Runtime` is final, a `Task` subclass other than
`Scheduler` is a [`Scope`'s `task_type`](#tasks-of-a-class-of-their-own), and the handles
`spawn()` returns cannot be constructed directly.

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

## Tasks

### Spawning

```python
t = rt.spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)
```

What `spawn()` is called on says where and when the task runs; `scope=`, a [`Scope`](#scope), says
whose it is: what it is stopped and waited for with. Every spawner's `spawn()` takes it, and
`scope.spawn(fn)` is short for the `spawn()` of the scope's owner with it.

`target` says where the task runs:

| `Target` | The task runs |
|----------|---------------|
| `LOCAL` | in the caller's process |
| `SCHED` | in a worker of a [`Scheduler`](#scheduler), which picks the worker: the runtime's [spawner of its own](#the-runtimes-spawner), or in a `Scheduler`'s worker that one; the default of a `Scheduler`. With no `Scheduler` to place it, `spawn()` raises `ValueError`: the runtime has no spawner of its own, and the caller is not a `Scheduler`'s worker |
| `ISOLATED` | in a process of its own |

`None` is the spawner's default: on a `Runtime` and through `this_task()`, the runtime's
`default_target`, [in its config](#configuration), `LOCAL` unless set there; on a `Scheduler`,
`SCHED`. What is neither a `Target` nor `None` raises `TypeError`. A runtime with
[a spawner of its own](#the-runtimes-spawner) has that place every task spawned on it or through
`this_task()` with `SCHED`.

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
[When a thread of the runtime's dies](#when-a-thread-of-the-runtimes-dies)).
`derive_lg` gives the task a logger of its own (see [Inside a task](#inside-a-task)); a suffix
that is not a string raises `TypeError`, an empty one `ValueError`.

### Processes

`target=Target.ISOLATED` calls the function in a child process, started with the runtime's
start method (`forkserver` unless [configured](#configuration) otherwise); the returned `Task`
is waited for and cancelled like any other. The child leads a process group of its own, as do
the processes it runs, unless `process.own_process_group` is `false`: a terminal's Ctrl-C does
not reach them, the parent's stop does (see [Ctrl-C and SIGTERM](#ctrl-c-and-sigterm)).

```python
from appinfra.runtime import Runtime, Target, this_task


def index(path: str) -> int:  # module level: the child imports it
    me = this_task()
    count = 0
    for _ in walk(path):
        if me.stop.is_set():
            break
        count += 1
    me.lg.info("indexed", extra={"path": path, "count": count})
    return count


if __name__ == "__main__":
    with Runtime(lg) as rt:
        t = rt.spawn(index, "/data", target=Target.ISOLATED)
        print(t.wait(timeout=60.0))
```

- the function and its arguments are pickled: the function is defined at module level, and
  process creation goes under `if __name__ == "__main__":`; the child does not see the parent's
  `contextvars`
- a plain function runs on the child's main thread, where signal handlers can be installed; an
  async one on the child's event loop, its plain [calls](#calling-either-kind) on the main thread
- inside the child, `this_task()` works as in any task, with the parent's task id and name. Its
  logger has the runtime logger's name, or the derived one with `derive_lg`, and the runtime's
  handlers in the parent emit its records: the child writes them to a log socket of its own,
  which the parent reads on one thread it shares among its children, the log thread. A log call
  in the child returns once its record is written: a handler slower than the child's logging
  fills the socket (`process.log_buffer`, 256 KiB by default) and the child's log calls wait for
  room, as a log call waits for a slow handler in one process. Nothing is dropped or queued
  without bound. The task ends once the child's records are handled, those it wrote before a
  kill too. A record the child logs after its task has ended, from an `atexit` handler say, is
  dropped. One the child's I/O thread logs, which must not wait, goes to the log thread over the
  child's link instead: it may be handled after the task's end. At shutdown, the records of a
  child whose task has not ended by then, which the log thread has not read, are dropped
- `this_task().spawn()` in the child runs a `LOCAL` task there, as a thread or async task, on a
  runtime of the child's own, made on the first spawn. One with no target is the runtime's
  `default_target`, in the child as in the main process. Each child process numbers its tasks in a
  block of 2^40 ids of its own, so a task id is unique across the parent and every child, with
  nothing asked of the parent.
  They stop with the process task: told as it is stopped or its call ends, and then waited for,
  `stop_timeout` at most, before the outcome goes back
- with `Target.SCHED` or `Target.ISOLATED` the child asks the main runtime, which spawns the
  task: in a worker, or in a process of its own. On a runtime without a spawner of its own,
  `spawn()` in the child raises `ValueError` for a `SCHED` task, as in the main process, unless
  the child is a `Scheduler`'s worker: the main runtime tells the child as it starts it. The
  function and its arguments are pickled, so `spawn()` raises `TypeError` for what does not
  pickle, and what does not unpickle in the main process fails the task. The `Task` returned is
  an ordinary one, with the task's own id: `wait()`, `await`, `cancel()`, `kill()`, `done=`, and
  a `Group`, `Pool` or `Scope` take it as any; `process.detail()` of an `ISOLATED` one has no
  `pid` there. Its `kill()` is carried out by the main runtime, which alone declares it lost: a
  task the main runtime loses is lost there too. In a [`Scheduler`](#scheduler) worker, that
  scheduler spawns such a task. On a runtime with [a spawner of its own](#the-runtimes-spawner),
  that one spawns every `SCHED` task, so that only a `LOCAL` one runs in the child, and an
  `ISOLATED` one is a process task of the runtime, in a worker too
- such a task is a peer of the main process: it runs on once the child has ended, and the `Task`
  in the child ends as stopped when the child stops. One spawned in a `Scope` made in the
  child is stopped by that scope, and by the end or the death of the child. If the process task
  is in a `Scope` of the main process, the new task is in it too
- the result comes back pickled; an exception is raised with the child's traceback as a note
  (`__notes__`), so it survives a `done=` Chan in another process too; an outcome that does not
  survive a pickle round trip, here or in the child, arrives as a `RuntimeError` naming why
- a task's or the runtime's `cancel()` tells the child, which sets its task's stop and cancels
  the tasks it spawned; the parent process going away does the same. The cancel's deadline then
  kills a child that does not comply, but a parent that was killed cannot: a child that does not
  look at its stop, or waits on a `Chan` of its own without `stop=`, outlives it
- a child that exits without an outcome (killed, crashed, `os._exit()`) fails the task with
  `ProcessExitError`, whose `exitcode` is negative for the signal that ended it (rarely lost: see
  [Known Issues](#known-issues)); a task stopped that way raises `StoppedError` instead
- a cancel kills a child still running after its timeout; `t.kill()` kills one task's, now or
  once it has started
- a queue, event or value shared with the child comes from `rt.process_context`, or
  `process_context()` before any runtime exists: one from the `fork` context, e.g. a default
  `mp.Queue()` on Linux before Python 3.14, fails in the child
- a process forked by other means while a runtime runs, as `multiprocessing` and
  `ProcessPoolExecutor` do by default on Linux before Python 3.14, may not use the runtime:
  starting one, spawning on one, waiting on a `StopSignal` for the first time and answering a
  `ChanReply` raise `RuntimeError` there. One forked before any runtime runs may start its own

With `forkserver`, every child is forked from one server process that imported the modules once,
so the children share those pages. What each more process task costs is its child's private
memory (Linux), not its resident set, which counts the shared pages in every child:

- before its first child, the runtime sets the server's preload to the main module and every
  `appinfra` module the process has imported by then
- the server imports the main module only when Python hands it the module's file path: 3.13.8
  and later, and 3.14.1 and later, do for a script run by path (`python app.py`); earlier
  releases, 3.12 included, do not, and no version does for `python -m pkg`. Where it does not,
  each child imports the main module itself, running its module-level code, but what it imports
  from appinfra is already shared
- the preload list is process-wide: it replaces one the application set with
  `set_forkserver_preload()`. Where the main module is not preloaded, a module it imports from
  outside appinfra, a large dependency say, is still imported by each child on its own

`t.process` is the task's child (`TaskProcess`), and `None` for a task on the loop or a thread:

| Member | Meaning |
|--------|---------|
| `t.process.detail()` | `ProcessDetail(pid, exitcode, alive)`, read anew on each call; once the child is reaped, as it ended |

`detail()` reads the child at that moment: two calls can see it end in between, so keep one
snapshot for the fields read together. Before the child has started, its `pid` is `None`.

### Lazy

A value that cannot be pickled (a nested closure, a live resource) cannot cross into a child.
`Lazy` carries how to build it instead: the qualified name of a module-level factory, and a
picklable config. The child imports the factory and calls it, so the value is made there.

```python
from appinfra.runtime import Lazy, Runtime, Target


def build_tick(config: TickConfig):  # module level: the child imports it
    counter = {"n": 0}

    def tick() -> int:  # a nested closure: does not pickle
        counter["n"] += 1
        return counter["n"]

    return tick


def run(lazy: Lazy) -> int:
    tick = lazy.resolve()  # build_tick(config), called in the child
    return sum(tick() for _ in range(3))


if __name__ == "__main__":
    with Runtime(lg) as rt:
        lazy = Lazy("myapp.workers:build_tick", TickConfig(start=0))
        print(rt.spawn(run, lazy, target=Target.ISOLATED).wait(timeout=10.0))
```

- `factory` is `"module.path:attr"`; `resolve()` raises `ValueError` for one without both parts
- `config` is passed to the factory; left out, the factory is called with no argument, while an
  explicit `None` is passed as `None`
- needed for any value that does not pickle: both start methods a runtime takes, `forkserver` and
  `spawn`, pickle a child's arguments
- parent state made after the child started, an `mp.Value` say, cannot cross `forkserver`, and
  `Lazy` does not change that
- the FastAPI layer takes `Lazy` for every handler, router, middleware, exception handler,
  lifecycle callback and rate limiter: see
  [FastAPI subprocess mode](fastapi.md#nested-closures-in-subprocess-mode)

### The Task handle

| Member | Meaning |
|--------|---------|
| `t.id` | the id the runtime assigned, never reused |
| `t.name` | the name given to `spawn()`, or `None` |
| `t.wait(timeout=None)` | block until the task ends; return its result or raise its error |
| `await t` | the same in a coroutine, on any event loop |
| `t.join(timeout=None, stop=None)` | block until the task ends; `True` once it has, `False` if it is still running after *timeout*; never raises its outcome. With `stop=`, a `StopSignal` such as `this_task().stop`, the wait ends with `StoppedError` once it is set, and the task runs on. With a *timeout* of 0 it answers at once, on an event loop as well |
| `await t.ajoin(timeout=None)` | the same in a coroutine, on any event loop, without `stop=`: a loop task's own stop cancels it at the `await`; with a *timeout* of 0 it answers at once |
| `t.wait_accepted(timeout=None, stop=None)` | block until the task is placed where it runs; raises `TimeoutError` if it is not after *timeout*, and what the task ended with if it ended before. With a *timeout* of 0 it answers at once, on an event loop as well |
| `await t.accepted` | the same in a coroutine, on any event loop |
| `with t.ended() as end` | `end`, a `Promise` settled with the task's `TaskDone`, the one a `done=` channel gets, for a [select](#select) of the end with other waits; one the task has not ended by the block's end fails with `ChanClosedError` |
| `t.cancel(timeout=None)` | stop the task: sets its `stop`, cancels a loop task unless its function is `@uninterrupted`, and tells a process task's child; kills it if it still runs once `timeout` has run out (see [A cancel's timeout](#a-cancels-timeout)). The tasks of the scopes it owns are cancelled too, also once it has ended. Returns the task at once |
| `t.kill()` | the hard stop, for a function that did not comply with its stop: sets its `stop`, then SIGKILL for a process task (to its process group, so what it started in it too, unless `process.own_process_group` is `false`), an interruption for an async function (also one that is `@uninterrupted` or handling a cancel). A function on a thread is told. One still running the config's `kill_timeout` later, a second, is declared lost, a thread at once; one whose function was not called yet ends as stopped. The tasks of the scopes it owns are killed too. Returns the task |
| `t.lost` | `True` for a task still running after its hard stop, by `kill()` or a cancel past its timeout: it has ended for the runtime, with a `TaskLostError`, and its function is left running |
| `t.alive()` | `True` until the task has ended |
| `t.state` | where the task is, as this handle reads it: a `TaskState` (see below) |
| `t.detach()` | give up waiting: a failure is logged instead, unless it has a `done=` channel: its end goes there, and nowhere once that channel is closed |
| `t.kind` | what the task runs as: `TaskKind.LOOP`, `THREAD` or `PROCESS`; one a `Scheduler` places, what its function runs as in the worker: `LOOP` or `THREAD`, also with `target=Target.ISOLATED` |
| `t.process` | the child of a process task (see [Processes](#processes)), else `None` |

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

### A cancel's timeout

`cancel(timeout)` gives the task `timeout` seconds to end after its stop; one still running then
is killed, as `kill()` does. `None` is the config's `stop_timeout`, and `math.inf` kills never.
The cancel reaches the tasks of the scopes the task owns (see [Scope](#scope)), a level down per
owner, and each level gets what a `TimeoutPolicy` gives it:

- `Reduced(timeout, share=0.7)`, what plain seconds and `None` give, with the config's
  `stop_share` as their share: each level down gets `share` of the timeout above for its timeout
  and its `kill_timeout` together, so an owner keeps the rest for itself once what it owns has
  ended. A `Reduced` given to a cancel keeps its own share, 0.7 unless given
- `Flat(timeout)`: every level gets the same

A policy carries the kill grace too: `Reduced(10.0, kill_timeout=2.0)`; one given none, plain
seconds and `None` take the config's `kill_timeout`. Plain seconds and `None` take the config's
`stop_share` as their share too. A task killed at its deadline has its
policy's `kill_timeout` to end before it is lost. A level down has its time split between the two
as the cancel's own is, so under `Reduced` a task's timeout and `kill_timeout` together fit within
`share` of its owner's timeout, whatever the two numbers are. The owner keeps the rest,
`(1 - share)` of it, to end after the task is due to be lost; at `share` 1 it keeps none. The loss
is a timer, which can fire late: the allocation is what the policy guarantees, not the moment of
the loss.

```python
from appinfra.runtime import Flat

# With the config's kill_timeout of 1 s: the server 10 s and 1 s; its connections 7 s in all,
# 6.36 s and 0.64 s; theirs 4.45 s in all
server.cancel(10.0)
server.cancel(Flat(10.0))  # 10 s and 1 s each
```

A policy of one's own subclasses `TimeoutPolicy` as a frozen dataclass, defined at module level so
that it pickles to the processes a cancel reaches; a cancel given one that does not pickle raises
`TypeError`, before it reaches any task. Its `give(ctx)` returns the seconds one task has in all,
its timeout and its `kill_timeout` together, which the runtime splits in the proportion of the
policy's own. They count from `ctx.since`, also for a task that joins late: the time that has
passed is not to be subtracted. It is asked for each task the cancel reaches, an owner before what
it owns, on the thread that cancels: it must be quick. It may be asked more than once for the same
task, so its answer is to depend on `ctx` alone. One that raises, or answers no number of seconds,
stops no cancel: the task gets the cancel's own time, within its owner's timeout, and a warning is
logged. Fields beyond `timeout` are kept as a cancel crosses processes.

`ctx` is a `TimeoutContext`, the task as the cancel finds it:

| Field | Meaning |
|-------|---------|
| `policy` | the cancel's policy |
| `default` | the policy of a cancel given nothing, a `Reduced` of the config's `stop_timeout`, `stop_share` and `kill_timeout`: what the cancel's own overrides |
| `name`, `kind` | the task's name, and the `TaskKind` it runs as |
| `level` | how far beneath the task or scope cancelled: 0 for that itself. A task a scope's `on_cancel()` holds `below=` others is a level beneath them |
| `height` | the levels from the task down, its own included: 1 with nothing beneath it. What runs in another process is not counted, nor, for the owner of a scope with an `on_cancel()`, the levels that adds with `below=` |
| `owners` | the contexts of what waits for it to end, their time given: the task that owns its scope, or in its place those it is held `below=`; empty at level 0 |
| `began`, `elapsed` | when the cancel came, in `time.monotonic()` seconds, and the seconds since |
| `since` | from when the task's seconds count, on the same clock: when the cancel came, or was sent to the task's process, also for a task that joins the scope later |
| `requested` | the cancel's own time, its timeout and `kill_timeout` together, as asked for: the same in every process, however much of it has passed. Below level 0, `limit` tells what the owner has |
| `limit` | the seconds until the first of its `owners` is killed, counted from `since`; `math.inf` with none |
| `total`, `timeout`, `kill_timeout` | the seconds it has in all, and the two parts of them, once given: set on each of `owners`, `math.nan` on the task asked for |

```python
from dataclasses import dataclass

from appinfra.runtime import TimeoutContext, TimeoutPolicy


@dataclass(frozen=True)
class Halved(TimeoutPolicy):
    """Each level down has half the timeout of its owner."""

    def give(self, ctx: TimeoutContext) -> float:
        return ctx.limit / 2 if ctx.owners else ctx.requested


# The server 8 s, its connections 4 s in all, theirs 2 s
server.cancel(Halved(8.0, kill_timeout=0.0))
```

A scope is no level: the tasks of a scope a task owns are one level down from it. A task given
two deadlines keeps the earlier. `cancel()` returns at once; `t.cancel(t1).join(t2)` waits. The
runtime keeps each deadline, about 100 bytes, until it has passed, even once the task has ended: a
long timeout over many short-lived tasks holds that much per cancel for as long.

A cancel keeps its policy across processes: a process task's child, a `Scheduler` worker's job,
and a task a child asked the main process for each get the task's context, its policy unchanged
and its `timeout` the seconds its deadline had left as the cancel was sent. In a process task's
child, its call is the process task and has that context, whatever it runs as; every other task
there is a level down, in a scope the call owns or not, as none outlives the process task. A
policy that answers `requested` there gives a task more than its process has left.

Only the timeout runs down on the way, not the `kill_timeout`, so the two are no longer in the
policy's own proportion. A task given the same total as its owner has the owner's own two parts, as
under `Flat`; any other total is split in the policy's proportion, and its timeout can then be
longer than the owner's: `limit` tells how long that is.

Only a task's first cancel crosses: a later one with an earlier deadline bounds it through the kill
at that deadline, and the tasks of the other process end with it.

How a wait ends:

| The task | `wait()` / `await` |
|----------|--------------------|
| returned | returns the result |
| raised | raises that exception |
| was stopped before it returned | raises `StoppedError` |
| is lost (`t.lost`) | raises `TaskLostError` |
| is still running after `timeout` | raises `TimeoutError` (`asyncio.wait_for` bounds an `await`) |

`t.state` says where the task is without waiting: `TaskState.PENDING` until it is placed (see
below), `RUNNING`, `STOPPING` once its stop is set and until it has ended (told to stop, or
ending: a task's stop is set as its function ends), then how it ended: `SUCCEEDED`, `FAILED`,
`STOPPED` or `LOST`. `STOPPED` is a task its own stop ended; any other error is `FAILED`, the
`StoppedError` a `Scheduler` fails a task no worker has with as it ends included. A function that
sees its stop and returns has succeeded. A kill reads as a cancel does, `STOPPING`, until the task
ends or is lost. Each process reads its own handle: a stop set through another process's handle
of the task, such as the main process cancelling a task a process task's child asked for, shows
on this one only as the task's end, its `TaskDone` then `cancelled`. A handle that is not told the
outcome, a `Scheduler` worker's own task in a scope of the main process (see [Scope](#scope)), reads
`ENDED`, or `STOPPED`.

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

Nothing interrupts a function on a thread: the runtime raises nothing in it, so `with` and
`try`/`finally` are all its cleanup needs. It is expected to look at its stop more often than
that stop is given time, to give it to its channel waits, `recv(stop=this_task().stop)`, and to
keep every other blocking call shorter than that. One that does not is
left running and declared lost: for the runtime it has ended, with a `TaskLostError`, which
`wait()` raises and its `TaskDone` carries; `t.lost` is `True`, and a `task lost` warning is
logged. The runtime is done with it then. If its function returns after all, a `done` channel
gets a second `TaskDone` for it, with what it returned or raised; nothing else hears of that. A
function that must be killable for certain is spawned with `target=Target.ISOLATED`.

A task of another kind is lost the same way if it is still running its `kill_timeout` after its
hard stop: its cancel's (see [A cancel's timeout](#a-cancels-timeout)), else the config's, 1
second unless set:
an async function that swallows every interruption, or a process task whose child is still
starting, which is killed once it has.

A task killed before its function is called is never lost: it ends as stopped at once, and its
function is never called. That covers a thread task whose thread has not run yet, an async
function behind a held loop, a process task whose child is not being started yet, and a
[`Scheduler`](#scheduler) job no worker has. A job sent to a scheduler in another process is that
process's to drop.

A function that sees its stop and returns ends with its result. A `StopIteration` from a task
becomes a `RuntimeError` caused by it, as in a coroutine.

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

### Inside a task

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
| `lg` | the task's logger: the runtime's own, shared by every task, or one derived with `derive_lg`; a `Scheduler`'s task logs below its worker, `<runtime lg>/worker-<id>` (see [Scheduler](#scheduler)) |
| `stop` | the task's `StopSignal` |
| `call(fn, *args, uninterrupted=False)` | awaited in an async task: calls *fn* as part of this task, a plain function on a thread, an async one in the task itself (see [Calling either kind](#calling-either-kind)) |
| `spawn()` | spawns a task on the runtime this one runs on, as `Runtime.spawn()`: the new task is a peer, which this task's end or stop does not stop. One spawned in a `Scope` this task owns, `scope=Scope(this_task())`, is cancelled with this task, also once it has ended, and waited for as the scope's `with` block is left. With no `scope=`, the new task of a task in a `Scope` is in that [scope](#scope) too. In a process task's child it spawns a `LOCAL` task on a runtime of the child's own, made on the first spawn: thread and async tasks, which stop with the process task and are waited for as its call ends. A `SCHED` or `ISOLATED` task is spawned from the main process by what spawned the process task (the runtime, or a `Scheduler` for its worker), and runs on once the child has ended unless spawned in a `Scope` made there (see [Processes](#processes)). On a runtime with [a spawner of its own](#the-runtimes-spawner), that one places a `SCHED` task, and the runtime spawns an `ISOLATED` one, whichever process asks for it |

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
`asyncio.create_task()` and `asyncio.to_thread()` do: it sees the spawner's values, and what it
sets stays its own. A process task's child starts with a fresh context (see Processes).

A thread or a process that a task starts itself, with `threading.Thread`, `run_in_executor()` or
`multiprocessing`, is not part of the task: `this_task()` raises `RuntimeError` there, and no
cancel reaches it. A spawn there through the task's own `TaskContext`, handed to it, is not in the
task's `Scope` if the task is a `SCHED` or an `ISOLATED` one: a cancel of that scope misses the new
task. A `LOCAL` task in the thread's place is part of both, or the thread posts to a `Chan` what
the task is to spawn.

### StopSignal

A task sees its stop on `this_task().stop`, a `StopSignal`:

| Member | Meaning |
|--------|---------|
| `is_set()` | `True` once set |
| `wait(timeout=None)` | block until set; `False` on timeout. On an event loop's thread it takes only a *timeout* of 0, and raises `RuntimeError` otherwise |
| `await stopped(timeout=None)` | the same in a coroutine, on any event loop; with a *timeout* of 0 it answers at once |
| `set()` | set it, for good; for a signal made by hand |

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
  stop, given to it as `stop=`
- it stays in its process: pickling one raises `TypeError`. A [`Promise`](#promise) or a `Chan`
  tells another process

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

### Calling either kind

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
  later if *fn* has not returned (see [The Task handle](#the-task-handle)). The runtime's shutdown
  does not wait for it: *fn* is left to run on its thread
- the threads are appinfra's, shared by every runtime in the process: daemon threads kept for a
  while between calls, one for each plain call running at once, as a thread task has one, and not
  stopped by the runtime's end. A plain call costs a hand-over each way, about 15 µs on one desktop
  machine, against under 1 µs for an async one
- a task whose function is marked [`@sync_lane`](#policy) holds one of those threads while it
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

### Promise

A value settled one time and waited for by any number of callers, in any process of the runtime.
The first `settle()` or `fail()` is final; a later one is ignored.

| Member | Meaning |
|--------|---------|
| `settle(value)` | settle with *value*, unless it is settled already. Never waits |
| `fail(error)` | settle with *error*, which every wait raises, unless it is settled already. Never waits |
| `is_settled()` | `True` once settled |
| `wait(timeout=None, *, stop=None)` | block until settled; return the value or raise the error. `TimeoutError` if it is not settled in time; with a *timeout* of 0 it answers at once |
| `await promise` | the same in a coroutine, on any event loop; bounded with `asyncio.wait_for()` |

A `Promise` is built on a `Chan` and behaves as one where the two meet:

- `wait()` takes `stop=`, a [`StopSignal`](#stopsignal): it ends with `StoppedError` once that is
  set
- [`select()`](#select) waits on it among other cases, as `ChanRecv(promise)`, in the process it
  was made in
- it crosses into a process task as a `Chan` does, in the task's arguments or inside a value sent
  on a `Chan`. A copy there settles it and waits for it; the value is kept in the process the
  promise was made in, and each copy fetches it once
- a copy that settles it with a value that cannot cross, one that does not pickle there or does
  not unpickle where the promise was made, settles it with a `RuntimeError` naming why. A value
  settled in the promise's own process is kept as it is: if it cannot cross, each wait in
  another process raises the error pickling or unpickling it raised (`pickle.PicklingError` if
  it does not pickle there), and the waits in its own process still get it
- once the process it was made in has ended, `wait()` and `is_settled()` in a copy that has not
  read the outcome yet raise `ChanClosedError`, and a settle is dropped; a copy that has read it
  keeps it
- in another process than its own, `is_settled()` and `wait(0)` are refused on an event loop's
  thread, as a `Chan`'s calls are: `await promise` is for there

Settled by a task that waits for another, it holds one outcome for every reader: whichever
settles it first, the task's end or the code that gives up at a deadline. A task that ends just
after `join()` times out can still settle it first:

```python
ended = Promise[int]()


def settle() -> None:
    try:
        ended.settle(task.wait())
    except BaseException as e:  # the task's outcome, whatever it raised
        ended.fail(e)


rt.spawn(settle).detach()
task.cancel()
if not task.join(5.0):
    ended.fail(TimeoutError("gave up"))  # ignored if the task's end settled it first
```

### Spawn options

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
sends one end. A [lost](#the-task-handle) task's carries a `TaskLostError`, and one more follows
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
there is room, and an end on a closed channel is dropped. `join()` waits for the ends still
on their way, once its tasks have ended, as one stage of its [close](#stopping); one still waiting
then is dropped, with a warning, unless the event loop is still running past its own stage (also
logged), when that end may still arrive. A Chan in the runtime's own process gets the end as is, its
result the object the task returned. A Chan homed in another process, through a child's proxy of it,
gets the end as it was when the task ended; an end that does not survive a pickle round trip arrives
with a `RuntimeError` naming why, in place of its result and error. A child's own runtime can
report its tasks' ends this way on a Chan of the parent.

In a process task's child or a worker, the main process sends the end of a task spawned with a
`done` Chan homed in another process, so the end is told even if the spawning process dies: a task
spawned with the `SCHED` or `ISOLATED` target, and a `LOCAL` one spawned by a task in a `Scope` of
the main process or by a `Scheduler`'s task. One of these that ran in the spawning process and died
with it ends stopped. Any other `LOCAL` task sends its own end, which is lost with its process. Nor
is the end told of a `LOCAL` task that the main process refuses to hold because its runtime is
ending.

### Stopping

A runtime is stopped as a task or a scope is, on the same `Shutdown` protocol:

- `rt.cancel(timeout=None)` takes no more tasks, and cancels every task as `Task.cancel(timeout)`
  does ([A cancel's timeout](#a-cancels-timeout)), but the runtime's
  [spawner](#the-runtimes-spawner) and its workers, which `join()` ends. The runtime is no level of
  its own: a task spawned on it gets `timeout` itself, the tasks of its scopes a level down. A
  cancel of a started runtime is final: a spawn on it then raises `NotRunningError`, and one in a
  `Scope` that a task owns raises `StoppedError` once the cancel has reached that task. It returns
  at once. Before `start()`, `cancel()`, `kill()` and `join()` do nothing, and `join()` returns
  `True`.
- `rt.kill()` takes no more tasks, and kills every task as `Task.kill()` does; it returns at once.
- `rt.join(timeout=None)` waits up to `timeout` for the runtime's end, `False` if it has not come:
  for a cancel, a kill or the runtime's failure, then for every task to end or be lost, and then
  closes the runtime. A later call returns at once, unless an interrupt cut the first one short:
  it then waits for the tasks still running, one with a deadline lost a little past its
  `kill_timeout`, one without (`cancel(math.inf)`) until it ends of itself.

A task still running at its deadline is killed, with a warning; a process task is sent SIGKILL. One
its hard stop did not end is [lost](#the-task-handle), with a warning: a thread at once, any other
`kill_timeout` later. Nothing is raised for it.

Once every task has ended, the runtime closes in five stages, in this order: its
[spawner](#the-runtimes-spawner) with its workers, the tasks' [ends](#spawn-options) still on
their way, its event loop, its I/O thread and its log thread. Each has 200 ms and what the stages
before it left unused, one second in all, past `join()`'s timeout if need be: a cancel with
`timeout` ends within `timeout`, plus `kill_timeout` if a task overran, plus one second.

In the first stage, a worker still starting is killed at once; one that has not ended after three
quarters of the stage is killed too, with a warning, whatever the `stop_timeout`. That cuts short
what a job registered to run as its process exits, and the log records still on their way to a slow
handler may be lost if the program ends then. Cleanup that has to finish belongs in the task, which
has the cancel's whole timeout for it.

A thread still running at the end of its stage is not waited for, and is logged: as an error for the
I/O thread, or as a warning for the loop and the log thread, which a lost coroutine or a slow log
handler may keep running. Leaving a `with Runtime(lg) as rt:` block calls `cancel().join()`, and so
does interpreter exit for a runtime left running.

`join()` blocks its caller, so it raises `RuntimeError` in a coroutine, on any event loop. There,
`await rt.ajoin(timeout)` does the same while the loop runs on, and `async with Runtime(lg) as rt:`
is the block to use. A task on the runtime's own loop cannot await `ajoin()`: that is the loop the
runtime's end stops.

```python
rt.cancel(10.0).join()  # each task ended: by itself, by its hard stop, or lost
```

### Ctrl-C and SIGTERM

A terminal's Ctrl-C reaches the main process alone: each child process leads a process group of
its own (see [Processes](#processes)). It raises `KeyboardInterrupt` there, and leaving the
`with Runtime(lg) as rt:` block stops every task in order, as `cancel()` does, each child told
over its link. A service of `appinfra.service` is stopped once the services depending on it have
ended, wherever each runs.

A second Ctrl-C while that stop runs kills what still runs, as `kill()` does, logs the tasks it
kills, and the `KeyboardInterrupt` goes on: the block is left within the largest `kill_timeout`
among them, plus about a second to close the runtime. Under `asyncio.run()`, whose first Ctrl-C
cancels the main task, `async with Runtime(lg) as rt:` does the same on the second: a cancel or
an interrupt while it awaits the stop. A plain `rt.join()` an interrupt cuts short only closes
the runtime, as [Stopping](#stopping) says.

The runtime installs no signal handler: it acts on a `KeyboardInterrupt`, which Python raises
for SIGINT unless a handler of the program's own does otherwise. The App framework's handler
raises it for SIGINT and SIGTERM alike: under it, a SIGTERM stops in order as a Ctrl-C does. A
second signal kills under the App's own runtime
([`AppBuilder.runtime()`](app-builder.md#runtime-block)); with a runtime the program makes
itself, the App ignores any signal after the first. A plain script's SIGTERM ends it on the
spot unless the script maps it:

```python
def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, _interrupt)
```

A signal at an unlucky moment can skip the stop or hang the program, two within milliseconds above
all: [Ctrl-C and SIGTERM](interrupt.md) lists these cases, and how to stay clear of them.

A SIGTERM must reach the main process alone, as `kill <pid>` and a container's stop send it.
A child that gets it ends at once, without `finalize()`. Under systemd, whose default
`KillMode=control-group` signals every process of the unit, a service unit sets
`KillMode=mixed`: SIGTERM to the main process, SIGKILL to what is left after `TimeoutStopSec`.

`process.own_process_group: false` (see [Configuration](#configuration)) keeps the children in
the caller's process group, for a program that handles the terminal's signals in them. It is
also the setting for debugging a child: in a group of its own, a child that reads the terminal
(`pdb`, `breakpoint()`, `input()`) is stopped by SIGTTIN.

### Configuration

Every setting has a default; `Runtime(lg)` takes them all. `Config` overrides them in code, and
`Factory` builds by name what a runtime section, an app config's `runtime`, describes: a runtime
that starts with a [`Scheduler`](#scheduler) of its own for its
[spawner](#the-runtimes-spawner), and the Schedulers and Pools made on one:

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
| `process.own_process_group` | `true` | each process task's child leads a process group of its own, out of the terminal's: its Ctrl-C reaches the main process alone (see [Ctrl-C and SIGTERM](#ctrl-c-and-sigterm)). `false` keeps the children in the caller's group, for a program that handles the terminal's signals in them |
| `stop_timeout` | `5s` | how long a task has after a `cancel()` given no timeout, before it is killed (see [A cancel's timeout](#a-cancels-timeout)): a task's, a scope's or the runtime's. The runtime's spawner and its workers, which end last, have a fixed time instead (see [Stopping](#stopping)) |
| `stop_share` | `0.7` | what each level down gets of its owner's timeout, for its own timeout and `kill_timeout` together, when a cancel is given seconds or nothing: the share of its `Reduced`, in (0, 1] |
| `kill_timeout` | `1s` | how long a task has to end after its hard stop, before it is [lost](#the-task-handle); `0` loses it at once. A thread is lost at once whatever it is. It comes on top of a stop's timeout |
| `default_target` | `sched` from `Factory`, `local` in `Config` | where a task spawned with no target runs, in every process of the runtime: `local`, `sched` or `isolated`, a [`Target`](#spawning)'s value. `sched` needs [a spawner of its own](#the-runtimes-spawner), which a runtime from `Factory` has |
| `scheduler.kind` | `loop` | what the runtime's scheduler's own task runs as: `loop`, `thread` or `process` (see [Scheduler](#scheduler)) |
| `scheduler.<field>` | the policy's | a field of the scheduler's [policy](#policy): `max_workers`, `min_workers`, `max_threads`, `max_coroutines`, `idle_timeout`, `ready_timeout`, and a subclass's own, which may not be named `kind`; one annotated `float`, `float \| None` or `Optional[float]` in seconds or a duration |
| `pool.limit` | none | the slots of `Factory.pool()`'s Pool; an entry without it has no pool |
| `pool.capacity` | `null` | the most tasks that may wait for one of its slots: `0` for none, `null` for no bound |
| `inbox.max_unread` | `16777216` | bytes of one request's answer that the caller of `Factory.inbox()`'s Inbox may leave unread before the next value finds no room; `null` for no limit |
| `inbox.max_pending` | `100` | requests each client may have unanswered at once |
| `inbox.response_timeout` | `60s` | how long a caller waits for an answer, and between two values of a stream, unless it gives its own time; seconds or a duration |

- a key left out keeps its default; an unknown key raises `ValueError`, so a misspelt one is not
  silently ignored; a runtime name the section does not have raises `KeyError` naming the ones it
  has, but for `default`, which has the defaults when the section leaves it out
- `Factory.runtime(name, policy)` gives a runtime not started, which makes a `Scheduler` named
  `sched` its spawner as it starts. `Factory.scheduler(rt, name, policy)` makes another on a
  running runtime, named `sched-<name>`, `Factory.pool(spawner, name)` a `Pool` in front of
  any spawner, and `Factory.inbox(name, key)` an [`Inbox`](#inbox). Each scheduler has its own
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

## Threads

A runtime runs on these threads, in each process that uses it. What may wait depends on the
thread. Where a wait is not allowed, the runtime's own calls raise `RuntimeError` at once: they
never wait there. A call with nothing left to wait for may answer there instead, as the `wait()` or
`join()` of a task that has ended does, or the `wait()` of a stop that is set.

| Thread | What runs on it | A call that blocks there |
|--------|-----------------|--------------------------|
| the caller's threads, and one per sync task (`appinfra-rt-<id>`, `appinfra-rt-<id>-<name>` for one with a name) | the caller's code | allowed: `send()`, `recv()`, `select()`, `wait()` and `join()` wait here |
| a process task's starting thread, in the parent (named as a task's) | the start of its child: the pickle methods of its function and arguments | a call that blocks delays the start |
| the event loop's thread (`appinfra-rt-loop`) | every async task of the runtime | the runtime's blocking calls raise; each has a form to await, but for the runtime's `join()`, whose `ajoin()` is refused on the runtime's own loop. A call that blocks by other means holds every async task |
| the I/O thread (`appinfra-rt-io`) | the runtime's own code; the caller's log handlers and pickle methods | the runtime's blocking calls raise |
| the log thread (`appinfra-rt-log`) | the logger's handlers, for the records of child processes | the runtime's blocking calls raise: a handler waiting on a child could wait for the child's own log call. A slow handler delays those records, the end of every process task whose records wait behind them, and, once a child's log socket is full, that child's log calls. A thread of this process that logs meanwhile waits for the handler's lock, the I/O thread included |

The runtime has no callbacks: nothing that happens is delivered to a function of the caller's. A
task's end is waited for (`wait()`, `join()`, `await`), or received on a `done=` channel, in a
task; a stop is seen on `this_task().stop`; a value is received from a `Chan`. Besides its tasks,
the runtime runs what the caller defined or configured for it: the methods of a `Scheduler`'s
[policy](#policy), the pickle methods of a value that crosses between processes, and the logger's
handlers, on whichever thread logs.

### What runs

In its process a runtime runs a few threads whatever the number of its tasks: the I/O thread,
the event loop's thread from the first async task on, and the log thread from the first process
task on. Each task adds this, and no more, for as long as it runs:

| Task | Threads | Coroutines on the event loop |
|------|---------|------------------------------|
| an async task | none | its own: its function's, and those of what it awaits |
| an async task marked [`@sync_lane`](#policy) | one, held while it runs; its plain calls run there | as an async task |
| a sync task | one, its own | none |
| an async task, in a [call](#calling-either-kind) of an async function | none | its own, and the called function's |
| the same, the call `uninterrupted` or of an `@uninterrupted` function | none | its own, one that waits for the call, and the called function's, which runs as an asyncio task of its own |
| an async task, in a call of a plain function | one, the call's | its own, and one that waits for the call |
| a task with `Target.ISOLATED`, or on a `Scheduler`'s process workers | none: it runs in its child | none |

So 100 sync tasks run on 100 threads besides those few, and 100 async tasks on none besides
them. A `Scheduler` whose own task runs as a thread has that thread, whatever the number of its
tasks.

### The I/O thread

One per runtime: started with each runtime in the main process, and with each process task's
child. It delivers everything that crosses between processes:
- the values of a `Chan` or `Promise` handed to a process task, in both directions
- a process task's end and outcome, and a `Scheduler`'s tasks and their outcomes
- a stop or a kill on its way to a child, and what a child asks of the main runtime
- the timers the runtime itself sets: a kill's `kill_timeout`, the timeout of a wait made from
  another process

It is the runtime's own, but two kinds of the caller's code run on it:
- **log handlers**: what the runtime itself logs on this thread, e.g. that a detached process task
  failed, goes to the logger's handlers there. A handler must not block, on any thread: `logging`
  holds its lock meanwhile, and a record logged on this thread waits for it
- **pickling**: a value that crosses between processes is unpickled on the I/O thread of the
  process that receives it, and a value another process receives from a `Chan` made here is
  pickled on this one. What a type defines for pickle runs there: `__reduce__`, `__getstate__`,
  `__setstate__`, and the import of its module if it was not imported yet. A `Scheduler` task
  spawned in one of its workers is unpickled there in the main process, and its function and
  arguments pickled again, for the worker it goes to. A process task's own function and
  arguments are the exception: pickled on its starting thread, unpickled as its child starts,
  and its outcome pickled on the child's task thread, unpickled on the parent's I/O thread

A pickle method only builds and restores state. If it does more:
- **it waits on the runtime** (`recv()`, the `wait()` or `join()` of a task still running,
  the runtime's `join()`): the call raises `RuntimeError`, and the value is lost with it.
  The send or receive that carried it fails with that error, or it is logged where nothing waits
  for it
- **it blocks by other means** (a sleep, a lock, a request over the network, a long computation):
  nothing detects it, and for as long as it lasts the process delivers nothing between
  processes. A process task that has ended is not seen to end, a `recv()` from another process
  does not return, a stop or a kill does not reach a child, and a `kill_timeout` does not run out.
  If what it blocks on is itself delivered by the I/O thread, it never ends

### Work that holds the GIL

The I/O thread is a Python thread, and Python has no thread priorities: while other threads of its
process keep the GIL from it, the process delivers nothing between processes. A task whose cancel
is held up past its timeout is killed, or lost, though it would have stopped in time. Another
process can be held up too: one handed a `Chan` homed in the busy process (see
[Channels across processes](#channels-across-processes)).

Threads that wait, on I/O, a lock or a sleep, do not hold it, however many they are. What does:
- **one long call into C** that does not release it, e.g. `pickle.dumps()` of a large value, a slow
  regular expression, or a garbage collection of a large heap. Nothing cuts it short: run such
  work in a process of its own
- **many threads that compute**: the I/O thread waits its turn among them
- **one thread that computes, and releases the GIL briefly every few milliseconds**, e.g. to
  decompress or hash the next few KB: the I/O thread may wait for seconds, a CPython issue
  ([python/cpython#161868](https://github.com/python/cpython/issues/161868))

For the last two, a shorter switch interval helps. The runtime leaves it at Python's default, 5 ms:

```python
import sys

sys.setswitchinterval(0.0005)  # seconds
```

It applies to one process. At the top level of the main script it is set in every child too, a
`Scheduler`'s workers included, as each imports that script; under `if __name__ == "__main__":`
it is set in the main process only. The same goes for the `pkg/__main__.py` of `python -m pkg`,
which no child imports: set it in `pkg/__init__.py` instead, which a child imports with any function
of the package. It costs some throughput where many threads compute, 7% with 100 of them in one
measurement, and does not help against a thread that releases the GIL more often than the interval.

### When a thread of the runtime's dies

The I/O thread and the log thread run the caller's code guarded: a pickle method or a log handler
that raises an `Exception` is logged, and the thread goes on, as a log call does in one process.
One that raises a `BaseException` past it, such as `SystemExit`, or a fault in the runtime's own
code, ends the thread. Nothing restarts it: the runtime fails, as a function does on an exception.

- every task is cancelled, as `cancel()` does unless a cancel or a kill came first, from a thread
  of its own (`appinfra-rt-fail`), and the failure is logged as an error. One still running past
  its time is lost, also if nothing calls `join()`. As after a `cancel()`, the runtime's
  [spawner](#the-runtimes-spawner) and its workers run until `join()` ends them
- `spawn()` raises `RuntimeFailedError`, a `NotRunningError`; its `__cause__` is the exception
  that ended the thread, and its message names the thread
- `join()` closes the runtime, then raises it, on every call; leaving `with Runtime(...)`, or
  a `start()` that fails as it makes the spawner, raises it in place of the exception leaving,
  most likely the failure's consequence. A `BaseException` that is not an `Exception`
  (`KeyboardInterrupt`, `SystemExit`, `CancelledError`) goes on instead

The owner decides what follows, a new runtime or the end of the program:

```python
while True:
    try:
        with Runtime(lg) as rt:
            serve(rt)
        break
    except RuntimeFailedError as e:
        lg.error("runtime failed", extra={"exception": e})
```

The owner learns of it at its next call into the runtime: a wait on a task ends as the task
stops, but one on something no task ends, such as a `recv()` with no timeout from a channel no
task closes, ends only as that happens. In a process task's child, the I/O thread's end ends the
child's link: the task is told to stop, and fails in the parent with `ProcessExitError`.

### Deadlocks

A wait in a task is the task's own: the runtime ends it at its `timeout`, at the `stop=` given,
or when what it waits for happens. Two tasks can still wait for each other, as in any concurrent
program. One case comes with a `Pool`, which makes tasks wait: tasks that spawn into the pool they
run in, and wait for what they spawned, need a limit above the number that can wait at once, or a
pool of their own for the tasks they spawn. What they spawned stays pending for good otherwise.
What a task spawns through `this_task()` takes no slot, whatever its `scope=`: only a spawn on the
pool does. The same holds for every wait a task of a full pool makes on that pool:

- `task.wait_accepted()` and `await task.accepted`, which wait for a slot, and a `Group` on the pool
- a task of one pool waiting for a task it spawned in another, whose tasks wait for tasks in the
  first
- `Pool(After(rt, promise), n)`: its tasks hold their slots while they wait for `promise`, so what
  settles it is not a task of that pool. In `After(Pool(rt, n), promise)` they hold none

A pool with `capacity=0` has no task wait for a slot: a spawn into it from its own tasks raises
[`PoolFullError`](#pool) once it is full. A larger `capacity` only bounds how many wait; those can
still wait for good.

A `Scheduler` makes no task wait for another to end: one past [its limits](#policy) fails instead.

**Never spawn, cancel, kill or join in a finalizer**, be it on a task, a scope, a pool or the
runtime. A finalizer is a `__del__`, a `weakref.finalize()` callback, or the cleanup of a generator
dropped part-way. Python may run it in the middle of a spawn, where the call waits for good, and
every later spawn with it. Two things follow:

- a generator with a `with Scope(...)` block, which cancels and joins as it ends, is closed by
  whoever iterates it: `with contextlib.closing(rows()) as it:`
- a finalizer with a task to stop leaves that to a task: it puts it on a `queue.SimpleQueue`, whose
  `put()` is safe there

## Channels

`Chan[T](capacity)` is a one-way FIFO channel between tasks of either kind. A send waits while
`capacity` values are buffered; with capacity 0 a send waits for a receiver to take the value.
With capacity `None` the buffer has no bound and a send never waits: for senders that must not,
such as a callback or sync code on the event loop; on a channel of another process such a sender
calls `post()` ([below](#channels-across-processes)). Nothing then slows a fast sender down; its
values pile up until received. `len(ch)` tells the receiver how many wait, so it can decide what
a depth means: log it, alert, or slow its senders.

| Thread code | Coroutine | Meaning |
|-------------|-----------|---------|
| `ch.send(v, timeout=None, *, stop=None)` | `await ch.asend(v, timeout=None, *, stop=None)` | send, waiting for room |
| `ch.post(v)` | `ch.post(v)` | send on an unbounded channel, waiting for nothing |
| `ch.flush()` | `ch.flush()` | on a channel of another process: wait until what was posted is written |
| `ch.recv(timeout=None, *, stop=None)` | `await ch.arecv(timeout=None, *, stop=None)` | receive, waiting for a value |
| `for v in ch:` | `async for v in ch:` | receive until closed and drained |
| `ch.close()` | | end the channel |
| `len(ch)` | | values waiting to be received |

- `timeout=0` means do not wait (`TimeoutError` when the call would have to wait)
- after `close()`, a receive still gets the buffered values, then raises `ChanClosedError`; a
  send raises `ChanClosedError`. A value handed to a receiver that is cancelled before it resumes
  comes back to the channel, closed or not, and a later receive takes it. A receive does not wait
  for it: once every receiver of a closed channel has stopped, such a value is lost
- `send()`, `recv()`, `asend()`, `arecv()`, `call()`, `acall()`, `select()` and `aselect()` take
  `stop=`, a [`StopSignal`](#stopsignal): the wait ends with `StoppedError` once it is set.
  Without it a wait goes on past a stop of the waiting task. One that need not wait completes
  either way, so a stopped task still drains what is there
- on an event loop's thread, `send()` and `recv()` take only `timeout=0`: coroutines await
  `asend()` and `arecv()`. A `send()` on an unbounded channel is allowed there with any timeout,
  as it never waits
- `post(v)` is for an unbounded channel only, and raises `TypeError` on one with a capacity. On
  a channel of this process it is `send(v)`. It matters for a channel of another process, below:
  there `send()` waits for the home's answer, and `post()` does not

### Select

`select(*cases, timeout=None, stop=None)` waits until one of several channel operations can
complete, completes exactly that one, and returns its position and the value received (`None` for
a send). Among cases ready at once, one is chosen at random. `aselect()` is the same in a
coroutine.

```python
from appinfra.runtime import Chan, ChanClosedError, ChanRecv, aselect


async def merge(a: Chan[str], b: Chan[str]) -> list[str]:
    cases, seen = [ChanRecv(a), ChanRecv(b)], []
    while cases:
        try:
            i, v = await aselect(*cases, timeout=5.0)
        except ChanClosedError as e:
            del cases[e.index]  # that input is done
            continue
        seen.append(v)
    return seen
```

With `timeout=0`, a select that cannot complete at once raises `TimeoutError`:

```python
try:
    select(ChanSend(out, v), timeout=0)
except TimeoutError:
    dropped += 1
```

A closed channel's case raises `ChanClosedError`, its `index` naming the case.

`ChanRecv` takes a [`Promise`](#promise) too. Its case completes once the promise is settled or
failed, and gives the promise itself, whose `wait(0)` returns the value or raises the error. The
select never raises a promise's error, so its own `TimeoutError`, `StoppedError` and
`ChanClosedError` keep their meaning. A promise stays ready once settled, for every select on it.
It is not a `ChanSend` case: `TypeError`.

```python
def serve(requests: Chan[str], ended: Promise[int]) -> int:
    while True:
        i, got = select(ChanRecv(requests), ChanRecv(ended))
        if i == 1:
            return got.wait(0)  # what `ended` was settled with, or its error
        handle(got)
```

A case on a [channel handed to a process task](#channels-across-processes) works in the channel's
home only. In another process, making the case raises `TypeError`: a select completes exactly one
case, and a proxy's operations are decided in its home. What a select there would do takes
another shape:

- waiting for data or a stop: `recv(stop=this_task().stop)` ends with `StoppedError` once the
  task is stopped
- waiting on several inputs: one channel carrying tagged values, `(source, value)`, instead of a
  channel per input
- receiving from a proxy among other cases: a thread task that receives from the proxy and sends
  each value on to a local `Chan`, which the select then waits on

A send on a proxy has no such shape: a select cannot choose it against other cases, so it is made
on its own.

The forwarding task takes each value off the proxy before the select chooses: that receive is not
one of the select's cases, and no other receiver of the proxy gets the value, whichever case the
select completes. A stop of the task while it passes a value on ends a `send()` given `stop=` with
`StoppedError`, the value still in its hands: the task handles that value, which nothing else
will receive.

### Latest

`Latest(value)` holds one value, the newest, for any number of readers: a state, such as a load
or a phase, where a `Chan` carries events that must each arrive. A reader that waits is woken at
every `set()`, and may miss a value that another follows.

```python
from appinfra.runtime import Latest

load = Latest(0)
load.set(3)
load.wait(lambda n: n < 5, timeout=10.0)  # 3
```

| Member | Meaning |
|--------|---------|
| `get()` | the value now |
| `set(value)` | replace the value and wake every reader; ignored once closed |
| `wait(until, timeout=None, *, stop=None)` | block until `until(value)` is true; return that value |
| `await latest.awaited(until, timeout=None, *, stop=None)` | the same in a coroutine, on any event loop |
| `follow(chan)` | have each value received from *chan* set it, and the end of *chan* close it; returns a function that ends the following |
| `close()`, `is_closed()` | keep the value for good; whether it is |

- a wait given `stop=` ends with `StoppedError` once that signal is set, and any wait with
  `ChanClosedError` once it is closed on a value `until` is not true of
- it stays in its process. `follow()` is how one process reads another's state: the one sends on
  a `Chan`, the other has a `Latest` follow it. The end of the process the `Chan` was made in
  closes the `Latest`; so does a value that cannot cross, and the waits raise its error

## Channels across processes

Any `Chan` can be handed to a process task. It lives in the process that made it, its home.
Handed to a process task, in its arguments or inside a value sent to another process, it arrives
in the child as a proxy of the same channel, used there as here: `send`, `recv`, iteration,
`close`, and the coroutine forms.

```python
from appinfra.runtime import Chan, Runtime, Target


def squares(out: Chan[int], n: int) -> None:  # module level: the child imports it
    for i in range(n):
        out.send(i * i, timeout=10.0)
    out.close()


if __name__ == "__main__":
    with Runtime(lg) as rt:
        out: Chan[int] = Chan(4)
        child = rt.spawn(squares, out, 3, target=Target.ISOLATED)
        assert list(out) == [0, 1, 4]
        child.wait(timeout=10.0)
```

Request and reply needs no ids: each request carries the Chan its reply comes back on.

```python
requests: Chan[tuple[int, Chan[int]]] = Chan(16)
rt.spawn(
    serve, requests, target=Target.ISOLATED
)  # def serve(requests): for n, reply in requests: ...
reply: Chan[int] = Chan(1)
requests.send((21, reply), timeout=5.0)
result = reply.recv(timeout=5.0)
```

- the channel's semantics are the same in every process: capacity, including 0, many senders
  and receivers, close; the buffer and the waits are in the home, a proxy's calls go there
- a value is copied only as it crosses: a receiver in the home gets the value itself, as sent;
  one in another process gets a copy, pickled as the value crosses. A proxy's send pickles its
  value at once, so a value that cannot cross fails at that sender. A value sent in the home
  that cannot cross fails the receiver in another process that takes it, with
  `pickle.PicklingError`, and is lost; its sender is not told, and the home logs the error
- a value sent from another process that does not unpickle in the home raises at its sender, and
  is logged as an error in the home
- a proxy can be handed on to a third process: a `Chan` made in one child and used in another.
  Its calls go to its home over a link of the two children, which the main process sets up the
  first time one of them needs it and records; it carries none of their traffic. A value
  carrying such a Chan is handled where it arrives once the Chan's home has named it there, and
  what follows it on the same link waits meanwhile, a cancel or a new task for a `Scheduler`'s
  worker included: a home slow to answer holds all of it up (see
  [Work that holds the GIL](#work-that-holds-the-gil)). If the process that handed it on ends
  before its home learns of it, the value is lost where it arrives, as one that does not unpickle
  there, with `ChanClosedError`. A link ends with either of its processes, and is set up again for
  a process started anew. It costs a descriptor in each of the two; a child that never uses
  another child's Chan has none. If the main process cannot set the link up, out of
  descriptors, each value carrying such a Chan between the two is lost the same way, with that
  `OSError`; nothing is retried, and the next value that needs the link asks for it again. A
  `send()` or `asend()` of such a value to a Chan homed in another process raises the error at
  its sender, which may send it again; into a Chan of the sender's own process the value is lost
  at its receiver, as above
- a Chan's traffic goes through its home's process: one homed in the main process is served by
  that process's I/O thread for every child that uses it. For heavy traffic between children,
  home the Chan in one of them
- handing on works between the processes of one runtime, the main process and the children it
  started. A Chan of a process of another runtime, a second `Runtime` in the main process or
  one made in a child, raises `TypeError` where it is sent
- `Chan(n, process=False)` stays in its home: handed to a process task, the task fails with a
  `TypeError` naming `process=False`; inside a value sent to another process, it is a value
  that cannot cross, as above: a proxy's send raises that `TypeError` at the sender, and a value
  sent in the home fails the receiver with `pickle.PicklingError`. For a channel meant to stay
  local, so that its crossing raises
- a close on any side closes the channel for all of them; the home exiting fails the calls of
  every proxy with `ChanClosedError`; a proxy's process exiting drops its waiting calls, and the
  values it already sent stay. A process task's child that returns or raises writes what it
  posted before its link closes; one killed may lose what it did not `flush()`
- values a proxy sends or posts before its `close()` reach the home before the close, so a
  receiver gets each of them, then `ChanClosedError`. That holds for a `post()` too, which waits
  for nothing, and through a proxy handed on to a third process. It covers calls made on one
  thread, or ordered before the close; a send racing the close from another thread may come
  after it, and is refused
- order is kept per sending process: what one process sends a home arrives in the order sent,
  while what two processes send it may interleave. One order holds across processes: a task's
  end, as the main process sends it (a `TaskDone` on a `done` Chan), reaches a home after
  everything that task's process sent there
- on an event loop's thread a proxy refuses `send()`, `recv()` and `len()`, `timeout=0`
  included: coroutines `await asend()` and `arecv()`. Its `close()` only posts, and is taken there
- `post(v)` on a proxy of an unbounded channel sends without waiting, from any thread or event
  loop: sync code on a loop, a callback. The value is handed to the link and not answered.
  `timeout` bounds the wait for room; `post()` also skips the wait for the home's answer, and
  with it any report that the value did not arrive:

  | | waits for room | waits for the home's answer | sender told of a closed home or a value that does not unpickle |
  |---|---|---|---|
  | `send(v)` | yes | yes | yes |
  | `send(v, timeout=0)` | no | yes | yes |
  | `post(v)` | no: unbounded only | no | no: the value is dropped there |

  A value that does not unpickle in the home is logged there as an error; one sent after the
  home closed is dropped without a log. A value that does not pickle raises at the call, and
  once the link to the home has ended `post()` raises `ChanClosedError`; a post racing that end
  is dropped instead. For a sender that must know its value arrived, `send()` or `asend()`
- `flush()` on a proxy waits until what its process posted is written to the link, so that it
  arrives though the process then dies. It is not told of a value the home drops, and raises
  `ChanClosedError` if the link ends first. Any thread may call it but the runtime's I/O thread: on
  an event loop's thread it blocks the loop, some 50 µs, or as long as the link is backed up. In
  the home it does nothing
- limits of `post()`: as any send on an unbounded channel it has no back-pressure, so values a
  receiver does not keep up with pile up in the home's memory. A bounded channel of another
  process has no send that never waits: `send(v, timeout=0)` still waits for the home's answer,
  and is refused on an event loop's thread
- `select` works on a channel in its home; on a proxy, in another process, it raises
  `TypeError`: a select must complete exactly one case, and a proxy's are decided in its home

## Request and reply

`chan.call(make, timeout=None, *, stop=None)` sends a request and waits for its answer. It builds
a `ChanReply`, the request's return address, and sends `make(reply)`: the request, carrying it.
The task that handles the request answers through it, once.

```python
from dataclasses import dataclass

from appinfra.runtime import Chan, ChanReply


@dataclass
class Size:
    reply: ChanReply[int]


requests: Chan[Size] = Chan(None)

# the caller
size = requests.call(Size, timeout=5.0)  # await requests.acall(Size), in a coroutine

# the task that handles requests
request = requests.recv()
request.reply.answer(len(store))  # or request.reply.fail(KeyError("store"))
```

- `call()` returns the answer, or raises the error the request was failed with. Its timeout
  bounds the send and the wait together: `TimeoutError` at the timeout, and `StoppedError` once
  the signal given as `stop=` is set, as for any Chan wait. `await acall()` is the same in a
  coroutine
- `answer(value)` and `fail(error)` never wait, on any thread or event loop. An answer to a
  caller in another process is posted to it: the answerer does not wait for that process. A
  second answer through the same `ChanReply` raises `RuntimeError`; one through another copy of
  it, in another process, is dropped, as is one to a caller whose process has gone
- an answer that cannot cross back reaches the caller as a `RuntimeError` naming why: one that
  does not pickle in the answerer's process, or does not unpickle in the caller's, its class not
  importable there say. The same holds for a value and an error, and whether or not the
  answerer's process is still running
- a request and its reply cross into process tasks as Chans do, either way: a process task
  calls a server in its parent as the parent calls one in it

A caller that sends at one point and waits at another makes the `ChanReply()` itself: `wait()`
gives the answer, a later `wait()` the same one, and `await reply` waits in a coroutine.

A handler with many requests under way at once, or with answers of more than one value, takes them
from an [`Inbox`](#inbox).

## Inbox

An `Inbox` gives each request with a key, and the request is answered by that key: from any thread
or event loop, in any order, with one value or a stream of them. Its callers hold an `InboxClient`,
in the same process or in others.

```python
from contextlib import aclosing

from appinfra.runtime import Inbox, InboxClient, InboxConfig, Target


# where requests are made: here a task in a process of its own
async def ask(client: InboxClient) -> None:
    size = await client.asubmit("size", timeout=5.0)  # one answer
    async with aclosing(client.astream("items")) as items:  # one of many values
        async for item in items:
            if item is not None:
                print(item, "of", size)


# where they are handled
inbox = Inbox(InboxConfig())
rt.spawn(ask, inbox.client(), target=Target.ISOLATED)

for key, request in inbox:  # until inbox.close()
    if request == "size":
        inbox.reply(key, len(store))
    elif request == "items":
        for item in store:
            inbox.reply(key, item, final=False)
        inbox.reply(key, None)  # ends the stream, of an empty store too
    else:
        inbox.fail(key, KeyError(request))
```

- `reply(key, value)` ends the request, `reply(key, value, final=False)` has more to come, and
  `fail(key, error)` ends it with an error, raised at the caller after the values before it. None
  of them waits, and each returns `False` once the request has ended
- a stream ends with a value or an error. One that may be empty, or whose last value is not known as
  it is sent, ends with a value both sides agree on, as the `None` above
- `gone(key)` is a `StopSignal` set once the caller has left: it timed out, was stopped, closed its
  stream, or its process died. Given as `stop=` to the work's own waits, it ends work nobody waits
  for. A caller in another process may have left before its request is taken: the request can still
  be given, its signal set a moment later
- `max_unread` limits what one caller leaves unread, counted as each value's pickled size and 512
  bytes. A value with more to come that finds that much unread ends the request: the caller gets
  what was sent, then a `BacklogError`, and `reply()` returns `False`. A value that finds less is
  sent, whatever its size. Given a `timeout`, `reply()` waits for room instead, and raises
  `TimeoutError` as it ends the request. The last value always goes, so one answer may be of any
  size. What is unread is held in the caller's process
- keys are numbers the `Inbox` issues, or what `Inbox(config, key=...)` reads from each request: its
  id, say. A request whose key another pending one has is refused, a `ValueError` at its caller.
  **An application's own keys must never repeat, however long it runs**: a late answer to a request
  that ended would go to the next one of that key. A `uuid4` made with the request is safe; a
  counter that restarts with its process, or an id a client chose, is not
- `submit()` and `stream()` are for threads, `asubmit()` and `astream()` for coroutines. `timeout`
  bounds all of a `submit()` and each value of a `stream()`, by default `response_timeout`; `stop=`
  ends the wait as for a Chan. A client with `max_pending` requests unanswered raises
  `RuntimeError`; each `inbox.client()`, and each copy in another process, counts its own
- no more than `max_pending` requests, of all clients, wait to be taken: while the handler takes
  none, a further one waits to be sent, within its `timeout`. One whose caller gave up keeps its
  place until the handler takes it
- values and errors are pickled, in one process too. A value that does not pickle raises from
  `reply()`, and the request goes on; in place of such an error the caller gets a `RuntimeError`
  naming it. One that does not unpickle at the caller, its class not importable there say, is a
  `RuntimeError` naming why
- `close()` takes no more requests; those taken can still be answered. A later request raises
  `ChanClosedError`, as does one to an `Inbox` whose process has ended. A caller already waiting as
  that process dies is not told: its wait ends at its timeout, or by its `stop`

The limits are an `InboxConfig`'s, given in code or read from a runtime section's `inbox` by
`Factory.inbox(name, key)` (see [Configuration](#configuration)). A client carries them with it.

## Correlator

A reply Chan in the request, a [`ChanReply`](#request-and-reply), is the reply's return address,
and it works wherever both ends can hold Chans. Over a transport that carries something else, a
socket to a peer written in any language, the reply is found by a key it shares with its request
instead: a correlation identifier. `Correlator` does that matching over a message stream the
caller owns.

```python
from appinfra.runtime import Correlator

c: Correlator[Envelope] = Correlator(
    transport.send,  # send(message, timeout)
    key=lambda m: m.id,
    failed=lambda m: m.error is not None,
    final=lambda m: m.is_final,
)
# the thread that reads the transport hands each arrival over:
#     c.deliver(message)
reply = c.submit(Envelope(id=new_id(), body=...), timeout=5.0)
for chunk in c.stream(Envelope(id=new_id(), body=...), timeout=5.0):
    ...
request = c.recv(timeout=1.0)  # a message no call waits on: the peer's own request
c.send(answer_to(request))
```

- a message whose key a `submit()` or `stream()` waits on goes to that call; any other, and a
  reply arriving after its call timed out or was stopped, goes to the inbox `recv()` reads
- the call's route exists before the request is sent, so a reply arriving during the send finds
  it; two calls cannot wait on one key (`ValueError`)
- `deliver()` never waits, so the reading thread never stalls; the inbox has no bound
- `submit()`'s timeout bounds the send and the wait together, `stream()`'s each chunk; a reply
  for which `failed` is true raises `ChanResponseError`, its `response` the reply
- `stream()` sends when its first chunk is asked for; leaving early ends the call when the
  iterator closes: at once for a loop over `stream()` itself, at `close()` for one kept in a
  variable
- `close()` fails the waiting calls and any after with `ChanClosedError`, drops later arrivals,
  and lets `recv()` drain the inbox first; the transport stays the caller's
- `submit()`, `stream()` and `recv()` take `stop=`, as a Chan wait does; it does not reach the
  transport's send

## Group

`Group(spawner, limit=None, *, name=None)` runs tasks together and waits for them together, at
most `limit` at once. The spawner is a `Runtime`, `this_task()`, a `Scheduler`, a `Pool` or an
`After`; each task is the spawner's own, and stops as one. For a stop of the calling task to stop
them, spawn them in a scope of that task: `with Scope(this_task()) as scope:`, then
`g.spawn(lookup, name, scope=scope)`; `scope.spawn()` adds nothing to the group.

```python
from appinfra.runtime import Group, this_task


def versions_of(names: list[str]) -> list[str]:
    g = Group(this_task(), limit=8)
    for name in names:
        g.spawn(lookup, name)
    return g.wait(timeout=30.0)  # results in spawn order
```

- `spawn(fn, *args, name=None, target=None, derive_lg=None, scope=None)` adds a task and returns
  its `Task` at once, in any thread or coroutine; while `limit` tasks run, the task is pending until
  one ends, as in a [`Pool`](#pool)
- `wait(timeout=None)` waits for every task and returns their results in spawn order; `await g`
  is the same in a coroutine, and `await asyncio.wait_for(g, timeout)` bounds it there: at the
  timeout it raises `TimeoutError`, and the tasks run on. A task spawned while it waits is
  waited for too, and a group that was waited for takes more tasks: a later wait gives every
  result again
- the wait joins the tasks, as `Task.wait()` does: a stop of the caller does not end it. In a
  `Scope` of `this_task()` that stop reaches the tasks, and the wait gives what they end with: a
  task that returns on its stop gives its result
- the first task to fail cancels the others as it ends, not at `wait()`, which raises its error
  once all have ended; a pending one ends without its call. `spawn()` raises `RuntimeError` from
  then on. A task that was stopped or
  lost is no failure: the others run on, and the wait raises its `StoppedError` or
  `TaskLostError` if nothing failed
- a task the spawner refuses to start fails that `spawn()`, not the group: a `Pool` that is
  [full](#pool), say. One registered whose launch fails, as a thread that cannot start, ends with
  the error, as a `Pool`'s does
- a `limit` puts a pool of the group's own in front of the spawner. If that is a `Pool` with a
  `capacity`, a task that finds it full ends with `PoolFullError`, and so fails the group. None does
  with a `limit` no higher than that pool's `limit` and `capacity` together, nothing else spawned
  through that pool, and no task [cancelled or killed](#pool)

A group keeps its tasks and their results until it is dropped, and each wait joins them all: it
is for a batch. For work that keeps coming, use a [`Pool`](#pool), which keeps nothing.

The group runs no task of its own: the limit is a `Pool` in front of the spawner, the wait joins
each task, and the failure is seen in each task's end. A task joins the group before it is
launched, so a failure has cancelled what is pending before its slot launches the next.

## Scope

`Scope(owner, *, name=None, task_type=Task)` holds tasks stopped together: `cancel(timeout)` stops
every task still running, `join(timeout)` waits for each to end, and leaving its `with` block does
both, `cancel().join()`. It says whose its tasks are, and nothing of where or when they run. Its
tasks can be of a class of their own (see [below](#tasks-of-a-class-of-their-own)).

```python
from appinfra.runtime import Pool, Scope, this_task

pool = Pool(rt, limit=64)  # shared: at most 64 connections, whoever serves them


def serve(listener: Listener) -> None:
    with Scope(this_task()) as scope:  # no connection outlives the server
        scope.spawn(report, listener)  # where the server's own spawns run
        while not this_task().stop.is_set():
            conn = listener.accept()
            pool.spawn(handle, conn, name=conn.peer, scope=scope)  # past the pool
```

A task is put in the scope by its spawn:

- `scope.spawn(fn, *args, name=None, done=None, target=None, derive_lg=None)` is its owner's
  `spawn()` with the scope as `scope=`, and nothing more: `Scope(this_task()).spawn(fn)` is
  `this_task().spawn(fn, scope=scope)`. It goes through no `Pool`, `After` or `Scheduler` object,
  so no pool bounds the task
- `spawner.spawn(fn, *args, scope=scope)` puts a task of any other spawner in it

A scope is not a `Spawner`: a `Pool`, an `After`, a `Group` and `Services.start()` raise
`TypeError` for one. They take the spawner to go through, and the scope as `scope=`.

The owner is what the scope is stopped with:

| Owner | The scope |
|-------|-----------|
| a `Runtime` | stops with the runtime, or by its own `cancel()` |
| a task, `this_task()` | is cancelled with that task too |
| another `Scope` | is nested in that one: its tasks are the outer scope's as well, which stops them and waits for them. Cancelling the nested one leaves the outer scope's other tasks running |

Anything else raises `TypeError`: a `Pool`, an `After`, a `Group` and a `Scheduler` say where and
when a task runs, and own none.

A cancel or kill of the owning task reaches every task of the scope, whichever task spawned it, a
level down (see [A cancel's timeout](#a-cancels-timeout)), a cancel
[in the order the scope says](#when-each-task-is-told-to-stop). The owner's end alone stops none: an
owner that returns while its scope holds tasks stays in the runtime's tree until they have ended,
so a cancel of it still reaches them, and its `join()` returns at once. A scope of `this_task()`
in a task of another scope is nested in that one.

What a scope's task spawns through `this_task()` with no `scope=` is in the scope too, and what
that one spawns, at any depth; a `Pool`, an `After` or a `Group` on `this_task()` spawns as it
does. A spawn on the runtime itself, `rt.spawn()`, or on a `Scheduler`, or through a `Pool` on
either, is in no scope unless given one: that is how a task starts one that outlives the scope.
The tasks of a scope are not tied to each other: one that is cancelled, fails or ends leaves those
it spawned running.

A scope belongs to one root runtime, a `Runtime` with the runtimes its process tasks' children
make: a spawn on another runtime with it as `scope=` raises `RuntimeError`.

A `Spawner` of the caller's own takes `scope=` as every spawner does, and hands it on. Typed as
below, it returns a task of the scope's class, and a plain `Task` without a scope:

```python
from collections.abc import Callable
from typing import Any

from typing_extensions import TypeVar

from appinfra.runtime import Chan, Scope, Spawner, Target, Task, TaskDone

T = TypeVar("T", bound=Task, default=Task)


class Counted:
    def __init__(self, on: Spawner) -> None:
        self._on, self.count = on, 0

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[T] | None = None,
    ) -> T:
        self.count += 1
        return self._on.spawn(
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
            scope=scope,
        )
```

`examples/13_runtime/tasks.py` runs it behind a `Pool`.

### When each task is told to stop

A cancel tells every task of a scope at once. A subclass that overrides `on_cancel()` decides
that itself: it is called with a `ScopeCancel` for each cancel that reaches the scope, its own, its
owner's or that of what is around it. The tasks it holds run on, all others are told as it returns.
Overriding `cancel()` would not do: a cancel from above never calls it.

```python
from typing import Any

from appinfra.runtime import Chan, ChanClosedError, Scope, ScopeCancel, Task, this_task


class Pipeline(Scope):
    """A feeder, told at once, and workers, which run until the queue is empty."""

    def __init__(self, owner: Any, jobs: Chan[int]) -> None:
        super().__init__(owner)
        self.workers: list[Task] = []
        for _ in range(4):
            self.workers.append(self.spawn(work, jobs))
        self.spawn(feed, jobs)

    def on_cancel(self, cancel: ScopeCancel) -> None:
        for worker in self.workers:
            cancel.hold(worker)  # never told: each ends with the queue


def feed(jobs: Chan[int]) -> None:
    while not this_task().stop.is_set():
        jobs.send(next_job())
    jobs.close()


def work(jobs: Chan[int]) -> None:
    try:
        while True:
            handle(jobs.recv(stop=this_task().stop))
    except ChanClosedError:
        pass  # every job is done
```

- `hold(task, below=())` leaves `task`, one of the scope's own, running until `tell()`, or until
  every task held below it has ended. `below` are tasks held before it that are to end after it: its
  time is that of a level below them, as if they owned it, so they keep the rest of theirs to end
  in. It is called in `on_cancel()` only
- `tell(task)` cancels a held task, and what it owns, from any thread, during `on_cancel()` or
  later. For a task told already it does nothing

A scope whose web server uses its database holds both, and tells the server. The runtime tells the
database once the server has ended:

```python
class Site(Scope):
    def on_cancel(self, cancel: ScopeCancel) -> None:
        cancel.hold(self.db)
        cancel.hold(self.web, below=[self.db])
        cancel.tell(self.web)
```

For a task to be told on any other condition, `on_cancel()` hands its `ScopeCancel` to what calls
`tell()`, as through an unbounded `Chan`, whose `post()` never waits. That is not the task that
leaves the scope's `with` block, or calls `cancel().join()`: it waits there until every task has
ended, or been killed at its deadline.

Holding a task gives it no more time, and an order that goes wrong keeps no task running:

- a held task not told by its deadline is told then, and killed
- what a held task leaves in scopes of its own is told as that task ends
- what is still held as the scope's owner ends is told at once, and so it is if the runtime fails.
  A cancel that comes once the owner has ended reaches every task at once, without `on_cancel()`.
  A nested scope's owner is here the task that owns the nearest scope around it
- an `on_cancel()` that raises holds nothing: every task is told, and the exception is logged
- a kill reaches every task at once, without `on_cancel()`
- a cancel of a scope with no task running does not call `on_cancel()`, which is thus no place to
  close or release anything else
- a further cancel calls `on_cancel()` again, with a `ScopeCancel` of its own; the earliest deadline
  holds. In a process task's child or a worker, only the first cancel from outside that process
  does, and a later one still moves the deadline

`on_cancel()` runs on the thread that cancels, in the process where the scope was made, which can be
that process's I/O thread: it is to be quick, and not to wait. A task it does not know is not
held, such as one just spawned. The scope takes no more tasks once `on_cancel()` is called, but a
held task still spawns into scopes of its own.

### Tasks of a class of their own

The tasks of a scope are one complex, and often share a trait. A layer whose units are tasks
gives them a class: `task_type`, a `Task` subclass, makes each task of the scope an object of it.
The layer hands out the task itself with its own state on it, in place of a handle type of its
own:

```python
from appinfra.runtime import Scope, Task


class Job(Task):
    label: str = ""  # a field: a class attribute with its default


jobs = Scope(rt, task_type=Job)
job = sched.spawn(render, path, scope=jobs)  # a Job, whatever spawns it
job.label = "frame"
job.wait(5.0)  # a Task as any: wait(), cancel(), kill(), join(), lost
```

The object `spawn()` returns is the one `tasks` holds, and so does every scope it is nested in,
whatever the outer one's class: a scope's `task_type` is its own, and a nested one given none
makes plain `Task`s. What its tasks spawn through `this_task()` is of the class too, a task a
process task's child asks the main runtime for included: in a worker or a process task's child,
the handle `spawn()` returns there is of the class, as is the object the scope holds. Each process
makes an object of its own, its fields at their defaults until a spawner in that process sets
them. A child imports the class, so for a task of the scope that runs in another process
(`SCHED`, `ISOLATED`, or any task of a `Scheduler`'s) the class is defined at module level:
`spawn()` raises `TypeError` for one that is not, such as a class defined in a function, which a
scope of `LOCAL` tasks takes. A class that pickles in the main process but that a child cannot
import, such as one defined under `if __name__ == "__main__":`, is refused there instead: the
`spawn()` in that child that needs it raises `TypeError`, and the child and its other tasks run
on. A scope made in a task of a scope that runs in another process, such as `Scope(this_task())`,
is nested in that scope: the main process holds its tasks as objects of its class too, so its
class is defined at module level, whatever its tasks' target. So is the class of a scope made in a
`Scheduler`'s task, whether that task is in a scope or not. A process where a scope around it was
made holds its tasks too: a task whose class that process cannot import is cancelled, with a
warning in the log. The scope does not have to be cancelled: one left open holds its tasks as they
run, and they stop with its owner's cancel or the runtime.

No `__init__` is called, so the class's fields are class attributes with defaults. A task is in
`tasks` as it is spawned, and one its scope's tasks spawn is held without any caller to set its
fields: each field reads as its default until the spawner sets it, once `spawn()` has returned.
A default is shared by every task of the class, so it is meant to be immutable, which nothing
checks: a list or a dict of a task's own is assigned once `spawn()` has returned. What the task
itself needs is passed to its function. The class adds state, and methods of its own; it does not
redefine what `Task` defines, which the scope stops and tracks its tasks with. A class that is not
a `Task` subclass, defines an `__init__` or a `__new__` of its own, as `Scheduler` does, redefines
another `Task` member or an attribute hook (`__setattr__`, `__getattribute__`, `__delattr__`), a
mixin's included, is abstract, or declares `__slots__`, whose fields would have no default, raises
`TypeError`.

- a spawn in it raises `StoppedError` once a cancel or kill has reached the scope, its own or its
  owner's, or once its owner has ended with no task left in it. It waits for nothing but, in a
  worker or a process task's child, the main process's answer (below), so a spawn racing a cancel,
  or its owner's end, is either refused or its task is cancelled with it, and waited for by a
  `join()`. In one of its tasks, `this_task().spawn()` is refused the same way, which ends that
  task, cancelled, as stopped
- `name` is the name of each task spawned without one, also by the scope's tasks
- in whichever process a task of the scope runs, what it spawns is in the scope, with any target. A
  task in a `Scheduler` worker or a process task's child that spawns `LOCAL` has the main process
  told of each such task, which costs about 0.1 ms. There, `spawn()` of any target returns once
  the main process holds the task, so what the spawning task does next, on any link, comes after
  that: it may end at once. One a gate (`Pool`, `After`) holds pending is asked for as it launches,
  so its spawner is to outlive that launch. The scope lists it, and its outcome stays in its
  process: the `Task` in `tasks` is not told it, so its `join()` waits and its `wait()` raises
  `RuntimeError`. Spawned once the scope is cancelled, it is cancelled with the same timeout
  rather than refused, or killed once the scope is killed, and `join()` waits for it too. That
  timeout counts from the cancel, not from the spawn: once it has passed, the task is killed at
  once. A `Scheduler` made in a scope is in it as one task: what its own process and workers spawn
  for themselves is not
- a scope made in a process task's child, or in a worker, holds its tasks as one made in the main
  process does: those spawned in it there, with any target, and what they spawn, in whichever
  process they run. The main process tells the scope's process of each task spawned in another
  one, before it is launched; as above, its outcome is not told. All of them are cancelled once
  the scope's process ends
- the tasks of one scope may be spawned through a `Pool`, and one pool may bound the tasks of
  several scopes. A task past the limit is in its scope as it is spawned, pending; a cancel
  reaches it with the rest, the latest first, and it ends without waiting for a slot, whoever
  holds the slots. The pool bounds what is spawned on it: what the tasks spawn through
  `this_task()` is in the scope, and takes no slot
- a `join()` from one of the scope's own tasks raises `RuntimeError`: a task cannot wait for
  itself
- `tasks` are those still running, in spawn order. A task is dropped as it ends, so a scope keeps
  nothing of work that keeps coming. `task(task_id)` is the one of that id among them, `None` if
  it is not, found without a scan: a task a process task's child spawned in the scope, say,
  known to the main process by its id
- `cancel(timeout=None)` takes no more tasks and cancels every task still running, as
  `Task.cancel(timeout)` does: the scope is no level of its own, so its tasks get `timeout`
  itself, and what they own a level down. A task its `on_cancel()` holds is
  [told later](#when-each-task-is-told-to-stop). It returns the scope at once. `kill()` takes no
  more tasks and kills every task still running: a process is sent SIGKILL, an async function is
  interrupted, and a thread is declared lost. A lost task has ended, and is dropped from `tasks`
- `join(timeout=None)` waits up to `timeout` for every task to end, those spawned meanwhile too:
  `True` once all have, `False` with the rest left in `tasks`. `await ajoin()` is the same in a
  coroutine. It joins as `Task.join()` does: the caller's own stop does not cut it short.
  `alive()` is `True` while a task still runs
- a cancel first waits for a spawn in the scope under way to return, which it does at once, or,
  in a worker or a process task's child, once the main process holds the task. One made on the
  runtime's own I/O thread, as an `on_cancel()` may, does not wait: the task is stopped once held
- leaving the `with` block is `cancel().join()`: the config's `stop_timeout` bounds it, then the
  kill and `kill_timeout`. A cancel that reached the scope first, a `cancel(t)` in the block or
  its owner's, sets the deadline instead, longer or shorter; `cancel(0)` kills at once. Leaving
  `async with` waits through every cancel of the owner, however often it comes, and raises it
  once the tasks have ended, as `asyncio.TaskGroup` does. An owner killed there (`Task.kill()`)
  kills them and raises at once; a thread owner is declared lost, as any thread is
- a failure stays with its task: the others run on, and the scope keeps no outcome. Wait on the
  `Task`, or pass `done=` to receive it

A `Group` is for a batch: it keeps results, and its first failure cancels the rest. A `Scope` is
for tasks that live as long as their owner, each on its own.

## Pool

`Pool(spawner, limit, capacity=None)` is a gate in front of something that spawns: a `Runtime`,
`this_task()`, a `Scheduler`, another `Pool` or an `After`, each a `Spawner`. At most `limit` of the
tasks spawned through it run at once, and at most `capacity` wait for a slot, `None` for no
bound. It runs nothing itself: each task is the spawner's own, returned
unchanged, and `name`, `done`, `target`, `derive_lg` and `scope` go to the spawner as given. A
`Spawner` of the caller's own has one of these spawn the task within its `spawn()` call, on the
calling thread: for one that spawns on another thread, `spawn()` raises `RuntimeError` once the
spawner has returned, and cancels the task it launched there, which no slot bounds; the same for
a `Group` and an `After`.

```python
from appinfra.runtime import Pool, this_task

pool = Pool(this_task(), limit=8)
tasks = [pool.spawn(fetch, url) for url in urls]  # 8 run, the rest are pending
pages = [task.wait(timeout=30.0) for task in tasks]
```

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)` has the
  spawner spawn the task, as its own `spawn()` does, and never waits, in any thread or
  coroutine. While `limit` tasks run, the task is pending: made and registered with the runtime,
  launched in spawn order as a slot frees. It is [placed](#the-task-handle) once launched:
  `wait_accepted()` waits for its slot
- a pending task that is cancelled or killed ends without its call and without waiting for a
  slot, and so does one the runtime's `cancel()` or `kill()` stops: a thread or process task
  before the call returns, a loop, remote or scheduler task on its next loop or io turn. It takes
  no slot
- a task whose launch fails, as a thread that cannot start, ends with the error, and `wait()`
  raises it, with a slot free at the spawn or not: `spawn()` raises only what the spawner raises
  before the task is registered, and `PoolFullError`
- the pool bounds the task it spawns, not what that one spawns: `this_task().spawn()` in it
  goes to its spawner directly
- the pool owns no task: one pool bounds the tasks of several [scopes](#scope), each spawned with
  its `scope=`, and a cancel of one scope gives its slots to the others' tasks
- without a `capacity` the pending tasks are held in memory, as many as are spawned: nothing slows
  the caller. With one, `spawn()` raises `PoolFullError` while `limit` tasks run and `capacity` are
  pending; nothing of that task is left, in its scope or on its `done` channel. With
  `limit=40, capacity=100` that is the 141st, with `capacity=0` the 41st. There is room again once
  a running task gives its slot back, or a pending one has ended, cancelled or killed
- a task that comes to a full pool from a gate in front, an `After` or another `Pool`, ends with
  `PoolFullError` instead, also one that gate let through at once: only the pool that is spawned
  through raises. A pool in front of one with a `capacity` has none refused if its `limit` is no
  higher than that one's `limit` and `capacity` together, and nothing else spawns through that one.
  As tasks are cancelled or killed, another may still be refused, rarely: one that comes while a
  stopped task is on its way through that pool
- for a caller that is to wait rather than be refused, wait for each task's slot before spawning
  the next, `task.wait_accepted()`, or `await task.accepted` in a coroutine: the caller then runs at
  most one task ahead of the limit. The next task needs a place to wait in, so a `capacity` is at
  least the number of callers that do this. With `capacity=0` there is none: wait for a task to end
  before spawning past the limit, or handle the `PoolFullError`. Not in a task of the same pool,
  which holds a slot meanwhile: see [Deadlocks](#deadlocks)
- a pool in front of a `Scheduler` with [limits](#policy) has a `limit` no higher than theirs,
  `max_workers` times the limit in each: a task launched past those ends with `SchedulerFullError`
- the function may be a plain one, a coroutine function, or run in a process of its own,
  whatever the spawner takes
- a task holds its slot until it has ended, however it ends. The slot comes back as the runtime
  sees the end, not through code in the task: a process that was killed frees its slot as well.
  It is back by the time `join()`, `wait()` or `alive()` report the end; the task it launches
  may still see the one before alive for a moment. A [lost](#the-task-handle) task is the exception:
  it has ended, and keeps its slot until its function returns, so `limit` bounds what really
  runs
- the pool has no stop, close or wait of its own. A task is waited for, cancelled and stopped
  as any task of its spawner's is

A server that sheds load rather than queue it without bound:

```python
from appinfra.runtime import Pool, PoolFullError

pool = Pool(rt, limit=40, capacity=100)


def serve(conn: Connection) -> None:
    try:
        pool.spawn(handle, conn)
    except PoolFullError:
        conn.close()  # 40 run and 100 wait: turned away
```

The pool is a gate the runtime passes the task through as it registers it: a slot free launches
the task then, else the pool keeps it in a queue, and a slot coming back launches the first
there.

## After

`After(spawner, promise)` is a gate in front of a spawner, as a `Pool` is: each task spawned
through it is pending until `promise` is settled. Pending, it is made and registered with the
runtime, and holds nothing it would run on: no thread, no slot of a `Pool` behind it, no worker of
a `Scheduler`. Once the promise has a value the task is launched; if it fails, the task ends
stopped without its call, as a pending task that is cancelled does. The promise's error is not
passed to the task: `promise.wait(0)` raises it.

```python
from appinfra.runtime import After, Promise

go: Promise[None] = Promise()
task = After(rt, go).spawn(serve, port)  # pending
go.settle(None)  # launched
```

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)` has the
  spawner spawn the task, as its own `spawn()` does, and never waits. The task is the spawner's,
  returned unchanged, and in its `scope` while pending
- one `After` gates every task spawned through it on the same promise; a promise settled already
  launches the task at once
- a pending task that is cancelled or killed ends at once, without its call, and lets go of the
  promise
- the promise is one made in the calling process: one from another process raises `TypeError`.
  In a process task's child, or a `Scheduler`'s job, a promise made there gates a task spawned
  there, of any target
- the gate is passed before a `Pool`'s behind it: a pending task takes no slot until it is
  launched
- the gate is for the task spawned through it: what that one spawns through `this_task()` passes
  none

## Scheduler

`Scheduler(rt, policy=SchedulerPolicy())` runs the tasks spawned on it in worker processes, each
with a GIL and a runtime of its own, so CPU-bound Python spreads over every core. The process
that schedules only
coordinates: the home of every Chan its workers use and every child's link go through it, and
work holding its GIL would slow every worker down.

```python
from appinfra.runtime import Pool, Runtime, Scheduler, SchedulerPolicy


def render(path: str) -> int:  # module level: a worker imports it
    ...


if __name__ == "__main__":
    with Runtime(lg) as rt:
        # The default policy: a worker per core but one
        policy = SchedulerPolicy()
        sched = Scheduler(rt, policy)
        # One frame per worker at a time: the pool makes the others wait
        pool = Pool(sched, limit=policy.max_workers)
        tasks = [pool.spawn(render, path) for path in paths]
        frames = [t.wait() for t in tasks]
```

A runtime from [`Factory`](#configuration) starts with one of its own: `Factory(lg).runtime()`
spawns what is given no target on it, as `rt.spawner`.

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)` takes
  `Runtime.spawn()`'s arguments and returns a `Task` at once, a task of the scheduling
  runtime: `wait()`, `await`, `done=` as any. Its target is `Target.SCHED` unless told
  otherwise: the policy picks its worker. `Target.LOCAL` raises `ValueError`, as the scheduler
  runs nothing in the scheduling process: `rt.spawn()` runs a task there. The task's logger with
  `derive_lg` is `<runtime>/worker-<id>/<derive_lg>`, below the worker that runs it. As any
  task, it is a peer of the task that spawned it and runs on past it; one spawned with
  `scope=Scope(this_task())` stops with the task that owns the scope. Its `cancel()` ends
  the `Task` at once if its worker is still starting: its function never runs. Otherwise it tells
  the worker to stop the call, and the `Task` ends once the call has, with what the function did:
  its result, its error, or `StoppedError` if its stop ended it. A `cancel()` ends no call by
  force, a `Target.ISOLATED` one included; `kill()`, below, does
- no task waits for another to end: each goes to a worker as it is spawned. One given to a worker
  that is still starting runs once that is ready, and fails with what ended the worker if it never
  is
- the policy's `max_threads` and `max_coroutines` limit how many tasks each worker runs at once
  (see [Policy](#policy)); unset, there is no limit. Once every worker is at its limit, `spawn()`
  raises `SchedulerFullError`, until a task ends. A task launched after its `spawn()` has returned
  ends with that error instead: one a `Pool` or an `After` held back, one spawned in a worker or
  another process, a service restarted. A [lost](#the-task-handle) task counts until its call has
  ended, or its worker
- tasks that are to wait for room are spawned through a [`Pool`](#pool) in front:
  `Pool(sched, limit=N)`, with N no higher than the scheduler's own limit
- a known limit: the scheduler's tasks, their stops and outcomes, and its workers' reports reach
  its own task on unbounded channels, sent without waiting ([`post()`](#channels-across-processes)).
  Nothing slows their senders to its pace: a scheduler that falls behind, its process or its loop
  busy, holds the backlog in memory, with no bound
- in a worker, `this_task().spawn()` with `Target.SCHED` or `Target.ISOLATED` spawns on the
  same scheduler. A `SCHED` task counts toward the limits, as any, beside the task that spawned it.
  An `ISOLATED` task is given a worker of its own and counts toward none. The `Task` returned in the
  worker is waited for, cancelled and killed as any. `Target.LOCAL` runs the new task in the same
  worker, and no target is the runtime's `default_target`. The main process is told of each `LOCAL`
  task, as of one in a [`Scope`](#scope), at the same cost: `rt.cancel()` reaches it as any other,
  and `rt.join()` waits for it, also once the task that spawned it has ended. A runtime with
  [a spawner of its own](#the-runtimes-spawner) places a `SCHED` task as its own; the runtime
  spawns an `ISOLATED` one
- plain functions run at once in one worker, each on a thread of its own, unless `max_threads=1`:
  what they share there, such as a module's globals or a library that is not thread-safe, needs a
  lock
- `target=Target.ISOLATED` gives the task a worker process of its own, as `Runtime.spawn()`
  does: started for it at once, outside `max_workers` and the limits, given no other task, and
  retired as the task ends. Its death fails that task alone. The policy sees it in `load()` as a
  worker with `dedicated` set
- in its worker, the function runs as a task on the worker's runtime, with the name given to
  `spawn()`: a plain function on a thread there, a coroutine function on its loop. Its error
  comes back with the worker's traceback as a note
- a worker that dies fails the tasks it has with `ProcessExitError`; the policy starts another as
  tasks need one
- a worker not ready within the policy's `ready_timeout` (60 s) is killed, as the scheduler
  serves or as it stops, and the tasks it was given fail with `WorkerNotReadyError`. While no
  shared worker is ready (one a task can be placed on), its end counts as one before it was ready:
  after three in a row the scheduler fails with what ended the last (below)
- a `Scheduler` is a `Task`: `sched.cancel()` stops it, any worker still starting killed at once,
  and `sched.wait()` returns once every worker has ended, as does `await sched`. Failed, it raises
  once they have the error its tasks end with: a policy's own error, or, for workers that keep
  ending before they are ready, what ended the last of them. `sched.kill()` kills its workers too;
  `join()` and `alive()` are a task's. It is a task of its runtime and stops with it
  (`Runtime.cancel()`), whichever task makes it, but the runtime's
  [spawner](#the-runtimes-spawner), which stops last; `Scheduler(rt, scope=scope)` makes it a task
  of that `Scope`, which stops and waits for it as for any of its tasks. The scope is one of
  the same runtime: any other raises `RuntimeError`, as at a spawn. Once
  stopped, `spawn()` raises `NotRunningError`, with what the scheduler failed with as its cause,
  and its workers are told to stop. A task whose worker is not ready yet fails with
  `StoppedError`: its function never runs. A running one is told to
  stop by its worker: a coroutine function is cancelled unless it is `@uninterrupted`, a plain
  function sees its stop set. Its `Task` ends once its function has, with what the function did
  after being told: its result, its error, or `StoppedError` if the stop ended it. A stop ends
  no worker by force: one whose function ignores it runs until `sched.kill()`, or
  the runtime's cancel past its timeout, ends it, and that task's `Task` ends then, with
  `StoppedError`
- its task runs on the runtime's loop; `Scheduler(rt, kind=TaskKind.THREAD)` runs it on a
  thread of its own, which a held loop does not hold. Its `kill()` is then a thread's: the
  scheduler is lost, and its thread runs on, kills its workers and ends its tasks
- `Scheduler(rt, policy, kind=TaskKind.PROCESS)` runs its task in a process of its own:
  `sched.process` is that child. The policy is pickled to it: one that does not pickle fails the
  scheduler with what pickling raised. Each task and its outcome cross to it and back, and
  `load()` is what it reported last, and empty once that process has ended, its workers still
  being killed. Its workers are still children of the main process. Its `kill()` kills that
  process; its workers are then killed, and its tasks ended, after its `wait()` has returned.
  If the process ends on its own, the same follows, the tasks left ending with its error
- `kill()` on a `Task` of the scheduler hard-stops that one call in its worker, as it does a task
  of its kind: an interruption for a coroutine function; a plain function is told. A
  `Target.ISOLATED` task has its worker killed. A task whose worker is not ready yet ends at once.
  The `Task` ends once the function has
- a task still running `kill_timeout` after its kill is [lost](#the-task-handle): its `Task` ends
  with a `TaskLostError`, and a `task lost in its worker` warning is logged with its `task_id`
  and `worker`. Its worker takes no more tasks: it ends the other tasks it has, and is killed once
  the lost ones are all it still runs, at once if there is no other. A `done` channel then hears
  how the call ended after all: with its function's outcome, or with its worker
- `load()` is a `SchedulerLoad` snapshot: each worker's load, and when it was taken

A function spawned on a scheduler is pickled to its worker by name: it is defined at module
level. The function and its arguments are pickled once, by `spawn()`, which raises `TypeError` for
a call that does not pickle (a lambda, a lock) or is longer than a frame. A change the caller makes
to the arguments after `spawn()` is not what the task gets. The call is restored in the worker as
the task starts: one that does not restore there fails that task, and the worker serves on. The
call goes through the scheduling process: keep it small. On a scheduler with
`kind=TaskKind.PROCESS` they cross twice more: into the scheduler's process, and from it to the
worker over a link of the two; each task is handed to it with one local round trip, so very
short tasks run at a lower rate there than on the other kinds. A task given a path, a key or a
[`Lazy`](#lazy) loads its data in the worker; a task given the data has it copied through the one
process every worker shares.

### Policy

What the scheduler decides is the policy's; how it carries the decisions out is the
scheduler's. `SchedulerPolicy` decides, by default:

| Method | Default answer |
|--------|----------------|
| `lane(fn)` | `SchedulerLane.ASYNC` for a coroutine function not marked `@sync_lane`, else `SYNC` |
| `place(lane, load)` | `None`, a new worker, while fewer than `max_workers` run (every core but one) and each has a task; else the least busy worker with room, of equals a ready one before one starting, then the oldest |
| `start(load)` | the workers `min_workers` still asks for (0: none before a task comes), besides those `place()` starts |
| `retire(load)` | workers idle for `idle_timeout` (30 s) beyond `min_workers`, the newest first |
| `next_check(load)` | seconds until `retire()` may answer otherwise with no task coming or ending, 0 once one is due; `None` while no idle worker is beyond `min_workers`. The scheduler waits 1 ms at least, whatever a policy answers |

Two limits hold in each worker, whatever `place()` answers:

| Limit | Tasks one worker runs at once |
|-------|-------------------------------|
| `max_threads` | sync tasks, each of which holds a thread |
| `max_coroutines` | async tasks, which share the worker's loop |

Either is `None` unless set: no limit. With `max_threads=100`, one worker takes 100 sync tasks and
16 workers take 1,600; `spawn()` of the next raises `SchedulerFullError`.
`has_room(worker, lane)` tells whether a worker is below its limit. `spawn()` counts these two
limits alone: past a stricter `has_room()` of a policy's own it raises nothing, and the task ends
with the error.

The counts are of the shared workers, `SchedulerLoad.shared`: a `Target.ISOLATED` task's worker
is the scheduler's to start and retire, and the default answers leave it out. In a worker's load,
`running` counts the tasks it has per lane, those it is given while it starts included, and `busy`
all of them.

A task may wait for its worker's process to start. A coroutine that computes holds its worker's
loop, so a worker each is what spreads async tasks over the cores; one that mostly waits gains
nothing from a process of its own. Measured on 32 cores, 0.5 s per task, with one worker up as
by default:

| Tasks | Load | All on one worker | A worker each, then shared |
|-------|------|-------------------|-----------------------------|
| 10 | async, computes | 5.01 s, 1 process | 0.52 s, 10 processes |
| 100 | async, computes | 50.0 s, 1 process | 2.06 s, 31 processes |
| 100 | async, waits | 0.51 s, 1 process | 0.55 s, 31 processes |
| 100 | sync, computes | 49.8 s, 1 process | 2.24 s, 31 processes |

A load of async tasks that only wait runs best on a policy of its own with `max_workers=1`.

`@sync_lane` marks an async function whose work is done in plain calls, through
[`this_task().call()`](#calling-either-kind): its task takes the sync lane, counting toward
`max_threads` for its whole run. Its plain calls run on one thread the task holds while it runs,
on any runtime. The mark
belongs to the function, as `@uninterrupted`'s does: a callable made from it is not marked. For
any other than an async function it raises `TypeError`.

The counts are `int`s and `idle_timeout` is seconds, an `int` or a `float`. `SchedulerPolicy()`
raises `TypeError` for any other type, a `bool` included, and `ValueError` for a value out of
range. A value of the wrong type read from a config section, a float count say, raises
`ValueError` there, as any invalid entry does.

A policy of an application's own subclasses `SchedulerPolicy` and overrides what it decides
otherwise. A `lane()` of its own that is to honour `@sync_lane` returns `super().lane(fn)` for
an async function: the mark is read there. Each method answers from the `SchedulerLoad` it is
given, at once, on the scheduler's own task: on the runtime's loop thread, with
`kind=TaskKind.THREAD` on the scheduler's thread, with `kind=TaskKind.PROCESS` on a copy of the
policy in the scheduler's process. `lane()` runs as the task is spawned, in the main process: on
the spawning thread, or on the I/O thread for a task a worker or a process task's child asks for.
With `kind=TaskKind.PROCESS` that is the main process's own policy, which the scheduler's copy
does not update. The scheduler asks `place()` once for each task, as that comes, and `start()` as
its load changes. A worker a policy retires gets no more tasks, drains what it has, and exits. One
still starting that has tasks is left up: the policy is asked again as the load changes. A
`place()` that answers `None` with `max_workers` running ends that task with `SchedulerFullError`.
One that names a worker without room is a policy's error: the scheduler fails with it, as with any
error its policy raises, and so do its tasks.

A known limit: `place()` is given the task's lane and the load, never the task. A policy cannot
place by a task's function or its arguments, to keep the tasks of one key on one worker, say.
The one choice a spawn has is `target=Target.ISOLATED`, a worker of its own.

```python
from appinfra.runtime import SchedulerLane, SchedulerLoad, SchedulerPolicy


class FillFirst(SchedulerPolicy):
    """A new worker only once every other is at its limit."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        room = [w.id for w in load.shared if self.has_room(w, lane)]
        return min(room, default=None)
```

### The runtime's spawner

`Runtime(lg, config, spawner=...)` gives a runtime a scheduler of its own, which spreads what is
spawned over its workers, with no `sched` to pass around; `Factory(lg).runtime()` gives every
runtime it makes one, configured from its entry, with `default_target` `SCHED`. `spawner` is a
function that makes it, since a `Scheduler` is made on a running runtime. `default_target`
`SCHED` in the runtime's config has the spawner place what is spawned with no target; it needs
the spawner, and `Runtime()` raises `ValueError` without one:

```python
def make_scheduler(rt: Runtime) -> Scheduler:
    return Scheduler(rt, SchedulerPolicy(max_workers=8))


if __name__ == "__main__":
    config = Config(default_target=Target.SCHED)
    with Runtime(lg, config, spawner=make_scheduler) as rt:
        rt.spawn(render, path)  # in a worker, as what render() spawns
        rt.spawn(serve, target=Target.LOCAL)  # here
```

Where a task spawned with `rt.spawn()` or `this_task().spawn()` runs is then the same from the main
process, a process task's child and a worker of any scheduler:

| `target` | The task runs |
|----------|---------------|
| `SCHED` | in a worker of the spawner |
| `LOCAL` | in the process that spawned it |
| `ISOLATED` | in a process of its own, started by the main runtime |
| none | as the runtime's `default_target` says |

- `start()` calls `spawner` with the runtime. It returns a `Scheduler` made on that runtime:
  anything else raises `TypeError`, and one of another runtime or in a [`Scope`](#scope), which
  would stop it before the tasks it places, `ValueError`. Whatever it raises,
  `start()` raises, the runtime ended, `cancel().join()`. That join blocks, so in a coroutine
  `start()` raises `RuntimeError` before it calls `spawner`: `async with` starts the runtime
  there.
  While `spawner` runs, a spawn that is `SCHED`, given or by default, raises `RuntimeError`, in
  every process of the runtime. `rt.spawner` is what it returned, and `None` without one
- a task for the spawner is pickled, in the main process too: `spawn()` raises `TypeError` for a
  function that does not pickle, a lambda say. `target=Target.LOCAL` runs that one
- another `Scheduler` of the runtime places the tasks spawned on it, and not what those spawn. A
  `Pool` spawns on what it was made on: the tasks of `Pool(rt, 8)` are the spawner's to place. A
  task in a [`Scope`](#scope) is in that scope wherever it runs, and so is what it spawns
- `rt.cancel()` stops the tasks it places as any other, but not the spawner nor its workers:
  `rt.join()` ends those once every task has ended ([Stopping](#stopping)), and until then a
  worker that dies is still replaced. `rt.kill()` ends them with the tasks. Any other `Scheduler`
  made on the runtime is a task like any other, and is stopped with them
- `rt.spawner.cancel()` stops the spawner itself. Once it has stopped, a spawn that is its to
  place fails with `NotRunningError`, and no other process takes the task: `spawn()` raises it in
  the main process, with the spawner's error as its cause; the `Task` fails with it elsewhere

### Logging

The scheduler logs under its runtime's logger: its decisions on `<runtime>/sched` at trace level
(each task submitted, placed and ended, by its `task_id`, the id of its `Task`; each worker started,
ready, retired and ended), each worker and the tasks it runs on `<runtime>/worker-<id>`; a task
spawned with `derive_lg="fetch"` on `<runtime>/worker-<id>/fetch`. A runtime from `Factory` logs
as `runtime`, or `runtime/<name>` for a runtime other than the default: an app's `--log-topic`
turns on the scheduler's decisions alone.

## API Reference

| Name | Kind |
|------|------|
| `Runtime` | runs tasks: `start`, `spawn`, `cancel`, `kill`, `join`, `ajoin`, `config`, `lg`, `spawner`, `process_context`, context manager |
| `Config`, `ProcessConfig` | what a runtime is configured with: start method, stop and kill timeouts, default target |
| `NotRunningError` | a `RuntimeError`: `spawn()` on a runtime that is not running |
| `Factory` | what a runtime section describes, by name: `runtime(name, policy)`, which starts with a Scheduler for its spawner and logs as `runtime` or `runtime/<name>`; `scheduler(rt, name, policy)`; `pool(spawner, name)`; `inbox(name, key)`; `runtime_config(name)`, `scheduler_config(name, policy)`, `inbox_config(name)` |
| `SchedulerConfig` | a Scheduler's `kind` and `policy`; `from_config(section, policy)` |
| `Task` | the handle `spawn()` returns |
| `Target` | where `spawn()` runs a task: `LOCAL`, `SCHED`, `ISOLATED` |
| `TaskKind` | what a task runs as: `LOOP`, `THREAD`, `PROCESS` |
| `TaskState` | where a task is, `Task.state`: `PENDING`, `RUNNING`, `STOPPING`, `SUCCEEDED`, `FAILED`, `STOPPED`, `LOST`, and `ENDED` where the outcome is not told |
| `TaskProcess`, `ProcessDetail` | a process task's child, and its `pid`, `exitcode`, `alive` |
| `process_context()` | a multiprocessing context for what is shared with a child before any runtime exists |
| `Lazy` | a value built in the child from a factory's name and a picklable config: `resolve()` |
| `TaskDone` | `(task_id, name, result, error, overdue, cancelled)`, sent on `done` |
| `this_task()`, `TaskContext` | the current task: its `id`, `name`, `lg` and `stop`, and `spawn()` for tasks on its runtime |
| `Spawner` | the protocol of what spawns tasks: a `Runtime`, `this_task()`, a `Scheduler`, a `Pool` or an `After` |
| `StopSignal`, `StoppedError` | a task's stop, given to a wait as `stop=`, and the error it ends the wait with |
| `uninterrupted` | marks an async function that a stop is not to cancel: it sees its stop and returns |
| `sync_lane` | marks an async function whose work is done in plain calls: its task holds one thread for them, and on a `Scheduler` counts toward `max_threads` |
| `loop_closing()` | true on a runtime's event loop once it is closing and cancelling the tasks left on it: a task cancelled then calls nothing it would wait for, as the loop's last wait has no bound |
| `Promise` | a value settled one time and waited for by any number of callers, in any process |
| `ProcessExitError` | a process task's child exited without an outcome; `exitcode` |
| `TaskLostError` | a task was still running after its hard stop: what it ended with, for the runtime; `task_id` |
| `SchedulerFullError` | a `RuntimeError`: a task past the limits of a `Scheduler`'s policy, raised by `spawn()`, or by `wait()` for one launched later or one the policy's `place()` finds no worker for |
| `PoolFullError` | a `RuntimeError`: a task past the `limit` and `capacity` of a `Pool`, raised by `spawn()`, or by `wait()` for one that came to the pool from a gate in front |
| `WorkerNotReadyError` | a `Scheduler` worker was not ready within its policy's `ready_timeout` |
| `Chan`, `ChanClosedError` | a channel, which can cross into process tasks unless made with `process=False`, and the error a closed one raises |
| `select`, `aselect`, `ChanRecv`, `ChanSend` | select and its cases |
| `Latest` | one value, the newest, read and waited on by any number of readers: `get`, `set`, `wait`, `awaited`, `follow`, `close` |
| `ChanReply` | the one answer to one request, carried with it: `answer`, `fail`, `wait`, awaitable; `Chan.call()` and `acall()` make one, send the request, and wait for its answer |
| `Inbox` | requests from any process, each answered by its key: `recv`, `arecv`, iteration, `reply`, `areply`, `fail`, `gone`, `client`, `pending_count`, `close` |
| `InboxClient` | makes requests of an `Inbox`, in any process: `submit`, `stream`, `asubmit`, `astream`, `config`, `pending_count` |
| `InboxConfig`, `BacklogError` | an `Inbox`'s limits: `max_unread`, `max_pending`, `response_timeout`; and the error of a request ended as its caller left too much unread |
| `Correlator`, `ChanResponseError` | request and reply by key over a caller's message stream, and a failed reply's error |
| `Group` | tasks spawned and waited for together, at most `limit` at once: `spawn`, `wait` |
| `Scope` | tasks stopped together, with their owner's cancel too, each spawned by its `spawn` or with it as `scope=`: `spawn`, `tasks`, `task`, `cancel`, `kill`, `join`, `ajoin`, `alive`, `on_cancel`, context manager |
| `ScopeCancel` | a cancel of a `Scope`, as its `on_cancel()` is given it, to say when each task is told: `hold`, `tell` |
| `Shutdown` | the protocol of what is stopped and waited for: `cancel(timeout)`, `kill()`, `join(timeout)`; a `Task`, a `Scope` or a `Runtime` |
| `TimeoutPolicy` | what a cancel gives each task it reaches, a timeout and a `kill_timeout`: `Reduced(timeout, share=0.7)`, the default, `Flat(timeout)`, or a subclass of one's own with its `give()` |
| `TimeoutContext` | a task a cancel reaches, as its policy's `give()` sees it: `policy`, `default`, `name`, `kind`, `level`, `height`, `owners`, `elapsed`, `requested`, `limit` |
| `Pool` | a gate in front of a spawner, at most `limit` of its tasks at once, the rest, at most `capacity`, pending: `spawn` |
| `After` | a gate in front of a spawner, its tasks pending until a `Promise` is settled: `spawn` |
| `Scheduler` | tasks in worker processes: `spawn`, `load` |
| `SchedulerPolicy`, `SchedulerLane`, `SchedulerLoad`, `WorkerLoad` | what a scheduler decides, and the snapshot it decides from: `lane`, `has_room`, `place`, `start`, `retire`, `next_check` |

## Known Issues

- **In very rare cases, a forked process hangs on a `StopSignal`.** It takes a signal waited on
  before the fork, and a fork within the microsecond or so that another thread holds that
  signal's lock, setting it or entering or leaving a wait. In the child, `set()`, and a wait on
  it with a `timeout` other than 0, then block for good. A signal first waited on in a child
  forked while a runtime ran raises `RuntimeError` instead (see [Processes](#processes)). The
  `spawn` and `forkserver` start methods are not affected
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
