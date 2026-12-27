# Runtime: Scheduler

Part of the [Runtime](../runtime.md) reference.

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

A runtime from [`Factory`](../runtime.md#configuration) starts with one of its own:
`Factory(lg).runtime()` spawns what is given no target on it, as `rt.spawner`.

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
  another process, a service restarted. A [lost](tasks.md#lost-tasks) task counts until its call has
  ended, or its worker
- tasks that are to wait for room are spawned through a [`Pool`](scopes.md#pool) in front:
  `Pool(sched, limit=N)`, with N no higher than the scheduler's own limit
- a known limit: the scheduler's tasks, their stops and outcomes, and its workers' reports reach its
  own task on unbounded channels, sent without waiting
  ([`post()`](channels.md#channels-across-processes)). Nothing slows their senders to its pace: a
  scheduler that falls behind, its process or its loop busy, holds the backlog in memory, with no
  bound
- in a worker, `this_task().spawn()` spawns on the same scheduler, unless the target is `LOCAL` or
  the runtime has [a spawner of its own](#the-runtimes-spawner): see
  [What a child spawns](processes.md#what-a-child-spawns)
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
- a task still running `kill_timeout` after its kill is [lost](tasks.md#lost-tasks): its `Task` ends
  with a `TaskLostError`, and a `task lost in its worker` warning is logged with its `task_id`
  and `worker`. Its worker takes no more tasks: it ends the other tasks it has, and is killed once
  the lost ones are all it still runs, at once if there is no other. A `done` channel then hears
  how the call ended after all: with its function's outcome, or with its worker
- `load()` is a `SchedulerLoad` snapshot: each worker's load, and when it was taken

A function spawned on a scheduler is pickled to its worker by name: it is defined at module level.
The function and its arguments are pickled once, by `spawn()`, which raises `TypeError` for a call
that does not pickle (a lambda, a lock) or is longer than a frame. A change the caller makes to the
arguments after `spawn()` is not what the task gets. The call is restored in the worker as the task
starts: one that does not restore there fails that task, and the worker serves on. The call goes
through the scheduling process: keep it small. On a scheduler with `kind=TaskKind.PROCESS` they
cross twice more: into the scheduler's process, and from it to the worker over a link of the two;
each task is handed to it with one local round trip, so very short tasks run at a lower rate there
than on the other kinds. A task given a path, a key or a [`Lazy`](processes.md#lazy) loads its data
in the worker; a task given the data has it copied through the one process every worker shares.

## Policy

What the scheduler decides is the policy's; how it carries the decisions out is the
scheduler's. `SchedulerPolicy` decides, by default:

| Method | Default answer |
|--------|----------------|
| `lane(fn)` | `SchedulerLane.ASYNC` for a coroutine function not marked [`@sync_lane`](tasks.md#sync_lane), else `SYNC` |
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
is the scheduler's to start and retire, and the default answers leave it out.

A `SchedulerLoad` has a `WorkerLoad` for each worker, those retiring left out: in `workers`, and
without the dedicated ones in `shared`. Its `now` is when it was taken, in `time.monotonic()`
seconds.

| `WorkerLoad` | Meaning |
|--------------|---------|
| `id` | the worker's id, which `place()` and `retire()` answer with |
| `ready` | whether its process has started and runs tasks |
| `running` | how many tasks it has per lane, those it is given while it starts included |
| `busy` | how many it has in all |
| `idle_since` | since when it has had no task, on the clock of `now`; `None` while it has one, and it may be `None` until the worker is `ready` |
| `dedicated` | whether it was started for one `Target.ISOLATED` task, which alone runs on it |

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

## The runtime's spawner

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
process, a process task's child and a worker of any scheduler: the spawner places every `SCHED`
task, and the main runtime starts every `ISOLATED` one (see
[What a child spawns](processes.md#what-a-child-spawns)).

- `start()` calls `spawner` with the runtime. It returns a `Scheduler` made on that runtime:
  anything else raises `TypeError`, and one of another runtime or in a [`Scope`](scopes.md#scope),
  which would stop it before the tasks it places, `ValueError`. Whatever it raises, `start()`
  raises, the runtime ended, `cancel().join()`. That join blocks, so in a coroutine `start()` raises
  `RuntimeError` before it calls `spawner`: `async with` starts the runtime there. While `spawner`
  runs, a spawn that is `SCHED`, given or by default, raises `RuntimeError`, in every process of the
  runtime. `rt.spawner` is what it returned, and `None` without one
- a task for the spawner is pickled, in the main process too: `spawn()` raises `TypeError` for a
  function that does not pickle, a lambda say. `target=Target.LOCAL` runs that one
- another `Scheduler` of the runtime places the tasks spawned on it, and not what those spawn. A
  `Pool` spawns on what it was made on: the tasks of `Pool(rt, 8)` are the spawner's to place. A
  task in a [`Scope`](scopes.md#scope) is in that scope wherever it runs, and so is what it spawns
- `rt.cancel()` stops the tasks it places as any other, but not the spawner nor its workers:
  `rt.join()` ends those once every task has ended ([Stopping](stopping.md#stopping-a-runtime)), and
  until then a worker that dies is still replaced. `rt.kill()` ends them with the tasks. Any other
  `Scheduler` made on the runtime is a task like any other, and is stopped with them
- `rt.spawner.cancel()` stops the spawner itself. Once it has stopped, a spawn that is its to
  place fails with `NotRunningError`, and no other process takes the task: `spawn()` raises it in
  the main process, with the spawner's error as its cause; the `Task` fails with it elsewhere

## Logging

The scheduler logs under its runtime's logger: its decisions on `<runtime>/sched` at trace level
(each task submitted, placed and ended, by its `task_id`, the id of its `Task`; each worker started,
ready, retired and ended), each worker and the tasks it runs on `<runtime>/worker-<id>`; a task
spawned with `derive_lg="fetch"` on `<runtime>/worker-<id>/fetch`. A runtime from `Factory` logs
as `runtime`, or `runtime/<name>` for a runtime other than the default: an app's `--log-topic`
turns on the scheduler's decisions alone.
