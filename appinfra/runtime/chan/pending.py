# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A call on an object homed across a link, until its Result comes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .waiter import Waiter


@dataclass(frozen=True, slots=True)
class Decoded:
    """A decoded Result: the *value* received, or the *error* its caller raises;
    *lost* when a value could not be decoded."""

    value: Any = None
    error: BaseException | None = None
    received: bool = False
    lost: bool = False
    cancelled: bool = False
    seq: int = 0


class Pending:
    """A call waiting for its Result, and the waiter of its caller."""

    __slots__ = (
        "call_id",
        "object_id",
        "op",
        "waiter",
        "answer",
        "stopped",
        "abandoned",
    )

    def __init__(self, object_id: int, op: str, waiter: Waiter) -> None:
        """A call of *op* on *object_id*, its caller woken through *waiter*."""
        self.call_id = 0  # once posted; a receive that stays posts one per value
        self.object_id = object_id
        self.op = op
        self.waiter = waiter
        self.answer = Decoded()  # set before the waiter is woken
        self.stopped = False  # the Cancel of a stop posted: answer awaited
        self.abandoned = False  # the caller left: no one takes the answer
