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
  operations and completes one; a `Chan` handed to a process task crosses into it
- **Groups, scopes and pools**, built on the above: a `Group` waits for tasks spawned together,
  at most so many at once; a `Scope` holds tasks that end with their owner, and the tasks those
  spawn; a `Pool` is a gate in front of anything that spawns, letting so many of its tasks run at
  once
- **A scheduler**: a `Scheduler` runs jobs in worker processes, one core each, placed and scaled
  by a policy, the default one or a subclass of it

What the package exports is the whole API: `Runtime` and `Task` are final, and the handles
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
t = rt.spawn(fn, *args, name=None, done=None, target=None, derive_lg=None)
```

`target` says where the task runs:

| `Target` | The task runs |
|----------|---------------|
| `LOCAL` | in the caller's process; the default of a `Runtime` and `this_task()` |
| `GLOBAL` | where the spawner puts it, in whichever process; the default of a [`Scheduler`](#scheduler), which picks a worker. On a `Runtime` it is `LOCAL`; in a process task's child, the main process |
| `ISOLATED` | in a process of its own |

`None` is the spawner's default, and what is neither a `Target` nor `None` raises `TypeError`.

Whether it is a coroutine or a thread there is the function's:

| Function | Runs as |
|----------|---------|
| `async def` | a task on the runtime's event loop, shared by every async task; its thread starts with the first |
| any other callable | a daemon thread of its own |
| any callable, `Target.ISOLATED` | a child process of its own; an `async def` runs on an event loop of the child's |

`spawn()` raises `NotRunningError`, a `RuntimeError`, once the runtime is not running.
`derive_lg` gives the task a logger of its own (see [Inside a task](#inside-a-task)); a suffix
that is not a string raises `TypeError`, an empty one `ValueError`.

### Processes

`target=Target.ISOLATED` calls the function in a child process, started with the runtime's
start method (`forkserver` unless [configured](#configuration) otherwise); the returned `Task`
is waited for and cancelled like any other.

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
- inside the child, `this_task()` works as in any task, with the parent's task id and name. Its
  logger has the runtime logger's name, or the derived one with `derive_lg`, and the runtime's
  handlers in the parent emit its records: they come back over the child's link, ahead of its
  outcome, and are handled on one thread the runtime shares among its children, or on its I/O
  thread ([`process.logs`](#configuration)). A record the child logs after its task has ended,
  from an `atexit` handler say, is dropped
- `this_task().spawn()` in the child runs thread and async tasks there, on a runtime of the
  child's own, made on the first spawn. Their ids come from the root's counter in ranges of
  [`process.task_ids`](#configuration), so a task id is unique across the parent and every child.
  They stop with the process task: told as it is stopped or its call ends, and then waited for,
  `stop_timeout` at most, before the outcome goes back
- with `Target.GLOBAL` or `Target.ISOLATED` the child asks the main runtime, which spawns the
  task: in the main process, or in a process of its own. The function and its arguments are
  pickled, so `spawn()` raises `TypeError` for what does not pickle, and what does not unpickle
  in the main process fails the task. The `Task` returned is an ordinary one, with the task's
  own id: `wait()`, `await`, `cancel()`, `kill()`, `done=`, and a `Group`, `Pool` or `Scope`
  take it as any; `process.detail()` of an `ISOLATED` one has no `pid` there. Its `kill()` is
  carried out by the main runtime, which alone declares it lost: a task the main runtime loses
  is lost there too. In a [`Scheduler`](#scheduler) worker, such a task is a job of that
  scheduler
- such a task is a peer of the main process: it runs on once the child has ended, and the `Task`
  in the child ends as stopped when the child stops. One spawned through a `Scope` made in the
  child is stopped by that scope, and by the end or the death of the child. If the process task
  is in a `Scope` of the main process, the new task is in it too
- the result comes back pickled; an exception is raised with the child's traceback as a note
  (`__notes__`), so it survives a `done=` Chan in another process too; an outcome that does not
  survive a pickle round trip, here or in the child, arrives as a `RuntimeError` naming why
- `cancel()` and the runtime's shutdown tell the child, which sets its task's stop and cancels
  the tasks it spawned; the parent process going away does the same. A `shutdown()` then kills a
  child that does not comply, but a parent that was killed cannot: a child that does not look at
  its stop, or waits on a `Chan` of its own without `stop=`, outlives it
- a child that exits without an outcome (killed, crashed, `os._exit()`) fails the task with
  `ProcessExitError`, whose `exitcode` is negative for the signal that ended it; a task stopped
  that way raises `StoppedError` instead
- `Runtime.shutdown()` kills a child still running after its timeout; `t.kill()` kills one
  task's, now or once it has started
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
- needed under `forkserver` and `spawn` (the defaults from Python 3.14, and on macOS), which pickle
  a child's arguments; under `fork` a closure crosses as is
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
| `t.join(timeout=None)` | block until the task ends; `True` once it has, `False` if it is still running after *timeout*; never raises its outcome. With a *timeout* of 0 it answers at once, on an event loop as well |
| `await t.ajoin(timeout=None)` | the same in a coroutine, on any event loop; with a *timeout* of 0 it answers at once |
| `t.cancel()` | stop the task: sets its `stop`, cancels a loop task unless its function is `@uninterrupted`, and tells a process task's child; returns the task |
| `t.kill()` | the hard stop, for a function that did not comply with its stop: sets its `stop`, then SIGKILL for a process task, an interruption for an async function (also one that is `@uninterrupted` or handling a cancel). A function on a thread is told. One still running the config's `kill_timeout` later, a second, is declared lost, a thread at once; returns the task |
| `t.lost` | `True` for a task still running after its hard stop, by `kill()`, `flush()` or `shutdown()`: it has ended for the runtime, with a `TaskLostError`, and its function is left running |
| `t.alive()` | `True` until the task has ended |
| `t.detach()` | give up waiting: a failure is logged instead |
| `t.on_end(fn)` | call `fn(TaskDone)` once the task has ended, or at once if it has; returns a function that unregisters it. The task stays waited for, where `done=` detaches it. `fn` runs on the thread the task ends on, or the caller's if it has ended, and must not block. A lost task (`t.lost`) has ended: `fn` gets its `TaskLostError`, on the thread that lost it. An exception `fn` raises is logged; on the main thread, one that is not an `Exception` (`KeyboardInterrupt`) is raised there, by `on_end()` or the call that lost the task. Unregistering as the task ends may come too late to stop the call |
| `t.kind` | what the task runs as: `TaskKind.LOOP`, `THREAD` or `PROCESS` |
| `t.process` | the child of a process task (see [Processes](#processes)), else `None` |

The outcome stays on the handle: `wait()` and `await` can be repeated, and each raises the
task's error from the task's own traceback. The runtime drops a task as it ends.

```python
t = rt.spawn(fetch, url)
try:
    page = t.wait(timeout=5.0)
