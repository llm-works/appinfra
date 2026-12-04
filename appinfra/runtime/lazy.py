# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Deferred value resolution across the multiprocessing pickle boundary."""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any


class _Unset:
    """Picklable sentinel distinguishing omitted config from explicit ``None``."""

    __slots__ = ()

    def __reduce__(self) -> tuple[object, tuple[()]]:
        # Import at call time so _get_unset (defined after UNSET) is available.
        from appinfra.runtime.lazy import _get_unset

        return (_get_unset, ())

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()


def _get_unset() -> _Unset:
    """Pickle helper returning the singleton; preserves identity across pickle."""
    return UNSET


@dataclass
class Lazy:
    """Deferred value resolved from a module qualname + config in the subprocess.

    The child imports the factory and calls it, so what the factory builds
    (closures, live resources) is made in the child, never pickled from the
    parent: ``forkserver`` and ``spawn`` pickle a process's arguments.

    Fields:
        factory: A callable to import, as ``"pkg.mod:build_health"``.
        config: The factory's argument, picklable. Left out, the factory is
            called with no arguments; an explicit ``None`` is passed.

    Example:
        lazy = Lazy("myapp.workers:build_counter", CounterConfig(...))
        counter = lazy.resolve()  # in the child
    """

    factory: str
    config: Any = field(default_factory=lambda: UNSET)

    def resolve(self) -> Any:
        """Import the factory and invoke it (with ``config`` if provided)."""
        module_name, _, attr = self.factory.rpartition(":")
        if not module_name or not attr:
            raise ValueError(
                f"Lazy.factory must be 'module.path:attr', got {self.factory!r}"
            )
        fn = getattr(importlib.import_module(module_name), attr)
        return fn() if isinstance(self.config, _Unset) else fn(self.config)
