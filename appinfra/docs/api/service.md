# Service Module

Services, and the runtime that runs them.

## Overview

The service module runs long-lived services with:
- **One entry point**: `Runtime.spawn()` takes services in any order, from any thread, and runs
  each as one task
- **Dependency ordering**: a service starts as soon as the services it depends on run
- **One stop signal**: every service gets a hierarchical `StopToken` as `self.stopping`
- **State machine**: explicit states, with hooks told of each transition
- **Restarts outside the runtime**: `Restarter` spawns a failed service again, with backoff
- **Execution kinds**: tasks on a shared event loop, threads, processes, scheduled ticks

## Architecture

| Layer | Responsibility | Examples |
|-------|---------------|----------|
| **Service** | WHAT to run (definition, config, behavior) | `Service`, `ScheduledService`, `AsyncService` |
| **Runtime** | Running them: dependency ordering, health, ordered stop | `Runtime` |
| **Runner** | A service's record in the runtime: state, hooks, outcome | `Runner` |
| **Restarter** | Spawning a failed service again, per a `RestartPolicy` | `Restarter` |

Each service is one task of an [`appinfra.runtime`](runtime.md) runtime the `Runtime` owns: a
thread, a task on the event loop, or a process of its own. That task runs the service's whole
lifecycle, in order: it waits for its dependencies, calls `setup()`, then `run()`, waits for the
children its run spawned, then calls `teardown()`, and moves the service's `Runner` at each step.
A stop only signals the task; the task ends the lifecycle.

## Quick Start

```python
from appinfra.log import Logger
from appinfra.service import Runtime, Service


class Database(Service):
    def __init__(self, lg: Logger):
        self._lg = lg

    @property
    def name(self) -> str:
        return "database"

    def run(self) -> None:
        self._lg.info("service started")
        self.stopping.wait()  # Block until stopped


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


lg = Logger(name="app")
with Runtime(lg) as rt:
    api = rt.spawn(Api(lg))  # waits: "database" is not running yet
    rt.spawn(Database(lg))  # starts; api starts once it is RUNNING
    rt.ready(api)
    # ... services are running ...
# Leaving the block stops api, then database
```

## Services

Services define WHAT to run. A `Service` implements `run()`, which holds its thread until the
service is stopped, or until its work is done and it returns its result. A `ScheduledService`
implements `tick()` instead: its `run()` is the tick loop. An `AsyncService`'s `run()` is a
coroutine: it runs as a task on the runtime's event loop, shared with every other async service.

```python
class Service(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """Unique service identifier."""

    @property
    def depends_on(self) -> list[str]:
        """Names of services this depends on."""
        return []

    @abstractmethod
    def run(self) -> Any:
        """Do the work, until stopped or done; what it returns is its result
        (Runner.result()). ScheduledService implements it."""

    def setup(self) -> None:
        """Initialize resources. Raise SetupError to abort."""

    def teardown(self) -> None:
        """Cleanup, once run() has returned and the children have ended."""

    def is_healthy(self) -> bool:
        """Check if ready. The runtime waits for this before RUNNING state."""
        return True

    @property
    def lg(self) -> Logger:
        """Logger instance."""
        return self._lg
```

| Class | Implement | Runs on |
|-------|-----------|---------|
| `Service` | `run()` | a thread of its own, or a process with `isolate=True`; held until stopped |
| `ScheduledService` | `tick()`, `interval` | as `Service`; `tick()` runs `interval` seconds after the last one returned |
| `AsyncService` | `async def run()` | a task on the runtime's event loop, shared by every async service; the loop of a process of its own with `isolate=True` |

`setup()` and `teardown()` run on the service's task, before and after `run()`: on its thread, in
its process when isolated, and on a thread off the event loop for an `AsyncService`. `teardown()`
always follows `run()`, however it ended, so it never overlaps `run()` or `tick()`.

### AsyncService

```python
class Doubler(AsyncService):
    def __init__(self, lg: Logger, requests: Chan[tuple[int, Chan[int]]]):
        self._lg = lg
        self._requests = requests

    @property
    def name(self) -> str:
        return "doubler"

    async def run(self) -> None:
        async for value, reply in self._requests:  # parked: holds no thread
            await reply.asend(value * 2)


requests: Chan[tuple[int, Chan[int]]] = Chan(16)
with Runtime(lg) as rt:
    rt.ready(rt.spawn(Doubler(lg, requests)))
    reply: Chan[int] = Chan(1)
    requests.send((21, reply))
    assert reply.recv(timeout=5.0) == 42
```

