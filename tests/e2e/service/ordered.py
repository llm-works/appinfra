# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An App program whose services stop in dependency order: ``python -m
tests.e2e.service.ordered <markers>`` starts web -> api, indexer -> db, prints
``up`` and runs until a signal stops it. Each service, as it finalizes, writes
a file in *markers*: ``in order``, or the dependents not yet finalized."""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

from appinfra.app import App, AppBuilder
from appinfra.runtime import (
    Chan,
    ChanReply,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    Target,
)
from appinfra.runtime import Config as RuntimeConfig
from appinfra.service import Config as ServicesConfig
from appinfra.service import ScheduledService, Service, Services

DEPENDENTS = {"db": ("api", "indexer"), "api": ("web",), "indexer": ("web",)}

# Seconds web waits for api's answer; reached only if none comes
DUE = 30.0


def finalized(markers: Path, name: str) -> None:
    """Mark *name* finalized, naming the dependents that were not yet."""
    early = [d for d in DEPENDENTS.get(name, ()) if not (markers / d).exists()]
    (markers / name).write_text(" ".join(early) or "in order")


class Worker(Service):
    """A service that waits for its stop."""

    def __init__(
        self, markers: Path, name: str, target: Target, depends_on: tuple[str, ...]
    ) -> None:
        self._markers = markers
        self._name = name
        self.default_target = target
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        """The name given."""
        return self._name

    def run(self) -> None:
        """Wait for the stop."""
        self.stopping.wait()

    def finalize(self) -> None:
        """Mark the end."""
        finalized(self._markers, self._name)


class Api(Worker):
    """The middle service: answers web until it is stopped."""

    def __init__(self, markers: Path, asked: Chan[ChanReply[None]]) -> None:
        super().__init__(markers, "api", Target.ISOLATED, ("db",))
        self._asked = asked

    def run(self) -> None:
        """Answer each on the Chan until the stop."""
        with contextlib.suppress(StoppedError):
            while True:
                self._asked.recv(stop=self.stopping).answer(None)


class Web(Worker):
    """The front service: finalizes only with an answer from api, which one
    stopped along with it would not give."""

    def __init__(self, markers: Path, asked: Chan[ChanReply[None]]) -> None:
        super().__init__(markers, "web", Target.LOCAL, ("api", "indexer"))
        self._asked = asked

    def finalize(self) -> None:
        """Ask api, then mark the end."""
        self._asked.call(lambda reply: reply, DUE)
        super().finalize()


class Indexer(ScheduledService):
    """A service in a Scheduler worker."""

    depends_on = ("db",)
    interval = 3600.0

    def __init__(self, markers: Path) -> None:
        self._markers = markers

    @property
    def name(self) -> str:
        """The service's name."""
        return "indexer"

    def tick(self) -> None:
        """Nothing to index."""

    def finalize(self) -> None:
        """Mark the end."""
        finalized(self._markers, self.name)


class OrderedApp(App):
    """Starts the services, and runs until a signal stops them."""

    def add_args(self) -> None:
        """The markers' directory."""
        super().add_args()
        self.parser.add_argument("markers", type=Path)

    def _run(self) -> int:
        """Start the services, then join them."""
        assert self.args is not None  # parsed before _run() is called
        markers = self.args.markers
        spawner = lambda rt: Scheduler(rt, SchedulerPolicy(max_workers=1))  # noqa: E731
        with Runtime(self.lg, RuntimeConfig(stop_timeout=60.0), spawner=spawner) as rt:
            services = Services.start(rt, ServicesConfig())
            asked: Chan[ChanReply[None]] = Chan(None)
            services.spawn(Worker(markers, "db", Target.ISOLATED, ()))
            services.spawn(Indexer(markers))
            services.spawn(Api(markers, asked))
            services.spawn(Web(markers, asked))
            services.wait_ready("web")
            print("up", flush=True)
            services.join()
        return 0


def main() -> int:
    """Build the App and run it."""
    app = AppBuilder("ordered").with_main_cls(OrderedApp).cli(log=True).build()
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