except TimeoutError:
    t.cancel()  # still running
```

How a wait ends:

| The task | `wait()` / `await` |
|----------|--------------------|
| returned | returns the result |
| raised | raises that exception |
| was stopped before it returned | raises `StoppedError` |
| is lost (`t.lost`) | raises `TaskLostError` |
| is still running after `timeout` | raises `TimeoutError` (`asyncio.wait_for` bounds an `await`) |

`join()` and `ajoin()` wait for the end alone and say whether it came, which makes a deadline of
them. They also wait for a detached task, one spawned with `done=` included, which `wait()` and
`await` refuse:

```python
if not t.cancel().join(5.0):
    t.kill().join(1.0)  # told to stop 5 s ago, and still running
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

A task of another kind is lost the same way if it is still running the config's `kill_timeout`
after its hard stop, 1 second unless set:
an async function that swallows every interruption, or a process task whose child has not
started yet, which is killed once it has.

A function that sees its stop and returns ends with its result. A `StopIteration` from a task
becomes a `RuntimeError` caused by it, as in a coroutine.

Refused with `RuntimeError`:
- `wait()` or `join()` in a coroutine while the task runs, on the runtime's loop or any other:
  it would block that loop (`await t` and `await t.ajoin()` are for there). One rule for every
  call that blocks: `Chan.send()` and `recv()`, `Pool.spawn()`, `Runtime.flush()` and
  `shutdown()` refuse the same way, and each has an async form. A task that has ended is still
  collected there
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
| `lg` | the task's logger: the runtime's own, shared by every task, or one derived with `derive_lg` |
| `stop` | the task's `StopSignal` |
| `spawn()` | spawns a task on the runtime this one runs on, as `Runtime.spawn()`: the new task is a peer, which this task's end or stop does not stop. One spawned in a `Scope` on `this_task()` is stopped with this task, and waited for as the scope closes. In a task of a `Scope`, the new task is in that [scope](#scope) too. In a process task's child it spawns on a runtime of the child's own, made on the first spawn: thread and async tasks, which stop with the process task and are waited for as its call ends. A `GLOBAL` or `ISOLATED` task is spawned by the main runtime, and runs on once the child has ended unless spawned through a `Scope` made there (see [Processes](#processes)) |

`TaskContext` exposes only `spawn()` of its runtime, never `shutdown()` or `start()`: a task
cannot shut down the runtime it runs on. `Spawner` is the protocol a `Runtime`, `this_task()`, a
`Scheduler` and a `Scope` satisfy; code that only starts tasks takes a `Spawner`:

```python
from appinfra.runtime import Scope, Spawner, this_task


def start_workers(spawner: Spawner, jobs: Chan[int]) -> list[Task]:
    return [spawner.spawn(worker, jobs, name=f"worker-{i}") for i in range(4)]


start_workers(rt, jobs)  # they stop with the runtime

with Scope(this_task()) as scope:  # in a task: they stop with it
    start_workers(scope, jobs)
    feed(jobs)  # the task's own work; leaving the block stops the workers
```

`spawn(..., derive_lg="worker")` derives a logger named `<runtime lg>/worker` for the task. The
logger factory keeps every derived logger: a suffix tasks share is one logger however many use it,
a suffix of each task's own (its id, say) adds one per task. The caller picks the suffix, and owns
a clash with another logger's name. A process task derives it in its child.

A task on a thread or the loop runs in a copy of its spawner's `contextvars`, as
`asyncio.create_task()` and `asyncio.to_thread()` do: it sees the spawner's values, and what it
sets stays its own. A process task's child starts with a fresh context (see Processes).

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
`for job in jobs:`, outlasts its `cancel()`, and `shutdown()` declares it lost.

A thread task cannot be interrupted: it checks its stop, waits on it, or gives it to its channel
waits. A loop task is also cancelled, with `CancelledError` at the `await` it is parked on, once,
so its plain `await jobs.arecv()` ends all the same.

- `set()` ends the waits on the signal and does nothing else. `cancel()` is what stops a task,
  and a `Scope` what stops several together
