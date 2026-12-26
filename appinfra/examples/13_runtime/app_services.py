#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: --seconds 1
# ci-timeout: 30

"""An App with a runtime and two services, declared on its builder.

The App starts both before its tool runs, each in a worker process, and stops
them once the tool returns or a signal comes: writer first, which depends on
reader. writer takes 2 s to finish: press Ctrl-C again meanwhile, and it is
killed.

    python app_services.py              # until Ctrl-C
    python app_services.py --seconds 3  # the tool returns after 3 s
    python app_services.py -l debug     # the services' work too
"""

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.app.tools import Tool, ToolConfig
from appinfra.runtime import this_task
from appinfra.service import Service


class Reader(Service):
    """Does its work every *interval* seconds until it is told to stop."""

    name = "reader"

    def __init__(self, interval: float) -> None:
        self._interval = interval

    def setup(self) -> None:
        """Take the logger of where it runs: the App's stays in its process."""
        self._lg = this_task().lg
        self._lg.info("started", extra={"service": self.name, "pid": os.getpid()})

    def run(self) -> None:
        """Work until the stop."""
        while not self.stopping.wait(self._interval):
            self._lg.debug("working", extra={"service": self.name})

    def finalize(self) -> None:
        """Report the end."""
        self._lg.info("stopped", extra={"service": self.name})


class Writer(Reader):
    """Works as Reader does, which it needs until it has finished."""

    name = "writer"
    depends_on = ("reader",)

    def finalize(self) -> None:
        """Finish for 2 s: the time for a second Ctrl-C."""
        self._lg.info("finishing for 2 s", extra={"service": self.name})
        time.sleep(2.0)
        super().finalize()


class Serve(Tool):
    """The App's one tool: runs beside the services."""

    def __init__(self) -> None:
        super().__init__(config=ToolConfig(name="serve"))

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """How long to run."""
        parser.add_argument("--seconds", type=float, help="default: until Ctrl-C")

    def run(self, **kwargs: Any) -> int:
        """Wait for the services, use the runtime, then stay until the end."""
        self.app.services.wait_ready("writer")
        total = self.app.runtime.spawn(sum, range(1000)).wait()
        self.lg.info("services up", extra={"pid": os.getpid(), "total": total})
        self.app.services.join(self.args.seconds)
        return 0


def build() -> App:
    """The App: one service as an object, one made from the config."""
    return (
        AppBuilder("app-services")
        .config.with_value("writer.interval", 0.5)
        .with_value("runtime.default.stop_timeout", "10s")  # room for writer's 2 s
        .done()
        .cli(log=True)
        .runtime(name="default")
        .with_service(Reader(interval=1.0))
        .with_service(lambda lg, config: Writer(config.writer.interval))
        .done()
        .tools(Serve(), main="serve")
        .build()
    )


if __name__ == "__main__":
    sys.exit(build().main())
