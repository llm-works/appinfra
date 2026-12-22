#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Stress appinfra.runtime on this Python version: each command repeats one
scenario at random timings and checks that it always ends: that nothing
deadlocks. A command exits 1 if a round went wrong. A round that gets stuck
prints every thread's stack, its processes' included, and one that hangs ends
the script so. ``deadlocks`` runs the commands whose tasks wait for each
other; ``all`` runs every one, and is the command when none is named. Its
progress is logged at debug, the default level; at info, a result line for
each command is all it prints, with a warning for each round that went wrong.

    runtime_stress.py
    runtime_stress.py -l info deadlocks
    runtime_stress.py -l info nested -n 1000 -s 7

See runtime_stress_all.sh for every supported Python version.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import faulthandler
import functools
import math
import multiprocessing
import os
import platform
import random
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
# Walk upward from the script to find the directory containing appinfra/.
_script_dir = Path(__file__).resolve().parent
for _ancestor in (_script_dir, *_script_dir.parents):
    if (_ancestor / "appinfra").is_dir():
        sys.path.insert(0, str(_ancestor))
        break

from appinfra.app import AppBuilder  # noqa: E402
from appinfra.app.tools.base import Tool, ToolConfig  # noqa: E402
from appinfra.log import LogConfig, Logger, LoggerFactory  # noqa: E402
from appinfra.runtime import (  # noqa: E402
    Chan,
    Pool,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskLostError,
    this_task,
)
from appinfra.service import Config as ServicesConfig  # noqa: E402
from appinfra.service import (  # noqa: E402
    DependencyError,
    Service,
    Services,
    ServiceTask,
)

# Seconds a stop has to come back, whatever it stops
_DUE = 5.0

# Seconds the tasks of a round have to end, where they start processes
_DUE_PROCESSES = 20.0

# Seconds one round may take before the script is taken for hung
_HUNG = 60.0

# Has a process of a round print its threads' stacks
_SHOW_STACKS = signal.SIGUSR1

# Seconds the processes have to print them
_SHOWN = 1.0

# How a round that went wrong is reported
_STUCK = "stuck"
_UNEXPECTED = "unexpected:"


class _StuckError(Exception):
    """A round's runtime has not ended after it: the round is stuck."""


# A command's own options, which follow its name
_OWN_OPTIONS = ("-n", "--rounds", "-s", "--seed")
_WRONG = (_STUCK, _UNEXPECTED)


def _spin(steps: int) -> None:
    """Run *steps* steps of Python code: where a stop can come."""
    for _ in range(steps):
        pass


def _spin_until_stopped(steps: int) -> None:
    """Spin *steps* steps at a time until this task is stopped."""
    stop = this_task().stop
    while not stop.is_set():
        _spin(steps)


def _steps(rng: random.Random) -> int:
    """How long one method of a round spins."""
    return rng.randrange(200, 4000)


def _prepare_process() -> None:
    """Set up the script's process, and each child as it imports the script."""
    # Threads take turns every 5 ms by default: longer than a round's task
    # spins, so the thread that stops it would get its turn after the end
    sys.setswitchinterval(0.00002)
    faulthandler.register(_SHOW_STACKS)


def _show_stacks() -> None:
    """Print the stack of every thread, here and in each child process."""
    print("stacks of the main process:", file=sys.stderr, flush=True)
    faulthandler.dump_traceback()
    for child in multiprocessing.active_children():
        print(f"stacks of {child.name}:", file=sys.stderr, flush=True)
        # ValueError: it has ended, and the runtime closed it
        with contextlib.suppress(ProcessLookupError, ValueError):
            if pid := child.ident:
                os.kill(pid, _SHOW_STACKS)
        time.sleep(_SHOWN)


def _hung() -> None:
    """End the script, a round of which hangs."""
    try:
        _show_stacks()
    finally:
        os._exit(1)


@contextlib.contextmanager
def _watched() -> Iterator[None]:
    """End the script if the block, a round, takes _HUNG seconds."""
    watchdog = threading.Timer(_HUNG, _hung)
    watchdog.daemon = True
    watchdog.start()
    # Where that thread cannot run: whatever hangs holds the GIL
    faulthandler.dump_traceback_later(_HUNG + 10, exit=True)
    try:
        yield
    finally:
        watchdog.cancel()
        faulthandler.cancel_dump_traceback_later()


def _all_end(tasks: Iterable[Task], due: float) -> bool:
    """Whether each of *tasks* ends within *due* seconds; the stacks are shown
    if not."""
    deadline = time.monotonic() + due
    if all(task.join(max(0.0, deadline - time.monotonic())) for task in tasks):
        return True
    _show_stacks()
    return False


