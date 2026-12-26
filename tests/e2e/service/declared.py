# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An App whose builder declares its runtime and services: ``python -m
tests.e2e.service.declared <markers> [deaf | returns]`` prints ``up`` and runs
until a signal. Each service writes a file in *markers* as it finalizes, as
ordered.py's do; the shutdown hook prints ``hook``. With ``deaf``, one ignores
its stop, and another prints ``told`` once it has been told of its own. With
``returns``, the tool returns by itself, and the first service to finalize sends
the App a SIGTERM."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from typing import Any

from appinfra.app import AppBuilder
from appinfra.app.tools.base import Tool, ToolConfig
from appinfra.runtime import Target
from appinfra.service import Service

from .deaf import STOP_TIMEOUT, Deaf
from .ordered import Indexer, Worker


class Told(Service):
    """Prints ``told`` once it is stopped."""

    name = "told"
    default_target = Target.LOCAL

    def run(self) -> None:
        """Wait for the stop."""
        self.stopping.wait()
        print("told", flush=True)


class Signals(Worker):
    """Sends the App a SIGTERM as it finalizes, those it depends on still up."""

    def finalize(self) -> None:
        """Mark the end, then send it."""
        super().finalize()
        os.kill(os.getpid(), signal.SIGTERM)


class Serve(Tool):
    """Runs until a signal stops the services, or *returns* once they are up."""

    def __init__(self, last: str, returns: bool) -> None:
        super().__init__(None, ToolConfig(name="serve"))
        self._last = last
        self._returns = returns

    def run(self, **kwargs: Any) -> int:
        """Join the services, once the *last* is ready."""
        self.app.services.wait_ready("told")
        self.app.services.wait_ready(self._last)
        print("up", flush=True)
        if not self._returns:
            self.app.services.join()
        return 0


def main() -> int:
    """Build the App and run it."""
    markers = Path(sys.argv[1])
    deaf, returns = "deaf" in sys.argv[2:], "returns" in sys.argv[2:]
    del sys.argv[1:]
    builder = AppBuilder("declared").config.with_overrides(
        {"runtime": {"default": {"stop_timeout": STOP_TIMEOUT}}}
    )
    block = builder.done().runtime().with_service(Told())
    if deaf:
        block.with_service(Deaf())
    else:
        block.with_service(Worker(markers, "db", Target.ISOLATED, ()))
        block.with_service(Indexer(markers))
        block.with_service(
            lambda lg, cfg: Worker(markers, "api", Target.SCHED, ("db",))
        )
        web = Signals if returns else Worker
        block.with_service(web(markers, "web", Target.LOCAL, ("api", "indexer")))
    app = (
        block.done()
        .tools.with_tool(Serve("deaf" if deaf else "web", returns))
        .with_main("serve")
        .done()
        .lifecycle.with_hook("shutdown", lambda context: print("hook", flush=True))
        .done()
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
