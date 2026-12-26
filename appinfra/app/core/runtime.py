# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime an App runs, and its services, as AppBuilder.runtime() declares
them. Imported by an App that has one alone: others start without the runtime."""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from ...dot_dict import DotDict
from ...log import Logger
from ...runtime import Factory, Runtime
from ...service import Service, Services
from .shutdown import ShutdownManager

# A service, or a function that makes one with the App's logger and config
ServiceSource = Service | Callable[[Logger, DotDict], Service]


@dataclass
class RuntimeSpec:
    """The runtime to run: its entry in the config's runtime section, and its
    services."""

    name: str
    services: list[ServiceSource] = field(default_factory=list)


@contextmanager
def open_runtime(
    lg: Logger, spec: RuntimeSpec, config: DotDict, signals: ShutdownManager
) -> Iterator[tuple[Runtime, Services]]:
    """Run *spec*'s runtime for the block, its services spawned, not waited for.
    One signal stops them in order, a second kills."""
    section = config.get("runtime")
    factory = Factory(lg, {} if section is None else section)
    with signals.repeating(), factory.runtime(spec.name) as rt:
        try:
            services = Services.start(rt)
            for source in spec.services:
                if not isinstance(source, Service):
                    source = functools.partial(source, lg, config)
                services.spawn(source)
            yield rt, services
        except KeyboardInterrupt:
            lg.info("interrupted: stopping in order; interrupt again to kill")
            raise
        finally:
            signals.stop_begins()