def _ended(task: Task) -> str:
    """How *task* ended, waited for up to _DUE seconds."""
    if not _all_end([task], _DUE):
        return _STUCK
    try:
        task.wait(0)
    except StoppedError:
        return "stopped"
    return "returned"


@contextlib.contextmanager
def _running(lg: Logger, due: float = _DUE, **runtime: Any) -> Iterator[Runtime]:
    """A runtime for a round, made with *runtime*'s arguments, cancelled with
    *due* and joined after it; _StuckError, in place of what the round
    returned, if it has not ended."""
    rt = Runtime(lg, **runtime)
    rt.start()
    try:
        yield rt
    finally:
        ended = _end(rt, due)
    if not ended:  # here only once the round returned: what it raised goes on
        raise _StuckError


def _end(rt: Runtime, timeout: float) -> bool:
    """Cancel *rt*, giving its tasks *timeout*, and join it, for _DUE more at
    most: False, the round stuck, if it has not ended by then."""
    return rt.cancel(timeout).join(timeout + _DUE)


def _positive(text: str) -> int:
    """The number *text* gives, 1 or more."""
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {number}")
    return number


class _Stress(Tool):
    """A command: one scenario, repeated. A subclass gives its name, its help,
    how many rounds it runs by default, and one round."""

    name = ""
    help_text = ""
    rounds = 3000

    def __init__(self, parent: Any = None) -> None:
        """Initialize tool."""
        super().__init__(parent, ToolConfig(name=self.name, help_text=self.help_text))

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """The rounds to run and the seed of their timings."""
        parser.add_argument(
            "-n", "--rounds", type=_positive, help="default: the command's"
        )
        parser.add_argument("-s", "--seed", type=int, default=1)

    def run(self, **kwargs: Any) -> int:
        """Run the rounds and print how they ended; 1 if one went wrong."""
        return self.stress(self.lg, self.args.rounds, self.args.seed)

    def stress(self, lg: Logger, rounds: int | None, seed: int) -> int:
        """Run *rounds* rounds, the command's if None, and print how they
        ended; 1 if one went wrong."""
        if rounds is None:
            rounds = self.rounds
        python = f"{platform.python_implementation()} {platform.python_version()}"
        run = {"command": self.name, "python": python, "rounds": rounds, "seed": seed}
        lg.debug("stressing", extra=run)
        ends = self._rounds(lg, rounds, seed)
        wrong = sum(n for end, n in ends.items() if end.startswith(_WRONG))
        if wrong:
            lg.error("rounds went wrong", extra=run | {"wrong": wrong} | ends)
        else:
            lg.debug("every round ended", extra=run | ends)
        summary = ", ".join(f"{end} {n}" for end, n in sorted(ends.items()))
        verdict = f"FAILED ({wrong})" if wrong else "ok"
        print(f"{python}  {self.name:<10} {verdict:<12} {summary}")
        return 1 if wrong else 0

    def _rounds(self, lg: Logger, rounds: int, seed: int) -> Counter[str]:
        """Run the rounds, a line of progress every tenth; how many ended in each way."""
        rng = random.Random(seed)
        ends: Counter[str] = Counter()
        # The tasks log each failure and stop they are put through: theirs is
        # a logger that shows errors alone
        quiet = LoggerFactory.create_or_replace(
            "/stressed", LogConfig.from_params(level="error")
        )
        for n in range(rounds):
            with _watched():
                end = self._end_of_round(quiet, rng, n)
            ends[end] += 1
            if end.startswith(_WRONG):
                lg.warning("round went wrong", extra={"round": n, "end": end})
            if (n + 1) % max(rounds // 10, 1) == 0:
                lg.debug("progress", extra={"command": self.name, "rounds": n + 1})
        return ends

    def _end_of_round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """round(), and what it raised if it did."""
        try:
            return self.round(lg, rng, n)
        except _StuckError:
            return f"{_STUCK}: the runtime's end"
        except Exception as e:
            return f"{_UNEXPECTED} {e!r}"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """Run round *n*; how it ended."""
        raise NotImplementedError


class ThreadStop(_Stress):
    """Stop a thread task as it starts, runs or ends."""

    name = "thread"
    help_text = "stop a task on a thread"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """A spinning thread task that watches its stop, stopped up to 0.5 ms on."""
        rt = Runtime(lg)
        rt.start()
        task = rt.spawn(_spin_until_stopped, _steps(rng))
        time.sleep(rng.random() * 0.0005)
        task.cancel()
        end = _ended(task)
        if not _end(rt, 1.0):
            return _STUCK
        return _UNEXPECTED + " lost" if task.lost else end


# -- nested: tasks of a Scheduler that wait for tasks they spawn ---------------

# How deep a tree of tasks is: up to 3 spawned by each, 40 in all
_DEPTH = 3

# Where a task of a tree runs, and how often
_TARGETS = {Target.SCHED: 20, Target.LOCAL: 4, Target.ISOLATED: 1}

# One task of a tree: its function, the arguments and its target
_Node = tuple[Callable[..., Any], tuple[int, int], Target]


def _below(seed: int, depth: int) -> list[_Node]:
    """What the task of a tree made from *seed*, *depth* above its leaves,
    spawns: the same each time."""
    if not depth:
        return []
    rng = random.Random(seed)
    targets = rng.choices(list(_TARGETS), list(_TARGETS.values()), k=rng.randint(1, 3))
    return [
        (rng.choice((_tree, _atree)), (rng.getrandbits(32), depth - 1), target)
        for target in targets
    ]


def _size(seed: int, depth: int) -> int:
    """How many tasks the tree made from *seed* has."""
    return 1 + sum(_size(*args) for _, args, _ in _below(seed, depth))


def _tree(seed: int, depth: int) -> int:
    """A task of a tree, on a thread: spawn those below and wait for each;
    returns how many there were, itself included."""
    below = _below(seed, depth)
    subs = [this_task().spawn(fn, *args, target=at) for fn, args, at in below]
    if seed % 2:
        subs.reverse()
    if seed % 3 == 0:
        for sub in subs:
            sub.wait_accepted()
    return 1 + sum(sub.wait() for sub in subs)


async def _atree(seed: int, depth: int) -> int:
    """_tree(), a coroutine."""
    below = _below(seed, depth)
    subs = [this_task().spawn(fn, *args, target=at) for fn, args, at in below]
    if seed % 2:
        subs.reverse()
    if seed % 3 == 0:
        for sub in subs:
            await sub.accepted
    return 1 + sum([await sub for sub in subs])


def _dies() -> None:
    """End the worker process this runs in."""
    os._exit(3)


def _disturb(rng: random.Random, sched: Scheduler, roots: list[Task]) -> str:
    """Leave the trees under *roots* alone, or cancel or kill one, or the
    worker of some of their tasks; returns which."""
    how = rng.choice(("left alone", "cancelled", "killed", "worker died"))
    if how == "left alone":
        return how
    time.sleep(rng.random() * 0.2)  # most of it, the first worker is starting
    if how == "cancelled":
        rng.choice(roots).cancel()
    elif how == "killed":
        rng.choice(roots).kill()
    else:
        roots.append(sched.spawn(_dies))
    return how


def _every_slot_free(sched: Scheduler) -> bool:
    """Whether the scheduler's workers come to hold no task, nor a slot."""
    deadline = time.monotonic() + _DUE_PROCESSES
    while True:
        load = sched.load()
        held = [n for w in load.workers for n in w.running.values()]
        idle = all(w.idle_since is not None for w in load.workers if w.ready)
        if idle and not any(held) and not any(load.queued.values()):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)


