# Runtime Examples

Concurrency patterns on `appinfra.runtime`: tasks on threads, on the runtime's event loop and in
processes of their own, and channels between them. Each script runs its examples in order, one
function per pattern. See the [Runtime API reference](../../docs/api/runtime.md).

## `tasks.py`

The lifecycle of tasks.

| Pattern | What it shows |
|---------|---------------|
| spawn and join | start a task, wait for its result |
| wait for all | start several tasks, await each from a coroutine |
| done channel | every task reports its end on one channel, in the order they end |
| error group | tasks in one Scope; the first error stops the rest |
| cancellation tree | cancelling a task stops the tasks of its `Scope` |
| deadline | a timer task cancels the work when time runs out |
| for-select loop | a worker selects over its jobs and a quit channel |
| heartbeat | the supervisor selects over heartbeats, the result and a timeout |
| own spawner | a class with a typed `spawn()` goes wherever a `Spawner` does |

```bash
python tasks.py
```

## `channels.py`

Patterns built on `Chan` and `select`.

| Pattern | What it shows |
|---------|---------------|
| ping-pong | an unbuffered hand-over between two sides |
| queue | a buffered channel; values come out in order |
| generator | a task produces values and closes; the caller ranges over them |
| pipeline | stages joined by channels, thread and loop tasks alike |
| fan-out, fan-in | workers read one input; their outputs merge with select |
| worker pool | fixed workers, a jobs channel and a results channel |
| semaphore | a buffered channel of slots bounds concurrency |
| timeout | wait for a reply, but only so long |
| non-blocking | `timeout=0` sends and receives |
| or-done | read until the stream ends or a quit channel closes |
| rate limiting | a ticker task paces requests |

```bash
python channels.py
```

## `processes.py`

Chans across processes: a `Chan(n)` handed to a process task, used there as here.

| Example | What it shows |
|---------|---------------|
| from a child | a child sends, the parent receives until the child closes |
| request and reply | each request carries the Chan its reply comes back on |
| a child's task ends | a child's own tasks report their ends on the parent's Chan with `done=` |
| select in the home | a Chan handed to a child, in select next to one that never left, in its home |
| between two children | Chans made in one child, used in another; the parent hands them on once |

```bash
python processes.py
```

## `scheduler.py`

CPU-bound tasks in worker processes, one core each: the runtime from `Factory(lg).runtime()`
starts with a `Scheduler` of its own, which takes every task spawned with no target and starts a
worker per task, up to every core but one, and the process running the script only coordinates. A
`Pool` in front makes the tasks past one per worker wait. Watch `htop` while it runs.

| Flag | What it sets |
|------|--------------|
| `-n`, `--tasks` | tasks to run; those past one per worker wait their turn |
| `-s`, `--seconds` | CPU seconds each task burns |
| `-l trace` | every scheduling decision, logged on `runtime/sched` |

```bash
python scheduler.py -n 64 -s 2
```

## `scheduler_kinds.py`

A `Scheduler`'s own task on the runtime's loop, the default, on a thread of its own with
`kind=TaskKind.THREAD`, or in a process of its own with `kind=TaskKind.PROCESS`. The same four
tasks run on a scheduler of each kind while a coroutine blocks the loop: on the loop they end
once the loop is free again, on a thread or in a process at once.

| Flag | What it sets |
|------|--------------|
| `-s`, `--seconds` | seconds the loop is held |
| `-l trace` | every scheduling decision, logged on `sched-<kind>` |

```bash
python scheduler_kinds.py -s 3
```

## `fanout.py`

One coroutine, a task in a worker, spawns coroutines that compute with `Target.SCHED` and awaits
them: in a worker, `SCHED` is the `Scheduler`'s, whose default policy gives each task, async
ones too, a worker of its own, so the cores work at once while the spawner waits. A coroutine
that computes holds its worker's loop: packed into one worker, the tasks would run one after
another.

| Flag | What it sets |
|------|--------------|
| `-n`, `--tasks` | tasks to spawn, and the workers the scheduler may start |
| `-s`, `--seconds` | CPU seconds each task burns |
| `-l trace` | every scheduling decision, logged on `runtime/sched` |

```bash
python fanout.py -n 10 -s 5
```

## `ctrl_c.py`

Ctrl-C on five services in a dependency graph, one in each place a service runs: a process of its
own, the runtime's event loop, a `Scheduler` worker and a thread. Press Ctrl-C at any time: the
terminal's signal reaches the main process alone, and the services stop in reverse dependency
order, wherever each runs. Press it again while they stop, and what still runs is killed.

| Flag | What it sets |
|------|--------------|
| `--auto S` | sends the Ctrl-C itself after `S` seconds, as a terminal does |
| `--twice` | with `--auto`, a second Ctrl-C a second later |
| `-l debug` | the services' work too, logged every second |

```bash
python ctrl_c.py
```

## `app_services.py`

An App whose builder declares its runtime and two services: the App starts them before its tool
runs, and stops them in reverse dependency order once the tool returns or on a Ctrl-C. A second
Ctrl-C kills what still runs.

| Flag | What it sets |
|------|--------------|
| `--seconds S` | the tool returns after `S` seconds, in place of running until Ctrl-C |
| `-l debug` | the services' work too |

```bash
python app_services.py
```

## `fastapi_app.py`

An App that serves HTTP beside its other services: `ServerBuilder.build_service()` makes the server
a service, declared with `with_service()`. Its route reads what one service counts, and another
calls that route every second. Ctrl-C stops the caller, then the server, then the counter. Needs
the `fastapi` extra.

```bash
python fastapi_app.py
curl http://127.0.0.1:25445/ticks
```

## `service_jobs.py`

A service that runs many tasks and handles those that go wrong. A `Services` restarts a service
whose own `run()` failed, never for a task under it: the service spawns its jobs in a `Scope` of
its own, takes how each ended from one done channel, and decides.

| Job | What the service does |
|-----|-----------------------|
| ends with a result | logs it |
| fails | tries it again, and gives up after the third time |
| runs out of time | cancels it |
| ignores its stop, and is lost | logs it, and starts no second one beside its thread |

```bash
python service_jobs.py
```
