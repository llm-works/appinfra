# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Admission: whether the runtime takes a service spawned into it, and the
token each start of it runs under."""

from __future__ import annotations

from ....runtime import StoppedError, StopToken
from ...base import Service
from ...errors import CycleError
from ...state import State
from ..runner import Runner
from .base import Base
from .messages import Spawn

# Levels a tree of services may have, the one the runtime was given counted:
# a spawn deeper is refused. A stop descends the tree on the owner's call
# stack, some 6 to 8 frames a level: 32 keeps it far inside Python's
# recursion limit. Not configurable, as a higher bound would not hold
MAX_DEPTH = 32


class Admission(Base):
    """Refusals of a spawn, and the token of each start."""

    def _refusal(self, m: Spawn) -> BaseException | None:
        """Why the runtime cannot take *m*'s service, spawned by its parent's
        run if given, or None."""
        if self._closing:
            return RuntimeError(f"runtime '{self._name}' is not running")
        if m.parent is not None:
            refusal = self._parent_refusal(m.parent, m.caller)
            if refusal is not None:
                return refusal
        return self._entry_refusal(m.runner.service)

    def _parent_refusal(
        self, parent: Service, caller: StopToken | None
    ) -> BaseException | None:
        """Why *parent*'s run cannot spawn a child from the task *caller* is
        the token of, or None. A task its run left behind (this_task().spawn(),
        an async run's asyncio task) has its token stopped once that run has
        ended, before its end reaches the inbox: a spawn of it is refused, and
        not taken as one of a later run of *parent*."""
        if caller is not None and caller.is_set():
            return StoppedError()
        runner = self._runners.get(parent.name)
        if runner is None or runner.service is not parent:
            return RuntimeError(
                f"service '{parent.name}' is not in runtime '{self._name}'"
            )
        # A run told to stop gets what its other waits raise then; its wait
        # for this reply raises it too, unless the reply came first
        if parent.stopping.is_set() or runner in self._draining:
            return StoppedError()
        if not self._spawns(runner):
            return RuntimeError(
                f"service '{parent.name}' spawns children only while its run "
                "is under way, not in setup()"
            )
        if _level(runner) >= MAX_DEPTH:
            return RuntimeError(
                f"service '{parent.name}' cannot spawn: the tree would be "
                f"deeper than {MAX_DEPTH} levels"
            )
        return None

    def _entry_refusal(self, service: Service) -> BaseException | None:
        """Why *service* cannot enter the runtime, or None."""
        if service.name in self._runners:
            return ValueError(f"service '{service.name}' is in the runtime already")
        cycle = self._deps.cycle(service)
        return CycleError(cycle) if cycle is not None else None

    def _spawns(self, parent: Runner) -> bool:
        """True if *parent*'s run has started and may spawn children
        (_parent_refusal() checks that it was not told to stop)."""
        return (
            parent.state in (State.STARTING, State.RUNNING, State.IDLE)
            and parent._task is not None
        )

    def _token_for(self, runner: Runner) -> StopToken:
        """A new token for *runner*'s next start: derived from its parent's
        run's, or from the root."""
        parent = runner._parent
        return (self._root if parent is None else parent.service.stopping).child()


def _level(runner: Runner) -> int:
    """*runner*'s level in its tree: 1 for one the runtime was given. At most
    MAX_DEPTH steps, as no tree is deeper."""
    level = 1
    while runner._parent is not None:
        runner = runner._parent
        level += 1
    return level