Every async service shares the runtime's one event loop thread: a service waiting on an `await`
costs its task, not a thread.

- `run()` runs on the loop; `setup()` and `teardown()` run on threads, off the loop. Open clients
  bound to the loop inside `run()` and close them in its `finally`.
- A stop cancels the task: `CancelledError` is raised at the `await` `run()` is parked on.
- An exception from `run()` fails that service only; the loop and its other services run on.
- `run()` must not call anything that blocks without awaiting: that stalls every service on the
  loop. Run blocking code through `asyncio.to_thread()`.
- One loop uses one core. With `isolate=True`, an `AsyncService` runs on the loop of its own
  process.

### Stopping a service

```python
class Database(Service):
    def __init__(self, lg: Logger):
        self._lg = lg

    @property
    def name(self) -> str:
        return "database"

    def run(self) -> None:
        self._lg.info("service started")
        self.stopping.wait()  # Block until stopped
```

The runtime gives every service a `StopToken` as `self.stopping`, set when the service is to stop.
Each service's token derives from the runtime's, so stopping the runtime reaches every service.
`self.stopping.child()` derives a token that is stopped with it, for work the service starts. The
runtime also stops the token once the run has ended, however it ended, before `teardown()`: work
derived from the token is told to stop first. Stopping a token does not wait for that work; a
service that must not release resources while its workers still use them waits for them, for
instance by joining them in `teardown()`.

A stop only sets the token, the equivalent of SIGTERM; the service stops itself:

- **A service with its own synchronous `run()`** blocks on `self.stopping.wait()` or checks
  `self.stopping.is_set()` between units of work, and returns soon after it is set. A `run()`
  blocked in a call that does not see the token (a socket's `accept()`, a queue's `get()`)
  gives that call a timeout and checks the token between attempts.
- **A `ScheduledService`** stops between ticks: a long `tick()` delays its stop by that long.
- **An `AsyncService`** needs no token to learn of a stop: stopping cancels its task at the
  `await` it is parked on. It never calls `self.stopping.wait()`, which blocks the loop every async
  service shares, and does not swallow the `CancelledError`. It derives tokens for work it hands
  to threads (`await asyncio.to_thread(token.wait)`), and may check `is_set()`.

