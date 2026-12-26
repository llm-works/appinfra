# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for spawn() with the SCHED or ISOLATED target in a process task's
child: a task the main runtime spawns."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
import types
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest

from appinfra.runtime import (
    After,
    Chan,
    ChanClosedError,
    Group,
    Pool,
    PoolFullError,
    Promise,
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
from appinfra.runtime.core.cross.controls import (
    _Child,
    child_endpoint,
    child_receivers,
)
from appinfra.runtime.core.process import _ProcessTask
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a step expected now may take: the failure path
DUE = 30.0


# One worker, so that its pid is known
ONE_WORKER = SchedulerPolicy(min_workers=1, max_workers=1)


class Kept(logging.Handler):
    """Keeps the records it handles."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _runtime(**config: Any) -> Iterator[Runtime]:
    """A runtime with a spawner: a child's SCHED task goes to its worker."""
    with Runtime(
        quiet_lg(), local_config(**config), spawner=lambda rt: Scheduler(rt, ONE_WORKER)
    ) as runtime:
        yield runtime


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """The runtime of most tests here, with the default config."""
    yield from _runtime()


@pytest.fixture
def rt_gives_up_at_once() -> Iterator[Runtime]:
    """The rt fixture's runtime with no kill_timeout, for a kill that is never obeyed."""
    yield from _runtime(kill_timeout=0)


@pytest.fixture
def worker(rt: Runtime) -> int:
    """The pid of the spawner's one worker."""
    assert rt.spawner is not None
    pid: int = rt.spawner.spawn(os.getpid).wait(DUE)
    return pid


# The child imports these by name: module level


def fails(message: str) -> None:
    raise ValueError(message)


def told_to_stop(up: Chan[None]) -> bool:
    """Reports on *up* once running, then: True once told to stop."""
    up.send(None)
    return this_task().stop.wait(DUE)


def says_once_let_go(gate: Chan[None], said: Chan[int]) -> None:
    """Waits for *gate*, then sends its pid on *said*."""
    gate.recv(DUE)
    said.send(os.getpid())


def says_if_told(up: Chan[None], said: Chan[bool]) -> None:
    """Reports on *up* once running, then sends whether it was told to stop."""
    up.send(None)
    said.send(this_task().stop.wait(DUE / 3))


def sends(on: Chan[str], value: str) -> None:
    on.send(value)


def its_id() -> int:
    return this_task().id


def pid_of_a_remote_task(target: Target) -> tuple[int, int]:
    """This process's pid, and that of a task the main runtime spawned."""
    remote = this_task().spawn(os.getpid, target=target)
    return os.getpid(), remote.wait(DUE)


async def apid_of_a_remote_task(target: Target) -> tuple[int, int]:
    """pid_of_a_remote_task(), spawned and awaited on the loop."""
    return os.getpid(), await this_task().spawn(os.getpid, target=target)


def pid_from_a_local_task(target: Target) -> tuple[int, int]:
    """pid_of_a_remote_task(), in a task of this process."""
    pids: tuple[int, int] = this_task().spawn(pid_of_a_remote_task, target).wait(DUE)
    return pids


def describes_an_isolated_task() -> tuple[TaskKind, bool, bool]:
    """Of a remote task in a process of its own: its Task's kind, whether that
    has a process, and whether its id is the task's own."""
    t = this_task().spawn(its_id, target=Target.ISOLATED)
    return t.kind, t.process is not None, t.wait(DUE) == t.id


def pid_of_a_remote_process_here() -> int | None:
    """The pid this process knows of a remote task's child: none."""
    remote = this_task().spawn(os.getpid, target=Target.ISOLATED)
    process = remote.process
    assert process is not None
    pid = process.detail().pid
    remote.wait(DUE)
    return pid


def error_of_a_remote_task(message: str) -> str:
    remote = this_task().spawn(fails, message, target=Target.SCHED)
    try:
        remote.wait(DUE)
    except ValueError as e:
        return str(e)
    return "no error"


def cancels_a_remote_task(up: Chan[None]) -> bool:
    """What a remote told_to_stop() returns, once cancelled from here."""
    remote = this_task().spawn(told_to_stop, up, target=Target.SCHED)
    up.recv(DUE)
    told: bool = remote.cancel().wait(DUE)
    return told


async def acancels_a_remote_task(up: Chan[None]) -> bool:
    """cancels_a_remote_task(), on the loop."""
    remote = this_task().spawn(told_to_stop, up, target=Target.SCHED)
    await up.arecv()
    told: bool = await remote.cancel()
    return told


def ignores_its_stop(up: Chan[None]) -> None:
    """Reports on *up* once running, then sleeps through any stop."""
    up.send(None)
    time.sleep(DUE)


def kills_a_remote_process_task(up: Chan[None]) -> tuple[bool, str]:
    """Whether a remote task that ignores its stop ended on a kill from here,
    and the kind of error its wait raised."""
    remote = this_task().spawn(ignores_its_stop, up, target=Target.ISOLATED)
    up.recv(DUE)
    ended = remote.kill().join(DUE)
    try:
        remote.wait(0)
    except Exception as e:
        return ended, type(e).__name__
    return ended, "no error"


def sends_on_a_chan_of_its_own() -> str:
    """What a remote task sent on a Chan made here."""
    made: Chan[str] = Chan(None)
    this_task().spawn(sends, made, "sent", target=Target.SCHED).wait(DUE)
    return made.recv(DUE)


def echoes(asked: Chan[str], said: Chan[str]) -> None:
    """In a process of its own: answer each value asked until the Chan closes."""
    with contextlib.suppress(ChanClosedError):
        while True:
            said.send(asked.recv(DUE) + "!", timeout=DUE)


async def aechoes(asked: Chan[str], said: Chan[str]) -> None:
    with contextlib.suppress(ChanClosedError):
        while True:
            await said.asend(await asked.arecv(DUE) + "!", timeout=DUE)


def talks_to_a_process_of_its_asking(echo: Callable[..., Any]) -> list[str]:
    """What a task in a third process answered on Chans made here, both ways."""
    asked: Chan[str] = Chan(None)
    said: Chan[str] = Chan(None)
    task = this_task().spawn(echo, asked, said, target=Target.ISOLATED)
    answers = []
    for value in ("a", "b"):
        asked.send(value, timeout=DUE)
        answers.append(said.recv(DUE))
    asked.close()
    task.wait(DUE)
    return answers


def spawns_a_partial_of_a_chan(said: Chan[str]) -> None:
    fn = functools.partial(sends, said)
    this_task().spawn(fn, "x", target=Target.SCHED).wait(DUE)


def spawns_what_does_not_pickle() -> list[str]:
    """What spawn() raised for a function, then an argument, that does not pickle."""
    raised = []
    for fn, *args in [(lambda: None,), (print, lambda: None)]:
        try:
            this_task().spawn(fn, *args, target=Target.SCHED)
        except TypeError as e:
            raised.append(str(e))
    return raised


class NotUnpickledError(Exception):
    """Pickles, but is called with too few arguments as it unpickles."""

    def __init__(self, first: str, second: str) -> None:
        super().__init__(first + second)


def function_of_a_module_made_here() -> Callable[..., Any]:
    """A function the main process cannot import: its module is made here."""
    module = types.ModuleType("made_in_the_child")
    exec("def fn(): pass", module.__dict__)
    sys.modules[module.__name__] = module
    fn: Callable[..., Any] = module.fn
    return fn


def spawns_what_does_not_unpickle() -> list[str]:
    """What the waits raised for an argument, then a function, that does not
    unpickle in the main process."""
    raised = []
    for fn, *args in [
        (print, NotUnpickledError("a", "b")),
        (function_of_a_module_made_here(),),
    ]:
        try:
            this_task().spawn(fn, *args, target=Target.SCHED).wait(DUE / 3)
        except Exception as e:
            raised.append(type(e).__name__)
    return raised


def returns_what_does_not_pickle() -> Callable[[], None]:
    return lambda: None


def error_of_an_end_that_does_not_pickle() -> str:
    """The kind of error the wait raised for a remote task whose result does
    not pickle where it ran."""
    remote = this_task().spawn(returns_what_does_not_pickle, target=Target.SCHED)
    try:
        remote.wait(DUE / 3)
    except Exception as e:
        return type(e).__name__
    return "no error"


class PicklesOutsideTheMain:
    """A value that pickles in a child, and not in the main process."""

    def __reduce__(self) -> tuple[Any, ...]:
        if mp.parent_process() is None:
            raise TypeError("not pickled in the main process")
        return (PicklesOutsideTheMain, ())


def returns_one_the_main_cannot_send_on() -> PicklesOutsideTheMain:
    return PicklesOutsideTheMain()


def error_of_an_end_the_main_cannot_send_on() -> str:
    """The kind of error the wait raised for an ISOLATED task whose result
    crosses to the main process, and cannot cross on to this one."""
    fn = returns_one_the_main_cannot_send_on
    remote = this_task().spawn(fn, target=Target.ISOLATED)
    try:
        remote.wait(DUE / 3)
    except Exception as e:
        return type(e).__name__
    return "no error"


def raises_with_notes_not_a_list() -> None:
    error = ValueError("noted")
    error.__notes__ = ("set by hand",)  # type: ignore[assignment]
    raise error


def error_with_notes_not_a_list(target: Target) -> str:
    """The kind of error the wait raised for a remote task whose error has
    __notes__ that is not a list."""
    remote = this_task().spawn(raises_with_notes_not_a_list, target=target)
    try:
        remote.wait(DUE / 3)
    except Exception as e:
        return type(e).__name__
    return "no error"


def raises_what_does_not_unpickle() -> None:
    raise NotUnpickledError("a", "b")


def error_that_does_not_unpickle_here() -> str:
    """The kind of error the wait raised for a remote task whose own error
    does not unpickle in this process."""
    remote = this_task().spawn(raises_what_does_not_unpickle, target=Target.SCHED)
    try:
        remote.wait(DUE / 3)
    except Exception as e:
        return type(e).__name__
    return "no error"


def _rebuilt_unless_in(pid: int) -> NotUnpickledInError:
    if os.getpid() == pid:
        raise TypeError("not unpickled in the process that asked")
    return NotUnpickledInError(pid)


class NotUnpickledInError(Exception):
    """Unpickles in every process but the one of *pid*."""

    def __init__(self, pid: int) -> None:
        super().__init__(pid)
        self.pid = pid

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuilt_unless_in, (self.pid,))


