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
from ...service import Config as ServicesConfig
from ...service import Service, Services

# A service, or a function that makes one from the App's config
ServiceSource = Service | Callable[[DotDict], Service]


@dataclass
class RuntimeSpec:
    """The runtime to run: its entry in the config's runtime section, and its
    services."""

    name: str
    services: list[ServiceSource] = field(default_factory=list)


@contextmanager
def open_runtime(
    lg: Logger, spec: RuntimeSpec, config: DotDict
) -> Iterator[tuple[Runtime, Services]]:
    """Run *spec*'s runtime for the block, its services spawned, not waited for."""
    factory = Factory(lg, config.get("runtime") or {})
    with factory.runtime(spec.name) as rt:
        services = Services.start(rt, ServicesConfig())
        for source in spec.services:
            if not isinstance(source, Service):
                source = functools.partial(source, config)
            services.spawn(source)
        yield rt, services
