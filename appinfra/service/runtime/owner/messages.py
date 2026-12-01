# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The requests the service Runtime sends the Owner, on its inbox."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ....runtime import Chan, StopToken
from ...base import Service
from ..runner import Runner


@dataclass(frozen=True, slots=True)
class Spawn:
    runner: Runner
    isolate: bool
    parent: Service | None  # whose run spawns it (Service.spawn()); None: the runtime
    # The token of the task the parent's spawn() runs in: stopped once that
    # run, or the task it started, has ended. None with no parent
    caller: StopToken | None
    reply: Chan[Any]


@dataclass(frozen=True, slots=True)
class Ready:
    runner: Runner
    reply: Chan[Any]


@dataclass(frozen=True, slots=True)
class Ended:
    """A result() asks for *runner*'s end: answered at once with the channel
    closed once it has left for good, or None if it has left already."""

    runner: Runner
    reply: Chan[Any]


@dataclass(frozen=True, slots=True)
class GiveUp:
    """A ready() timed out: why, and fail a start."""

    runner: Runner
    waited: Chan[Any]  # the reply channel of the Ready it waited on
    reply: Chan[Any]


@dataclass(frozen=True, slots=True)
class StopService:
    runner: Runner
    reply: Chan[Any]  # room for two: the stop's span, then its end
    timeout: float  # how long its run gets before it is forced


@dataclass(frozen=True, slots=True)
class Stop:
    timeout: float  # per service
    reply: Chan[Any]


@dataclass(frozen=True, slots=True)
class Services:
    reply: Chan[Any]
