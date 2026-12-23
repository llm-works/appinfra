# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Services in the runtime's tree: its manager, its services, and the tasks
a service holds in a scope of its own."""

from __future__ import annotations

import threading

from appinfra.log import Logger
from appinfra.runtime import Runtime, Scope, Target, Task, this_task
from appinfra.service import Config, Service, Services
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE


class _Owning(Service):
    """A service whose run() holds a task in a scope of its own."""

    def __init__(self, lg: Logger, held: list[Task], running: threading.Event) -> None:
        self._lg = lg
        self._held, self._running = held, running

    @property
    def name(self) -> str:
        return "owning"

    def run(self) -> None:
        with Scope(this_task()) as scope:
            self._held.append(this_task().spawn(_until_stopped, scope=scope))
            self._running.set()
            self.stopping.wait(DUE)


def _until_stopped() -> None:
    this_task().stop.wait(DUE)


def test_a_service_and_the_tasks_in_its_scope_are_in_the_tree() -> None:
    lg, held, running = quiet_lg(), list[Task](), threading.Event()
    with Runtime(lg) as rt:
        services = Services.start(rt, Config(target=Target.LOCAL))
        service = services.spawn(_Owning(lg, held, running))
        assert running.wait(DUE)
        with rt._lock:  # Private
            tree = rt._tree
            walked, tasks = tree._node.walk(), set(tree._tasks.values())
        assert set(walked) == tasks and len(walked) == len(tasks)
        assert {services._t, service._t, held[0]._t} == tasks
        # The task the service spawned hangs off the service, not the runtime
        assert service._t.scopes is not None
        (scope,) = service._t.scopes
        assert list(scope._node.tasks) == [held[0].id]
        assert not tree._node.tasks
        assert services.cancel().join(DUE)
        assert not service.alive() and not held[0].alive()
        assert tree._node.empty()