class Nested(_Stress):
    """Trees of tasks on a Scheduler with few slots, each task waiting for
    those it spawned: some left alone, some disturbed."""

    name = "nested"
    help_text = "tasks of a scheduler that wait for tasks they spawn"
    rounds = 200

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """Up to four trees; they all end, and leave every slot free."""
        policy = SchedulerPolicy(
            max_workers=rng.randint(1, 3),
            sync_slots=rng.randint(1, 2),
            async_slots=rng.randint(1, 2),
        )
        seeds = [rng.getrandbits(32) for _ in range(rng.randint(1, 4))]
        with _running(lg) as rt:
            sched = Scheduler(rt, policy, kind=rng.choice(list(TaskKind)))
            roots = [sched.spawn(rng.choice((_tree, _atree)), s, _DEPTH) for s in seeds]
            how = _disturb(rng, sched, roots)
            if not _all_end(roots, _DUE_PROCESSES):
                return _STUCK
            if how == "left alone":
                sizes = [root.wait(0) for root in roots]
                if sizes != [_size(seed, _DEPTH) for seed in seeds]:
                    return f"{_UNEXPECTED} tasks are missing"
            return how if _every_slot_free(sched) else f"{_STUCK}: a slot"


# -- pool: tasks of a Scope and a Pool that wait for tasks they spawn ----------

