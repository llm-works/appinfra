# Service Module

Long-lived services, and the manager that runs them on an `appinfra.runtime` spawner.

## Overview

- **One entry point**: `Services.spawn()` takes services in any order, from any thread, and runs
  each as one task
- **Dependency ordering**: a service starts as soon as the services it depends on run
- **One manager**: a single task starts and stops every service, acting on one message at a time;
  nothing else uses its records, so nothing locks them
- **Any spawner**: services run on the runtime itself, or on a `Scheduler`'s worker processes
- **Health checks without a task per service**: one monitor per `Services`, or per worker of a
  `Scheduler`, probes the services starting there

## Architecture

| Piece | Responsibility |
|-------|----------------|
| `Service`, `AsyncService`, `ScheduledService` | What to run: `setup()`, `run()`, `teardown()` |
| `Services` | Takes services in, starts each on its spawner once its dependencies run, stops them in order |
| `Handle` | A spawned service, as its caller holds it: state, `healthy()`, `result()`, `stop()` |
| `WorkerHooks`, `HealthConfig` | The health monitor in each `Scheduler` worker, and how it probes |

Each service is one task of the spawner given as `on`: an [`appinfra.runtime`](runtime.md)
`Runtime`, or a `Scheduler`, which places the task in a worker process. The task is spawned once the
service's dependencies run; a child's, which its parent's run spawns, is there at once and waits
for them. It runs the service's lifecycle in order: it calls `setup()`, then `run()`, waits for the
children its run spawned, then calls `teardown()`. A stop only signals the task; the task ends the
lifecycle.

## Quick Start

```python
from appinfra.log import Logger
from appinfra.runtime import Runtime
from appinfra.service import Service, Services


class Database(Service):
    def __init__(self, lg: Logger):
        self._lg = lg

    @property
    def name(self) -> str:
        return "database"

    def run(self) -> None:
        self._lg.info("service started")
        self.stopping.wait()  # until stopped


class Api(Service):
    def __init__(self, lg: Logger):
        self._lg = lg

    @property
    def name(self) -> str:
        return "api"

    @property
    def depends_on(self) -> list[str]:
        return ["database"]

    def run(self) -> None:
        self.stopping.wait()


if __name__ == "__main__":
    lg = Logger(name="app")
    with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=5.0) as services:
        api = services.spawn(Api(lg))  # waits: "database" is not running yet
        services.spawn(Database(lg))  # starts; api starts once it is RUNNING
        api.healthy(timeout=10.0)
        # ... services are running ...
    # Leaving the block stops api, then database
```

## Services

A `Service` implements `run()`, which holds its thread until the service is stopped, or until its
work is done and it returns its result. A `ScheduledService` implements `tick()` instead: its
`run()` calls `tick()`, then waits `interval` seconds, until stopped. An `AsyncService`'s `run()`
is a coroutine, run as a task on an event loop.

| Class | Implement | Runs on |
|-------|-----------|---------|
| `Service` | `run()` | a thread of its own |
| `ScheduledService` | `tick()`, `interval` | as `Service`; an exception from `tick()` fails the service |
| `AsyncService` | `async def run()` | the event loop of the process it runs in |

- `name` is unique among the services in `Services`; `depends_on` names the services that must be
  `RUNNING` before this one starts.
- `setup()` and `teardown()` run on the service's task, before and after `run()`; an
  `AsyncService`'s are coroutines too (`async def`), and a plain function is refused with
  `TypeError`. `teardown()` follows `run()` however it ended. A failure in `setup()` fails the
  start with a `SetupError`, caused by it; a failure in `teardown()` is logged on the service's
  logger, and the outcome of `run()` stands. A `setup()` that raises, on a failure or as a stop
  ends a wait in it, is not followed by `teardown()`.
- A wait on a `Chan` in the `teardown()` of a service that was stopped raises `StoppedError` at
  once, as any in a stopped task does.