Only a process can be made to stop (see [Stop](#stop)). A thread service that does not return in
time ends `LOST`; an async one stays `STOPPING` until it does. Either way `stop_service()` raises
`TimeoutError`, and `shutdown()` logs it and goes on.

## State Machine

Services transition through explicit states:

```
CREATED → INITD → STARTING → RUNNING → STOPPING → STOPPED
   │                 │           │
   │                 └─────┬─────┴──→ DONE (its run returned) or FAILED
   └──→ STOPPED (stopped before it started) or FAILED (its setup failed)
```

`STOPPED`, `FAILED`, `DONE` and `LOST` are final: a runner that reaches one moves no more, and a
restart is a new runner. A `Restarter` does not restart a `LOST` service: its thread may still
run. While it does, `spawn()` refuses that service object with `ValueError`; another object may
take its name.

| State | Description |
|-------|-------------|
| `CREATED` | Spawned, not started: waiting for its dependencies, or in `setup()` |
| `INITD` | Setup completed successfully |
| `STARTING` | Running, not yet healthy |
| `RUNNING` | Healthy and serving |
| `IDLE` | Allowed after `RUNNING`; the Runtime does not enter it, and a `ScheduledService` ticks while `RUNNING` |
| `STOPPING` | Told to stop, its run not ended yet |
| `STOPPED` | Stopped: its run ended on a stop, or it was stopped before it started |
| `FAILED` | Error occurred |
| `DONE` | Terminal state, will not run again |
| `LOST` | On a thread, still running when its stop's timeout ran out: given up on, never restarted |

### State Hooks

Register callbacks for state changes on the runner `spawn()` returns:

```python
def on_change(name: str, old: State, new: State) -> None:
    print(f"{name}: {old.value} -> {new.value}")


runner = rt.spawn(service)
runner.on_state_change(on_change)
```

`spawn()` starts the service at once, so a hook sees the transitions from the moment it is
registered. A hook runs on the thread making the transition, and holds that thread while it runs:
it is quick. That is the service's own thread for a thread service, a worker thread for an async
or isolated one (an isolated service's moves are made in this process, as its child reports
them), and the caller's thread for a move a call makes, such as `stop_service()`'s to STOPPING.
Moves made on different threads are told in no set order between them; each call names its own
`old` and `new`. A hook may call the runtime: `stop_service()` of its own service asks the stop
and returns, the service stopping as from anywhere else. A hook that raises is logged; the
transition stands.

## Runtime

`Runtime` is the entry point for running services. `spawn()` takes a service and starts its task,
which runs it once its dependencies run:

| Service | Its task |
|---------|---------|
| `AsyncService` | a task on the runtime's event loop, shared by every async service |
| `Service`, `ScheduledService` | a task on a thread of its own |
| any service with `isolate=True` | a task in a process of its own |

```python
from appinfra.service import Restarter, RestartPolicy, Runtime

with Runtime(lg) as rt:
    api = rt.spawn(Api(lg))
    Restarter(rt, RestartPolicy(max_retries=5)).spawn(Database(lg, cfg))
    rt.spawn(Indexer(lg), isolate=True)
    rt.ready(api, timeout=30.0)
    run_application()
```

`Runtime(lg)` is started by `start()` or by entering the `with` block, once; `shutdown()` or leaving
the block stops it. `spawn()` returns the service's `Runner`, its record in the runtime: `state`,
`exception`, `on_state_change()`, and `task`, the runtime `Task` the service runs on: set by
`spawn()`, for an isolated service once its process starts, and `None` once it has left. On a
runtime not started, or shutting down, `spawn()` raises `NotRunningError` (a `RuntimeError`,
the same type `appinfra.runtime` raises). `rt.services` maps the names of the services in the
runtime to their runners.
`stop_service(runner, timeout=5.0)` stops one service and waits until it has ended and been torn
down; it then leaves the runtime.

`runner.result(timeout=None)`, or `await runner.aresult(timeout=None)`, waits until the service
has left the runtime and returns what its run returned: a run that returns by itself ends the
service `DONE`, before or after its health check passed. A service that failed raises its error
(the run's, `SetupError`, ...), one that was stopped `StoppedError`, and one
still in the runtime at the timeout `TimeoutError`. Called in a run, the wait also ends with
`StoppedError` once that run is told to stop. The result stays on the runner the caller holds;
the runtime keeps nothing of a service once it has left. An isolated service's result comes back
pickled.

### Isolated services

`isolate=True` runs the service in a child process started with the runtime's start method
(`forkserver` unless configured): `setup()`, `run()` and `teardown()` all run there, an
`AsyncService`'s `run()` on the child's own event loop. The service must be picklable; its logger
is not pickled, the child makes one that forwards its records to the service's logger in the
parent. Its `self.stopping` is stopped when the parent stops the service.

An isolated service follows the same rules as any other: its states, hooks, result, errors and
logs are those it would have in the runtime's process. The child runs the same lifecycle, on a
runner of its own, and each of its transitions is made on the service's runner in the parent.
What differs is what crosses: the service is a copy, so what it sets on itself in the child stays
there.

- While it runs, `runner.task.kind` is `TaskKind.PROCESS` and `runner.task.process` gives the
  child: `detail()` (pid, exit code, liveness; see [runtime](runtime.md#processes)).
- A queue, event or value the service shares with its child is made from `rt.process_context`
  before `spawn()` and handed to the service, e.g. in its constructor.
- A child that has not ended when a stop's timeout runs out is killed: see
  [Stop](#stop).

### Dependencies

A service names the services it needs in `depends_on`:

```python
class Api(Service):
    @property
    def depends_on(self) -> list[str]:
        return ["database", "cache"]
```

- **Any order.** `spawn()` takes services in any order, from any thread, before or after others
  start. A service's task waits, its runner `CREATED`, until each of its dependencies is
  `RUNNING`, then sets up and runs. An async or isolated service waits on the event loop and
  holds no thread, so any number of them may wait. Once `shutdown()` has begun, a service still
  waiting never starts. A service with no `is_healthy()` of its own is `RUNNING` once its `run()`
  starts; one with its own is checked until it reports healthy.
- **`ready(*runners, timeout=30.0)`** waits until each is healthy, *timeout* in all, and raises how
  a start failed: `SetupError` if `setup()` failed, `RunError` if the run raised or was stopped
  while starting, `HealthTimeoutError` if it is not healthy in time. A run that returns by itself
  while starting ends `DONE`, and `ready()` returns for it. A service still waiting for a
  dependency raises `DependencyNotRunningError`, which names it. A `ready()` that times out only
  raises: the service goes on, and what follows is the caller's.
- **Cycles.** A `spawn()` whose dependencies would lead back to the service raises `CycleError`.
- **A dependency that leaves.** A service waiting on one that leaves the runtime keeps waiting, for
  a service of that name to run again, until it is stopped. A service already running is not
  stopped when a dependency leaves.

### Stop

- `stop_service(runner, timeout=5.0)` sets the service's token, cancels an async run, and waits
  until the service has left. A service on a thread that has not left in time is `LOST`, and so
  is each of its children on a thread: logged as `service lost`, left to itself, out of the
  runtime, and `result()` raises `RunError`. An async one stays `STOPPING` until it leaves. For
  both, `stop_service()` raises `TimeoutError`. An isolated one is killed at the timeout, and
  the call raises only if it has not left a second later.
- `shutdown(timeout=5.0)` stops the services still waiting for their dependencies, which never
  start, then the started ones in reverse start order, each within *timeout*: children before
  their parents, dependents before what they depend on. A service that does not end in time is
  logged and the rest stop regardless. `ready()` on a service stopped before it started raises
  `RunError`. The runtime's tasks are then shut down (`appinfra.runtime` `Runtime.shutdown()`):
  an async one still running after *timeout* is hard-stopped, and `shutdown()` raises
  `TaskStopError` for those that did not end.
- `shutdown()` blocks its caller, so in a coroutine it raises `RuntimeError` before anything is
  stopped. There, `await rt.ashutdown(timeout)` does the same while the loop runs on, and
  `async with Runtime(lg) as rt:` is the block to use.
- An isolated service's process still running when its stop's *timeout* runs out gets SIGKILL,
  and `stop_service()` and `shutdown()` wait through that. A stop the runtime makes on its own (a
  failed health check, the children of a run that ended) gives the runtime's `stop_timeout`
  (appinfra.runtime `Config`). A second stop of a service already stopping kills a process
  within its own timeout.
- `stop_service()` forces neither a thread nor an async service. A thread service that does not
  return is `LOST`, as above. An async one is given up on, and ends when its run does, or
  hard-stopped by the runtime's `shutdown()`.
- A negative timeout is refused with `ValueError`, before anything is stopped.

### Children

A running service spawns children from its run: `self.spawn(child)`, or `await
self.aspawn(child)` from an `AsyncService`, whose loop the blocking `spawn()` would stall. They
take `Runtime.spawn()`'s arguments, return the child's `Runner`, and the child runs as any
service: its kind, `isolate=True`, `depends_on`, `ready()` and `stop_service()` as for one the
runtime was given. Names are unique across the tree.

```python
class Crawler(Service):
    def run(self) -> None:
        for site in self._sites:
            self.spawn(Fetcher(self.lg, site))  # each a child of this run
        self.stopping.wait()
```

- **Its lifetime is the run's.** The child's `stopping` derives from its parent run's, and no
  child outlives that run: a stop of the parent reaches all its children at once, and the
  parent's run, once ended however it ended, stops the children still running and waits for every
  one before its `teardown()`. A child that does not stop keeps its parent waiting, `STOPPING`.
  A stop of the parent that then times out finds it as any service (see [Stop](#stop)): `LOST`
  if it runs on a thread, with its children on threads.
- **A child's failure is its own.** A child that fails leaves `FAILED`, logged, as any service
  does; its parent and siblings run on. A parent that cares acts on it: `child.result()` raises
  the child's error into its run, or a hook on the child's runner sees it fail.
- **A child restarted.** `Restarter(self, policy)`, made in the run, spawns a child of that run
  and spawns it again after it fails, as the policy says, each time a child of the same run. The
  run's end calls off a restart still to come. A parent a `Restarter` spawned is restarted with
  no children: its run spawns them again.

```python
class Crawler(Service):
    def run(self) -> None:
        policy = RestartPolicy(max_retries=3)
        for site in self._sites:  # one Restarter per child: it keeps one service
            Restarter(self, policy).spawn(Fetcher(self.lg, site))
        self.stopping.wait()
```
- **Who may spawn.** Only a run under way: `spawn()` in `setup()` raises `RuntimeError`, and a run
  told to stop gets `StoppedError`, as from its other waits. The runtime is found through the
  run's task context, so the run itself, its asyncio tasks and tasks from `this_task().spawn()`
  spawn; a plain thread the run starts, a service outside a runtime, or one isolated in a process
  of its own, has no runtime there to spawn on: `RuntimeError`.
- `Runner.parent` is the runner of the service whose run spawned it (`None` for one the runtime
  was given; its service is `parent.service`), and `Runner.children` the children still in the
  runtime, in spawn order.

## Scheduled Services

For periodic execution, extend `ScheduledService`. Its `run()` calls `tick()`, then waits
`interval` seconds, until the service is stopped; ticks start `interval` plus the time `tick()`
took apart. An exception from `tick()` ends the run with it:

```python
class MetricsCollector(ScheduledService):
    interval = 60.0  # Seconds from one tick() returning to the next

    def __init__(self, lg: Logger):
        self._lg = lg

    @property
    def name(self) -> str:
        return "metrics"

    def tick(self) -> None:
        """Called repeatedly at interval."""
        metrics = collect_metrics()
        send_to_server(metrics)
```

## Restarts

The runtime restarts nothing: a service that fails leaves it. `Restarter` keeps one service
running by spawning it again after it fails, each time as a new runner:

```python
from appinfra.service import Restarter, RestartPolicy

policy = RestartPolicy(
    max_retries=5,  # Attempts after a failure, counted again once one reaches RUNNING
    backoff=1.0,  # Seconds before the first attempt
    backoff_multiplier=2.0,  # Each further wait is multiplied by it
    max_backoff=60.0,  # The longest wait
    restart_on_failure=True,
)

restarter = Restarter(rt, policy)
restarter.spawn(service)  # the first runner; restarter.runner is always the latest
...
restarter.stop_restarts()  # no restart from now on; the service runs on
```

- It restarts a service that fails once it has run, and each attempt that fails in turn, until
  `max_retries` attempts have failed; an attempt that reaches `RUNNING` starts the count over. A
  service whose first start fails is not restarted: its failure reaches the `ready()` waiting
  for it.
- Each restart is a new `Runner` of the same service object. `restarter.runner` is the latest;
  `restarter.spawn(service, hooks=...)` registers hooks on every runner it makes.
- A service stopped from outside, by `stop_service()` or `shutdown()`, is not restarted.
  `restarter.stop_restarts()`, or the runtime's `shutdown()`, calls off a restart waiting out its
  backoff; the service itself runs on until `stop_service()` stops it.
- `restarter.wait(timeout=None)` waits until the service has ended with no restart to follow and
  returns what its last run returned, as `Runner.result()`; `StoppedError` if a stop called off
  the restart that was to follow.
- A restart whose dependency is down waits for it, as any start does.
- `Restarter(self, policy)` in a run spawns children of that run instead; the run's end calls
  off its restarts (see [Children](#children)). Once stopped, or once that run has ended,
  `restarter.spawn()` raises `StoppedError`.

`RestartPolicy` is frozen; derive a variant with `dataclasses.replace()`.

## Error Handling

| Error | When Raised |
|-------|-------------|
| `SetupError` | `setup()` failed; from `ready()`. Any other exception from `setup()` becomes one, caused by it |
| `RunError` | The run raised or was stopped while starting, or the runtime stopped before the service started |
| `HealthTimeoutError` | `ready()` timed out on a service not yet healthy |
| `InvalidTransitionError` | Invalid state transition attempted |
| `CycleError` | A `spawn()` whose dependencies lead back to the service |
| `DependencyNotRunningError` | `ready()` timed out on a service still waiting for a dependency; also a `TimeoutError` |

## Talking to a Service

Services and their callers talk over [`appinfra.runtime`](runtime.md#channels) Chans. A request
carries the Chan its reply comes back on, so replies need no ids:

```python
from appinfra.runtime import Chan

requests: Chan[tuple[str, Chan[str]]] = Chan(16)
rt.spawn(WorkerService(lg, requests=requests))

reply: Chan[str] = Chan(1)
requests.send(("work", reply))
# TimeoutError if no reply came; ChanClosedError if it was refused
result = reply.recv(timeout=5.0)
```

A streaming reply is any number of values on the reply Chan, ended by the replier closing it; the
caller iterates the reply Chan. The same code works for an isolated service: the requests Chan
is homed in the parent and crosses into the service's process with the service, each reply Chan
crosses inside its request, and a restarted process reaches the same Chan. Values are copied as
they cross, so the isolated service gets a copy of each request.

## API Reference

### Classes

- `Service` - Base class for service definitions; its run() holds its thread until stopped
- `ScheduledService` - Service whose run() calls tick() every interval seconds
- `AsyncService` - Service whose run() is a coroutine, run as a task on the runtime's event loop
- `Runtime` - The entry point: spawns services in dependency order, and stops them
- `Runner` - A service's record in the runtime: state, hooks, task, outcome, parent and children
- `Restarter` - Spawns a failed service again, per a `RestartPolicy`
- `RestartPolicy` - How a `Restarter` restarts: attempts and backoff
- `StopToken` - Hierarchical, one-way stop signal; every service's `self.stopping`
- `State` - State enum
