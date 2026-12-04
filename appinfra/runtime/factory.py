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
    """Runtimes by name, from a runtime section: each <name> in it holds the
    fields of a Config, a key left out keeping its default. An
    INFRA_RUNTIME_<NAME>_... variable overrides a key the config declares,
    when the section comes from an appinfra.config.Config, which applies the
    overrides as it loads. The default runtime needs no entry: without one, it
    has Config's defaults.

    Example:
        rt = Factory(lg).create()  # the default runtime, logging as runtime

        # runtime:
        #   compute:
        #     process: {method: spawn, logs: rt-io}
        #     stop_timeout: 30s
        rt = Factory(lg, config.runtime).create("compute")
    """

    def __init__(self, lg: Logger, runtimes: Mapping[str, Any] = _NO_CONFIG) -> None:
        """Runtimes logging to *lg*, configured from *runtimes*, a runtime
        section: any mapping of names to runtime configs, a plain dict or an
        app config's section."""
        self._lg = lg
        self._section: Mapping[str, Any] = runtimes

    def config(self, name: str = DEFAULT) -> Config:
        """The config of the runtime named *name*, as a service runtime takes
        it too: Config's defaults for the default one the section leaves out.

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

    def create(self, name: str = DEFAULT) -> Runtime:
        """A runtime, not started, configured as the one named *name*. It logs
        under its own topic, derived from the factory's logger: runtime for
        the default one, runtime/<name> for another.

        Raises:
            KeyError: If the section has no runtime of that name, other than
                the default.
            ValueError: If its entry is invalid.
        """
        config = self.config(name)
        tags = ["runtime"] if name == DEFAULT else ["runtime", name]
        return Runtime(LoggerFactory.derive(self._lg, tags), config)