def raises_one_that_fails_to_unpickle_in(pid: int) -> None:
    raise NotUnpickledInError(pid)


def error_of_an_end_that_does_not_unpickle_here() -> str:
    """What the wait raised for an ISOLATED task whose error unpickles in the
    main process, and not in this one."""
    fn = raises_one_that_fails_to_unpickle_in
    remote = this_task().spawn(fn, os.getpid(), target=Target.ISOLATED)
    try:
        remote.wait(DUE / 3)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return "no error"


def held_here() -> int:
    """How many Chans this process's link holds as handed to the other side."""
    return len(child_endpoint().home._objects)


def holds_after_a_refused_spawn() -> int:
    """What the link holds more after a spawn refused for its name, with a
    Chan in its arguments."""
    before = held_here()
    with contextlib.suppress(TypeError):
        this_task().spawn(sends, Chan(None), "x", name=3, target=Target.SCHED)  # type: ignore[arg-type]
    return held_here() - before


def holds_after_a_request_past_a_frame() -> tuple[str, int, int]:
    """A spawn, with a Chan in its arguments, whose call fits a frame and whose
    request, with its long name, does not: the error spawn() raised, and what
    the link and its receivers hold more after it. The frame is cut to 2000
    bytes here, in place of a call of a GiB."""
    before = (held_here(), len(child_receivers()._by_key))
    with patch("appinfra.runtime.chan.codec.MAX_PAYLOAD", 2000):
        try:
            this_task().spawn(
                sends, Chan(None), "x", name="n" * 5000, target=Target.SCHED
            )
            raised = "nothing"
        except ValueError as e:
            raised = type(e).__name__
    after = (held_here(), len(child_receivers()._by_key))
    return raised, after[0] - before[0], after[1] - before[1]


def holds_after_a_join_past_a_frame() -> tuple[str, int]:
    """A process task of a Scope in the main process: a task spawned here,
    held there, whose Join, with its long name, does not fit the frame, cut to
    2000 bytes: the error spawn() raised, and how many more receivers the link
    has after it."""
    before = len(child_receivers()._by_key)
    with patch("appinfra.runtime.chan.codec.MAX_PAYLOAD", 2000):
        try:
            this_task().spawn(int, name="n" * 5000)
            raised = "nothing"
        except ValueError as e:
            raised = type(e).__name__
    return raised, len(child_receivers()._by_key) - before


def holds_after_a_pooled_request_past_a_frame() -> tuple[str, int]:
    """holds_after_a_request_past_a_frame(), through a Pool: its gates launch
    the task once spawn() has returned, so the error ends the task: the
    error's type, and what the link holds more."""
    before = held_here()
    with patch("appinfra.runtime.chan.codec.MAX_PAYLOAD", 2000):
        pooled = Pool(this_task(), 1).spawn(
            sends, Chan(None), "x", name="n" * 5000, target=Target.SCHED
        )
        try:
            pooled.wait(DUE)
            raised = "nothing"
        except ValueError as e:
            raised = type(e).__name__
    return raised, held_here() - before


