# Runtime: Scopes, groups and pools

Part of the [Runtime](../runtime.md) reference.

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
level down (see [A cancel's timeout](stopping.md#a-cancels-timeout)), a cancel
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

### What a scope does

- a spawn in it raises `StoppedError` once a cancel or kill has reached the scope, its own or its
  owner's, or once its owner has ended with no task left in it. It waits for nothing but, in a
  worker or a process task's child, the main process's answer (below), so a spawn racing a cancel,
  or its owner's end, is either refused or its task is cancelled with it, and waited for by a
  `join()`. In one of its tasks, `this_task().spawn()` is refused the same way, which ends that
  task, cancelled, as stopped, or as failed if an `on_cancel()` has
  [not told it yet](#when-each-task-is-told-to-stop)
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

- `spawn(fn, *args, name=None, done=None, target=None, derive_lg=None, scope=None)` has the spawner
  spawn the task, as its own `spawn()` does, and never waits, in any thread or coroutine. While
  `limit` tasks run, the task is pending: made and registered with the runtime, launched in spawn
  order as a slot frees. It is [placed](tasks.md#when-a-task-is-placed) once launched:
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
  which holds a slot meanwhile: see [Deadlocks](threads.md#deadlocks)
- a pool in front of a `Scheduler` with [limits](scheduler.md#policy) has a `limit` no higher than
  theirs, `max_workers` times the limit in each: a task launched past those ends with
  `SchedulerFullError`
- the function may be a plain one, a coroutine function, or run in a process of its own,
  whatever the spawner takes
- a task holds its slot until it has ended, however it ends. The slot comes back as the runtime sees
  the end, not through code in the task: a process that was killed frees its slot as well. It is
  back by the time `join()`, `wait()` or `alive()` report the end; the task it launches may still
  see the one before alive for a moment. A [lost](tasks.md#lost-tasks) task is the exception: it has
  ended, and keeps its slot until its function returns, so `limit` bounds what really runs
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