- `is_healthy()`, if overridden, decides when a started service is `RUNNING`: see
  [Health](#health). Without it, a service is `RUNNING` once `run()` starts.
- `self.stopping` is the run's `StopToken`, set when the service is to stop. A run that returns
  after it is set ends `STOPPED`, whatever it returned. It is also set once `run()` has ended by
  itself, before `teardown()`, which can therefore join a thread that waits on it.

### Stopping a service

A stop sets the token, the equivalent of SIGTERM; the service stops itself:

- **A synchronous `run()`** blocks on `self.stopping.wait()` or checks `self.stopping.is_set()`
  between units of work. A call that does not see the token (a socket's `accept()`) gets a timeout,
  and the run checks the token between attempts.
- **A `ScheduledService`** stops between ticks: a long `tick()` delays its stop by that long.
- **An `AsyncService`** is cancelled at the `await` its `setup()` or `run()` is parked on. It does
  not swallow the `CancelledError`, and never calls `self.stopping.wait()`, which blocks its loop.
  Its `teardown()` is not cancelled by a stop, only by being given up on while it runs. After a run
  that was given up on, it runs to its end, so it bounds its own waits. On the runtime, that loop is
  the manager's too: while a service blocks it, every request waits, a `stop(timeout)` past its
  timeout.

Blocking work in an `AsyncService` goes through `asyncio.to_thread()`, in its `teardown()` too.
Python shuts down the threads behind that as the interpreter exits, before services still open
then are stopped: one whose teardown needs them is stopped before, by a `close()`.

A run that raises an error of its own as it stops ends `FAILED`, and `result()` raises that error.
One that expects an error then, from a socket closed under it say, catches it and returns.

A service that does not stop within its stop's timeout is given up on: a thread one leaves
`ABANDONED` (its thread is left to itself), an async one is killed and is `STOPPED`. Either has
left at that moment, its children with it: nothing waits for a `setup()` or `teardown()` still
running, or for the kill to take effect. Its name is free at once; its service object
is not spawned again, with a `ValueError`, until the task of that run has ended.

`state` and `result()` agree once a service has left. If the runtime stops before `close()`, the
services end with it: both raise `NotRunningError` for a service that was still running.

## States

```
CREATED → STARTING → RUNNING → STOPPING → STOPPED
   │         │          │
   │         └────┬─────┴──→ DONE (its run returned) or FAILED
   └──→ STOPPED (stopped before it started)
```

| State | Description |
|-------|-------------|
| `CREATED` | Taken in, not started: waiting for its dependencies or a worker, or in `setup()` |
| `STARTING` | `setup()` returned and `run()` was called; not yet healthy |
| `RUNNING` | Healthy and serving |
| `STOPPING` | Told to stop, or its health check raised; its task not ended yet |
| `STOPPED` | Its run ended on a stop, or it was stopped before it started |
| `FAILED` | Its setup, run or health check raised |
| `DONE` | Its run returned by itself; `result()` returns what it returned |
| `ABANDONED` | On a thread, still running when its stop's timeout ran out |

A state is never stored: it is worked out, each time it is read, from four things that happen to
a run at most one time each, in this order of precedence. It is over (ended, or given up on):
the state it left in. It was asked to stop: `STOPPING`. It is healthy: `RUNNING`, or its health
check raised: `STOPPING`. It started: `STARTING`. None of these: `CREATED`.

`STOPPED`, `FAILED`, `DONE` and `ABANDONED` are final: the service has left `Services`, and its name
is free again.

## Services and handles

`Services(lg, rt, on, stop_timeout, *, health=HealthConfig())` starts its manager as a task of
`rt`; each service runs as a task of `on`. `close()`, or leaving its `with` block, stops every
service, then ends the manager. It is also registered to run at exit, before the runtime's own
stop.

- `spawn(service)` takes a service in and returns its `Handle`. It starts once its dependencies
  run. Raises `ValueError` for a name in use, `CycleError` if its dependencies lead back to it,
  and `NotRunningError` once the services are closing.
- `healthy(*handles, timeout=None)` waits until each has come up, *timeout* seconds in all; with
  no timeout, as long as it takes.

These block, and are refused on an event loop's thread. A coroutine awaits `aspawn()`,
`ahealthy()` and `aclose()`, and uses `async with`.

A `Handle` asks the manager; each method has an awaited twin (`ahealthy()`, `aresult()`,
`astop()`), and `astate()` reads the state. Each wait takes as long as it needs unless a
*timeout*, in seconds, is given:

- `state`: worked out, as it is read, from what has happened to the service.
- `healthy(timeout)`: returns the state once the service is `RUNNING`, or `DONE` if its run returned
  while starting. Raises `SetupError` if `setup()` failed, `RunError` if it failed or was stopped
  while starting, `DependencyNotRunningError` if it still waits for a dependency at *timeout*,
  `NotStartedError` if it has not started by then (its spawner has not run its task, or its
  `setup()` has not returned), and `HealthTimeoutError` if it is not healthy by then. A timeout
  only raises: the service goes on.
- `result(timeout)`: waits until the service has left; returns what its run returned, or raises
  what it failed with, `StoppedError` if it was stopped, `TimeoutError` if it has not left.
- `stop(timeout)`: stops the service, and returns once it has left. Raises `TimeoutError` if it
  has not left by *timeout*; it is given up on then (see [Stopping a service](#stopping-a-service)).

### Dependencies and shutdown

- **Any order.** A service whose dependencies do not all run yet is `CREATED` and holds no task:
  the manager starts it once they do.
- **Shutdown** refuses new services, stops those still waiting (they never start), then stops the
  started ones in the reverse of the dependency order: each once every service that depends on it
  is gone, and independent ones at the same time. Each has `stop_timeout` from its own stop on; one
  that does not stop in time is given up on, and the rest stop regardless.
- A runtime stopped before `close()` stops the manager too: every request still waiting is
  answered with `NotRunningError`.

### Children

A running service spawns children from its run: `self.spawn(child)`, or `await
self.aspawn(child)` from an `AsyncService`. Each returns the child's `Handle`; the child is a
service like any other, with its own `depends_on`, state and outcome. Names are unique across the
tree.

```python
class Crawler(Service):
    def run(self) -> None:
        for site in self._sites:
            self.spawn(Fetcher(self.lg, site))  # each a child of this run
        self.stopping.wait()
```

- **Its lifetime is the run's.** A child's task runs in its parent run's process, and the run,
  once it ends however it ended, stops its children and waits for each before its `teardown()`.
  A stop of a service is a stop of its children: each is `STOPPING` with it. A service leaves
  after its children: one whose end is not reported within `stop_timeout` of its parent's (one
  second at least), because its worker died say, is given up on.
- **A child's failure is its own.** It leaves `FAILED`, logged, as any service does; its parent
  and siblings run on. A child stopped alone leaves its parent running.
- **Who may spawn.** Only a run under way, through its own service: in `setup()`, a child's too,
  on a thread the run started, or called on another service, `spawn()` raises `RuntimeError`; a
  run told to stop gets `StoppedError`.

## Health

A service that overrides `is_healthy()` is `STARTING` until it returns `True`. A check that raises
stops the service: `healthy()` raises a `HealthCheckError` at once, the service is `STOPPING`, and
once its run has ended it leaves `FAILED` with that error, whatever the run raised as it stopped.
Services that do not override it are `RUNNING` as their run starts, and cost the monitor nothing.

The checks run on one monitor per `Services`, or per worker of a `Scheduler`, set by
`Services(health=)` or by `WorkerHooks(health)`; with a `Scheduler`, `Services(health=)` is
refused. Each starting service registers with its monitor, and it probes
each every `HealthConfig.interval` seconds until the check holds, raises, or the service stops.
No service has a task for its check. `HealthConfig(tasks=N)` gives a monitor N tasks
sharing the probes, so a slow check holds back only its share. A check is a readiness probe: once
a service is `RUNNING`, it is not probed again.

A check must return promptly, with a timeout on anything it waits for. One that never returns
blocks its monitor task: the checks waiting behind it are not probed, and those services do not
come up.

### Services on a Scheduler

`on` may be a `Scheduler`, which runs each service in one of its worker processes. A worker then
needs a monitor of its own, which `WorkerHooks` starts in each:

```python
from appinfra.log import Logger
from appinfra.runtime import Runtime, Scheduler
from appinfra.service import HealthConfig, Services, WorkerHooks

# Indexer: a Service defined at module level, here or in a module imported here

if __name__ == "__main__":
    lg = Logger(name="app")
    with Runtime(lg) as rt:
        scheduler = Scheduler(rt, hooks=WorkerHooks(HealthConfig(tasks=2)))
        with Services(lg, rt, on=scheduler, stop_timeout=5.0) as services:
            services.spawn(Indexer(lg))
```

- The service object is pickled to its worker: it is defined at module level, and process
  creation goes under `if __name__ == "__main__":`.
- On a `Scheduler` without `WorkerHooks`, a service with a health check fails as it starts, with
  a `RuntimeError` naming them; services without one run as usual.
- A `Service` holds one of its worker's sync slots for as long as it runs, and the default
  `SchedulerPolicy` has one such slot per worker and a worker per core but one: on four cores,
  three run at once. One more waits for a worker, and its `healthy(timeout)` raises
  `NotStartedError`. A policy with `max_workers` or `sync_slots` for the services to run gives
  them room; an `AsyncService` takes an async slot, of which a worker has 100.
- An application with hooks of its own subclasses `WorkerHooks`, calling `super()`.

## Error Handling

| Error | When Raised |
|-------|-------------|
| `SetupError` | `setup()` failed; from `healthy()` |
| `RunError` | The run failed or was stopped while starting; an `ABANDONED` service's `result()`; a run that raised a `CancelledError` or `StoppedError` without being stopped |
| `HealthCheckError` | `is_healthy()` raised: what the service failed with; a `RunError` |
| `HealthTimeoutError` | `healthy()` timed out on a service not yet healthy; also a `TimeoutError` |
| `DependencyNotRunningError` | `healthy()` timed out on a service still waiting for a dependency; also a `TimeoutError` |
| `NotStartedError` | `healthy()` timed out on a service not started: its task not run yet, or still in `setup()`; also a `TimeoutError` |
| `CycleError` | A `spawn()` whose dependencies lead back to the service |
| `NotRunningError` | A request once the services are closed or closing |
| `StoppedError` | `result()` of a service that was stopped; a `spawn()` by a run told to stop |

## Talking to a Service

Services and their callers talk over [`appinfra.runtime`](runtime.md#channels) Chans. A request
carries the Chan its reply comes back on, so replies need no ids:

```python
from appinfra.runtime import Chan

requests: Chan[tuple[str, Chan[str]]] = Chan(16)
services.spawn(WorkerService(lg, requests=requests))

reply: Chan[str] = Chan(1)
requests.send(("work", reply))
# TimeoutError if no reply came; ChanClosedError if it was refused
result = reply.recv(timeout=5.0)
```

A streaming reply is any number of values on the reply Chan, ended by the replier closing it; the
caller iterates the reply Chan. The same code works for a service in a `Scheduler` worker: the
requests Chan crosses into the worker with the service, each reply Chan inside its request.

## API Reference

- `Service` - Base class for service definitions; its run() holds its thread until stopped
- `ScheduledService` - Service whose run() calls tick() every interval seconds
- `AsyncService` - Service whose setup(), run() and teardown() are coroutines, run as a task on an
  event loop
- `Services` - Runs services on a spawner, in dependency order, and stops them in order
- `Handle` - A spawned service: state, healthy(), result(), stop(), and their awaited twins
- `WorkerHooks` - Scheduler hooks starting a health monitor in each worker
- `HealthConfig` - Tasks per monitor, and seconds between two probes of a service
- `StopToken` - One-way stop signal; every service's `self.stopping`
- `State` - State enum