def holds_after_a_full_pool(gated: bool) -> tuple[str, int, bool, int]:
    """A spawn, with a Chan in its arguments, through a Pool that is full, or
    that was once its task came to it: the error, what the link holds more
    after it, and of the task, if there is one, whether it has ended for
    join() and the size of the encoded call its handle still holds."""
    pool, go = Pool(this_task(), 1, capacity=0), Promise[None]()
    release: Chan[None] = Chan(None)
    first = pool.spawn(release.recv, target=Target.LOCAL)
    before = held_here()
    task: Any = None
    try:
        on = After(pool, go) if gated else pool
        task = on.spawn(sends, Chan(None), "x", target=Target.SCHED)
        go.settle(None)
        task.wait(DUE)
        raised = "nothing"
    except PoolFullError as e:
        raised = type(e).__name__
    release.send(None)
    first.wait(DUE)
    ended = task is None or task._t.join(DUE)  # Private
    kept = 0 if task is None else len(task._t._request.call)
    return raised, held_here() - before, ended, kept


def holds_after_a_spawn_once_stopped(up: Chan[None]) -> int:
    """What the link holds more after a spawn made once this task was told
    to stop, with a Chan in its arguments: its task is let go, never sent."""
    up.send(None)
    assert this_task().stop.wait(DUE), "the stop never came"
    before = held_here()
    remote = this_task().spawn(sends, Chan(None), "x", target=Target.SCHED)
    remote.join(DUE)
    return held_here() - before


def holds_after_a_spawn_the_ended_link_refused() -> int:
    """What the link holds more after a spawn, with a Chan in its arguments,
    asked for once the link has ended: the ask is refused, nothing sent."""
    # Takes this process's ids: LOCAL, it hands over no Chan, whose release
    # could come in during the count
    this_task().spawn(int).wait(DUE)
    controls = _Child.controls
    assert controls is not None
    # As link_ended() marks it, without the stop it sets: the ask is refused
    with controls._lock:
        controls._ended = True
    before = held_here()
    remote = this_task().spawn(sends, Chan(None), "x", target=Target.SCHED)
    remote.join(DUE)
    return held_here() - before


def call_held_once_ended() -> tuple[int, bool]:
    """What a remote task's handle still holds of its call once ended: the
    size of its encoded call, and whether it keeps the packed call."""
    remote = this_task().spawn(len, bytes(1 << 20), target=Target.SCHED)
    remote.wait(DUE)
    handle: Any = remote._t
    return len(handle._request.call), handle._call is not None


async def ticks() -> AsyncIterator[int]:
    """An async generator function: no task runs one."""
    yield 1


def spawns_with_bad_arguments() -> list[str]:
    """What spawn() itself raised for each bad argument; "nothing" if it
    returned a Task, whose wait would raise instead."""
    bad: list[tuple[object, dict[str, object]]] = [
        (os.getpid, {"derive_lg": ""}),
        (os.getpid, {"name": 3}),
        (ticks, {}),
    ]
    raised = []
    for fn, options in bad:
        try:
            this_task().spawn(fn, target=Target.SCHED, **options)  # type: ignore[arg-type]
        except (TypeError, ValueError) as e:
            raised.append(type(e).__name__)
        else:
            raised.append("nothing")
    return raised


def pids_through_a_group_and_a_pool() -> tuple[list[int], int]:
    group = Group(this_task())
    group.spawn(os.getpid, target=Target.SCHED)
    pooled = Pool(this_task(), 2).spawn(os.getpid, target=Target.SCHED)
    return group.wait(DUE), pooled.wait(DUE)


def leaves_a_remote_task(gate: Chan[None], said: Chan[int]) -> None:
    this_task().spawn(says_once_let_go, gate, said, target=Target.SCHED)


async def asends(on: Chan[str], value: str) -> None:
    await on.asend(value)


def leaves_an_async_remote_task(said: Chan[str]) -> None:
    this_task().spawn(asends, said, "late", target=Target.SCHED)


def leaves_a_remote_task_it_owns(up: Chan[None], said: Chan[bool]) -> None:
    """Returns with a remote task of a Scope made here still running."""
    me = this_task()
    me.spawn(says_if_told, up, said, target=Target.SCHED, scope=Scope(me))
    up.recv(DUE)


def dies_with_a_remote_task(up: Chan[None], said: Chan[bool]) -> None:
    """Exits, nothing unwound, once a remote task of a Scope made here runs."""
    me = this_task()
    me.spawn(says_if_told, up, said, target=Target.SCHED, scope=Scope(me))
    up.recv(DUE)
    os._exit(1)


def leaves_its_scope_once_the_link_ends(up: Chan[None], gate: Chan[None]) -> str:
    """Leaves a Scope, no timeout, that owns a remote task deaf to its stop,
    once this process's link has ended as its parent's death ends it."""
    me = this_task()
    with Scope(me) as scope:
        me.spawn(deaf_until_let_go, up, gate, target=Target.SCHED, scope=scope)
        up.recv(DUE)
        controls = _Child.controls
        assert controls is not None
        controls.link_ended()
    return "left"


def says_pid_of_a_remote_task(said: Chan[object]) -> None:
    """Sends the pid of a task the main runtime spawned, or the kind of
    error its wait raised."""
    try:
        said.send(this_task().spawn(os.getpid, target=Target.SCHED).wait(DUE))
    except Exception as e:
        said.send(type(e).__name__)


def runs_until_let_go(up: Chan[None], gate: Chan[None], said: Chan[int]) -> None:
    """Reports on *up* once running, then says_once_let_go()."""
    up.send(None)
    says_once_let_go(gate, said)


def dies_with_a_peer(up: Chan[None], gate: Chan[None], said: Chan[int]) -> None:
    """Exits, nothing unwound, once a remote task no Scope here owns runs."""
    this_task().spawn(runs_until_let_go, up, gate, said, target=Target.SCHED)
    up.recv(DUE)
    os._exit(1)


def says_let_go(gate: Chan[None]) -> str:
    """Waits for *gate*, then returns "let go"."""
    gate.recv(DUE)
    return "let go"


def leaves_a_remote_task_with_a_done(gate: Chan[None], done: Chan[TaskDone]) -> None:
    this_task().spawn(says_let_go, gate, target=Target.SCHED, done=done)


def is_told_on_its_own_done(chans: Chan[Chan[TaskDone]]) -> tuple[object, str]:
    """Sends a done Chan of this process on *chans*; the end told on it, as
    its result and its error's class name."""
    done: Chan[TaskDone] = Chan(None)
    chans.send(done)
    end = done.recv(DUE)
    return end.result, type(end.error).__name__


def is_refused_with_a_done(done: Chan[TaskDone]) -> None:
    """Spawns what the main process cannot decode, with *done*, and waits for
    the refusal."""
    call = (print, NotUnpickledError("a", "b"))
    this_task().spawn(*call, target=Target.SCHED, done=done).join(DUE)


