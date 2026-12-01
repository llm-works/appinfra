# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtimes by name, from a config's runtime section."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from ..log import Logger, LoggerFactory
from .config import Config
from .core.runtime import Runtime

DEFAULT = "default"
_NO_CONFIG: Mapping[str, Any] = MappingProxyType({})


class Factory:
    """Runtimes by name, from the runtime section of a config: each
    runtime.<name> holds the fields of a Config, a key left out
    keeping its default. An INFRA_RUNTIME_<NAME>_... variable overrides a key
    the config declares, when *config* is an appinfra.config.Config, which
    applies the overrides as it loads. The default runtime needs no section:
    without one, it has Config's defaults.

    Example:
        rt = Factory(lg).create()  # the default runtime, logging as runtime

        # runtime:
        #   compute:
        #     process: {method: spawn, grace: 5s}
        #     stop_timeout: 30s
        rt = Factory(lg, config).create("compute")
    """

    def __init__(self, lg: Logger, config: Mapping[str, Any] = _NO_CONFIG) -> None:
        """Runtimes logging to *lg*, configured from *config*'s runtime section.
        *config* is any mapping: a plain dict, or an app's loaded config."""
        self._lg = lg
        self._section: Mapping[str, Any] = config.get("runtime") or _NO_CONFIG

    def config(self, name: str = DEFAULT) -> Config:
        """The config of the runtime named *name*, as a service runtime takes
        it too: Config's defaults for the default one the config leaves out.

        Raises:
            KeyError: If the config has no runtime of that name, other than
                the default.
            ValueError: If its section is invalid.
        """
        if name not in self._section:
            if name == DEFAULT:
                return Config()
            known = ", ".join(repr(k) for k in sorted(self._section)) or "none"
            raise KeyError(f"no runtime {name!r} in the config; it has {known}")
        return Config.from_config(self._section[name] or {})

    def create(self, name: str = DEFAULT) -> Runtime:
        """A runtime, not started, configured as the one named *name*. It logs
        under its own topic, derived from the factory's logger: runtime for
        the default one, runtime/<name> for another.

        Raises:
            KeyError: If the config has no runtime of that name, other than
                the default.
            ValueError: If its section is invalid.
        """
        config = self.config(name)
        tags = ["runtime"] if name == DEFAULT else ["runtime", name]
        return Runtime(LoggerFactory.derive(self._lg, tags), config)
