#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run:
# ci-stop: 2
# ci-requires: port:25443

"""simple_server.py with the server in a process of its own, whose route asks
the App's process for the answer.

HTTP is served while the App works, and a server that crashes is started again.
Ctrl-C ends both:

    python process_server.py
    python process_server.py -l debug
"""

import sys
from pathlib import Path
from typing import Any
from urllib.request import urlopen

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from fastapi import Request

from appinfra.app import AppBuilder
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.tools import Tool, ToolConfig
from appinfra.runtime import Inbox, Target
from appinfra.time import Ticker


async def shout(text: str, request: Request) -> dict[str, str]:
    """The route, in the server's process: ask the App's process."""
    return {"answer": await request.app.state.ipc_channel.submit(text)}


async def answer(inbox: Inbox) -> None:
    """In the App's process: answer each request by its key."""
    async for key, text in inbox:
        inbox.reply(key, text.upper())


class Serve(Tool):
    """Runs the server, answers its route, and calls it."""

    def __init__(self) -> None:
        super().__init__(config=ToolConfig(name="serve"))

    def run(self, **kwargs: Any) -> int:
        """Start the server and what answers it, then ask it every second."""
        server = (
            ServerBuilder(self.lg, "api")
            .with_port(25443)
            .subprocess.with_ipc()  # a process of its own, and server.inbox
            .done()
            .routes.with_route("/shout/{text}", shout)
            .done()
            .build_service()
        )
        self.app.runtime.spawn(answer, server.inbox, target=Target.LOCAL)
        self.app.services.spawn(server).wait_ready()
        Ticker(self.lg, self.ask, secs=1).run()
        return 0

    def ask(self) -> None:
        """Call the route, as a browser does."""
        with urlopen("http://127.0.0.1:25443/shout/hello") as response:
            self.lg.info("asked", extra={"answer": response.read().decode()})


if __name__ == "__main__":
    app = AppBuilder("process-server").cli(log=True).runtime().done()
    sys.exit(app.tools(Serve(), main="serve").build().main())
