#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chans between a process and its process tasks.

A ``Chan(n)`` lives in the process that made it, its home; handed to a process
task, it arrives in the child as the same Chan, and the child uses it as the
parent does. A value is copied only as it crosses: a receiver in the home gets
the value itself, one in a child a copy. Each example is a function, from a
child sending to two children talking to each other; main() runs them in
order. A child's function is defined at module level, as the child finds it in
this module by name.
"""

import math
import sys
from collections.abc import Callable
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.log import LogConfig, Logger, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ChanRecv,
    Runtime,
    Target,
    TaskDone,
    select,
)


def _logger() -> Logger:
    """A logger for this process, the parent or a child."""
    return LoggerFactory.create_root(LogConfig.from_params(level="info"))


# -- functions the child processes run ------------------------------------------------


def squares(out: Chan[int], n: int) -> None:
    """In the child: send n squares, then close."""
    for i in range(n):
        out.send(i * i, timeout=10.0)
    out.close()


def square_server(requests: Chan[tuple[int, Chan[int]]]) -> None:
    """In the child: answer each request on the Chan it came with."""
    for n, reply in requests:  # until the parent closes the requests
        reply.send(n * n, timeout=10.0)


def run_jobs(done: Chan[TaskDone], go: Chan[bool]) -> None:
    """In the child: run tasks on a runtime of its own, each reporting its end
    on the parent's Chan; stay until told to go, so the runtime does not stop
    tasks that have not ended yet."""
    with Runtime(_logger()) as rt:
        for n in (16, 81, -1):
            rt.spawn(math.isqrt, n, name=f"isqrt({n})", done=done)
        go.recv(timeout=10.0)


def greet(out: Chan[str]) -> None:
    """In the child: send one greeting, then close."""
    out.send("hello from the child", timeout=10.0)
    out.close()


def dispatch(made: Chan[tuple[Chan[int], Chan[int]]], n: int) -> int:
    """In one child: hand over two Chans made here, send n jobs on the one and
    sum what comes back on the other."""
    jobs: Chan[int] = Chan(4)
    results: Chan[int] = Chan(None)  # no bound: the worker never waits to send
    made.send((jobs, results), timeout=10.0)
    for i in range(n):
        jobs.send(i, timeout=10.0)
    jobs.close()
    return sum(results.recv(timeout=10.0) for _ in range(n))


def work(jobs: Chan[int], results: Chan[int]) -> None:
    """In the other child: square each job, until the first closes them."""
    for n in jobs:
        results.send(n * n, timeout=10.0)


# -- the examples ---------------------------------------------------------------------


def from_a_child(lg: Logger, rt: Runtime) -> None:
    """A child sends; the parent receives until the child closes."""
    out: Chan[int] = Chan(4)
    child = rt.spawn(squares, out, 10, target=Target.ISOLATED)
    lg.info("received", extra={"values": list(out)})
    child.wait(timeout=10.0)


def request_and_reply(lg: Logger, rt: Runtime) -> None:
    """Each request carries the Chan its reply comes back on: no ids, no
    second channel to match replies against."""
    requests: Chan[tuple[int, Chan[int]]] = Chan(4)
    child = rt.spawn(square_server, requests, target=Target.ISOLATED)
    answers = []
    for n in (3, 4, 5):
        reply: Chan[int] = Chan(1)
        requests.send((n, reply), timeout=10.0)
        answers.append(reply.recv(timeout=10.0))
    requests.close()  # the child's loop ends
    lg.info("replies", extra={"answers": answers})
    child.wait(timeout=10.0)


def a_childs_task_ends(lg: Logger, rt: Runtime) -> None:
    """A child runs its own tasks with done= on the parent's Chan: the parent
    learns of each end, errors included, as a TaskDone."""
    done: Chan[TaskDone] = Chan(3)
    go: Chan[bool] = Chan(1)
    child = rt.spawn(run_jobs, done, go, target=Target.ISOLATED)
    for _ in range(3):
        end = done.recv(timeout=10.0)
        if end.error is None:
            lg.info("task ended", extra={"task": end.name, "result": end.result})
        else:
            lg.warning(
                "task failed (expected)",
                extra={"task": end.name, "error": str(end.error)},
            )
    go.send(True, timeout=10.0)
    child.wait(timeout=10.0)


def select_in_the_home(lg: Logger, rt: Runtime) -> None:
    """A Chan handed to a child takes part in select in its home, next to
    one that never left; the child's proxy of it cannot."""
    remote: Chan[str] = Chan(1)
    child = rt.spawn(greet, remote, target=Target.ISOLATED)
    local: Chan[str] = Chan(1)
    local.send("hello from this process")
    local.close()
    cases, seen = [ChanRecv(local), ChanRecv(remote)], []
    while cases:
        try:
            _, value = select(*cases, timeout=10.0)
        except ChanClosedError as e:
            assert e.index is not None
            del cases[e.index]
            continue
        seen.append(value)
    lg.info("merged", extra={"values": seen})
    child.wait(timeout=10.0)


def between_two_children(lg: Logger, rt: Runtime) -> None:
    """One child makes the Chans, the other uses them: the parent hands them
    on once, and the runtime relays every value between the two."""
    made: Chan[tuple[Chan[int], Chan[int]]] = Chan(1)
    dispatcher = rt.spawn(dispatch, made, 10, target=Target.ISOLATED)
    jobs, results = made.recv(timeout=10.0)
    worker = rt.spawn(work, jobs, results, target=Target.ISOLATED)
    lg.info("sum of squares", extra={"result": dispatcher.wait(timeout=10.0)})
    worker.wait(timeout=10.0)


EXAMPLES: list[Callable[[Logger, Runtime], None]] = [
    from_a_child,
    request_and_reply,
    a_childs_task_ends,
    select_in_the_home,
    between_two_children,
]


def main() -> int:
    """Run every example in order, on one runtime."""
    lg = _logger()
    with Runtime(lg) as rt:
        for n, example in enumerate(EXAMPLES, 1):
            lg.info("example", extra={"n": n, "example": example.__name__})
            example(lg, rt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
