# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtimes by name, from a config's runtime section."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from ..log import Logger, LoggerFactory
from .config import Config
from .core.runtime import Runtime
from .scheduler import Scheduler

DEFAULT = "default"
_NO_CONFIG: Mapping[str, Any] = MappingProxyType({})


class Factory:
    """Runtimes by name, from a runtime section: each <name> in it holds the
    fields of a Config, a key left out keeping its default. The default
    runtime needs no entry.

    Example:
        rt = Factory(lg).create()  # the default runtime, logging as runtime

        # runtime:
        #   compute:
        #     process: {method: spawn}
        #     stop_timeout: 30s
        rt = Factory(lg, config.runtime).create("compute")
    """

    def __init__(self, lg: Logger, runtimes: Mapping[str, Any] = _NO_CONFIG) -> None:
        """Runtimes logging to *lg*, configured from the section *runtimes*."""
        self._lg = lg
        self._section: Mapping[str, Any] = runtimes

    def config(self, name: str = DEFAULT) -> Config:
        """The config of the runtime named *name*.

        Raises:
            KeyError: If the section has no runtime of that name, other than
                the default.
            ValueError: If its entry is invalid.
        """
        if name not in self._section:
            if name == DEFAULT:
                return Config()
            known = ", ".join(repr(k) for k in sorted(self._section)) or "none"
            raise KeyError(f"no runtime {name!r} in the section; it has {known}")
        return Config.from_config(self._section[name] or {})

    def create(
        self,
        name: str = DEFAULT,
        *,
        make_spawner: Callable[[Runtime], Scheduler] | None = None,
    ) -> Runtime:
        """A runtime, not started, configured as the one named *name*.

        It logs as runtime, or runtime/<name>. *make_spawner*: as Runtime's.
        Raises as config()."""
        config = self.config(name)
        tags = ["runtime"] if name == DEFAULT else ["runtime", name]
        lg = LoggerFactory.derive(self._lg, tags)
        return Runtime(lg, config, make_spawner=make_spawner)
