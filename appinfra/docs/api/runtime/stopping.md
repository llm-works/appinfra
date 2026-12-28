# Runtime: Stopping

Part of the [Runtime](../runtime.md) reference.

## A cancel's timeout

`cancel(timeout)` gives the task `timeout` seconds to end after its stop; one still running then is
killed, as `kill()` does. `None` is the config's `stop_timeout`, and `math.inf` kills never. The
cancel reaches the tasks of the scopes the task owns (see [Scope](scopes.md#scope)), a level down
per owner, and each level gets what a `TimeoutPolicy` gives it:

- `ReducedTimeout(timeout, share=0.7)`, what plain seconds and `None` give, with the config's
  `stop_share` as their share: each level down gets `share` of the timeout above for its timeout
  and its `kill_timeout` together, so an owner keeps the rest for itself once what it owns has
  ended. A `ReducedTimeout` given to a cancel keeps its own share, 0.7 unless given
- `FlatTimeout(timeout)`: every level gets the same

A policy carries the kill grace too: `ReducedTimeout(10.0, kill_timeout=2.0)`; one given none, plain
seconds and `None` take the config's `kill_timeout`. Plain seconds and `None` take the config's
`stop_share` as their share too. A task killed at its deadline has its
policy's `kill_timeout` to end before it is lost. A level down has its time split between the two
as the cancel's own is, so under `ReducedTimeout` a task's timeout and `kill_timeout` together fit
within `share` of its owner's timeout, whatever the two numbers are. The owner keeps the rest,
`(1 - share)` of it, to end after the task is due to be lost; at `share` 1 it keeps none. The loss
is a timer, which can fire late: the allocation is what the policy guarantees, not the moment of
the loss.

```python
from appinfra.runtime import FlatTimeout

# One or the other, with the config's kill_timeout of 1 s.
# The server 10 s and 1 s; its connections 7 s in all, 6.36 s and 0.64 s; theirs 4.45 s in all:
server.cancel(10.0)
# The server, its connections and theirs 10 s and 1 s each:
server.cancel(FlatTimeout(10.0))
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
| `default` | the policy of a cancel given nothing, a `ReducedTimeout` of the config's `stop_timeout`, `stop_share` and `kill_timeout`: what the cancel's own overrides |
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
class HalvedTimeout(TimeoutPolicy):
    """Each level down has half the timeout of its owner."""

    def give(self, ctx: TimeoutContext) -> float:
        return ctx.limit / 2 if ctx.owners else ctx.requested


# The server 8 s, its connections 4 s in all, theirs 2 s
server.cancel(HalvedTimeout(8.0, kill_timeout=0.0))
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
under `FlatTimeout`; any other total is split in the policy's proportion, and its timeout can then
be longer than the owner's: `limit` tells how long that is.

Only a task's first cancel crosses: a later one with an earlier deadline bounds it through the kill
at that deadline, and the tasks of the other process end with it.

## Stopping a runtime

A runtime is stopped as a task or a scope is, on the same `Shutdown` protocol:

- `rt.cancel(timeout=None)` takes no more tasks, and cancels every task as `Task.cancel(timeout)`
  does ([A cancel's timeout](#a-cancels-timeout)), but the runtime's
  [spawner](scheduler.md#the-runtimes-spawner) and its workers, which `join()` ends. The runtime is
  no level of its own: a task spawned on it gets `timeout` itself, the tasks of its scopes a level
  down. A cancel of a started runtime is final: a spawn on it then raises `NotRunningError`, and one
  in a `Scope` that a task owns raises `StoppedError` once the cancel has reached that task. It
  returns at once. Before `start()`, `cancel()`, `kill()` and `join()` do nothing, and `join()`
  returns `True`.
- `rt.kill()` takes no more tasks, and kills every task as `Task.kill()` does; it returns at once.
- `rt.join(timeout=None)` waits up to `timeout` for the runtime's end, `False` if it has not come:
  for a cancel, a kill or the runtime's failure, then for every task to end or be lost, and then
  closes the runtime. A later call returns at once, unless an interrupt cut the first one short:
  it then waits for the tasks still running, one with a deadline lost a little past its
  `kill_timeout`, one without (`cancel(math.inf)`) until it ends of itself.

A task still running at its deadline is killed, with a warning; a process task is sent SIGKILL. One
its hard stop did not end is [lost](tasks.md#lost-tasks), with a warning: a thread at once, any
other `kill_timeout` later. Nothing is raised for it.

Once every task has ended, the runtime closes in five stages, in this order: its
[spawner](scheduler.md#the-runtimes-spawner) with its workers, the tasks'
[ends](tasks.md#spawn-options) still on their way, its event loop, its I/O thread and its log
thread. Each has 200 ms and what the stages before it left unused, one second in all, past
`join()`'s timeout if need be: a cancel with `timeout` ends within `timeout`, plus `kill_timeout` if
a task overran, plus one second.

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

## Ctrl-C and SIGTERM

A terminal's Ctrl-C reaches the main process alone: each child process leads a process group of its
own (see [Processes](processes.md#process-tasks)). It raises `KeyboardInterrupt` there, and leaving
the `with Runtime(lg) as rt:` block stops every task in order, as `cancel()` does, each child told
over its link. A service of `appinfra.service` is stopped once the services depending on it have
ended, wherever each runs.

A second Ctrl-C while that stop runs kills what still runs, as `kill()` does, logs the tasks it
kills, and the `KeyboardInterrupt` goes on: the block is left within the largest `kill_timeout`
among them, plus about a second to close the runtime. Under `asyncio.run()`, whose first Ctrl-C
cancels the main task, `async with Runtime(lg) as rt:` does the same on the second: a cancel or
an interrupt while it awaits the stop. A plain `rt.join()` an interrupt cuts short only closes
the runtime, as [Stopping](#stopping-a-runtime) says.

The runtime installs no signal handler: it acts on a `KeyboardInterrupt`, which Python raises
for SIGINT unless a handler of the program's own does otherwise. The App framework's handler
raises it for SIGINT and SIGTERM alike: under it, a SIGTERM stops in order as a Ctrl-C does. A
second signal kills under the App's own runtime
([`AppBuilder.runtime()`](../app-builder.md#runtime-block)); with a runtime the program makes
itself, the App ignores any signal after the first. A plain script's SIGTERM ends it on the
spot unless the script maps it:

```python
def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, _interrupt)
```

A signal at an unlucky moment can skip the stop or hang the program, two within milliseconds above
all: [Ctrl-C and SIGTERM](../interrupt.md) lists these cases, and how to stay clear of them.

A SIGTERM must reach the main process alone, as `kill <pid>` and a container's stop send it.
A child that gets it ends at once, without `finalize()`. Under systemd, whose default
`KillMode=control-group` signals every process of the unit, a service unit sets
`KillMode=mixed`: SIGTERM to the main process, SIGKILL to what is left after `TimeoutStopSec`.

`process.own_process_group: false` (see [Configuration](../runtime.md#configuration)) keeps the
children in the caller's process group, for a program that handles the terminal's signals in them.
It is also the setting for debugging a child: in a group of its own, a child that reads the terminal
(`pdb`, `breakpoint()`, `input()`) is stopped by SIGTTIN.