- a wait for a slot, in a `Pool` or a `Group` with a limit, takes no `stop=`: it ends with the
  calling task's stop by itself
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
- `Runtime.shutdown()` still ends it: one that has not returned by the timeout is interrupted,
  as by `kill()`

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

With `Task.on_end()` it holds one outcome for every reader: whichever settles it first, the task's
end or the code that gives up at a deadline. A task that ends just after `join()` times out can
still settle it first:

```python
ended = Promise[int]()


def settle(end: TaskDone) -> None:
    if end.error is not None:
        ended.fail(end.error)
    else:
        ended.settle(end.result)


task.on_end(settle)
task.cancel()
if not task.join(5.0):
    ended.fail(TimeoutError("gave up"))  # ignored if the task's end settled it first
```

### Spawn options

**`name=`** names the task: its thread, asyncio task or child process (`appinfra-rt-7-db`),
the `task_name` field of its log records, and its `TaskDone`.

**`done=`** takes a `Chan`, local or process. The task is detached, and its end is sent there as
a `TaskDone`, so one receiver learns of the ends of many tasks:

```python
done = Chan[TaskDone](len(urls))
for url in urls:
    rt.spawn(fetch, url, name=url, done=done)
for _ in urls:
    end = done.recv()  # TaskDone(task_id, name, result, error, overdue)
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

The ending task never waits for room: an end that finds the channel full is sent from the loop once
there is room, and an end on a closed channel is dropped. `shutdown()` waits for the ends still
on their way, for the rest of its timeout; one still waiting then is dropped, with a warning, so a
channel nobody receives on any more is closed first. A Chan in the runtime's own process gets the
end as is, its result the object the task returned. A Chan homed in another process, through a
child's proxy of it, gets the end as it was when the task ended; an end that does not survive a
pickle round trip arrives with a `RuntimeError` naming why, in place of its result and error. A
child's own runtime can report its tasks' ends this way on a Chan of the parent.

### Stopping

`Runtime.shutdown(timeout=None)` tells every task to stop, waits up to `timeout` for them (the
config's `stop_timeout`, 5 seconds, when `None`), hard-stops those still running as `Task.kill()`
does, and closes the runtime. A process task still running at the timeout is sent SIGKILL at
once. A task its hard stop did not end is [lost](#the-task-handle), with a warning: a thread at
once, any other `kill_timeout` later. Nothing is raised for it, and the runtime is closed all the
same. Leaving a `with Runtime(lg) as rt:` block calls it. A runtime left running is shut down
at interpreter exit, the same way.

`Runtime.flush(timeout=None)` clears out the tasks that were told to stop, while the runtime
keeps running. It waits up to `timeout` for them (the config's `stop_timeout` when `None`), then
hard-stops those still running, as `Task.kill()` does; `flush(0)` hard-stops at once. A task that
ended on its hard stop is logged as a warning. One still running `kill_timeout` after it is lost, a
thread at once. Tasks not told to stop are left alone.

Both block their caller, so both raise `RuntimeError` in a coroutine, on any event loop. There,
`await rt.aflush(timeout)` and `await rt.ashutdown(timeout)` do the same while the loop runs on,
and `async with Runtime(lg) as rt:` is the block to use. A task on the runtime's own loop cannot
await `ashutdown()`: that is the loop the shutdown stops.

```python
for t in batch:
    t.cancel()
rt.flush(5.0)  # each has ended: by itself, by its hard stop, or lost
```

### Configuration

Every setting has a default; `Runtime(lg)` takes them all. `Config` overrides them in code, and
`Factory` builds a runtime by name from a runtime section, an app config's `runtime`:

```python
from appinfra.runtime import Config, Factory, ProcessConfig, Runtime

rt = Runtime(lg)  # forkserver, a 5 s stop
rt = Runtime(lg, Config(process=ProcessConfig(method="spawn"), stop_timeout=10.0))

# The defaults, logging as runtime
rt = Factory(lg).create()

# The section's compute entry, logging as runtime/compute
rt = Factory(lg, config.runtime).create("compute")
```

```yaml
runtime:
  default:            # what Factory.create() with no name builds; the defaults if left out
    process:
      method: forkserver
  compute:
    process:
      method: spawn   # forkserver or spawn
      logs: thread    # thread or rt-io
    stop_timeout: 30s # seconds, or a duration: 500ms, 2s, 1m30s
    kill_timeout: 2s
