# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scopes made at each place up to two tasks deep, with what they hold and how
they end combined: ``python -m tests.e2e.runtime.scopes <scheduler>`` runs
them on that one of SCHEDULERS, and prints, as one JSON line, how many it made
and those that went wrong. With ``--every`` it runs every combination, eight
times as many (chosen())."""

from __future__ import annotations

import itertools
import json
import sys
from collections.abc import Iterator
from typing import Any

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Config,
    Pool,
    ProcessConfig,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    Target,
    Task,
    TaskKind,
)
from tests.e2e.runtime.scope_jobs import (
    CANCEL,
    DUE,
    JOIN,
    KILL,
    OWNER,
    Case,
    Chans,
    launch,
)
from tests.helpers.lg import quiet_lg

# How many cases run at once
AT_ONCE = 8

# Where the jobs of a case meet: all in one worker, the Scheduler on a thread;
# or in two, the Scheduler in a process of its own
SCHEDULERS = {"one-worker": (1, TaskKind.THREAD), "two-workers": (2, TaskKind.PROCESS)}

# Where a scope is made: the target of each task down to its owner
PLACES = [p for deep in (1, 2) for p in itertools.product(Target, repeat=deep)]

# What a scope holds: the targets of its member and of the sibling
PAIRS = list(itertools.product(Target, repeat=2))

# Each way to run a case: the Scheduler, whether the scope is made by a task in
# a scope of the main process, and whether that is an async one
WAYS = list(itertools.product(SCHEDULERS, (False, True), (False, True)))

ENDINGS = (CANCEL, KILL, OWNER, JOIN)

# A place, a case, and whether its tasks are in a scope of the main process
Made = tuple[tuple[Target, ...], Case, bool]


def chosen(scheduler: str, every: bool) -> Iterator[Made]:
    """The cases to run on *scheduler*. Unless *every*, each place, pair,
    nesting and ending meet in one way: the next one from a place, or a pair,
    to the next, so each way still meets every place and every pair, with each
    nesting and ending."""
    shapes = itertools.product(
        enumerate(PLACES), enumerate(PAIRS), (False, True), enumerate(ENDINGS)
    )
    for (at, place), (held, pair), nested, (last, ending) in shapes:
        turn = (at + held + 3 * nested + 2 * last) % len(WAYS)
        for way, (on, outer, is_async) in enumerate(WAYS):
            if on == scheduler and (every or way == turn):
                yield place, Case(*pair, nested, ending, is_async), outer


def _told(chan: Chan[Any]) -> Any:
    """What was sent on *chan* by now; None if nothing was."""
    return chan.recv(timeout=0) if len(chan) else None


def wrong(case: Case, chans: Chans, task: Task) -> dict[str, Any] | None:
    """What went otherwise than it should in *case*, run by *task*; None if
    nothing did."""
    try:
        task.wait(DUE)
    except Exception as e:
        return {"error": repr(e)}
    saw, said = _told(chans.out) or {}, _told(chans.said)
    if case.ending == KILL:  # it may end without a word
        said = None
    listed = ["member"] * case.stays + ["sibling"]
    due = {"listed": listed, "ended early": False, "joined": True, "left": []}
    last = {KILL: None, JOIN: "done"}.get(case.ending, "stopped")
    return None if (saw, said) == (due, last) else {**saw, "said": said}


def sweep(lg: Logger, scheduler: str, every: bool) -> Iterator[Any]:
    """Run the cases chosen for *scheduler*: None for each that went right,
    what went wrong for each other."""
    workers, kind = SCHEDULERS[scheduler]
    # Slots for every job of the cases that run at once
    policy = SchedulerPolicy(
        min_workers=workers, max_workers=workers, sync_slots=64, async_slots=64
    )
    # In this program's process group: killed with it, even when stuck
    process = ProcessConfig(own_process_group=False)
    config = Config(default_target=Target.LOCAL, process=process)
    with Runtime(lg, config, spawner=lambda rt: Scheduler(rt, policy, kind=kind)) as rt:
        pool, around, running = Pool(rt, AT_ONCE), Scope(rt), []
        for made in chosen(scheduler, every):
            place, case, outer = made
            chans = Chans(Chan(None), Chan(None), Chan(None), Chan(None))
            scope = around if outer else None
            task = pool.spawn(launch, list(place), case, chans, scope=scope)
            running.append((made, chans, task))
        for made, chans, task in running:
            found = wrong(made[1], chans, task)
            yield None if found is None else {"case": repr(made), **found}


def main(scheduler: str, every: bool) -> dict[str, Any]:
    """What the program prints."""
    found = list(sweep(quiet_lg(), scheduler, every))
    return {"made": len(found), "wrong": [w for w in found if w is not None]}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1], "--every" in sys.argv[2:])))
