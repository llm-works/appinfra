# Runtime: Processes

Part of the [Runtime](../runtime.md) reference.

## Process tasks

`target=Target.ISOLATED` calls the function in a child process, started with the runtime's start
method (`forkserver` unless [configured](../runtime.md#configuration) otherwise); the returned
`Task` is waited for and cancelled like any other. The child leads a process group of its own, as do
the processes it runs, unless `process.own_process_group` is `false`: a terminal's Ctrl-C does not
reach them, the parent's stop does (see [Ctrl-C and SIGTERM](stopping.md#ctrl-c-and-sigterm)).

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
- a plain function runs on the child's main thread, where signal handlers can be installed; an async
  one on the child's event loop, its plain [calls](tasks.md#calling-either-kind) on the main thread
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
- the child spawns tasks too, with `this_task().spawn()`: see
  [What a child spawns](#what-a-child-spawns)
- the result comes back pickled; an exception is raised with the child's traceback as a note
  (`__notes__`), so it survives a `done=` Chan in another process too; an outcome that does not
  survive a pickle round trip, here or in the child, arrives as a `RuntimeError` naming why
- a task's or the runtime's `cancel()` tells the child, which sets its task's stop and cancels
  the tasks it spawned; the parent process going away does the same. The cancel's deadline then
  kills a child that does not comply, but a parent that was killed cannot: a child that does not
  look at its stop, or waits on a `Chan` of its own without `stop=`, outlives it
- a child that exits without an outcome (killed, crashed, `os._exit()`) fails the task with
  `ProcessExitError`, whose `exitcode` is negative for the signal that ended it (rarely lost: see
  [Known Issues](../runtime.md#known-issues)); a task stopped that way raises `StoppedError` instead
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

## What a child spawns

`this_task().spawn()` works in a process task's child, and in the worker of a
[`Scheduler`](scheduler.md#scheduler), as in the main process. Where the new task runs depends on
its `target`, and on whether the runtime has
[a spawner of its own](scheduler.md#the-runtimes-spawner):

| `target` | Spawned in the main process | In a process task's child | In a `Scheduler`'s worker |
|----------|-----------------------------|---------------------------|---------------------------|
| `LOCAL` | there | in the child | in the same worker |
| `SCHED`, with a spawner | in a worker of the spawner | in a worker of the spawner | in a worker of the spawner |
| `SCHED`, without | `ValueError` | `ValueError` | in a worker of the same `Scheduler` |
| `ISOLATED`, with a spawner | in a process of its own | in a process of its own | in a process of its own |
| `ISOLATED`, without | in a process of its own | in a process of its own | in a worker of its own, of the same `Scheduler` |

With no target it is the runtime's `default_target`, in every process.

A `LOCAL` task runs as a thread or async task:

- in a process task's child, it runs on a runtime of the child's own, made on the first spawn, and
  stops with the process task: told as that one is stopped or its call ends, and then waited for,
  `stop_timeout` at most, before the outcome goes back
- in a worker, the main process is told of it, as of one in a
  [`Scope`](scopes.md#what-a-scope-does), at the same cost: `rt.cancel()` reaches it as any other,
  and `rt.join()` waits for it, also once the task that spawned it has ended

A `SCHED` or `ISOLATED` task is one the child asks the main process for:

- the function and its arguments are pickled, so `spawn()` raises `TypeError` for what does not
  pickle, and what does not unpickle in the main process fails the task
- it is a peer of the main process: it runs on once the child has ended, and the `Task` in the
  child ends as stopped when the child stops. One spawned in a `Scope` made in the child is stopped
  by that scope, and by the end or the death of the child. If the process task is in a `Scope` of
  the main process, the new task is in it too
- the `Task` returned is an ordinary one, with the task's own id: `wait()`, `await`, `cancel()`,
  `kill()`, `done=`, and a `Group`, `Pool` or `Scope` take it as any; `process.detail()` of an
  `ISOLATED` one has no `pid` there. Its `kill()` is carried out by the main runtime, which alone
  declares it lost: a task the main runtime loses is lost there too
- a `Scheduler` counts a `SCHED` task toward its limits, as any, beside the task that spawned it. An
  `ISOLATED` one counts toward none

A task's id is unique across the parent and every child: each child process numbers its tasks in a
block of 2^40 ids of its own, with nothing asked of the parent.

## Lazy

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
  [FastAPI subprocess mode](../fastapi.md#nested-closures-in-subprocess-mode)