# Seconds a round's trees, which only spawn and wait, have to end
_DUE_POOLED = 1.0


def _fanned(seed: int, depth: int) -> list[tuple[Callable[..., Any], int]]:
    """What the task of a pooled tree made from *seed*, *depth* above its
    leaves, spawns: the same each time."""
    if not depth:
        return []
    rng = random.Random(seed)
    fns = rng.choices((_pooled, _apooled), k=rng.randint(1, 2))
    return [(fn, rng.getrandbits(32)) for fn in fns]


def _pooled_size(seed: int, depth: int) -> int:
    """How many tasks the pooled tree made from *seed* has."""
    return 1 + sum(_pooled_size(s, depth - 1) for _, s in _fanned(seed, depth))


def _pooled(seed: int, depth: int) -> int:
    """A task of a tree, on a thread: spawn those below through this_task()
    and wait for each, until stopped; returns how many there were."""
    me = this_task()
    subs = [me.spawn(fn, s, depth - 1) for fn, s in _fanned(seed, depth)]
    for sub in subs:
        sub.join(stop=me.stop)
    return 1 + sum(sub.wait(0) for sub in subs)


async def _apooled(seed: int, depth: int) -> int:
    """_pooled(), a coroutine."""
    subs = [this_task().spawn(fn, s, depth - 1) for fn, s in _fanned(seed, depth)]
    return 1 + sum([await sub for sub in subs])


class Pooled(_Stress):
    """Trees of tasks spawned in a Scope through a Pool of few slots, or one
    Pool in front of another, each waiting for those it spawned.
    What a task spawns through this_task() takes no slot: were it to, the
    tasks that wait would come to hold every slot, and nothing would end."""

    name = "pool"
    help_text = "tasks of a scope and a pool that wait for tasks they spawn"
    rounds = 100

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """Up to four trees; they all end, or the round is stuck."""
        limit, two = rng.randint(1, 3), rng.random() < 0.5
        layout = "two pools" if two else "one pool"
        seeds = [rng.getrandbits(32) for _ in range(rng.randint(1, 4))]
        with _running(lg) as rt:
            scope, pool = Scope(rt), Pool(rt, limit)
            if two:
                pool = Pool(pool, rng.randint(1, 3))
            roots = [
                pool.spawn(rng.choice((_pooled, _apooled)), s, 2, scope=scope)
                for s in seeds
            ]
            deadline = time.monotonic() + _DUE_POOLED
            ended = all(
                root.join(max(0.0, deadline - time.monotonic())) for root in roots
            )
            # A stuck round's tasks: stopped here; no deadline, which would
            # kill what is stuck instead of showing it
            if not scope.cancel(math.inf).join(_DUE):
                return f"{_STUCK}: the scope's join, {layout}"
            if not ended:
                return f"{_STUCK}: {layout}"
            if [root.wait(0) for root in roots] != [_pooled_size(s, 2) for s in seeds]:
                return f"{_UNEXPECTED} tasks are missing"
            return layout


# -- chan: processes that send to each other both ways -------------------------

# How many values each sends, and the bytes of one: with the largest, what is
# on its way does not fit a pipe
_VALUES = 30
_BYTES = (0, 100, 300_000)

# A value: its number, its bytes, and a Chan its receiver answers on if it is
# one the sender waits for
_Value = tuple[int, bytes, "Chan[int] | None"]


def _value(rng: random.Random, n: int) -> _Value:
    """Value *n*, one in three to be answered."""
    reply = Chan[int](1) if rng.random() < 0.3 else None
    return n, bytes(rng.choice(_BYTES)), reply


def _sends(seed: int, out: Chan[_Value]) -> None:
    """Send every value, waiting for the answers."""
    rng, stop = random.Random(seed), this_task().stop
    for n in range(_VALUES):
        value = _value(rng, n)
        out.send(value, stop=stop)
        if value[2] is not None:
            value[2].recv(stop=stop)


async def _asends(seed: int, out: Chan[_Value]) -> None:
    """_sends(), a coroutine."""
    rng, stop = random.Random(seed), this_task().stop
    for n in range(_VALUES):
        value = _value(rng, n)
        await out.asend(value, stop=stop)
        if value[2] is not None:
            await value[2].arecv(stop=stop)


def _receives(into: Chan[_Value]) -> list[int]:
    """The numbers of the values received, each answered."""
    numbers, stop = [], this_task().stop
    for _ in range(_VALUES):
        n, _, reply = into.recv(stop=stop)
        if reply is not None:
            reply.send(n, stop=stop)
        numbers.append(n)
    return numbers


