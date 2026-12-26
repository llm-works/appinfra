#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run:
# ci-stop: 2
# ci-timeout: 20
# ci-requires: port:25445

"""An App that serves HTTP with FastAPI, beside its other services.

build_service() makes the server a service like any other: the App starts it,
restarts it if it fails, and stops it. Its route reads the ticker, and the
pinger calls that route every second, so each depends on the one before:
Ctrl-C stops the pinger, then the server, then the ticker.

    python fastapi_app.py
    curl http://127.0.0.1:25445/ticks
"""

import sys
import urllib.request
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.tools import Tool, ToolConfig
from appinfra.log import Logger
from appinfra.runtime import Target, this_task
from appinfra.service import ScheduledService, Service


class Ticker(ScheduledService):
    """Counts the seconds, on a thread of the App's process."""

    name = "ticker"
    default_target = Target.LOCAL

    def __init__(self) -> None:
        self._ticks = 0

    def tick(self) -> None:
        """Count one."""
        self._ticks += 1

    def ticks(self) -> dict[str, int]:
        """The server's route: it runs in this process too."""
        return {"ticks": self._ticks}


class Pinger(ScheduledService):
    """Calls the server's route every second, as a client would."""

    name = "pinger"
    depends_on = ("api",)
    default_target = Target.LOCAL

    def __init__(self, port: int) -> None:
        self._url = f"http://127.0.0.1:{port}/ticks"

    def setup(self) -> None:
        """Take the logger of where it runs."""
        self._lg = this_task().lg

    def tick(self) -> None:
        """Ask once; a server between two runs refuses, and is asked again."""
        try:
            with urllib.request.urlopen(self._url, timeout=5.0) as response:
                answer = response.read().decode()
        except OSError as e:
            self._lg.warning("ping failed", extra={"exception": e})
        else:
            self._lg.info("pinged", extra={"answer": answer})


class Serve(Tool):
    """The App's one tool: runs beside the services."""

    def __init__(self) -> None:
        super().__init__(config=ToolConfig(name="serve"))

    def run(self, **kwargs: Any) -> int:
        """Wait until the server serves, then stay until Ctrl-C."""
        self.app.services.wait_ready("api")
        self.lg.info("serving", extra={"port": self.app.config.api.port})
        self.app.services.join()
        return 0


def build() -> App:
    """The App: a ticker, and the server and its pinger, made as the App runs."""
    ticker = Ticker()

    def api(lg: Logger, config: Any) -> Service:
        return (
            ServerBuilder(lg, "api")
            .with_host("127.0.0.1")
            .with_port(config.api.port)
            .routes.with_route("/ticks", ticker.ticks)
            .done()
            .build_service(depends_on=(ticker.name,))
        )

    return (
        AppBuilder("fastapi-app")
        .config.with_value("api.port", 25445)
        .done()
        .cli(log=True)
        .runtime()
        .with_service(ticker)
        .with_service(api)
        .with_service(lambda lg, config: Pinger(config.api.port))
        .done()
        .tools(Serve(), main="serve")
        .build()
    )


if __name__ == "__main__":
    sys.exit(build().main())
