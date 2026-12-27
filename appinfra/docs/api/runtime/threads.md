# Runtime: Threads

Part of the [Runtime](../runtime.md) reference.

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
| the I/O thread (`appinfra-rt-io`) | the runtime's own code; the caller's log handlers and pickle methods, and what decides on a cancel or a spawn from another process (see [The I/O thread](#the-io-thread)) | the runtime's blocking calls raise |
| the log thread (`appinfra-rt-log`) | the logger's handlers, for the records of child processes | the runtime's blocking calls raise: a handler waiting on a child could wait for the child's own log call. A slow handler delays those records, the end of every process task whose records wait behind them, and, once a child's log socket is full, that child's log calls. A thread of this process that logs meanwhile waits for the handler's lock, the I/O thread included |

The runtime has no callbacks: nothing that happens is delivered to a function of the caller's, but
for a `Scope`'s [`on_cancel()`](scopes.md#when-each-task-is-told-to-stop), which says when each task
is told of a cancel. A task's end is waited for (`wait()`, `join()`, `await`), or received on a
`done=` channel, in a task; a stop is seen on `this_task().stop`; a value is received from a `Chan`.
Besides its tasks and `on_cancel()`, the runtime runs what the caller defined or configured for it:
the methods of a `Scheduler`'s [policy](scheduler.md#policy), the `give()` of a
[`TimeoutPolicy`](stopping.md#a-cancels-timeout), the pickle methods of a value that crosses between
processes, and the logger's handlers, on whichever thread logs.

## What runs

In its process a runtime runs a few threads whatever the number of its tasks: the I/O thread,
the event loop's thread from the first async task on, and the log thread from the first process
task on. Each task adds this, and no more, for as long as it runs:

| Task | Threads | Coroutines on the event loop |
|------|---------|------------------------------|
| an async task | none | its own: its function's, and those of what it awaits |
| an async task marked [`@sync_lane`](tasks.md#sync_lane) | one, held while it runs; its plain calls run there | as an async task |
| a sync task | one, its own | none |
| an async task, in a [call](tasks.md#calling-either-kind) of an async function | none | its own, and the called function's |
| the same, the call `uninterrupted` or of an `@uninterrupted` function | none | its own, one that waits for the call, and the called function's, which runs as an asyncio task of its own |
| an async task, in a call of a plain function | one, the call's | its own, and one that waits for the call |
| a task with `Target.ISOLATED`, or on a `Scheduler`'s process workers | none: it runs in its child | none |

So 100 sync tasks run on 100 threads besides those few, and 100 async tasks on none besides
them. A `Scheduler` whose own task runs as a thread has that thread, whatever the number of its
tasks.

## The I/O thread

One per runtime: started with each runtime in the main process, and with each process task's
child. It delivers everything that crosses between processes:
- the values of a `Chan` or `Promise` handed to a process task, in both directions
- a process task's end and outcome, and a `Scheduler`'s tasks and their outcomes
- a stop or a kill on its way to a child, and what a child asks of the main runtime
- the timers the runtime itself sets: a kill's `kill_timeout`, the timeout of a wait made from
  another process

It is the runtime's own, but three kinds of the caller's code run on it:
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
- **decisions**: a `Scope`'s [`on_cancel()`](scopes.md#when-each-task-is-told-to-stop) and a
  `TimeoutPolicy`'s [`give()`](stopping.md#a-cancels-timeout), for a cancel that comes from another
  process, and a `SchedulerPolicy`'s [`lane()`](scheduler.md#policy), for a task another process
  asks for. Each answers at once, and waits for nothing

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

## Work that holds the GIL

The I/O thread is a Python thread, and Python has no thread priorities: while other threads of its
process keep the GIL from it, the process delivers nothing between processes. A task whose cancel
is held up past its timeout is killed, or lost, though it would have stopped in time. Another
process can be held up too: one handed a `Chan` homed in the busy process (see
[Channels across processes](channels.md#channels-across-processes)).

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

## When a thread of the runtime's dies

The I/O thread and the log thread run the caller's code guarded: a pickle method or a log handler
that raises an `Exception` is logged, and the thread goes on, as a log call does in one process.
One that raises a `BaseException` past it, such as `SystemExit`, or a fault in the runtime's own
code, ends the thread. Nothing restarts it: the runtime fails, as a function does on an exception.

- every task is cancelled, as `cancel()` does unless a cancel or a kill came first, from a thread
  of its own (`appinfra-rt-fail`), and the failure is logged as an error. One still running past
  its time is lost, also if nothing calls `join()`. As after a `cancel()`, the runtime's
  [spawner](scheduler.md#the-runtimes-spawner) and its workers run until `join()` ends them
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

## Deadlocks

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
[`PoolFullError`](scopes.md#pool) once it is full. A larger `capacity` only bounds how many wait;
those can still wait for good.

A `Scheduler` makes no task wait for another to end: one past [its limits](scheduler.md#policy)
fails instead.

**A finalizer calls nothing of `appinfra.runtime`**, not even what returns at once elsewhere, such
as a task's `detach()` or a `Promise`'s `settle()`. A finalizer is a `__del__`, a
`weakref.finalize()` callback, or the cleanup of a generator dropped part-way. Python may run it in
the middle of another call into the runtime, a spawn or a send say, where its own call waits for
good, and every later one with it. Two things follow:

- a generator with a `with Scope(...)` block, which cancels and joins as it ends, is closed by
  whoever iterates it: `with contextlib.closing(rows()) as it:`
- a finalizer with a task to stop leaves that to a task: it puts it on a `queue.SimpleQueue`, whose
  `put()` is safe there