def reports_then_says_let_go(up: Chan[None], gate: Chan[None]) -> str:
    up.send(None)
    return says_let_go(gate)


def dies_with_a_remote_task_with_a_done(
    up: Chan[None], gate: Chan[None], done: Chan[TaskDone]
) -> None:
    """Exits, nothing unwound, once its remote task with *done* runs."""
    call = (reports_then_says_let_go, up, gate)
    this_task().spawn(*call, target=Target.SCHED, done=done)
    up.recv(DUE)
    os._exit(1)


def member_spawns_a_local_task_with_a_done(
    gate: Chan[None], done: Chan[TaskDone]
) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done*, held in that Scope too, and wait for it."""
    this_task().spawn(says_let_go, gate, done=done).wait(DUE)


def member_spawns_what_fails_after_its_join(done: Chan[TaskDone]) -> str:
    """A process task of a Scope in the main process: spawn a task here with
    *done* whose logger name a library's logger holds, so the spawn raises
    once the main process was asked to hold it; what it raised."""
    parent = this_task().lg.name
    library_lg = logging.getLogger(parent.rstrip("/") + "/taken")  # as derive()
    try:
        this_task().spawn(its_id, derive_lg="taken", done=done)
    except Exception as e:
        return type(e).__name__
    finally:
        library_lg.manager.loggerDict.pop(library_lg.name, None)
    return "spawned"


def task_type_of_a_module_made_here() -> type[Task]:
    """A Task subclass the main process cannot import: its module is made here."""
    module = types.ModuleType("tasks_made_in_the_child")
    exec("from appinfra.runtime import Task\nclass Made(Task): pass", module.__dict__)
    sys.modules[module.__name__] = module
    made: type[Task] = module.Made
    return made


def member_spawns_what_the_main_cannot_hold(done: Chan[TaskDone]) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done*, in a Scope whose task_type the main process cannot import,
    and wait for it: refused there, it is stopped."""
    scope = Scope(this_task(), task_type=task_type_of_a_module_made_here())
    call = (told_to_stop, Chan[None](None))
    this_task().spawn(*call, done=done, scope=scope).join(DUE)


def member_dies_with_what_the_main_cannot_hold(
    ids: Chan[int], done: Chan[TaskDone]
) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done* that the main process refuses to hold and its stop does not end,
    send its id, then exit, nothing unwound, while it runs. The send, a call
    to the main process, comes back after the join it asked first."""
    up: Chan[None] = Chan(None)
    scope = Scope(this_task(), task_type=task_type_of_a_module_made_here())
    call = (deaf_until_let_go, up, Chan[None](None))
    task = this_task().spawn(*call, done=done, scope=scope)
    up.recv(DUE)
    ids.send(task.id)
    os._exit(1)


def member_spawns_what_the_main_cannot_hold_with_no_done() -> bool:
    """A process task of a Scope in the main process: spawn a task here with no
    done, in a Scope whose task_type the main process cannot import; what
    it returned once refused there and stopped."""
    scope = Scope(this_task(), task_type=task_type_of_a_module_made_here())
    task = this_task().spawn(told_to_stop, Chan[None](None), scope=scope)
    result: bool = task.wait(DUE)
    return result


def member_loses_what_the_main_cannot_hold(
    gate: Chan[None], said: Chan[bool], bye: Chan[None], done: Chan[TaskDone]
) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done* that the main process refuses to hold and its stop does not end,
    kill it, say whether it is lost, and stay until *bye*."""
    up: Chan[None] = Chan(None)
    scope = Scope(this_task(), task_type=task_type_of_a_module_made_here())
    task = this_task().spawn(deaf_until_let_go, up, gate, done=done, scope=scope)
    up.recv(DUE)
    said.send(task.kill().join(DUE) and task.lost)
    bye.recv(DUE)


def member_holds_a_deaf_local_task(
    up: Chan[None],
    gate: Chan[None],
    ids: Chan[int],
    bye: Chan[None],
    done: Chan[TaskDone],
) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done* that its stop does not end, send its id, and stay until *bye*."""
    ids.send(this_task().spawn(deaf_until_let_go, up, gate, done=done).id)
    bye.recv(DUE)


def member_waits_for_a_local_failure_with_a_done(done: Chan[TaskDone]) -> list[str]:
    """A process task of a Scope in the main process: spawn a task here with
    *done* that fails, and return the notes on the error its wait raises."""
    try:
        this_task().spawn(fails, "boom", done=done).wait(DUE)
    except ValueError as e:
        return list(getattr(e, "__notes__", []))
    return ["no error"]


def returns_what_does_not_cross(how: str) -> object:
    """A result that does not pickle here, or does but not unpickle there."""
    return (lambda: None) if how == "pickle" else NotUnpickledError("a", "b")


def member_spawns_what_returns_what_does_not_cross(
    done: Chan[TaskDone], how: str
) -> None:
    """A process task of a Scope in the main process: spawn a task here with
    *done* whose result does not cross to it, *how*, and wait for its end."""
    this_task().spawn(returns_what_does_not_cross, how, done=done).join(DUE)


def member_dies_with_a_local_task_with_a_done(
    up: Chan[None], ids: Chan[int], done: Chan[TaskDone]
) -> None:
    """A process task of a Scope in the main process: exit, nothing unwound,
    once a task spawned here with *done* runs; its id is sent on *ids*."""
    ids.send(this_task().spawn(told_to_stop, up, done=done).id)
    up.recv(DUE)
    os._exit(1)


def member_spawns_a_remote_task(up: Chan[None], ids: Chan[int]) -> None:
    """A process task of a Scope in the main process: spawn a remote task
    with a plain spawn, send its id, and wait for this task's stop."""
    remote = this_task().spawn(told_to_stop, up, target=Target.SCHED)
    ids.send(remote.id)
    this_task().stop.wait(DUE)


def scopes_a_remote_task(up: Chan[None]) -> tuple[bool, bool]:
    """Whether a remote task of its Scope had ended as the block was left,
    and what it returned."""
    me = this_task()
    with Scope(me) as scope:
        remote = me.spawn(told_to_stop, up, target=Target.SCHED, scope=scope)
        up.recv(DUE)
    return not remote.alive(), remote.wait(0)


def deaf_until_let_go(up: Chan[None], gate: Chan[None]) -> str:
    """Reports on *up* once running, then waits for *gate* through any stop:
    in an empty context, where its stop does not end the wait."""
    up.send(None)
    contextvars.Context().run(gate.recv, DUE)
    return "returned late"


