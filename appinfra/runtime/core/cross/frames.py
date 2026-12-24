# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Task frames: control frames about one task each, between a process
task's child and the parent, routed by the task's id to the receiver it has
on that side (Receivers).

    TaskStop       either way      stop the task the other side runs
    TaskEnd        either way      how the task this side runs ended, or its loss
    TaskAccepted   parent -> child the parent placed a task the child has a handle of
    TaskUnspawned  child -> parent the child never spawned a task it joined"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol

from ..cancel.timeout import TimeoutContext


@dataclass(frozen=True, slots=True)
class TaskFrame:
    """A control frame about one task, *key*: routed to its receiver there."""

    key: int


@dataclass(frozen=True, slots=True)
class TaskStop(TaskFrame):
    """Either way: stop task *key*, which the other side runs, at *level*, a
    cancel or a kill; a cancel as *ctx*, its seconds those left."""

    level: int
    ctx: TimeoutContext | None = None


@dataclass(frozen=True, slots=True)
class TaskEnd(TaskFrame):
    """Either way: how task *key*, which this side runs, ended, or that it
    was lost: a Told, encoded for the link as *data*; its error's traceback
    *trace*, if sent apart; and *cancelled*, as TaskDone's, on this side:
    apart from the outcome, which may not encode."""

    data: bytes
    trace: str | None
    cancelled: bool


@dataclass(frozen=True, slots=True)
class TaskAccepted(TaskFrame):
    """Parent -> child: task *key*, which the child has a handle of, is placed."""


@dataclass(frozen=True, slots=True)
class TaskUnspawned(TaskFrame):
    """Child -> parent: task *key* was never spawned: its spawn() raised."""


def unknown(frame: object) -> TypeError:
    """What a side raises, on rt-io, for a control frame it does not know."""
    return TypeError(f"unknown control frame: {type(frame).__name__}")


class Receiver(Protocol):
    """What a link's frames about one task go to; both calls run on rt-io."""

    def control(self, frame: TaskFrame) -> None:
        """A frame about its task."""

    def link_ended(self) -> None:
        """The link ended: no frame comes any more."""


class Receivers:
    """One side's receivers of a link's task frames, by key; frames of the
    types it *takes* only, those for no receiver dropped."""

    def __init__(self, takes: tuple[type[TaskFrame], ...]) -> None:
        self._takes = takes
        self._lock = threading.Lock()  # guards _by_key and _ended
        self._by_key: dict[int, Receiver] = {}
        self._ended = False

    def add(self, key: int, receiver: Receiver) -> bool:
        """Route frames about task *key* to *receiver*; False, and nothing
        routed, once the link has ended."""
        with self._lock:
            if self._ended:
                return False
            self._by_key[key] = receiver
            return True

    def remove(self, key: int) -> None:
        """Route no more frames about task *key*."""
        with self._lock:
            self._by_key.pop(key, None)

    def control(self, frame: object) -> bool:
        """rt-io: hand *frame* to its task's receiver, if any; False if it is
        not a frame this side takes."""
        if not isinstance(frame, self._takes):
            return False
        with self._lock:
            receiver = self._by_key.get(frame.key)
        if receiver is not None:
            receiver.control(frame)
        return True

    def link_ended(self) -> None:
        """rt-io: tell every receiver the link ended, and route nothing more."""
        with self._lock:
            self._ended = True
            ended, self._by_key = self._by_key, {}
        for receiver in ended.values():
            receiver.link_ended()
