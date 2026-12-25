# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Fakes for a Services' Book and its stop: a scope, and runs told to it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from appinfra.runtime import Promise, Target, TaskDone
from appinfra.service import RestartPolicy, Service
from appinfra.service.book import Book
from appinfra.service.messages import Launch, Readiness, Ready, Spawned
from appinfra.service.scope import ServicesScope


class FakeScope:
    """A Scope as the manager reads it: task() gives the tasks still alive."""

    def __init__(self) -> None:
        self.tasks: dict[int, MagicMock] = {}
        self.respawned: list[tuple[int, Run]] = []  # each restart: task id, run
        self.launches: list[Launch] = []  # each restart's launch

    def task(self, task_id: int) -> MagicMock | None:
        return self.tasks.get(task_id)

    def spawned(self, task_id: int) -> MagicMock:
        self.tasks[task_id] = MagicMock(id=task_id)
        return self.tasks[task_id]

    def end(self, task_id: int) -> TaskDone:
        del self.tasks[task_id]
        return TaskDone(task_id, "svc", None, None)


class FakeCancel:
    """A ScopeCancel as on_cancel() uses it, its tasks by id: those held, each
    with those it is held below, and those told."""

    def __init__(self) -> None:
        self.held: dict[int, list[int]] = {}
        self.told: list[int] = []

    def hold(self, task: Any, *, below: Iterable[Any] = ()) -> None:
        self.held[task.id] = [other.id for other in below]

    def tell(self, task: Any) -> None:
        self.told.append(task.id)


class Cancelled(ServicesScope):
    """The scope of *book*'s services, its tasks those of *tasks*: no more of
    a Scope than on_cancel() uses."""

    def __init__(self, book: Book, tasks: Any) -> None:
        self.book, self._fake = book, tasks

    def task(self, task_id: int) -> Any:
        return self._fake.task(task_id)


def cancel(book: Book, tasks: Any) -> FakeCancel:
    """A cancel that comes to the scope of *book*'s services."""
    came = FakeCancel()
    Cancelled(book, tasks).on_cancel(came)  # type: ignore[arg-type]
    return came


class Run:
    """A service's task as the manager is told of it: its go and readiness."""

    def __init__(self) -> None:
        self.go: Promise[None] = Promise()
        self.ready: Readiness = Promise()
        self.launch_id = -1  # its Launch's, once told

    @property
    def let_go(self) -> bool:
        """True once the manager let the task start."""
        if not self.go.is_settled():
            return False
        try:
            self.go.wait(0)
        except Exception:
            return False
        return True

    @property
    def refusal(self) -> BaseException | None:
        """Why the manager refused the task, if it did."""
        try:
            self.ready.wait(0)
        except TimeoutError:  # not settled
            return None
        except Exception as e:
            return e
        return None


def told(
    task_id: int,
    name: str,
    depends_on: tuple[str, ...],
    run: Run,
    restart: RestartPolicy | None = None,
    make: Callable[[], Service] | None = None,
) -> Spawned:
    """The Spawned of *run*, a stub service's, spawned with *restart* and *make*."""
    service = stub(name, depends_on)
    launch = Launch(service, Target.LOCAL, restart, make)
    run.launch_id = launch.id
    return Spawned(task_id, name, depends_on, run.go, run.ready, launch)


def stub(name: str, depends_on: tuple[str, ...] = ()) -> Service:
    """A service as the manager reads it: its name and depends_on."""
    # A plain stub: a spec'd MagicMock costs ~90 us, and the stop bench makes 20,000
    return cast(Service, SimpleNamespace(name=name, depends_on=depends_on))


def respawn(scope: FakeScope) -> Callable[[Launch], Spawned]:
    """A Book's respawn on *scope*: each restart's task id from 100 up, it
    and its run recorded in scope.respawned."""

    def respawned(launch: Launch) -> Spawned:
        task_id = 100 + len(scope.respawned)
        scope.spawned(task_id)
        run = Run()
        scope.respawned.append((task_id, run))
        scope.launches.append(launch)
        service = launch.service
        depends_on = service.depends_on
        return Spawned(task_id, service.name, depends_on, run.go, run.ready, launch)

    return respawned


def spawn(
    book: Book,
    scope: FakeScope,
    task_id: int,
    name: str = "svc",
    depends_on: tuple[str, ...] = (),
    restart: RestartPolicy | None = None,
    make: Callable[[], Service] | None = None,
) -> Run:
    """Spawn the task *task_id* in *scope* under *name*, and tell *book*."""
    scope.spawned(task_id)
    run = Run()
    book.spawned(told(task_id, name, depends_on, run, restart, make))
    return run


def ready(book: Book, task_id: int, run: Run) -> None:
    """*run* of *task_id* announces itself ready, as its task does."""
    run.ready.settle(None)
    book.ready(Ready(task_id))