def loses_a_remote_task(up: Chan[None], gate: Chan[None]) -> tuple[bool, bool, bool]:
    """Kills a remote task its kill does not end: whether its Task ended, is
    lost, and raises a TaskLostError with the Task's own id."""
    remote = this_task().spawn(deaf_until_let_go, up, gate, target=Target.SCHED)
    up.recv(DUE)
    ended = remote.kill().join(DUE)
    try:
        remote.wait(0)
    except TaskLostError as e:
        return ended, remote.lost, e.task_id == remote.id
    return ended, remote.lost, False


def pools_a_lost_remote_task(
    up: Chan[None], gate: Chan[None], held: Chan[None], hold: Chan[None]
) -> list[object]:
    """Loses a remote task of a Pool of one, then lets it return: whether a
    task spawned through the pool was placed while it was lost, its late end,
    and whether that task ran after. Another job keeps the worker up, so the
    lost one's function can return."""
    spawn = this_task().spawn
    holder = spawn(deaf_until_let_go, held, hold, target=Target.SCHED)
    held.recv(DUE)
    pool = Pool(this_task(), 1)
    done: Chan[TaskDone] = Chan(None)
    remote = pool.spawn(deaf_until_let_go, up, gate, target=Target.SCHED, done=done)
    up.recv(DUE)
    remote.kill()
    lost = done.recv(DUE)
    after = pool.spawn(int)
    try:
        after.wait_accepted(0)
        placed_while_lost = True
    except TimeoutError:
        placed_while_lost = False
    gate.send(None)
    late = done.recv(DUE)
    ran_after = after.wait(DUE) == 0
    hold.send(None)
    holder.wait(DUE)
    return [type(lost.error), placed_while_lost, late.result, ran_after]


def kills_a_pending_remote_task() -> tuple[bool, bool]:
    """Kills a remote task pending in a Pool of one whose slot a local task
    holds: whether it ended, and whether the holder still ran as it did."""
    release = threading.Event()
    pool = Pool(this_task(), 1)
    holder = pool.spawn(release.wait, DUE)
    late = pool.spawn(os.getpid, target=Target.SCHED)
    late.kill()
    ended = late.join(DUE)
    held = holder.alive()
    release.set()
    return ended, held


def waits_out_a_kill_in_the_main_process(
    up: Chan[None], ids: Chan[int], gate: Chan[None]
) -> bool:
    """Whether a remote task is lost here once the main runtime lost it."""
    remote = this_task().spawn(deaf_until_let_go, up, gate, target=Target.SCHED)
    ids.send(remote.id)
    return remote.join(DUE) and remote.lost


async def holds_the_loop(held: threading.Event, release: threading.Event) -> None:
    """Blocks the loop it runs on from *held* until *release*."""
    held.set()
    release.wait(DUE)


def stops_a_remote_task_at_once(up: Chan[None], gate: Chan[None], kill: bool) -> object:
    """Cancels or kills a running remote task before the loop here has run
    anything for it: what its Task returned, or that it is lost."""
    held, release = threading.Event(), threading.Event()
    me = this_task()
    me.spawn(holds_the_loop, held, release)
    assert held.wait(DUE)
    fn = deaf_until_let_go if kill else told_to_stop
    args = (up, gate) if kill else (up,)
    remote = me.spawn(fn, *args, target=Target.SCHED)
    up.recv(DUE)
    remote.kill() if kill else remote.cancel()
    release.set()
    assert remote.join(DUE)
    return "lost" if remote.lost else remote.wait(0)