```

| Key | Default | Meaning |
|-----|---------|---------|
| `process.method` | `forkserver` | how a process task's child starts: `forkserver` forks it from a server that imported the runtime once; `spawn` starts a fresh interpreter. `fork` is refused: a running runtime has threads |
| `process.logs` | `thread` | where the records the children log are handled: `thread`, on one thread of the runtime's, started once a child logs; `rt-io`, on the runtime's I/O thread, which then waits for the logger's handlers, and every child's channels with it |
| `process.task_ids` | `1024` | how many task ids a child takes from the root runtime at a time, for the tasks it spawns: one request to the root per range |
| `stop_timeout` | `5s` | how long `shutdown()` and `flush()` wait when given no timeout |
| `kill_timeout` | `1s` | how long a task has to end after its hard stop, before it is [lost](#the-task-handle); `0` loses it at once. A thread is lost at once whatever it is. It comes on top of a stop's timeout |

- a key left out keeps its default; an unknown key raises `ValueError`, so a misspelt one is not
  silently ignored; an unknown runtime name raises `KeyError` naming the known ones, all but
  `default`, which has the defaults when the section leaves it out
- the section is any mapping of names to runtime configs: a plain dict, or an app config's
  `runtime`; an app whose config may have none passes `config.get("runtime", {})`
- `INFRA_RUNTIME_<NAME>_<KEY>` overrides a key the config declares, e.g.
  `INFRA_RUNTIME_COMPUTE_PROCESS_METHOD=forkserver`, when the section given to `Factory` is loaded
  through `appinfra.config.Config` (an App's, `Config.from_path()`, `Config.from_spec()`), which
  applies the overrides as it loads; a plain mapping gets none. appinfra's own `etc/infra.yaml`
  declares a `default` runtime with every key, so `INFRA_RUNTIME_DEFAULT_...` works there out of
  the box
- `rt.config` is what a runtime was configured with. An application that also uses
  `appinfra.config.Config` imports it under another name: `from appinfra.runtime import Config as
  RuntimeConfig`

## Channels

`Chan[T](capacity)` is a one-way FIFO channel between tasks of either kind. A send waits while
`capacity` values are buffered; with capacity 0 a send waits for a receiver to take the value.
With capacity `None` the buffer has no bound and a send never waits: for senders that must not,
such as a callback or sync code on the event loop. Nothing then slows a fast sender down; its
values pile up until received. `len(ch)` tells the receiver how many wait, so it can decide what
a depth means: log it, alert, or slow its senders.

| Thread code | Coroutine | Meaning |
|-------------|-----------|---------|
| `ch.send(v, timeout=None, *, stop=None)` | `await ch.asend(v, timeout=None, *, stop=None)` | send, waiting for room |
| `ch.recv(timeout=None, *, stop=None)` | `await ch.arecv(timeout=None, *, stop=None)` | receive, waiting for a value |
| `for v in ch:` | `async for v in ch:` | receive until closed and drained |
| `ch.close()` | | end the channel |
| `len(ch)` | | values waiting to be received |

- `timeout=0` means do not wait (`TimeoutError` when the call would have to wait)
- after `close()`, a receive still gets the buffered values, then raises `ChanClosedError`; a
  send raises `ChanClosedError`. A value handed to a receiver that is cancelled before it resumes
  comes back to the channel: until it is back, or kept, a receive waits for it instead of
  raising
- `send()`, `recv()`, `asend()`, `arecv()`, `call()`, `acall()`, `select()` and `aselect()` take
  `stop=`, a [`StopSignal`](#stopsignal): the wait ends with `StoppedError` once it is set.
  Without it a wait goes on past a stop of the waiting task. One that need not wait completes
  either way, so a stopped task still drains what is there
- on an event loop's thread, `send()` and `recv()` take only `timeout=0`: coroutines await
  `asend()` and `arecv()`. A `send()` on an unbounded channel is allowed there with any timeout,
  as it never waits

### Select

`select(*cases, timeout=None, stop=None)` waits until one of several channel operations can
complete, completes exactly that one, and returns its position and the value received (`None` for
a send). Among cases ready at once, one is chosen at random. `aselect()` is the same in a
coroutine.

```python
from appinfra.runtime import ChanClosedError, ChanRecv, aselect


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
  Its calls go through the main process, which unpickles each value and pickles it again, so
  the value's classes must be importable there too
- `Chan(n, process=False)` stays in its home: handed to a process task, the task fails with a
  `TypeError` naming `process=False`; inside a value sent to another process, the receiver
  there fails with it, as with any value that cannot cross. For a channel meant to stay local,
  so that its crossing raises
- a close on any side closes the channel for all of them; the home exiting fails the calls of
  every proxy with `ChanClosedError`; a proxy's process exiting drops its waiting calls, and the
  values it already sent stay
- on an event loop's thread a proxy takes no sync call: coroutines `await asend()` and
  `arecv()`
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
most `limit` at once. The spawner is a `Runtime`, `this_task()`, a `Scheduler` or a `Scope`; each
task is the spawner's own, and stops as one. For a stop of the calling task to stop them, give the
group a scope of that task: `with Scope(this_task()) as scope:`, then `Group(scope)`.

```python
from appinfra.runtime import Group, this_task


def versions_of(names: list[str]) -> list[str]:
    g = Group(this_task(), limit=8)
    for name in names:
        g.spawn(lookup, name)
    return g.wait(timeout=30.0)  # results in spawn order
```

- `spawn(fn, *args, name=None, target=None, derive_lg=None)` adds a task and returns its
  `Task`; while `limit` tasks run, it waits for one to end first. `try_spawn()` returns `None`
  instead of waiting, and `await aspawn()` is `spawn()` in a coroutine
- `wait(timeout=None)` waits for every task and returns their results in spawn order; `await g`
  is the same in a coroutine, and `await asyncio.wait_for(g, timeout)` bounds it there: at the
  timeout it raises `TimeoutError`, and the tasks run on. A task spawned while it waits is
  waited for too, and a group that was waited for takes more tasks: a later wait gives every
  result again
- the wait joins the tasks, as `Task.wait()` does: a stop of the caller does not end it. On a
  `Scope` of `this_task()` that stop reaches the tasks, and the wait gives what they end with: a
  task that returns on its stop gives its result
- the first task to fail cancels the others as it ends, not at `wait()`, which raises its error
  once all have ended; `spawn()` raises `RuntimeError` from then on. A task that was stopped or
  lost is no failure: the others run on, and the wait raises its `StoppedError` or
  `TaskLostError` if nothing failed
- a task the spawner refuses to start fails that `spawn()`, not the group

