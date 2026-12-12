# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtimes, Schedulers and Pools by name, from a config's runtime section."""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from ..log import Logger, LoggerFactory
from .config import Config, _check_keys
from .core.runtime import Runtime
from .core.task import Spawner, Target
from .pool import Pool
from .scheduler import Config as SchedulerConfig
from .scheduler import Policy as SchedulerPolicy
from .scheduler import Scheduler
from .scheduler.policy import DEFAULT_POLICY

DEFAULT = "default"
# The keys of a runtime's entry for what is made on the runtime
SCHEDULER = "scheduler"
POOL = "pool"
_NO_CONFIG: Mapping[str, Any] = MappingProxyType({})


class Factory:
    """Makes what a runtime section describes, by name. Each <name> in it
    holds the fields of a Config, under ``scheduler`` those of a
    SchedulerConfig, and under ``pool`` a Pool's ``limit``; a key left out
    keeps its default. The default name needs no entry.

    runtime() gives a runtime that starts with a Scheduler of its own for its
    spawner; its default_target is SCHED unless the entry sets one.

    Example:
        # runtime:
        #   compute:
        #     stop_timeout: 30s
        #     scheduler: {kind: thread, max_workers: 8}
        #     pool: {limit: 16}
        factory = Factory(lg, config.runtime)
        with factory.runtime("compute") as rt:
            pool = factory.pool(rt, "compute")
    """

    def __init__(self, lg: Logger, runtimes: Mapping[str, Any] = _NO_CONFIG) -> None:
        """What the section *runtimes* describes, logging to *lg*."""
        self._lg = lg
        self._section: Mapping[str, Any] = runtimes

    def runtime_config(self, name: str = DEFAULT) -> Config:
        """The config of the runtime named *name*, default_target SCHED
        unless its entry sets one.

        Raises:
            KeyError: If the section has no entry of that name, other than
                the default.
            ValueError: If its entry is invalid.
        """
        entry = self._entry(name)
        own = {k: v for k, v in entry.items() if k not in (SCHEDULER, POOL)}
        config = Config.from_config(own)
        if "default_target" in own:
            return config
        return dataclasses.replace(config, default_target=Target.SCHED)

    def scheduler_config(
        self, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> SchedulerConfig:
        """The config of the Scheduler named *name*: *policy*, of a class of
        the application's own say, with the section's fields set on it, as
        SchedulerConfig.from_config() does. Raises as runtime_config()."""
        section = self._entry(name).get(SCHEDULER) or _NO_CONFIG
        return SchedulerConfig.from_config(section, policy)

    def runtime(
        self, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> Runtime:
        """A runtime, not started, configured as the one named *name*. As it
        starts, it makes scheduler(rt, name, policy) its spawner.

        It logs as runtime, or runtime/<name>. Raises as runtime_config()."""
        config = self.runtime_config(name)
        spawner = functools.partial(_scheduler, self.scheduler_config(name, policy))
        tags = ["runtime"] if name == DEFAULT else ["runtime", name]
        lg = LoggerFactory.derive(self._lg, tags)
        return Runtime(lg, config, spawner=spawner)

    def scheduler(
        self, rt: Runtime, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> Scheduler:
        """A Scheduler on the running *rt*, configured as scheduler_config()
        gives it; raises as that, and as Scheduler()."""
        return _scheduler(self.scheduler_config(name, policy), rt)

    def pool(self, spawner: Spawner, name: str = DEFAULT) -> Pool:
        """A Pool in front of *spawner*, with the limit of the one named *name*.

        Raises:
            KeyError: If the section has no entry of that name, or the entry
                no pool limit.
            ValueError: If the pool's section is invalid.
        """
        section = self._entry(name).get(POOL) or _NO_CONFIG
        _check_keys("runtime pool", section, {"limit"})
        if "limit" not in section:
            raise KeyError(f"no pool limit in the section for {name!r}")
        limit = section["limit"]
        if type(limit) is not int:
            raise ValueError(f"pool limit must be an int, not {limit!r}")
        return Pool(spawner, limit)

    def _entry(self, name: str) -> Mapping[str, Any]:
        """The section's entry named *name*; KeyError as runtime_config()."""
        if name not in self._section:
            if name == DEFAULT:
                return _NO_CONFIG
            known = ", ".join(repr(k) for k in sorted(self._section)) or "none"
            raise KeyError(f"no runtime {name!r} in the section; it has {known}")
        return self._section[name] or _NO_CONFIG


def _scheduler(config: SchedulerConfig, rt: Runtime) -> Scheduler:
    """A Scheduler on the running *rt*, as *config* says."""
    return Scheduler(rt, config.policy, kind=config.kind)