async def _areceives(into: Chan[_Value]) -> list[int]:
    """_receives(), a coroutine."""
    numbers, stop = [], this_task().stop
    for _ in range(_VALUES):
        n, _, reply = await into.arecv(stop=stop)
        if reply is not None:
            await reply.asend(n, stop=stop)
        numbers.append(n)
    return numbers


def _peer(seed: int, out: Chan[_Value], into: Chan[_Value]) -> bool:
    """Send on *out* and receive on *into* at once; whether the values came
    in order."""
    rng = random.Random(seed)
    me = this_task()
    with Scope(me) as scope:
        sending = me.spawn(rng.choice((_sends, _asends)), seed, out, scope=scope)
        receiving = me.spawn(rng.choice((_receives, _areceives)), into, scope=scope)
        sending.wait()
        return bool(receiving.wait() == list(range(_VALUES)))


def _interrupt(rng: random.Random, chans: list[Any], peers: list[Task]) -> str:
    """Leave *peers* alone, or stop them as they send; returns how."""
    how = rng.choice(("left alone", "closed", "cancelled", "killed"))
    if how == "left alone":
        return how
    time.sleep(rng.random() * 0.2)  # most of it, the processes are starting
    if how == "closed":
        for chan in chans:
            chan.close()
    elif how == "killed":
        rng.choice(peers[1:]).kill()
    for peer in peers:  # one whose other side is gone waits for good
        peer.cancel()
    return how


class Chans(_Stress):
    """Two or three processes in a ring, each sending to the next over a
    small Chan and receiving from the last: some interrupted."""

    name = "chan"
    help_text = "processes that send to each other both ways"
    rounds = 200

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """One ring, this process in it; every task of it ends."""
        count = rng.randint(2, 3)
        chans = [Chan[_Value](rng.randint(0, 2)) for _ in range(count)]
        with _running(lg) as rt:
            peers = [
                rt.spawn(
                    _peer,
                    rng.getrandbits(32),
                    chans[i],
                    chans[i - 1],
                    target=Target.ISOLATED if i else Target.LOCAL,
                )
                for i in range(count)
            ]
            how = _interrupt(rng, chans, peers)
            if not _all_end(peers, _DUE_PROCESSES):
                return _STUCK
            if how == "left alone" and not all(peer.wait(0) for peer in peers):
                return f"{_UNEXPECTED} values out of order"
            return how


# -- shutdown: a runtime or a Scope stopped as its tasks spawn and wait --------


def _moves(chan: Chan[int]) -> None:
    """Send and receive until stopped."""
    stop = this_task().stop
    with contextlib.suppress(StoppedError):
        while not stop.is_set():
            chan.send(0, stop=stop)
            chan.recv(stop=stop)


async def _amoves(chan: Chan[int]) -> None:
    """_moves(), a coroutine."""
    stop = this_task().stop
    with contextlib.suppress(StoppedError):
        while not stop.is_set():
            await chan.asend(0, stop=stop)
            await chan.arecv(stop=stop)


def _spawns(seed: int, chan: Chan[int]) -> None:
    """Spawn tasks until refused, then wait for them all."""
    rng, me = random.Random(seed), this_task()
    subs: list[Task] = []
    with contextlib.suppress(StoppedError, RuntimeError):  # the spawn's refusals
        while len(subs) < 20:
            subs.append(me.spawn(rng.choice((_moves, _amoves)), chan))
            time.sleep(rng.random() * 0.0002)
    for sub in subs:
        sub.join()


async def _aspawns(seed: int, chan: Chan[int]) -> None:
    """_spawns(), a coroutine."""
    rng, me = random.Random(seed), this_task()
    subs: list[Task] = []
    with contextlib.suppress(StoppedError, RuntimeError):  # the spawn's refusals
        while len(subs) < 20:
            subs.append(me.spawn(rng.choice((_moves, _amoves)), chan))
            await chan.arecv(stop=me.stop)
    for sub in subs:
        await sub.ajoin()


