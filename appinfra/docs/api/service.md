# Service Module

Long-running work, each service a task of [`appinfra.runtime`](runtime.md): started in dependency
order, watched until ready, and stopped in reverse order within a time bound.

## Overview

`appinfra.service` runs services under a manager:
- **A service is a class**: a `Service` (on a thread), an `AsyncService` (on an event loop) or a
  `ScheduledService` (a `tick()` every `interval` seconds), with a unique `name`, a `run()` and
  optional `setup()` and `finalize()`
- **One task per run**: `Services.spawn(service)` returns a `ServiceTask`, the runtime `Task`
  the service runs as, with `wait_ready()` on top; a service restarted runs as a new one under
  its name (see [Restarts](#restarts))
- **Readiness**: a service is ready as `run()` begins, or once it calls `ready()` itself; its
  start takes as long as it takes, and a wait on it is bounded by the waiter
- **Dependencies**: a service names the services it needs in `depends_on`; it starts once each
  of them is ready and is stopped before them
- **An ordered, bounded stop**: `Services.cancel()`, or a stop of the runtime, stops every
  service, each once the services depending on it have ended; the runtime kills one that has not
  ended within its share of the cancel's timeout
- **Where services run**: where the runtime's `default_target` says, or as the service names it:
  in the caller's process with `Target.LOCAL`, in a worker of a `Scheduler` with `Target.SCHED`,
  or in a process of its own with `Target.ISOLATED`
- **Restarts**: a service spawned with a `RestartPolicy` runs again after its run ends

## Quick Start

```python
import asyncio

from appinfra.log import Logger
from appinfra.runtime import Runtime
from appinfra.service import AsyncService, Service, Services


class Db(AsyncService):
    announces_ready = True  # ready once connected, not as run() begins

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "db"

    async def run(self) -> None:
        await asyncio.sleep(0.1)  # connect
        self.ready()
        await asyncio.Event().wait()  # serve until cancelled


class Api(Service):
    depends_on = ("db",)

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "api"

    def run(self) -> None:
        self.stopping.wait()  # serve until stopped


lg = Logger(name="app")
with Runtime(lg) as rt:
    services = Services.start(rt)
    api = services.spawn(Api(lg))  # held until db is ready
    services.spawn(Db(lg))
    api.wait_ready(5.0)
    services.cancel().join()  # api stops first, then db
```

## Services

`Services.start(spawner, *, scope=None)` starts the manager task and returns it once it runs: a
`Services`, which is a `Task`. It belongs to `spawner`, a `Runtime` or a task's `this_task()`, or to
`scope`, a [`Scope`](runtime/scopes.md#scope), and is cancelled with it. Another spawner owns
nothing: with one, `scope` is required, as in `Services.start(Pool(rt, 8), scope=Scope(rt))`, or
`start()` raises `TypeError`.

`spawner` spawns the services, their restarts included, and not the manager: a
[`Pool`](runtime/scopes.md#pool) of N runs N services at once, the others pending until a slot
frees, and an [`After`](runtime/scopes.md#after) holds them all until its promise is settled; if
that fails, each ends stopped without running, and is not restarted. A service waiting for those in
its `depends_on` takes no slot meanwhile. With a `capacity`, a service or a restart that finds the
pool full ends with `PoolFullError`, its `spawn()` having returned; a restart refused so counts as a
failed run, toward `max_restarts`.

The manager runs in the caller's process; its services run where `spawn()`, their class or the
runtime says (see [Where services run](#where-services-run)). `start()` waits for the manager's
thread to run, so it is not for an event loop's thread: there it raises `RuntimeError`, as it
does if the task ended before it ran.

`services.spawn(service, target=..., restart=...)` returns the `ServiceTask` of the service's
first run at once, before the service is ready, and before it starts. In place of a service it
takes a factory, a function that makes one (see [Restarts](#restarts)). It raises `TypeError` if
`depends_on` is not a sequence of names or `restart` not a `RestartPolicy`, and `RuntimeError`
once the `Services` has stopped, or if the spawner given to `start()` refuses the task: a stopped
`Scheduler`, or one of another runtime than `scope`'s.

`services.remove(name, timeout=None)` ends one service for good: its run is cancelled, or the
restart due dropped, and it is not restarted. The run is cancelled as `Task.cancel(timeout)` does:
one not ended within `timeout` seconds is killed by the runtime (its `stop_timeout` if `None`; 0
kills it at once). It returns the run's task, to join, or `None`; the name is free once that run
has ended. The services depending on it are not stopped. `ValueError` if `timeout` is negative
or not a number.

`services.cancel()` stops every service (see [Stopping](#stopping)); `join()` or `wait()` then
waits for the manager.

## A service

A subclass sets `name`, implements `run()`, and sets `self._lg` in its `__init__` (`lg` reads
it). The manager runs, as one task:

1. `setup()`: raise to abort the start. The service never runs, and its readiness fails with a
   `SetupError` caused by what was raised. `finalize()` does not follow a failed `setup()`: undo
   partial work in it
2. `run()`: the service's work. What it returns is the task's result; what it raises, the task's
   error, once stopped too. That includes the error of a task it waits on, unless it catches it
   (see [Tasks a service spawns](#tasks-a-service-spawns)). Once stopped, the task ends stopped
   instead if `run()` returns, whatever it returned, ends on its cancel (an `AsyncService`), or
   raises a `StoppedError`, its own or another task's. An `AsyncService` that catches that cancel
   and returns ends with its result
3. `finalize()`: once `setup()` has returned, after `run()` however it ended, or in its place if
   the service was stopped before it began. A raise from it is logged as a warning, and the run's
   outcome stands. It is not called once the runtime closes while `run()` runs, a `run()` that
   ignored its stop and was lost: that is logged as a warning instead

The `Services` logs how each run ended. One that failed, in `setup()` or `run()`, is a
`service failed` warning with its exception, restarted or not. One that returned, was stopped,
never started or was lost is logged at debug; the runtime warns of a loss itself (`task lost`).
Each names the service and its `task_id`, which tells one run of a name from another.

The stop reaches each kind in its own way:

| Class | Runs on | Stop |
|-------|---------|------|
| `Service` | a thread | `self.stopping`, the task's `StopSignal`, is set: `run()` returns once it sees it |
| `AsyncService` | an event loop | `setup()` or `run()` is cancelled; `finalize()` is not. None of the three may block without awaiting |
| `ScheduledService` | a thread | `run()` (not to be overridden) calls `tick()`, then waits `interval` seconds on `self.stopping`, until it is set. A raise from `tick()` fails the service |

## Readiness

A service is ready as `run()` begins, unless its class sets `announces_ready = True`: then it is
ready once it calls `self.ready()`. A later call does nothing; a call
on a service object no run has begun on (the caller's copy of a service run in a worker, say)
raises `RuntimeError`.

`task.wait_ready(timeout=None, *, stop=None)` waits for it, and `await task.await_ready()` in a
coroutine. Both return once the service is ready, and raise `NotReadyError` if it will not be:

| Raised | When |
|--------|------|
| `NotReadyError` | its task ended before it was ready, caused by how it ended (a `SetupError`, the run's error, a stop) |
| `DependencyError` | a service it depends on ended while it waited, and no restart of it follows: it is stopped before its `setup()` |
| `DependencyCycleError` | its `depends_on` closes a cycle: it is refused, and stopped before its `setup()` |
| `DuplicateServiceError` | another service of the same `Services` holds its name, running or due a restart: it is stopped before its `setup()` |

All but `NotReadyError` itself are its subclasses. `wait_ready()` also raises `TimeoutError`
after `timeout`, the service still starting, and `StoppedError` if `stop` is set meanwhile.
Neither stops the service: a start takes as long as it takes, and a service that must be ready
within a time enforces it in its own `setup()` or `run()`, failing the run.

## Dependencies

`depends_on` names services of the same `Services`:

```python
class Api(Service):
    depends_on = ("db", "cache")
```

It is read from the service as it is spawned, so an instance can set its own, as it sets its
name: a generic service takes both in its constructor.

```python
class Compute(Service):
    def __init__(self, lg: Logger, name: str, depends_on: tuple[str, ...] = ()) -> None:
        self._lg, self._name = lg, name
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.stopping.wait()


services.spawn(Compute(lg, "embed", depends_on=("db", "cache")))
```

A service is held until each one it names is ready, pending and holding no worker meanwhile; then
it starts. It may be spawned before them, or after: a name not yet spawned is waited for. If one
of them ends while it waits, and no restart of it follows, its readiness fails with
`DependencyError`, caused by how that one ended. The spawn whose `depends_on` closes a cycle is
refused with `DependencyCycleError`; the services already on the cycle wait on for its name, as
for a service not spawned, and start once a service of that name closes no cycle. A service that
ends after it was ready does not stop those depending on it: they run on.

Names are unique among the running services of a `Services`. A name is free again once its
service's task has ended and no restart of it is due.

## Stopping

A service's own `task.cancel()` stops it alone, at once, whatever depends on it.

A service that decides by itself to end calls `self.retire()`, from its run, `setup()` and
`finalize()` included, or from another thread of its process. It sets `self.stopping`, and the
service is not restarted, whatever its `RestartPolicy` and however the run then ends, its process
dying included. For that the call returns once the manager's message is written to the link, which
blocks the event loop of an `AsyncService` for some 50 µs, longer if the link is backed up. A later
call does nothing; on a service object no run has begun on, it raises `RuntimeError`, as `ready()`
does. One that comes once its run has ended, from a thread the run left, ends the service too: it
calls off the restart, or cancels the run that has replaced it.

It is not a cancel: nothing bounds the time the run takes to end, a `run()` that returns ends with
its result, and an `AsyncService` is not interrupted. That one returns after the call, or awaits
`self.stopping.stopped()` where it waits. Retired in `setup()`, the service never runs, and
`finalize()` follows only if `setup()` returned. A run that ends with a `StoppedError` once it has
retired counts as one that returned `None`: its task's `state` is `SUCCEEDED`, or `STOPPED` if it
was cancelled too.

`services.cancel(timeout)` stops all services, and so does a stop of the runtime the `Services` is
on (see the runtime's [Stopping](runtime/stopping.md#stopping-a-runtime)). They stop in reverse
dependency order: a service is told to stop once every service depending on it has ended,
`finalize()` included. Until then its `run()` goes on and serves them, so a dependent can still use
it in its own `finalize()`. One that none depends on is told at once, and no service waits for one
that does not depend on it. From the cancel on, no service is started or restarted.

The runtime kills a service that has not ended in its time. That time comes from the cancel's policy
(see [A cancel's timeout](runtime/stopping.md#a-cancels-timeout)), with each service a level below
those it depends on, and one that depends on none a level below the `Services`. It counts from the
cancel, not from when the service is told to stop. The default policy gives each level 0.7 of the
time of the one above, so the first to stop is also the first due:

```
web depends on api, api on db; rt.cancel() at the defaults (stop_timeout 5 s)

       told to stop            killed, counted from the cancel
web    at once                 after 1.0 s
api    once web has ended      after 1.7 s
db     once api has ended      after 2.9 s
```

A service that hangs is killed at its own time, which leaves those it depends on the rest of
theirs. Once killed it has its share of the cancel's `kill_timeout` to end, 0.2 s for `web` above,
and is lost if it does not: either way it has ended for those it depends on.

The deeper the graph, the less time its first to stop have: of 5 s, 1.0 s in a chain of three
services, 0.3 s in one of five and 0.02 s in one of ten. Two settings give them more:

- **A longer timeout**, which gives every level more: `services.cancel(30.0)`, `rt.cancel(30.0)` or
  `stop_timeout` in the runtime's config. Of 30 s, `web` above has 9.3 s.
- **A larger share**, for a deep graph: `stop_share` in the runtime's config, or
  `rt.cancel(ReducedTimeout(5.0, share=0.9))`. With 0.9, the first of ten has 0.28 s of 5 s. The
  services they depend on have less left after them.

`FlatTimeout` gives each level the whole time, and so none a time of its own: one that hangs uses up
that of the services it depends on.

Ctrl-C in a terminal is such a stop: it leaves the `with Runtime(lg) as rt:` block, whose cancel
ends the services in this order, `ISOLATED` and Scheduler ones included, since a child process
does not see the terminal's Ctrl-C itself. A second Ctrl-C kills what still runs;
`examples/13_runtime/ctrl_c.py` shows both. A SIGTERM to the main process stops in the same
order where the program maps it to `KeyboardInterrupt`, as the App framework does; under
systemd that takes `KillMode=mixed` (see the runtime's
[Ctrl-C and SIGTERM](runtime/stopping.md#ctrl-c-and-sigterm)).

A kill is `Task.kill()`. An `AsyncService` is interrupted where it awaits, and an `ISOLATED`
service is sent SIGKILL. A `Service` on a thread cannot be interrupted: if it ignores its stop, its
task is lost once the `kill_timeout` is up, with a warning, and its thread is left running.

## Tasks a service spawns

A task that a service's `run()` spawns through `this_task()` is a sibling of the service, not a
child: it runs on when the service ends, and has no place in the order of a stop. A stop of the
`Services` tells it to stop at once, while its service may still serve those depending on it, and
one spawned from then on is refused with `StoppedError` or stopped right away. A `run()` that
waits on one then fails with it, ahead of its turn.

A task that must run as long as the service, and end with it, runs in a `Scope` opened in `run()`.
That scope takes tasks until the service itself is told to stop, so a service that runs a task per
request spawns them there:

```python
from appinfra.log import Logger
from appinfra.runtime import Scope, this_task
from appinfra.service import Service


def fetch(url: str) -> None:
    stop = this_task().stop
    while not stop.is_set():
        stop.wait(1.0)  # fetch url, then wait for the next round


class Crawler(Service):
    def __init__(self, lg: Logger, urls: list[str]) -> None:
        self._lg, self._urls = lg, urls

    @property
    def name(self) -> str:
        return "crawler"

    def run(self) -> None:
        with Scope(this_task()) as fetchers:  # stopped with the service
            for url in self._urls:
                fetchers.spawn(fetch, url)
            self.stopping.wait()
        # leaving the block stopped them and waited for each, before finalize()
```

As in any `Scope`, leaving the block is `cancel().join()`: one task that ignores its stop holds
the service in `run()` until its deadline kills it. A cancel that stopped the service reached the
fetchers too, a level down, and set that deadline (a share of its timeout); else it is the
config's `stop_timeout`. A `fetchers.cancel(t)` in the block gives one too, and the earliest
holds. A thread is lost, not ended (see the runtime's [Scope](runtime/scopes.md#scope)).

The `Services` watches none of these tasks: what the end of one means is the service's to decide.
`task.wait()` raises a task's error in `run()`, and one not caught there fails the service. A
service with many tasks takes their ends from a `done=` channel instead, where an error is a
value, and goes on, tries again or gives up on each; `examples/13_runtime/service_jobs.py` does
that for jobs that fail, run out of time and are lost.

## Where services run

`services.spawn(service, target=...)` places a service. Without it, the service class's
`default_target` attribute does, if set. A service that names none runs where any task of the
runtime does, by the runtime's `default_target` (see its
[Configuration](runtime.md#configuration)). If the `Services` was started on a `Scheduler` itself,
in place of the runtime, it runs in that scheduler's workers:

```python
services.spawn(Indexer(lg), target=Target.ISOLATED)
```

| `Target` | A service runs |
|----------|----------------|
| `SCHED` | in a worker of the runtime's `Scheduler`: the runtime needs [a spawner of its own](runtime/scheduler.md#the-runtimes-spawner) |
| `LOCAL` | in the caller's process: a `Service` on a thread of its own, an `AsyncService` on the runtime's event loop |
| `ISOLATED` | in a child process of its own, which ends with it: a `Service` on its main thread, where it can install signal handlers |

Where it runs, a service adds this to what its runtime runs (see the runtime's
[What runs](runtime/threads.md#what-runs)), and no more: an `AsyncService` one coroutine, its
lifecycle's, besides its own, and no thread; a `Service` one thread, and three coroutines on the
event loop, which call its steps and wait for them. A `Scheduler`'s worker adds coroutines of its
own for each service it runs, which start it and wait for its end: six, and no thread. The manager
is one thread, whatever the number of its services.

On `Scheduler` workers each service gets a worker of its own while fewer than one per core but one
run; past that, services share workers. By default a worker runs any number of them. With the
runtime's [policy](runtime/scheduler.md#policy) set to limit that, a `Service` counts toward
`max_threads` and an `AsyncService` toward `max_coroutines`, from its launch until it has ended,
idle or not. A service launched past the limit, a restart included, ends with `SchedulerFullError`.
A restart refused so counts as a failed run, toward `max_restarts`: a service whose place stays
taken is given up on. With all that runs there spawned through one [`Pool`](runtime/scopes.md#pool),
its limit no higher than the scheduler's, a restart waits for room instead.

## Restarts

A `Services` is its services' supervisor: a service spawned with a `RestartPolicy` is run again
once its run ends, as the policy says. Each run is a `ServiceTask` of its own, under the service's
name, on the service's target, starting again as any spawn does: once those it depends on are
ready, taking as long as its start takes. The name is the service's identity across its runs, held
while a restart is due: a spawn under it meanwhile is refused with `DuplicateServiceError`.

```python
from appinfra.service import RestartPolicy

services.spawn(Api(lg), restart=RestartPolicy(max_restarts=5, delay=1.0))
task = services.wait_ready("api", 10.0)  # the run that is ready, through restarts
services.current("api", timeout=1.0)  # the run holding the name, once one does
services.current("api", after=task, timeout=1.0)  # the run after that one
services.remove("api")  # ended for good: not restarted
services.tasks  # the runs still running, also of a Services started in one, in this process
```

The task `spawn()` returns is the first run's: its `wait_ready()` raises once that run ends.
`services.wait_ready(name)` follows the service through its restarts. A name that no run holds
and no restart will follow (not spawned, ended for good, removed or given up on) raises
`NotReadyError` at once, as after the `Services` has stopped: `depends_on` waits for a name not
yet spawned, `wait_ready(name)` does not. `services.current(name)` waits while a restart is due,
and with `after` while that run is still running: give it a `timeout`. Both take `stop`, as
`ServiceTask.wait_ready()` does.

A restart runs the same service object again, unless `spawn()` was given a factory: then each
restart calls it for a new one, which must have the same name. Either way, what one run needs
belongs in `setup()` and `finalize()`, not in `__init__`, so each run starts clean: without a
factory, a run in a worker or a process of its own starts from the object as spawned, one on
`LOCAL` from where the last run left it. `spawn()` calls the factory once for the first run, and
an error from it is raised there. For each restart the manager calls it on its own thread, so it
only builds the object and leaves connecting to `setup()`; one that raises counts as a failed
restart. There it cannot wait on its own `Services`: `current()`, `wait_ready()` and `remove()`
raise `RuntimeError`.

```python
services.spawn(lambda: Api(lg), restart=RestartPolicy())  # a new Api for each run
```

As with `default_target`, a service class may give a default policy as a `restart_policy`
attribute, used when `spawn()` is given none.

| `RestartPolicy` field | Default | Meaning |
|-----------------------|---------|---------|
| `on` | `"failure"` | `"failure"`: after a run raised or its process died; `"always"`: after a clean end too |
| `max_restarts` | `3` | restarts counted at most, `None` for no limit |
| `window` | `None` | `None`: restarts in a row are counted, from 0 again once a run is ready; seconds: those within the last `window` seconds |
| `delay` | `1.0` | seconds from an end to the first restart counted |
| `backoff` | `2.0` | factor the delay grows by with each further restart counted |
| `max_delay` | `60.0` | seconds the delay grows to at most |

A run cancelled before it ended (its own `cancel()` or `kill()`, `remove()`, the `Services`' stop,
or the stop or failure of the `Scheduler` it runs on), however it ended and also in `finalize()`,
that called `retire()` (see [Stopping](#stopping)), that was refused, or whose task was lost is not
run again. Nor is one that failed with the `StoppedError` or `TaskLostError` of a task it waited on,
or with a `SetupError` caused by one, its own or that of a service it ran. A `cancel()` of a run
that has ended does not call off its restart; `remove()` does, and so does a `retire()` that comes
once the run has ended. While a restart is due, the services waiting on the name keep waiting; once
none is left, they fail with `DependencyError`, caused by the last run's error if it had one, and
`wait_ready(name)` raises `NotReadyError`. Services already running are left as they are.

## Configuration

A `Services` has no configuration of its own. The [runtime's](runtime.md#configuration) applies:
its `default_target` places the services that name no target (see
[Where services run](#where-services-run)), and its `stop_timeout` bounds a stop given no timeout
(see [Stopping](#stopping)).

## Errors

Every error of the package is an `appinfra.service.Error`, an `InfraError`. It crosses to another
process with its attributes, and with its cause if that can be pickled. `SetupError` and the
`NotReadyError` family carry `service_name`; `DependencyError` also carries `dependency`, and
`DependencyCycleError` `cycle`, the names around it.

## Cost

An idle `AsyncService` on the event loop adds about 3.3 KiB over a plain asyncio task, over 5,000
of them on CPython 3.12. A test holds it under 4 KiB at 200, where it reads about 3.4 KiB on 3.12
and 3.7 KiB on 3.14. `scripts/runtime_bench.py` prints, for this machine, the memory and the start,
stop and request/reply rates of async services on the loop, sync services on threads and async
services on `Scheduler` workers, beside the runtime's task kinds; `-s` sets the number of async
services, `-t` of sync ones.

## See Also

- [Runtime](runtime.md) - Tasks, scopes, the `Scheduler` and its policy, which services run on