class TestFromAProcessTask:
    @pytest.mark.parametrize("fn", [apid_of_a_remote_task, pid_from_a_local_task])
    def test_any_task_of_the_process_spawns_it(
        self, rt: Runtime, worker: int, fn: Callable[..., Any]
    ) -> None:
        """An async process task, and a task it spawned in its process."""
        child, remote = rt.spawn(fn, Target.SCHED, target=Target.ISOLATED).wait(DUE)
        assert remote == worker != child

    def test_it_runs_in_the_spawners_worker(self, rt: Runtime, worker: int) -> None:
        t = rt.spawn(pid_of_a_remote_task, Target.SCHED, target=Target.ISOLATED)
        child, remote = t.wait(DUE)
        assert remote == worker != child

    def test_an_isolated_one_runs_in_a_process_of_its_own(self, rt: Runtime) -> None:
        t = rt.spawn(pid_of_a_remote_task, Target.ISOLATED, target=Target.ISOLATED)
        child, remote = t.wait(DUE)
        assert remote not in (os.getpid(), child)

    def test_it_is_spawned_while_the_process_task_still_starts(
        self, rt: Runtime, worker: int
    ) -> None:
        """The thread starting the process task is held in the task's context
        until the child's spawn has come back."""
        release = threading.Event()
        publish = _ProcessTask._publish

        def held(task: _ProcessTask, process: Any) -> None:
            release.wait(DUE)
            publish(task, process)

        said: Chan[object] = Chan(None)
        with patch.object(_ProcessTask, "_publish", held):
            t = rt.spawn(says_pid_of_a_remote_task, said, target=Target.ISOLATED)
            try:
                assert said.recv(DUE) == worker
            finally:
                release.set()
        t.wait(DUE)

    def test_an_isolated_ones_task_has_its_kind_and_id(self, rt: Runtime) -> None:
        t = rt.spawn(describes_an_isolated_task, target=Target.ISOLATED)
        assert t.wait(DUE) == (TaskKind.PROCESS, True, True)

    def test_the_child_of_an_isolated_one_has_no_pid_there(self, rt: Runtime) -> None:
        """It is the main runtime's child: the process that asked knows no pid."""
        t = rt.spawn(pid_of_a_remote_process_here, target=Target.ISOLATED)
        assert t.wait(DUE) is None

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_its_error_with_notes_not_a_list_is_raised_by_the_wait(
        self, rt: Runtime, target: Target
    ) -> None:
        """The traceback note cannot be added there: the error comes without."""
        t = rt.spawn(error_with_notes_not_a_list, target, target=Target.ISOLATED)
        assert t.wait(DUE) == "ValueError"

    def test_its_error_is_raised_by_the_wait(self, rt: Runtime) -> None:
        t = rt.spawn(error_of_a_remote_task, "refused", target=Target.ISOLATED)
        assert t.wait(DUE) == "refused"

    @pytest.mark.parametrize("fn", [cancels_a_remote_task, acancels_a_remote_task])
    def test_a_cancel_of_its_task_stops_it(
        self, rt: Runtime, fn: Callable[..., Any]
    ) -> None:
        up: Chan[None] = Chan(None)
        assert rt.spawn(fn, up, target=Target.ISOLATED).wait(DUE) is True

    def test_a_kill_of_its_task_kills_it(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        t = rt.spawn(kills_a_remote_process_task, up, target=Target.ISOLATED)
        assert t.wait(DUE) == (True, "StoppedError")

    @pytest.mark.parametrize(("kill", "outcome"), [(False, True), (True, "lost")])
    def test_a_stop_right_after_the_spawn_reaches_it(
        self, rt_gives_up_at_once: Runtime, kill: bool, outcome: object
    ) -> None:
        """Its Task ends as it does, not before: with what it returned once
        told to stop, or lost if its kill did not end it."""
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        t = rt_gives_up_at_once.spawn(
            stops_a_remote_task_at_once, up, gate, kill, target=Target.ISOLATED
        )
        try:
            assert t.wait(DUE) == outcome
        finally:
            gate.send(None)

    def test_a_group_and_a_pool_pass_it_on(self, rt: Runtime, worker: int) -> None:
        t = rt.spawn(pids_through_a_group_and_a_pool, target=Target.ISOLATED)
        assert t.wait(DUE) == ([worker], worker)

    def test_a_kill_ends_it_at_once_while_pending_in_a_pool(self, rt: Runtime) -> None:
        t = rt.spawn(kills_a_pending_remote_task, target=Target.ISOLATED)
        assert t.wait(DUE * 2) == (True, True)

    def test_a_scope_stops_it_and_waits_for_it(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        t = rt.spawn(scopes_a_remote_task, up, target=Target.ISOLATED)
        assert t.wait(DUE) == (True, True)

    def test_a_chan_made_in_the_child_reaches_it(self, rt: Runtime) -> None:
        t = rt.spawn(sends_on_a_chan_of_its_own, target=Target.ISOLATED)
        assert t.wait(DUE) == "sent"

    @pytest.mark.parametrize("echo", [echoes, aechoes])
    def test_chans_made_in_the_child_reach_a_third_process_both_ways(
        self, rt: Runtime, echo: Callable[..., Any]
    ) -> None:
        """The child's Chans, used by a process task it asked for: the main
        process between them passes each call on."""
        t = rt.spawn(talks_to_a_process_of_its_asking, echo, target=Target.ISOLATED)
        assert t.wait(DUE) == ["a!", "b!"]

    def test_its_function_may_hold_a_chan(self, rt: Runtime) -> None:
        said: Chan[str] = Chan(None)
        rt.spawn(spawns_a_partial_of_a_chan, said, target=Target.ISOLATED).wait(DUE)
        assert said.recv(0) == "x"


class TestWhatDoesNotCross:
    def test_what_does_not_pickle_is_refused_by_spawn(self, rt: Runtime) -> None:
        t = rt.spawn(spawns_what_does_not_pickle, target=Target.ISOLATED)
        for_the_function, for_an_argument = t.wait(DUE)
        assert "are pickled" in for_the_function
        assert "are pickled" in for_an_argument

    def test_what_does_not_unpickle_fails_its_wait(self, rt: Runtime) -> None:
        """In the main process, which spawns nothing then: the caller is told."""
        t = rt.spawn(spawns_what_does_not_unpickle, target=Target.ISOLATED)
        assert t.wait(DUE) == ["TypeError", "ModuleNotFoundError"]

    def test_what_does_not_unpickle_is_logged_here(self, rt: Runtime) -> None:
        with patch.object(rt.lg, "warning", wraps=rt.lg.warning) as warning:
            rt.spawn(spawns_what_does_not_unpickle, target=Target.ISOLATED).wait(DUE)
        logged = [c.args[0] for c in warning.call_args_list]
        assert logged == ["task asked for by a process task cannot be decoded"] * 2

    def test_an_end_that_does_not_pickle_fails_its_wait(self, rt: Runtime) -> None:
        t = rt.spawn(error_of_an_end_that_does_not_pickle, target=Target.ISOLATED)
        assert t.wait(DUE) == "RuntimeError"

    def test_an_end_the_main_process_cannot_send_on_is_logged_and_fails_its_wait(
        self, rt: Runtime
    ) -> None:
        with patch.object(rt.lg, "warning", wraps=rt.lg.warning) as warning:
            fn = error_of_an_end_the_main_cannot_send_on
            assert rt.spawn(fn, target=Target.ISOLATED).wait(DUE) == "RuntimeError"
        logged = [c.args[0] for c in warning.call_args_list]
        assert logged == ["task end cannot be sent to the process that asked for it"]

    def test_an_error_that_does_not_unpickle_still_ends_its_wait(
        self, rt: Runtime
    ) -> None:
        t = rt.spawn(error_that_does_not_unpickle_here, target=Target.ISOLATED)
        assert t.wait(DUE) == "RuntimeError"

    def test_an_end_that_unpickles_in_the_main_process_alone_fails_its_wait(
        self, rt: Runtime
    ) -> None:
        fn = error_of_an_end_that_does_not_unpickle_here
        came = rt.spawn(fn, target=Target.ISOLATED).wait(DUE)
        assert came.startswith("RuntimeError: how the task ended could not be sent")
        assert "not unpickled in the process that asked" in came, (
            came
        )  # here, not there

    def test_a_refused_spawn_keeps_no_chan_of_its_arguments(self, rt: Runtime) -> None:
        t = rt.spawn(holds_after_a_refused_spawn, target=Target.ISOLATED)
        assert t.wait(DUE) == 0

    def test_a_request_past_a_frame_raises_and_keeps_nothing(self, rt: Runtime) -> None:
        """No Chan of its arguments, and no receiver of its frames."""
        t = rt.spawn(holds_after_a_request_past_a_frame, target=Target.ISOLATED)
        assert t.wait(DUE) == ("ValueError", 0, 0)

    def test_a_pooled_request_past_a_frame_keeps_no_chan(self, rt: Runtime) -> None:
        """Its task ends with the error, its call released all the same."""
        fn = holds_after_a_pooled_request_past_a_frame
        assert rt.spawn(fn, target=Target.ISOLATED).wait(DUE) == ("ValueError", 0)

    @pytest.mark.parametrize("gated", [False, True], ids=["spawn", "gate"])
    def test_one_a_full_pool_refuses_keeps_no_chan(
        self, rt: Runtime, gated: bool
    ) -> None:
        with Scope(rt) as scope:  # which is told of no task refused
            fn = holds_after_a_full_pool
            t = rt.spawn(fn, gated, target=Target.ISOLATED, scope=scope)
            assert t.wait(DUE) == ("PoolFullError", 0, True, 0)
            assert scope.join(DUE)

    def test_a_join_past_a_frame_keeps_no_receiver(self, rt: Runtime) -> None:
        with Scope(rt) as scope:
            fn = holds_after_a_join_past_a_frame
            t = rt.spawn(fn, target=Target.ISOLATED, scope=scope)
            assert t.wait(DUE) == ("ValueError", 0)

    def test_a_spawn_never_sent_keeps_no_chan_of_its_arguments(
        self, rt: Runtime
    ) -> None:
        up: Chan[None] = Chan(None)
        t = rt.spawn(holds_after_a_spawn_once_stopped, up, target=Target.ISOLATED)
        up.recv(DUE)
        assert t.cancel().wait(DUE) == 0

    def test_a_spawn_the_ended_link_refuses_keeps_no_chan(self, rt: Runtime) -> None:
        t = rt.spawn(holds_after_a_spawn_the_ended_link_refused, target=Target.ISOLATED)
        assert t.wait(DUE) == 0

    def test_its_handle_keeps_no_call_once_sent(self, rt: Runtime) -> None:
        """As a local task drops its function and arguments as it starts."""
        t = rt.spawn(call_held_once_ended, target=Target.ISOLATED)
        assert t.wait(DUE) == (0, False)

    def test_a_bad_argument_is_refused_by_spawn(self, rt: Runtime) -> None:
        """As a spawn in the process itself refuses it: by the caller."""
        t = rt.spawn(spawns_with_bad_arguments, target=Target.ISOLATED)
        assert t.wait(DUE) == ["ValueError", "TypeError", "TypeError"]


class TestOnceItsProcessEnds:
    def test_it_runs_on(self, rt: Runtime, worker: int) -> None:
        gate: Chan[None] = Chan(None)
        said: Chan[int] = Chan(None)
        rt.spawn(leaves_a_remote_task, gate, said, target=Target.ISOLATED).wait(DUE)
        gate.send(None)
        assert said.recv(DUE) == worker

    def test_one_that_starts_later_still_has_its_arguments(self, rt: Runtime) -> None:
        """The main loop held, it starts once its process has ended, and the
        Chan it was given, of this process, is released there."""
        held, release = threading.Event(), threading.Event()
        rt.spawn(holds_the_loop, held, release)
        assert held.wait(DUE)
        said: Chan[str] = Chan(None)
        try:
            asker = rt.spawn(leaves_an_async_remote_task, said, target=Target.ISOLATED)
            asker.wait(DUE)
        finally:
            release.set()
        assert said.recv(DUE) == "late"

    def test_it_runs_on_as_that_process_dies(self, rt: Runtime, worker: int) -> None:
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        said: Chan[int] = Chan(None)
        t = rt.spawn(dies_with_a_peer, up, gate, said, target=Target.ISOLATED)
        assert t.join(DUE)
        gate.send(None)
        assert said.recv(DUE) == worker

    def test_one_of_a_scope_there_stops(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        said: Chan[bool] = Chan(None)
        owner = rt.spawn(leaves_a_remote_task_it_owns, up, said, target=Target.ISOLATED)
        owner.wait(DUE)
        assert said.recv(DUE) is True

    def test_one_of_a_scope_there_stops_as_that_process_dies(self, rt: Runtime) -> None:
        """The process gone with the scope: nothing there stops the task."""
        up: Chan[None] = Chan(None)
        said: Chan[bool] = Chan(None)
        t = rt.spawn(dies_with_a_remote_task, up, said, target=Target.ISOLATED)
        assert t.join(DUE)
        assert said.recv(DUE) is True

    def test_one_of_a_scope_there_lets_the_scope_join_once_the_link_ends(
        self, rt: Runtime
    ) -> None:
        """No end can come over the link: the task is let go there."""
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        t = rt.spawn(
            leaves_its_scope_once_the_link_ends, up, gate, target=Target.ISOLATED
        )
        try:
            assert t.wait(DUE) == "left"
        finally:
            gate.send(None)

    def test_one_a_member_of_a_scope_here_spawns_is_in_that_scope(
        self, rt: Runtime
    ) -> None:
        """The main runtime spawns it through what the asking task spawns
        through: the scope takes it, and its cancel stops it. The id comes
        after the request on the child's link: the scope holds the task by
        then."""
        up: Chan[None] = Chan(None)
        ids: Chan[int] = Chan(None)
        scope = Scope(rt)
        call = (member_spawns_a_remote_task, up, ids)
        rt.spawn(*call, target=Target.ISOLATED, scope=scope)
        up.recv(DUE)
        remote_id = ids.recv(DUE)
        remote = scope.task(remote_id)
        assert remote is not None
        assert scope.cancel().join(DUE)
        assert remote.wait(0) is True


class TestADoneOfAnotherProcess:
    """A done Chan of the main process, given to a spawn in a child: the main
    process sends the TaskDone, whatever becomes of the child."""

    def test_it_is_told_how_the_task_ended_once_its_process_returned(
        self, rt: Runtime
    ) -> None:
        gate: Chan[None] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        call = (leaves_a_remote_task_with_a_done, gate, done)
        rt.spawn(*call, target=Target.ISOLATED).wait(DUE)
        gate.send(None)
        end = done.recv(DUE)
        assert (end.result, end.error) == ("let go", None)

    def test_it_is_told_how_the_task_ended_once_its_process_died(
        self, rt: Runtime
    ) -> None:
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        call = (dies_with_a_remote_task_with_a_done, up, gate, done)
        assert rt.spawn(*call, target=Target.ISOLATED).join(DUE)
        gate.send(None)
        end = done.recv(DUE)
        assert (end.result, end.error) == ("let go", None)

    @pytest.mark.parametrize("refused", [False, True])
    def test_one_homed_in_a_sibling_process_is_told(
        self, rt: Runtime, refused: bool
    ) -> None:
        """A done of another child: the main process sends through its proxy,
        a task's end or a refusal's."""
        chans: Chan[Chan[TaskDone]] = Chan(None)
        gate: Chan[None] = Chan(None)
        holder = rt.spawn(is_told_on_its_own_done, chans, target=Target.ISOLATED)
        done = chans.recv(DUE)
        if refused:
            rt.spawn(is_refused_with_a_done, done, target=Target.ISOLATED).wait(DUE)
            assert holder.wait(DUE) == (None, "TypeError")
            return
        call = (leaves_a_remote_task_with_a_done, gate, done)
        rt.spawn(*call, target=Target.ISOLATED).wait(DUE)
        gate.send(None)
        assert holder.wait(DUE) == ("let go", "NoneType")

    def test_it_is_told_the_refusal_of_a_spawn(self, rt: Runtime) -> None:
        """The main process refuses what it cannot decode: no task, but an end."""
        done: Chan[TaskDone] = Chan(None)
        rt.spawn(is_refused_with_a_done, done, target=Target.ISOLATED).wait(DUE)
        assert isinstance(done.recv(DUE).error, TypeError)

    def test_the_end_of_a_task_run_in_the_child_comes_with_its_result(
        self, rt: Runtime
    ) -> None:
        """Sent by the main process, the end of a task run in the child comes
        with what it returned, not only whether it was stopped."""
        gate: Chan[None] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_spawns_a_local_task_with_a_done, gate, done)
            member = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            gate.send(None)
            end = done.recv(DUE)
            assert (end.result, end.error) == ("let go", None)
            member.wait(DUE)

    def test_a_spawn_that_raises_in_the_child_sends_no_end(self) -> None:
        """No task: spawn() raised. Shut down, the runtime has sent every end."""
        done: Chan[TaskDone] = Chan(None)
        with (
            Runtime(quiet_lg(), local_config()) as rt,
            Scope(rt) as scope,
        ):
            call = (member_spawns_what_fails_after_its_join, done)
            member = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            assert member.wait(DUE) == "LoggerExistsError"
        assert len(done) == 0

    def test_the_error_of_a_task_run_in_the_child_is_its_own_there(
        self, rt: Runtime
    ) -> None:
        """Its error, sent on done from the main process, gains nothing in the
        child; the copy on done carries the traceback of the child."""
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_waits_for_a_local_failure_with_a_done, done)
            assert rt.spawn(*call, target=Target.ISOLATED, scope=scope).wait(DUE) == []
            error = done.recv(DUE).error
            assert isinstance(error, ValueError)
            [note] = error.__notes__
            assert note.startswith("Traceback in the process of task")
            assert "raise ValueError(message)" in note

    @pytest.mark.parametrize("how", ["pickle", "unpickle"])
    def test_an_end_that_does_not_cross_is_told_as_such(
        self, rt: Runtime, how: str
    ) -> None:
        """A task run in the child whose result does not *how*: its end is a
        RuntimeError that says so, in place of the result."""
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_spawns_what_returns_what_does_not_cross, done, how)
            rt.spawn(*call, target=Target.ISOLATED, scope=scope).wait(DUE)
            end = done.recv(DUE)
            assert end.result is None
            assert isinstance(end.error, RuntimeError)

    def test_the_end_of_a_task_the_main_process_cannot_hold_is_told(
        self, rt: Runtime
    ) -> None:
        """Refused there, it is told to stop here, and this process sends its
        end: what it returned, True for told to stop."""
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_spawns_what_the_main_cannot_hold, done)
            rt.spawn(*call, target=Target.ISOLATED, scope=scope).wait(DUE)
            end = done.recv(DUE)
            assert (end.result, end.error) == (True, None)

    def test_the_end_of_a_task_the_main_process_cannot_hold_is_told_once_that_died(
        self,
    ) -> None:
        """Refused, it is held here still, in no Scope: it died with its
        process, stopped, as its handle here ends. Shut down, the runtime has
        sent every end."""
        ids: Chan[int] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        with (
            Runtime(quiet_lg(), local_config()) as rt,
            Scope(rt) as scope,
        ):
            call = (member_dies_with_what_the_main_cannot_hold, ids, done)
            assert rt.spawn(*call, target=Target.ISOLATED, scope=scope).join(DUE)
        assert len(done) == 1
        end = done.recv(0)
        assert end.task_id == ids.recv(0)
        assert isinstance(end.error, StoppedError)

    def test_a_task_the_main_process_cannot_hold_with_no_done_just_stops(
        self,
    ) -> None:
        """Without a done, the refusal only stops it: the child's rt-io logs no
        failure. Its records are all handled once the runtime has shut down."""
        lg = quiet_lg()
        records = Kept()
        lg.addHandler(records)
        with Runtime(lg, local_config()) as rt, Scope(rt) as scope:
            call = (member_spawns_what_the_main_cannot_hold_with_no_done,)
            assert (
                rt.spawn(*call, target=Target.ISOLATED, scope=scope).wait(DUE) is True
            )
        messages = [r.getMessage() for r in records.records]
        assert "task stopped: the main runtime cannot hold it" in messages
        assert "io callback failed" not in messages

    def test_a_task_the_main_process_cannot_hold_tells_its_late_end(
        self, rt: Runtime
    ) -> None:
        """Refused there and lost here: its loss, then how its call ended."""
        gate: Chan[None] = Chan(None)
        said: Chan[bool] = Chan(None)
        bye: Chan[None] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_loses_what_the_main_cannot_hold, gate, said, bye, done)
            member = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            assert said.recv(DUE) is True
            assert isinstance(done.recv(DUE).error, TaskLostError)
            gate.send(None)
            late = done.recv(DUE)
            bye.send(None)
            member.wait(DUE)
        assert late.result == "returned late"
        assert late.overdue is not None

    def test_a_task_run_in_the_child_lost_here_tells_its_late_end(
        self, rt: Runtime
    ) -> None:
        """Killed from the main process and lost: its loss, then how its call
        ended."""
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        ids: Chan[int] = Chan(None)
        bye: Chan[None] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_holds_a_deaf_local_task, up, gate, ids, bye, done)
            member = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            up.recv(DUE)
            task = scope.task(ids.recv(DUE))
            assert task is not None
            task.kill()
            assert isinstance(done.recv(DUE).error, TaskLostError)
            gate.send(None)
            late = done.recv(DUE)
            bye.send(None)
            member.wait(DUE)
        assert late.result == "returned late"
        assert late.overdue is not None

    def test_the_end_of_a_task_run_in_the_child_is_told_once_that_died(
        self, rt: Runtime
    ) -> None:
        """It died with its process: stopped, as its handle here ends."""
        up: Chan[None] = Chan(None)
        ids: Chan[int] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        with Scope(rt) as scope:
            call = (member_dies_with_a_local_task_with_a_done, up, ids, done)
            assert rt.spawn(*call, target=Target.ISOLATED, scope=scope).join(DUE)
            end = done.recv(DUE)
            assert end.task_id == ids.recv(DUE)
            assert isinstance(end.error, StoppedError)


