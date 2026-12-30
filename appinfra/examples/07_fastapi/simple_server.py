#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run:
# ci-stop: 2
# ci-requires: port:25442

"""An App with a server of one route, which it calls once a second.

Ctrl-C ends it:

    python simple_server.py
    python simple_server.py -l debug
"""

import sys
from pathlib import Path
from typing import Any
from urllib.request import urlopen

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import AppBuilder
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.tools import Tool, ToolConfig
from appinfra.time import Ticker


def hello(name: str) -> dict[str, str]:
    """The route."""
    return {"hello": name}


class Serve(Tool):
    """Runs the server, and calls its route."""

    def __init__(self) -> None:
        super().__init__(config=ToolConfig(name="serve"))

    def run(self, **kwargs: Any) -> int:
        """Start the server, then ask it every second."""
        server = (
            ServerBuilder(self.lg, "api")
            .with_port(25442)
            .routes.with_route("/hello/{name}", hello)
            .done()
            .build_service()
        )
        self.app.services.spawn(server).wait_ready()
        Ticker(self.lg, self.ask, secs=1).run()
        return 0

    def ask(self) -> None:
        """Call the route, as a browser does."""
        with urlopen("http://127.0.0.1:25442/hello/world") as response:
            self.lg.info("asked", extra={"answer": response.read().decode()})


if __name__ == "__main__":
    app = AppBuilder("simple-server").cli(log=True).runtime().done()
    sys.exit(app.tools(Serve(), main="serve").build().main())