class Shutdown(_Stress):
    """Shut a runtime down, or cancel and join a Scope of it, as their tasks
    spawn, send and wait; one round in eight has processes."""

    name = "shutdown"
    help_text = "a runtime or a scope stopped as its tasks spawn and wait"
    rounds = 1000

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """One runtime, closed by one thread or two at once."""
        with _running(lg) as rt:
            scope = Scope(rt) if rng.random() < 0.5 else None
            tasks = self._spawned(rt, scope, rng, processes=n % 8 == 0)
            if scope is not None and not scope.cancel(math.inf).join(_DUE_PROCESSES):
                _show_stacks()
                return _STUCK
            return self._shut_down(rt, tasks, rng.random() < 0.5)

    def _spawned(
        self, rt: Runtime, scope: Scope | None, rng: random.Random, processes: bool
    ) -> list[Task]:
        """The tasks of a round, spawned in *scope*, a moment ago."""
        chan = Chan[int](rng.randint(0, 2))
        calls = [_spawns, _aspawns, _moves, _amoves]
        rng.shuffle(calls)
        tasks = []
        for call in calls:
            args = (chan,) if call in (_moves, _amoves) else (rng.getrandbits(32), chan)
            tasks.append(rt.spawn(call, *args, scope=scope))
        if processes:
            seed = rng.getrandbits(32)
            isolated = Target.ISOLATED
            tasks.append(rt.spawn(_spawns, seed, chan, target=isolated, scope=scope))
            sched = Scheduler(rt, scope=scope, kind=rng.choice(list(TaskKind)))
            tasks += [sched, sched.spawn(_tree, seed, _DEPTH)]
        time.sleep(rng.random() * (0.3 if processes else 0.003))
        return tasks

    def _shut_down(self, rt: Runtime, tasks: list[Task], twice: bool) -> str:
        """Cancel and join *rt*, from another thread at the same time if *twice*."""
        begun = time.monotonic()
        other = threading.Thread(target=_end, args=(rt, _DUE_PROCESSES))
        if twice:
            other.start()
        ended = _end(rt, _DUE_PROCESSES)
        if twice:
            other.join(_DUE_PROCESSES + _DUE)
        if not ended or other.is_alive():
            return _STUCK
        if time.monotonic() - begun >= _DUE_PROCESSES:
            return _STUCK
        if any(task.alive() or task.lost for task in tasks):
            return f"{_UNEXPECTED} a task left"
        return "shut down twice" if twice else "shut down"


# -- cross: a process task's tasks, their ends told on a done of this process -

# Where the child runs a task it spawns, and how often: LOCAL, held by a Scope
# here; SCHED and ISOLATED, asked of this process
_CROSS_TARGETS = {Target.LOCAL: 3, Target.SCHED: 3, Target.ISOLATED: 1}

# Chunks of spinning a task of the child runs at most, watching its stop
_CHUNKS = 100

# Seconds the ends of a round's tasks have to come once its Scope is cancelled, and
# then for one told twice to show
_DUE_TOLD = 5.0
_TWICE = 0.05

# A task the child spawned: its id and its seed
_Spawned = tuple[int, int]


def _ends_as(seed: int) -> int:
    """How a task of the child that is not stopped ends: ValueError(*seed*)
    raised, or *seed* returned."""
    if seed % 3 == 0:
        raise ValueError(seed)
    return seed


def _crossed(seed: int) -> int | None:
    """A task of the child: spin, watching its stop, then end as _ends_as();
    None once stopped."""
    stop = this_task().stop
    for _ in range(seed % _CHUNKS):
        if stop.is_set():
            return None
        _spin(2000)
    return _ends_as(seed)


async def _acrossed(seed: int) -> int | None:
    """_crossed(), a coroutine."""
    stop = this_task().stop
    for _ in range(seed % _CHUNKS):
        if stop.is_set():
            return None
        _spin(2000)
        await asyncio.sleep(0)
    return _ends_as(seed)


def _spawns_across(
    seed: int, done: Chan[TaskDone], ids: Chan[_Spawned], dies_after: int
) -> None:
    """In the child: spawn tasks with *done*, sending each one's id and seed
    on *ids*, then wait for them; with *dies_after*, exit at once after the
    *dies_after*th, or the last if fewer."""
    rng, me = random.Random(seed), this_task()
    subs, count = [], rng.randint(1, 6)
    dies_after = min(dies_after, count)
    for i in range(count):
        sub_seed = rng.getrandbits(32)
        fn = rng.choice((_crossed, _acrossed))
        at = rng.choices(list(_CROSS_TARGETS), list(_CROSS_TARGETS.values()))[0]
        sub = me.spawn(fn, sub_seed, target=at, done=done)
        # Waits: the spawn was asked of this process before the id comes
        ids.send((sub.id, sub_seed), stop=me.stop)
        subs.append(sub)
        if i + 1 == dies_after:
            os._exit(1)
    for sub in subs:
        sub.join(stop=me.stop)