A group keeps its tasks and their results until it is dropped, and each wait joins them all: it
is for a batch. For work that keeps coming, use a [`Pool`](#pool), which keeps nothing.

The group runs no task of its own: the limit is a `Pool` in front of the spawner, the wait joins
each task, and the failure is seen in each task's end.

## Scope

`Scope(spawner, *, name=None, timeout=None, owner=None)` holds tasks that must not outlive their
owner: `close()`, or leaving its `with` block, stops every task still running and waits for each
to end. The spawner is a `Runtime`, `this_task()`, a `Scheduler` or another `Scope`.

What a scope's task spawns through `this_task()` is in the scope too, and what that one spawns, at
any depth. A spawn on the runtime itself, `rt.spawn()`, or through a `Pool` or a `Scheduler` made
on it, is in no scope: that is how a task starts one that outlives the scope. A scope on a
`Scheduler`, or on a `Spawner` of the caller's own, holds only the tasks spawned through it. The
tasks of a scope are not tied to each other: one that is cancelled, fails or ends leaves those it
spawned running.

A scope made on another, or on `this_task()` in a task of another, is nested in it: its tasks are
the outer scope's as well, which stops them and waits for them. Closing the nested one leaves the
outer scope's other tasks running.

A scope with an owner is stopped with it: once the owner is cancelled or ends, every task of the
scope is cancelled, whichever task spawned it. The owner is the task whose `this_task()` the scope
is given, or the one passed as `owner=`: `Scope(sched, owner=this_task())`. The tasks are told and
no more: one that ignores its stop is killed by the close, or by whoever stopped the owner. A
scope on a `Runtime` or a `Scheduler` with no `owner=` has none: the close alone stops its tasks
together.

```python
from appinfra.runtime import Scope, this_task


def serve(listener: Listener) -> None:
    with Scope(this_task()) as scope:  # no connection outlives the server
        while not this_task().stop.is_set():
            conn = listener.accept()
            scope.spawn(handle, conn, name=conn.peer)
```

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None)` spawns through the
  spawner and returns its `Task`; it raises `RuntimeError` once the scope is closing, and
  `StoppedError` once its owner was stopped or has ended. It never waits, so a spawn racing a
  close is either refused or its task is waited for by the close, and one racing the owner's stop
  is refused or its task is cancelled. In one of its tasks, `this_task().spawn()` is refused the
  same way
- `name` is the name of each task spawned without one, also by the scope's tasks
- a process task's child spawns on a runtime of its own: what it spawns there stops with the
  process task, and a scope in the parent does not list it. What the child has the main runtime
  spawn, with `Target.GLOBAL` or `Target.ISOLATED`, is in the scope the process task is in. What
  a `Scheduler` job spawns `LOCAL` is its worker's, and what it spawns `GLOBAL` or `ISOLATED` is
  a job of its scheduler: neither is in a scope of the parent. A scope made in
  the child holds the child's tasks, those the main runtime spawns for it included
- a `Pool` bounds a scope from in front of it: `Pool(scope, 8).spawn(handle, conn)`, or one
  pool shared by several scopes, `pool.spawn(handle, conn, on=scope)`. What those tasks spawn
  through `this_task()` is in the scope too, but takes no slot. The wait for a slot comes first,
  then the scope spawns; a call whose turn comes once the scope has closed is refused, and its
  slot goes back. `Scope(pool)` raises `TypeError`: a scope's spawner must not wait
- a close from one of the scope's own tasks cancels every task, then raises `RuntimeError`: a
  task cannot wait for itself
- `tasks` are those still running, in spawn order. A task is dropped as it ends, so a scope keeps
  nothing of work that keeps coming
- `close(timeout=None)` cancels every task still running, then waits up to `timeout` for each:
  `True` once all have ended, `False` with the rest left in `tasks`, for a `kill()` say. `await
  aclose()` and `async with` are the same in a coroutine. The wait joins, as `Task.join()` does:
  an owner whose own stop has come still waits for its tasks, however often it is cancelled,
  and the cancel is raised once they have ended, as `asyncio.TaskGroup` does. An owner in
  `aclose()` or `async with` that is killed (`Task.kill()`) kills them and raises at once; a
  thread owner is declared lost, as any thread is, and its tasks, cancelled by the close, are
  not killed
- a close first waits for a spawn under way to return, and `timeout` does not cut that wait
  short. It is the spawner's own `spawn()`, which returns at once, except in a process task's
  child when it has to ask the root runtime for a range of [task ids](#configuration)
- leaving the `with` block closes with the scope's `timeout`, for ever when `None`, then kills
  each task still running: a process is sent SIGKILL, an async function is interrupted, and a
  thread is declared lost. A lost task has ended, and is dropped from `tasks`
- a failure stays with its task: the others run on, and the scope keeps no outcome. Wait on the
  `Task`, or pass `done=` to receive it

A `Group` is for a batch: it keeps results, and its first failure cancels the rest. A `Scope` is
for tasks that live as long as their owner, each on its own.

## Pool

`Pool(spawner, limit)` is a gate in front of something that spawns: a `Runtime`, `this_task()`
or a `Scheduler`, each a `Spawner`. At most `limit` of the tasks spawned through it run at once.
It runs nothing itself: each task is the spawner's own, returned unchanged, and `name`, `done`,
`target` and `derive_lg` go to the spawner as given.

```python
from appinfra.runtime import Pool, this_task

