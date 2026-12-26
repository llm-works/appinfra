# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtimes, Schedulers, Pools and Inboxes by name, from a config's runtime
section."""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from ..log import Logger, LoggerFactory
from .chan.inbox import Inbox, InboxConfig, KeyOf
from .config import Config, _check_keys, _check_mapping, _seconds, _subsection
from .core.runtime import Runtime
from .core.task import Spawner, Target
from .pool import Pool
from .scheduler import Config as SchedulerConfig
from .scheduler import Policy as SchedulerPolicy
from .scheduler import Scheduler
from .scheduler.policy import DEFAULT_POLICY

DEFAULT = "default"
# The keys of a runtime's entry for what is made besides the runtime
SCHEDULER = "scheduler"
POOL = "pool"
INBOX = "inbox"
_NO_CONFIG: Mapping[str, Any] = MappingProxyType({})


class Factory:
    """Makes what a runtime section describes, by name. Each <name> in it
    holds the fields of a Config, under ``scheduler`` those of a
    SchedulerConfig, under ``inbox`` those of an InboxConfig, and under
    ``pool`` a Pool's ``limit`` and ``capacity``; a key left out keeps its
    default, but for the limit, which has none. The default name needs no entry.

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
        """What the section *runtimes* describes, logging to *lg*; ValueError
        if it is not a mapping."""
        _check_mapping("the runtime section", runtimes)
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
        own = {k: v for k, v in entry.items() if k not in (SCHEDULER, POOL, INBOX)}
        config = Config.from_config(own)
        if "default_target" in own:
            return config
        return dataclasses.replace(config, default_target=Target.SCHED)

    def scheduler_config(
        self, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> SchedulerConfig:
        """The config of the Scheduler named *name*: *policy*, of a class of
        the application's own say, with the section's fields set on it, as
        SchedulerConfig.from_config() does. Raises as runtime_config() and
        SchedulerConfig.from_config()."""
        section = _subsection(self._entry(name), SCHEDULER)
        return SchedulerConfig.from_config(section, policy)

    def runtime(
        self, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> Runtime:
        """A runtime, not started, configured as the one named *name*. As it
        starts, it makes its spawner: a Scheduler named sched, configured as
        scheduler_config(name, policy) gives it.

        It logs as runtime, or runtime/<name>. Raises as scheduler_config()."""
        config = self.runtime_config(name)
        sched = self.scheduler_config(name, policy)
        spawner = functools.partial(_scheduler, sched, "sched")
        tags = ["runtime"] if name == DEFAULT else ["runtime", name]
        lg = LoggerFactory.derive(self._lg, tags)
        return Runtime(lg, config, spawner=spawner)

    def scheduler(
        self, rt: Runtime, name: str = DEFAULT, policy: SchedulerPolicy = DEFAULT_POLICY
    ) -> Scheduler:
        """A Scheduler named sched-<name> on the running *rt*, configured as
        scheduler_config() gives it; raises as that, and as Scheduler()."""
        return _scheduler(self.scheduler_config(name, policy), f"sched-{name}", rt)

    def pool(self, spawner: Spawner, name: str = DEFAULT) -> Pool:
        """A Pool in front of *spawner*, with the limit and the capacity of
        the one named *name*.

        Raises:
            KeyError: If the section has no entry of that name, or the entry
                no pool limit.
            ValueError: If the pool's section is invalid.
        """
        section = _subsection(self._entry(name), POOL)
        _check_keys("runtime pool", section, {"limit", "capacity"})
        if "limit" not in section:
            raise KeyError(f"no pool limit in the section for {name!r}")
        try:
            return Pool(spawner, section["limit"], section.get("capacity"))
        except (TypeError, ValueError) as e:  # a value read, not a call
            raise ValueError(f"pool {e}") from e

    def inbox_config(self, name: str = DEFAULT) -> InboxConfig:
        """The config of the Inbox named *name*; its response_timeout may be a
        duration string. Raises as runtime_config()."""
        section = _subsection(self._entry(name), INBOX)
        known = {f.name for f in dataclasses.fields(InboxConfig)}
        _check_keys("runtime inbox", section, known)
        given = dict(section)
        if "response_timeout" in given:
            given["response_timeout"] = _seconds(
                "response_timeout", given["response_timeout"]
            )
        return InboxConfig(**given)

    def inbox(self, name: str = DEFAULT, key: KeyOf | None = None) -> Inbox:
        """An Inbox configured as the one named *name*, its requests under
        what *key* reads from them, as Inbox() takes it. Raises as
        runtime_config()."""
        return Inbox(self.inbox_config(name), key)

    def _entry(self, name: str) -> Mapping[str, Any]:
        """The section's entry named *name*; KeyError as runtime_config()."""
        if name not in self._section:
            if name == DEFAULT:
                return _NO_CONFIG
            known = ", ".join(repr(k) for k in sorted(self._section)) or "none"
            raise KeyError(f"no runtime {name!r} in the section; it has {known}")
        entry: Mapping[str, Any] = _subsection(self._section, name)
        _check_mapping(f"runtime {name!r}", entry)
        return entry


def _scheduler(config: SchedulerConfig, name: str, rt: Runtime) -> Scheduler:
    """A Scheduler named *name* on the running *rt*, as *config* says."""
    return Scheduler(rt, config.policy, name=name, kind=config.kind)