class TestALostRemoteTask:
    """A remote task still running after its kill: lost, as a local one is."""

    @pytest.fixture
    def rt(self, rt_gives_up_at_once: Runtime) -> Runtime:
        """The kills here are never obeyed."""
        return rt_gives_up_at_once

    def test_its_task_is_lost(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        t = rt.spawn(loses_a_remote_task, up, gate, target=Target.ISOLATED)
        try:
            assert t.wait(DUE) == (True, True, True)
        finally:
            gate.send(None)

    def test_it_keeps_its_slot_until_it_returns_and_its_late_end_is_sent(
        self, rt: Runtime
    ) -> None:
        chans: list[Chan[None]] = [Chan(None) for _ in range(4)]
        t = rt.spawn(pools_a_lost_remote_task, *chans, target=Target.ISOLATED)
        try:
            assert t.wait(DUE) == [TaskLostError, False, "returned late", True]
        finally:
            for chan in chans:
                chan.close()

    def test_one_the_main_runtime_loses_is_lost_there_too(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(None)
        ids: Chan[int] = Chan(None)
        scope = Scope(rt)
        call = (waits_out_a_kill_in_the_main_process, up, ids, Chan[None](None))
        asker = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
        up.recv(DUE)
        remote_id = ids.recv(DUE)
        remote = scope.task(remote_id)
        assert remote is not None
        remote.kill()
        assert asker.wait(DUE) is True