def _drained(chan: Chan[Any], wait: float = 0.0) -> list[Any]:
    """What *chan* holds now, and what comes within *wait* seconds of the last."""
    values = []
    with contextlib.suppress(TimeoutError):
        while True:
            values.append(chan.recv(wait))
    return values


def _told_by(
    done: Chan[TaskDone], spawned: dict[int, int]
) -> dict[int, list[TaskDone]]:
    """The ends told on *done*, by task: those of every task in *spawned*
    waited for, up to _DUE_TOLD seconds, then any other, or a second one."""
    told: dict[int, list[TaskDone]] = {}
    deadline = time.monotonic() + _DUE_TOLD
    while any(task_id not in told for task_id in spawned):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        with contextlib.suppress(TimeoutError):
            end = done.recv(left)
            told.setdefault(end.task_id, []).append(end)
    for end in _drained(done, _TWICE):
        told.setdefault(end.task_id, []).append(end)
    return told


def _wrong_ends(told: dict[int, list[TaskDone]], spawned: dict[int, int]) -> str:
    """What is wrong in the ends *told*, of tasks the child said it *spawned*
    and of any it spawned as it died; "" if nothing."""
    if missing := [task_id for task_id in spawned if task_id not in told]:
        return f"{_UNEXPECTED} {len(missing)} ends never told"
    for ends in told.values():
        ordinary = [end for end in ends if end.overdue is None]
        if len(ordinary) != 1 or ends[0] is not ordinary[0]:
            return f"{_UNEXPECTED} an end told {len(ordinary)} times, or late first"
        if len(ends) > 2 or (
            len(ends) == 2 and not isinstance(ends[0].error, TaskLostError)
        ):
            return f"{_UNEXPECTED} a late end with no loss before it"
    return ""


def _not_died(child: Task) -> str:
    """What is wrong if *child*, ended, did not exit as told; "" if it did."""
    try:
        child.wait(0)
    except ProcessExitError:
        return ""
    except Exception as e:
        return f"{_UNEXPECTED} the child did not die: {e!r}"
    return f"{_UNEXPECTED} the child did not die: it returned"


def _wrong_outcomes(told: dict[int, list[TaskDone]], spawned: dict[int, int]) -> str:
    """What is wrong in how the tasks the child *spawned* ended, left alone."""
    for task_id, seed in spawned.items():
        end = told[task_id][0]
        if seed % 3 == 0:
            right = isinstance(end.error, ValueError) and end.error.args == (seed,)
        else:
            right = end.error is None and end.result == seed
        if not right:
            return f"{_UNEXPECTED} a task told the wrong end: {end!r}"
    return ""


class Cross(_Stress):
    """A process task's child spawns tasks held here, or asks this process to
    spawn them, each with a done of this process: some left alone, some
    disturbed. Each task's end is told on it once, a late end only after a
    loss; left alone, as the task ended."""

    name = "cross"
    help_text = "a process task's tasks, their ends told on a done of this process"
    rounds = 100

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """One process task and the tasks it spawns, in a Scope cancelled and
        joined after."""
        how = rng.choice(
            ("left alone", "cancelled", "killed", "child died", "scope cancelled")
        )
        dies_after = rng.randint(1, 6) if how == "child died" else 0
        done, ids = Chan[TaskDone](None), Chan[_Spawned](None)
        policy = SchedulerPolicy(max_workers=1, sync_slots=2, async_slots=2)
        spawner = functools.partial(Scheduler, policy=policy)
        with _running(lg, _DUE_PROCESSES, spawner=spawner) as rt:
            scope = Scope(rt)
            args = (rng.getrandbits(32), done, ids, dies_after)
            isolated = Target.ISOLATED
            child = rt.spawn(_spawns_across, *args, target=isolated, scope=scope)
            self._disturb(rng, how, scope, child)
            # It waits for its tasks: the cancel stops none left alone
            if not _all_end([child], _DUE_PROCESSES):
                return _STUCK
            if not scope.cancel(math.inf).join(_DUE_PROCESSES):
                _show_stacks()
                return _STUCK
            spawned = dict(_drained(ids))
            told = _told_by(done, spawned)
            wrong = _wrong_ends(told, spawned)
            if not wrong and how == "child died":
                wrong = _not_died(child)
            if not wrong and how == "left alone":
                child.wait(0)  # a child that failed fails the round
                wrong = _wrong_outcomes(told, spawned)
            return wrong or how

    def _disturb(self, rng: random.Random, how: str, scope: Scope, child: Task) -> None:
        """Disturb the round as *how* says, a moment after its start."""
        if how in ("left alone", "child died"):
            return
        time.sleep(rng.random() * 0.05)
        if how == "cancelled":
            child.cancel()
        elif how == "killed":
            child.kill()
        else:
            scope.cancel(math.inf)


