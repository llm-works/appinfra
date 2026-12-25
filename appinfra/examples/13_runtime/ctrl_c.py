#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: --auto 3
# ci-run: --auto 3 --twice
# ci-timeout: 30

"""Ctrl-C on a set of services: an ordered stop, and a kill on the second.

Five services in a dependency graph, one in each place a service can run:

    db       its own process (ISOLATED)
    cache    the runtime's event loop (an AsyncService, LOCAL)
    indexer  a Scheduler worker process (SCHED), depends on db
    api      its own process (ISOLATED), depends on db and cache
    web      a thread of this process (LOCAL), depends on api and indexer

Press Ctrl-C at any time, during the start too. The terminal sends it to this
process alone: the child processes lead process groups of their own. Leaving
the ``with Runtime`` block stops every service, each once the services depending
on it have ended, wherever it runs: web first, db last. web takes 3 s to drain,
the others still serving: press Ctrl-C again meanwhile, and what still runs is
killed.

    python ctrl_c.py                    # press Ctrl-C yourself
    python ctrl_c.py --auto 3           # Ctrl-C after 3 s, as a terminal sends it
    python ctrl_c.py --auto 3 --twice   # and a second one 1 s later
    python ctrl_c.py -l debug           # the services' work too, every second
"""

import argparse
import asyncio
import os
import signal
import sys
import threading
import time
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Config as RuntimeConfig
from appinfra.runtime import Runtime, Scheduler, SchedulerPolicy, Target, this_task
from appinfra.service import AsyncService, ScheduledService, Service, Services


class Worker(Service):
    """A service that reports its work every second until stopped."""

    def __init__(
        self, name: str, target: Target, depends_on: tuple[str, ...] = ()
    ) -> None:
        self._name = name
        self.default_target = target
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        """The name given."""
        return self._name

    def setup(self) -> None:
        """Take the run's logger, then connect, as it were."""
        self._lg = this_task().lg  # a logger is not sent to a child process
        self._lg.info("setting up", extra={"service": self.name, "pid": os.getpid()})
        self.stopping.wait(0.5)

    def run(self) -> None:
        """Report the work every second until stopped."""
        served = 0
        while not self.stopping.wait(1.0):
            served += 1
            self._lg.debug("serving", extra={"service": self.name, "served": served})

    def finalize(self) -> None:
        """Report the end: its place in the order shows in the log."""
        self._lg.info("finalized", extra={"service": self.name})


class Web(Worker):
    """The front service: slow to drain, which leaves time for a second Ctrl-C."""

    def __init__(self) -> None:
        super().__init__("web", Target.LOCAL, ("api", "indexer"))

    def finalize(self) -> None:
        """Drain for 3 s, the window for a second Ctrl-C."""
        self._lg.info("draining connections for 3 s", extra={"service": self.name})
        time.sleep(3.0)
        super().finalize()


class Cache(AsyncService):
    """A service on the runtime's event loop: a stop cancels its run()."""

    default_target = Target.LOCAL

    @property
    def name(self) -> str:
        """The service's name."""
        return "cache"

    async def setup(self) -> None:  # type: ignore[override]  # as AsyncService's
        """Take the run's logger."""
        self._lg = this_task().lg

    async def run(self) -> None:
        """Report the work every second until cancelled."""
        hits = 0
        while True:
            await asyncio.sleep(1.0)
            hits += 1
            self._lg.debug("serving", extra={"service": self.name, "hits": hits})

    async def finalize(self) -> None:  # type: ignore[override]  # as AsyncService's
        """Report the end."""
        self._lg.info("finalized", extra={"service": self.name})


class Indexer(ScheduledService):
    """A service in a Scheduler worker: tick() every second until stopped."""

    depends_on = ("db",)
    interval = 1.0

    @property
    def name(self) -> str:
        """The service's name."""
        return "indexer"

    def setup(self) -> None:
        """Take the run's logger."""
        self._lg = this_task().lg
        self._batches = 0

    def tick(self) -> None:
        """Index one batch."""
        self._batches += 1
        self._lg.debug("indexed", extra={"service": self.name, "batch": self._batches})

    def finalize(self) -> None:
        """Report the end."""
        self._lg.info("finalized", extra={"service": self.name})


def _scheduler(rt: Runtime) -> Scheduler:
    """The runtime's scheduler, whose workers run the SCHED services."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2))


def _interrupt_later(delay: float, twice: bool) -> None:
    """Send this process group SIGINT after *delay* s, as a terminal's Ctrl-C
    does; with *twice*, again 1 s later."""
    # A group of its own, as a shell gives a job: run from a script, the
    # signal reaches nothing of the script's
    if os.getpgrp() != os.getpid():
        os.setpgrp()
    # As a terminal's foreground job has it: a script's background job starts
    # with SIGINT ignored
    signal.signal(signal.SIGINT, signal.default_int_handler)

    def interrupt() -> None:
        """Send the Ctrl-Cs, each after its wait."""
        for wait in (delay, 1.0) if twice else (delay,):
            time.sleep(wait)
            os.killpg(os.getpgrp(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()


def _parse() -> argparse.Namespace:
    """The command line's options."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--auto", type=float, metavar="S", help="Ctrl-C after S seconds"
    )
    parser.add_argument(
        "--twice", action="store_true", help="with --auto, a second one"
    )
    parser.add_argument(
        "-l", "--log-level", default="info", help="debug: the services' work too"
    )
    return parser.parse_args()


def main() -> int:
    """Start the services, and run until Ctrl-C has stopped them."""
    args = _parse()
    lg = LoggerFactory.create_root(LogConfig.from_params(level=args.log_level))
    # Room for web's drain: the first to stop, it has 4.2 s of these, and those
    # it depends on the rest. indexer names no target: it runs where this says
    config = RuntimeConfig(stop_timeout=15.0, default_target=Target.SCHED)
    if args.auto is not None:
        _interrupt_later(args.auto, args.twice)
    else:
        print("Press Ctrl-C at any time; press it again while the services stop.")
    try:
        with Runtime(lg, config, spawner=_scheduler) as rt:
            services = Services.start(rt)
            services.spawn(Worker("db", Target.ISOLATED))
            services.spawn(Cache())
            services.spawn(Indexer())
            services.spawn(Worker("api", Target.ISOLATED, ("db", "cache")))
            services.spawn(Web())
            services.wait_ready("web")
            lg.info("all services up")
            services.join()  # until Ctrl-C
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
