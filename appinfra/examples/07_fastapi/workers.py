#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run:
# ci-run: -w 1
# ci-run: -u 2 -w 3
# ci-run: --threads -w 2
# ci-timeout: 30
# ci-requires: port:25446

"""N uvicorn workers on one port, and M workers behind them for the heavy work.

By default the uvicorn workers, each a process, do the work in their routes.
With -w M they only take the requests: M processes of the App's do the work.
The two numbers have nothing to do with each other.

    python workers.py                  # 4 uvicorn workers do the work
    python workers.py -w 1             # they hand it to one worker, which could
                                       # hold a model too large to load in each
    python workers.py -u 2 -w 6        # 2 take the requests, 6 do the work
    python workers.py --threads -w 4   # uvicorn on threads of the App's process
    python workers.py -w 2 -l debug    # who takes and who does each request

It sends its server some requests, logs how many processes took and did them,
and ends.
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.request import urlopen

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from fastapi import Request

from appinfra.app import App, AppBuilder
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.tools import Tool, ToolConfig
from appinfra.runtime import (
    Inbox,
    Pool,
    Scheduler,
    SchedulerPolicy,
    Scope,
    Target,
    this_task,
)
from appinfra.service import AsyncService

PORT = 25446


def work(below: int) -> dict[str, int]:
    """The heavy work: count the primes *below*, in whatever process calls it."""
    this_task().lg.debug("working on a request", extra={"below": below})
    found = sum(all(n % d for d in range(2, int(n**0.5) + 1)) for n in range(2, below))
    return {"primes": found, "done_by": os.getpid()}


# The three routes to choose from. One that a process runs is a function of the
# module: the process imports it


def do_it(below: int) -> dict[str, int]:
    """Do the work here, in the uvicorn worker."""
    return {"taken_by": os.getpid(), **work(below)}


async def send_it(request: Request, below: int) -> dict[str, int]:
    """Send the work to the App's process, which has it done: see Backend."""
    this_task().lg.debug("sending a request on", extra={"below": below})
    done = await request.app.state.ipc_channel.submit(below)
    return {"taken_by": os.getpid(), **done}


def share_with(pool: Pool) -> Callable[..., Awaitable[dict[str, int]]]:
    """The route of uvicorn workers on threads, which can use *pool* directly."""

    async def share_it(below: int) -> dict[str, int]:
        this_task().lg.debug("sending a request on", extra={"below": below})
        return {"taken_by": os.getpid(), **await pool.spawn(work, below)}

    return share_it


class Backend(AsyncService):
    """Has the pool's workers do what comes to the inbox."""

    name = "backend"
    default_target = Target.LOCAL

    def __init__(self, inbox: Inbox, pool: Pool) -> None:
        self._inbox, self._pool = inbox, pool

    async def run(self) -> None:
        """Start on each request as it comes, whatever the others are at."""
        answers = Scope(this_task())  # they stop with the service
        async for key, below in self._inbox:
            answers.spawn(self._answer, key, below, target=Target.LOCAL)

    async def _answer(self, key: Any, below: int) -> None:
        """Answer the request of *key* once a worker has done it."""
        try:
            self._inbox.reply(key, await self._pool.spawn(work, below))
        except Exception as e:  # raised in the route
            self._inbox.fail(key, e)


class Serve(Tool):
    """The App's one tool: starts the services, and sends the requests."""

    def __init__(self) -> None:
        super().__init__(config=ToolConfig(name="serve"))

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "-u", "--uvicorn", type=int, default=4, help="uvicorn workers (4)"
        )
        parser.add_argument(
            "-w",
            "--workers",
            type=int,
            default=0,
            help="workers behind them for the work (0: the uvicorn workers do it)",
        )
        parser.add_argument(
            "--threads", action="store_true", help="the uvicorn workers on threads"
        )
        parser.add_argument(
            "-r", "--requests", type=int, default=40, help="requests to send (40)"
        )

    def run(self, **kwargs: Any) -> int:
        """Send the requests once the server serves."""
        self._start()
        self.app.services.wait_ready("api")
        start = time.monotonic()
        answers = self._ask()
        self.lg.info(
            "requests answered",
            extra={
                "requests": len(answers),
                "taken_by": len({a["taken_by"] for a in answers}),
                "done_by": len({a["done_by"] for a in answers}),
                "elapsed": f"{time.monotonic() - start:.2f}s",
            },
        )
        return 0

    def _start(self) -> None:
        """Start the server, and what its route needs."""
        args, services = self.args, self.app.services
        target = Target.LOCAL if args.threads else Target.ISOLATED
        server = ServerBuilder(self.lg, "api").with_host("127.0.0.1").with_port(PORT)
        server.uvicorn.with_workers(args.uvicorn, target=target)
        if args.workers == 0:
            server.routes.with_route("/work", do_it)
            services.spawn(server.build_service())
        elif args.threads:
            server.routes.with_route("/work", share_with(self._pool()))
            services.spawn(server.build_service())
        else:
            server.routes.with_route("/work", send_it)
            server.subprocess.with_ipc()
            api = server.build_service(depends_on=(Backend.name,))
            assert api.inbox is not None  # with_ipc() made it
            services.spawn(Backend(api.inbox, self._pool()))
            services.spawn(api)

    def _pool(self) -> Pool:
        """The M workers: a process each, one request at a time."""
        workers = self.args.workers
        policy = SchedulerPolicy(max_workers=workers)
        return Pool(Scheduler(self.app.runtime, policy), limit=workers)

    def _ask(self) -> list[dict[str, int]]:
        """The answers to the requests, sent 16 at a time."""

        def get(_: int) -> dict[str, int]:
            url = f"http://127.0.0.1:{PORT}/work?below=20000"
            with urlopen(url, timeout=30) as response:
                return dict(json.load(response))

        with ThreadPoolExecutor(16) as clients:
            return list(clients.map(get, range(self.args.requests)))


def build() -> App:
    """The App, with a runtime for its services to run on."""
    return (
        AppBuilder("workers")
        # The uvicorn workers get as long to stop as the server itself
        .config.with_value("runtime.default.stop_share", 1.0)
        .done()
        .cli(log=True)
        .runtime()
        .done()
        .tools(Serve(), main="serve")
        .build()
    )


if __name__ == "__main__":
    sys.exit(build().main())
