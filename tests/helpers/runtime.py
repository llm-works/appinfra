# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime helpers for tests: a config that states its target, and a
finalizer probe."""

from typing import Any

from appinfra.runtime import Config, Target
from appinfra.runtime.core.task import _STARTING


def local_config(**fields: Any) -> Config:
    """A runtime Config whose default_target is LOCAL, whatever Config's own is."""
    return Config(default_target=Target.LOCAL, **fields)


class Finalized:
    """A task argument that records, when finalized, whether the lock every
    task start takes was held."""

    def __init__(self, seen: list[bool]) -> None:
        self._seen = seen

    def __del__(self) -> None:
        self._seen.append(_STARTING.locked())  # Private