# -- depends: readiness told across processes, dependents let go on it --------

# Pairs of services a round spawns: each a dependent and its dependency
_PAIRS = 4


class _Lasting(Service):
    """A service ready as its run begins, which spins *steps* at a time until
    it is stopped."""

    def __init__(self, name: str, depends_on: tuple[str, ...], steps: int) -> None:
        """A service named *name*, started after those in *depends_on*."""
        self._name, self._steps = name, steps
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        """Its name, as given."""
        return self._name

    def run(self) -> None:
        """Spin until stopped."""
        _spin_until_stopped(self._steps)


class Depends(_Stress):
    """Services on process workers, and one depending on each, spawned
    before it: each dependency's Ready, posted from its worker, lets its
    dependent go; none is failed or left waiting."""

    name = "depends"
    help_text = "dependents let go as their dependencies' readiness is told across"
    rounds = 100

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """_PAIRS pairs, each dependent spawned first, on SCHED or ISOLATED."""
        target = rng.choice((Target.SCHED, Target.ISOLATED))
        # A sync slot for each service: each holds one as it runs
        policy = SchedulerPolicy(max_workers=2, sync_slots=_PAIRS)
        spawner = functools.partial(Scheduler, policy=policy)
        with _running(lg, _DUE_PROCESSES, spawner=spawner) as rt:
            config = ServicesConfig(target=target)
            services = Services.start(rt, config)
            dependents = []
            for i in range(_PAIRS):
                api = _Lasting(f"api{i}", (f"db{i}",), _steps(rng))
                dependents.append(services.spawn(api))
                services.spawn(_Lasting(f"db{i}", (), _steps(rng)))
            wrong = _not_let_go(dependents)
            services.cancel()
            if not _all_end([services], _DUE_PROCESSES):
                return _STUCK
            services.wait(0)  # a stop that raised fails the round
            return wrong or target.name.lower()


def _not_let_go(dependents: list[ServiceTask]) -> str:
    """How a dependent was not ready, if one was not; "" if each was."""
    for task in dependents:
        try:
            task.wait_ready(_DUE_PROCESSES)
        except DependencyError as e:
            return f"{_UNEXPECTED} failed: {e}"
        except TimeoutError:
            _show_stacks()
            return _STUCK
    return ""


_COMMANDS: tuple[type[_Stress], ...] = (
    ThreadStop,
    Nested,
    Pooled,
    Chans,
    Shutdown,
    Cross,
    Depends,
)


class All(_Stress):
    """Run every command, with the same seed, and the same rounds if given."""

    name = "all"
    help_text = "every command"
    commands = _COMMANDS

    def run(self, **kwargs: Any) -> int:
        """Run each command; 1 if a round of any went wrong."""
        rounds, seed = self.args.rounds, self.args.seed
        results = [
            command(self).stress(self.lg, rounds, seed) for command in self.commands
        ]
        return max(results)


class Deadlocks(All):
    """Run the commands whose tasks wait for each other."""

    name = "deadlocks"
    help_text = "nested, pool, chan, shutdown and cross: tasks that wait for each other"
    commands = (Nested, Pooled, Chans, Shutdown, Cross)


# The commands that run others
_GROUPS: tuple[type[All], ...] = (Deadlocks, All)


def _app() -> Any:
    """The app, a tool for each command."""
    tools = AppBuilder("runtime_stress").with_description(
        "Repeat a runtime scenario at random timings; every round must end"
    )
    tools = tools.logging(level="debug").cli(log_level=True, quiet=True).tools
    for command in (*_COMMANDS, *_GROUPS):
        tools = tools.with_tool(command())
    return tools.done().build()


def _with_command(args: list[str]) -> list[str]:
    """*args*, with ``all`` put in where no command is named: before the
    first of a command's own options, which follow it."""
    names = {command.name for command in (*_COMMANDS, *_GROUPS)}
    if names & set(args) or {"-h", "--help"} & set(args):
        return args
    own = [i for i, arg in enumerate(args) if arg in _OWN_OPTIONS]
    at = own[0] if own else len(args)
    return [*args[:at], All.name, *args[at:]]


if __name__ in ("__main__", "__mp_main__"):  # the latter: in a child process
    _prepare_process()

if __name__ == "__main__":
    sys.argv[1:] = _with_command(sys.argv[1:])
    sys.exit(_app().main())