pool = Pool(this_task(), limit=8)
tasks = [pool.spawn(fetch, url) for url in urls]  # waits while 8 run
pages = [task.wait(timeout=30.0) for task in tasks]
```

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None)` has the spawner spawn
  the task, as its own `spawn()` does; while `limit` tasks run, it waits for one to end first,
  which is the backpressure. On an event loop's thread it raises `RuntimeError`: the wait would
  block the loop
- `on=` names another spawner for that one call, once the slot is taken: one pool then bounds
  the tasks of several [scopes](#scope), `pool.spawn(handle, conn, on=scope)`, each task
  ending with its own scope. A spawn that spawner refuses gives its slot back
- `await aspawn(...)` is `spawn()` for a coroutine, on any event loop
- `try_spawn(...)` never waits: it returns `None` at once if `limit` tasks run, and may be
  called from any thread
- the function may be a plain one, a coroutine function, or run in a process of its own,
  whatever the spawner takes
- a task holds its slot until it has ended, however it ends. The slot comes back as the runtime
  sees the end, not through code in the task: a process that was killed frees its slot as well.
  It is back by the time `join()`, `wait()` or `alive()` report the end; a spawn that takes it
  may still see the task alive for a moment. A [lost](#the-task-handle) task is the exception:
  it has ended, and keeps its slot until its function returns, so `limit` bounds what really
  runs
- the pool has no stop, close or wait of its own. A task is waited for, cancelled and stopped
  as any task of its spawner's is

The slots are a `Chan(limit)` holding one value for each free slot: a receive takes one, a send
gives it back. A slot handed to an `aspawn()` that was cancelled before it resumed is free again:
a channel returns a value its receiver left without.

## Scheduler

`Scheduler(rt, policy=SchedulerPolicy())` runs jobs in worker processes, each with a GIL and a
runtime of its own, so CPU-bound Python spreads over every core. The process that schedules only
coordinates: the home of every Chan its workers use and every child's link go through it, and
work holding its GIL would slow every worker down.

```python
from appinfra.runtime import Factory, Pool, Scheduler, SchedulerPolicy


def render(path: str) -> int:  # module level: a worker imports it
    ...


if __name__ == "__main__":
    with Factory(lg).create() as rt:
        policy = SchedulerPolicy()  # the default: a worker per core but one
        sched = Scheduler(rt, policy)
        # A scheduler refuses a job it has no slot for: the pool waits for one
        pool = Pool(sched, policy.max_workers * policy.sync_slots)
        tasks = [pool.spawn(render, path) for path in paths]
        frames = [t.wait() for t in tasks]
```

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None)` takes
  `Runtime.spawn()`'s arguments and returns a `Task` at once, a task of the scheduling
  runtime: `wait()`, `await`, `done=` as any. A job is `Target.GLOBAL` unless told otherwise:
  the policy picks its worker. `Target.LOCAL` raises `ValueError`, as a job never runs in the
  scheduling process: `rt.spawn()` runs a task there. The job's logger with `derive_lg` is
  `<runtime>/worker-<id>/<derive_lg>`, below the worker that runs it. As any task, a job is a
  peer of the task that spawned it and runs on past it, unless that task made the scheduler,
  which stops with it. A job in `Scope(sched, owner=this_task())` stops with the task that owns
  the scope. Its `cancel()` ends the `Task` at once if no worker has the
  job yet (queued, or `Target.ISOLATED` with its worker still starting): it never runs.
  Otherwise it tells the worker to stop the job, and the `Task` ends once the job has, as any
  task ends with its call, and with what the function did: its result, its error, or
  `StoppedError` if its stop ended it. A `cancel()` ends no job by force, a `Target.ISOLATED`
  one included; `kill()`, below, does
- a scheduler holds no job it has no slot for. It takes `max_workers` times the lane's slots
  (see [Policy](#policy)) jobs per lane, running or waiting for a worker, and `spawn()` raises
  `NoSlotError` for one more. A [`Pool`](#pool) in front, of as many slots, waits instead; of
  fewer, where jobs spawn jobs of their own, which take slots the pool does not count. A slot
  is free again once its job's function has ended, a [lost](#the-task-handle) job's included
- a job's own `this_task().spawn()` with `Target.GLOBAL` or `Target.ISOLATED` is a job of the
  same scheduler: placed on a worker, or given one of its own, and counted against the slots as
  any job. The `Task` it returns in the worker is waited for, cancelled and killed as any. With
  every slot taken, that `Task` ends with `NoSlotError`, raised where the job waits for it:
  jobs that each wait for a sub-job cannot hold every slot for good. `Target.LOCAL`, the
  default, runs the task in the job's own worker
- `target=Target.ISOLATED` gives the job a worker process of its own, as it gives a task of
  `Runtime.spawn()` one: started for it at once, outside `max_workers`, given no other job, and
  retired as the job ends. Its death fails that job alone. The policy sees it in `load()` as a
  worker with `dedicated` set and no free slot
- in its worker, a job is a task on the worker's runtime: a plain function on a thread there, a
  coroutine function on its loop. Its error comes back with the worker's traceback as a note
- a worker that dies fails the jobs it was running with `ProcessExitError`; the policy starts
  another as jobs need one
- a scheduler has no stop of its own: it stops with its runtime (`Runtime.shutdown()`), or, made in
  a task, with that task. `spawn()` raises `NotRunningError` from then on, and its workers are
  told to stop. A job no worker has yet fails with `StoppedError`: it never runs. A running job
  is told to stop by its worker: a coroutine function is cancelled unless it is `@uninterrupted`,
  a plain function sees its stop set. Its `Task` ends once its function has, with what the
  function did after being told: its result, its error, or `StoppedError` if the stop ended it.
  The scheduler ends no worker by force: one whose function ignores the stop runs until
  `Runtime.shutdown()` ends it, past its timeout, and that job's `Task` ends then, with
  `StoppedError`
- `kill()` on a job's `Task` hard-stops that one job in its worker, as it does a task of its
  kind: an interruption for a coroutine function; a plain function is told. A
  `Target.ISOLATED` job has its worker killed. A job no worker has yet ends at once. The `Task`
  ends once the function has
- a job still running `kill_timeout` after its kill is [lost](#the-task-handle): its `Task` ends
  with a `TaskLostError`, and a `job lost` warning is logged. The job keeps its slot, and its worker
  takes no more jobs: it ends the other jobs it has, and is killed once the lost ones are all it
  still runs, at once if there is no other. A `done` channel then hears how the job ended after
  all: with its function's outcome, or with its worker
- `load()` is a `SchedulerLoad` snapshot: the jobs queued per lane, and each worker's load

A job's function is pickled to its worker by name: it is defined at module level, and `spawn()`
refuses one that does not pickle, a lambda say. Its arguments are pickled too, through the
scheduling process: keep them small. A job given a path, a key or a [`Lazy`](#lazy) loads its data
in the worker; a job given the data has it copied through the one process every worker shares.

### Policy

What the scheduler decides is the policy's; how it carries the decisions out is the
scheduler's. `SchedulerPolicy` decides, by default:

| Method | Default answer |
|--------|----------------|
| `lane(fn)` | `SchedulerLane.ASYNC` for a coroutine function, else `SYNC` |
| `slots()` | per worker: `sync_slots` (1) sync jobs, which hold a core; `async_slots` (100) async jobs, which yield while they wait |
| `place(lane, load)` | the least busy ready worker with a free slot in the lane, the oldest of equals; `None` keeps the job queued |
| `start(load)` | up to `min_workers` (1), then one worker per job queued that no slot will take, up to `max_workers` (every core but one) |
| `retire(load)` | workers idle for `idle_timeout` (30 s) beyond `min_workers`, the newest first |
| `next_check(load)` | seconds until `retire()` may answer otherwise with no job coming or ending; 1 ms at least |

The counts are of the shared workers, `SchedulerLoad.shared`: a `Target.ISOLATED` job's worker
is the scheduler's to start and retire, and the default answers leave it out.

A policy of an application's own subclasses `SchedulerPolicy` and overrides what it decides
otherwise. Each method answers from the `SchedulerLoad` it is given, at once: it runs on the
runtime's loop thread, `lane()` on the spawning thread. A worker a policy retires gets no more
jobs, drains what it has, and exits; `place()` returning a worker without a free slot is refused.

A known limit: `place()` is given the job's lane and the load, never the job. A policy cannot
place by a job's function or its arguments, to keep the jobs of one key on one worker, say. The
one choice a job has is `target=Target.ISOLATED`, a worker of its own.

```python
class OneWorker(SchedulerPolicy):
    """Every job on one worker, however busy."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        ready = [w.id for w in load.workers if w.free(lane) > 0]
        return min(ready, default=None)

    def start(self, load: SchedulerLoad) -> int:
        return 0 if load.workers else 1
```

### Hooks

`Scheduler(rt, policy, hooks=...)` takes a `SchedulerHooks`, called in every worker process:
`on_worker_setup(worker)` as the worker starts, before it takes a job, and
`on_worker_shutdown(worker)` after its last job has ended, before it exits. `worker` is a
`WorkerInfo`: its `id`, `dedicated` for a `Target.ISOLATED` job's worker, and `stopping` when
it ends by a stop rather than retiring. A hook runs in the worker's main task, so it can start
work of its own there that every job of the worker reaches:

```python
from contextvars import ContextVar
from dataclasses import dataclass

from appinfra.runtime import (
    Chan,
    Factory,
    Scheduler,
    SchedulerHooks,
    WorkerInfo,
    this_task,
)


@dataclass
class Check:
    name: str
    ok: bool


MONITOR: ContextVar[Chan[Check]] = ContextVar("monitor")


def monitor(checks: Chan[Check]) -> None:
    stop = this_task().stop
    while True:
        check = checks.recv(stop=stop)  # until the worker stops
        ...


class Monitoring(SchedulerHooks):
    """One monitor task per worker, which every job there can send checks to."""

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        checks: Chan[Check] = Chan(None, process=False)
        this_task().spawn(monitor, checks, name="monitor")
        MONITOR.set(checks)


def fetch(url: str) -> None:  # a job: module level, so a worker imports it
    MONITOR.get().send(Check(url, ok=True))


if __name__ == "__main__":
    with Factory(lg).create() as rt:
        sched = Scheduler(rt, hooks=Monitoring())
        sched.spawn(fetch, "https://example.com").wait()
```

- a task a hook spawns with `this_task().spawn()` is the worker's own: it runs while the worker
  takes jobs and stops with the worker. One task or several, a thread or a coroutine, is the
  hook's choice. That is a `LOCAL` task, the default: with `Target.GLOBAL` or `Target.ISOLATED`
  the main runtime spawns it, as for any [process task](#processes), and it runs on after the
  worker. The same holds for what a job spawns
- a context variable `on_worker_setup()` sets is seen by every job the worker runs, sync or async
- a worker ends by retiring or by a stop: its scheduler stopping, with the runtime or the task
  that made it. On a stop, `on_worker_shutdown()` runs with the worker's stop set: a wait in it
  given that stop raises `StoppedError` at once, and the tasks the setup spawned are already
  stopping
- a scheduler takes one `SchedulerHooks`: several are one of the application's own that calls
  each in turn
- the worker takes no job until `on_worker_setup()` returns, and the scheduler starts none in its
  place: a setup that waits holds the worker's jobs back for as long
- `on_worker_setup()` raising fails the worker's start: no job runs on it, a `Target.ISOLATED`
  job fails with the error, and shared workers failing in a row stop the scheduler, as any
  worker that never becomes ready does. `on_worker_shutdown()` raising is logged; the worker
  exits as it would have. It is not called in a worker that was killed or failed (a job it could
  not take ends it, with other jobs still running), or one whose setup failed
- the hooks are plain functions, not `async def`: a setup with async work spawns an async task
  for it
- the hooks are pickled to every worker and called on that copy: what they set on themselves
  stays in that worker. They are fixed when the scheduler is made: it keeps a copy, which a later
  change to them does not reach
- `Scheduler()` raises `TypeError` for hooks that are `async def` or cannot be pickled

### Logging

The scheduler logs under its runtime's logger: its decisions on `<runtime>/sched` at trace level
(each job queued, placed and ended, each worker started, ready, retired and ended), each worker
and the jobs it runs on `<runtime>/worker-<id>`; a job spawned with `derive_lg="fetch"` on
`<runtime>/worker-<id>/fetch`. A runtime from `Factory` logs as `runtime`, or
`runtime/<name>` for a runtime other than the default: an app's `--log-topic` turns on the
scheduler's decisions alone.

## API Reference

| Name | Kind |
|------|------|
| `Runtime` | runs tasks: `start`, `spawn`, `flush`, `shutdown`, `config`, `lg`, `process_context`, context manager |
| `Config`, `ProcessConfig` | what a runtime is configured with: start method, logs, stop timeout |
| `Factory` | runtimes by name from a runtime section: `create(name)`, logging as `runtime` or `runtime/<name>`; `config(name)` |
| `Task` | the handle `spawn()` returns |
| `Target` | where `spawn()` runs a task: `LOCAL`, `GLOBAL`, `ISOLATED` |
| `TaskKind` | what a task runs as: `LOOP`, `THREAD`, `PROCESS` |
| `TaskProcess`, `ProcessDetail` | a process task's child, and its `pid`, `exitcode`, `alive` |
| `process_context()` | a multiprocessing context for what is shared with a child before any runtime exists |
| `Lazy` | a value built in the child from a factory's name and a picklable config: `resolve()` |
| `TaskDone` | `(task_id, name, result, error, overdue)`, sent on `done` and given to `Task.on_end()`'s function |
| `this_task()`, `TaskContext` | the current task: its `id`, `name`, `lg` and `stop`, and `spawn()` for tasks on its runtime |
| `Spawner` | the protocol of what spawns tasks: a `Runtime`, `this_task()`, a `Scheduler` or a `Scope` |
| `StopSignal`, `StoppedError` | a task's stop, given to a wait as `stop=`, and the error it ends the wait with |
| `Promise` | a value settled one time and waited for by any number of callers, in any process |
| `ProcessExitError` | a process task's child exited without an outcome; `exitcode` |
| `TaskLostError` | a task was still running after its hard stop: what it ended with, for the runtime; `task_id` |
| `Chan`, `ChanClosedError` | a channel, which can cross into process tasks unless made with `process=False`, and the error a closed one raises |
| `select`, `aselect`, `ChanRecv`, `ChanSend` | select and its cases |
| `Latest` | one value, the newest, read and waited on by any number of readers: `get`, `set`, `wait`, `awaited`, `follow`, `close` |
| `ChanReply` | the one answer to one request, carried with it: `answer`, `fail`, `wait`, awaitable; `Chan.call()` and `acall()` make one, send the request, and wait for its answer |
| `Correlator`, `ChanResponseError` | request and reply by key over a caller's message stream, and a failed reply's error |
| `Group` | tasks spawned and waited for together, at most `limit` at once: `spawn`, `try_spawn`, `wait` |
| `Scope` | tasks that end with their owner, stopped and waited for at close, killed past the `with` block's `timeout`: `spawn`, `tasks`, `close`, `aclose`, context manager |
| `Pool` | a gate in front of a spawner, at most `limit` of its tasks at once: `spawn`, `aspawn`, `try_spawn` |
| `Scheduler`, `NoSlotError` | jobs in worker processes: `spawn`, `load`; the error for a job it has no slot for |
| `SchedulerPolicy`, `SchedulerLane`, `SchedulerLoad`, `WorkerLoad` | what a scheduler decides, and the snapshot it decides from: `lane`, `slots`, `place`, `start`, `retire`, `next_check` |
| `SchedulerHooks`, `WorkerInfo` | what a scheduler calls in each worker process: `on_worker_setup`, `on_worker_shutdown`; the worker's `id`, `dedicated` and `stopping` |

## Known Issues

- **In very rare cases, a forked process hangs on a `StopSignal`.** The fork has to come while a
  runtime runs (see [Processes](#processes)), within the microsecond or so that another thread
  holds the signal's lock. A later wait on that signal in the child then blocks for good, whatever
  its `timeout`. The `spawn` and `forkserver` start methods are not affected

## See Also

- [Runtime examples](../../examples/13_runtime/) - Tasks and channels, in one process and across
  processes, run as scripts
