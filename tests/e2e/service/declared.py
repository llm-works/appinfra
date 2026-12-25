# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An App whose builder declares its runtime and services: ``python -m
tests.e2e.service.declared <markers> [deaf]`` prints ``up`` and runs until a
signal. Each service writes a file in *markers* as it finalizes, as ordered.py's
do; the shutdown hook prints ``hook``. With ``deaf``, one ignores its stop, and
another prints ``told`` once it has been told of its own."""

from __future__ import annotations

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


class Serve(Tool):
    """Runs until a signal stops the services."""

    def __init__(self, last: str) -> None:
        super().__init__(None, ToolConfig(name="serve"))
        self._last = last

    def run(self, **kwargs: Any) -> int:
        """Join the services, once the *last* is ready."""
        self.app.services.wait_ready("told")
        self.app.services.wait_ready(self._last)
        print("up", flush=True)
        self.app.services.join()
        return 0


def main() -> int:
    """Build the App and run it."""
    markers, deaf = Path(sys.argv[1]), "deaf" in sys.argv[2:]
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
        block.with_service(lambda config: Worker(markers, "api", Target.SCHED, ("db",)))
        block.with_service(Worker(markers, "web", Target.LOCAL, ("api", "indexer")))
    app = (
        block.done()
        .tools.with_tool(Serve("deaf" if deaf else "web"))
        .with_main("serve")
        .done()
        .lifecycle.with_hook("shutdown", lambda context: print("hook", flush=True))
        .done()
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
