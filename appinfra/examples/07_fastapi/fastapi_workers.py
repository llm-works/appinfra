#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: processes
# ci-run: threads
# ci-run: inbox

"""
Several uvicorn workers on one port, and three ways to use them:

1. processes - each worker in a process of its own: for routes that compute
2. threads - each on a thread of this process: for routes that share its objects
3. inbox - in processes that hand the heavy work to this one, which has the model

Each starts a server of four workers, sends it requests and prints who answered.

Usage:
    python fastapi_workers.py processes
    python fastapi_workers.py threads
    python fastapi_workers.py inbox
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.request import urlopen

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from fastapi import Request

from appinfra.app.fastapi import ServerBuilder
from appinfra.app.fastapi.runtime.server import Server
from appinfra.log import Logger
from appinfra.runtime import Target

WORKERS = 4
REQUESTS = 40


def ask(server: Server, path: str) -> list[dict[str, Any]]:
    """The answers to REQUESTS requests for *path*, sent several at a time."""

    def get(_: int) -> dict[str, Any]:
        with urlopen(f"http://127.0.0.1:{server.port}{path}", timeout=30) as response:
            return dict(json.load(response))

    with ThreadPoolExecutor(2 * WORKERS) as clients:
        return list(clients.map(get, range(REQUESTS)))


# -----------------------------------------------------------------------------
# 1. Processes: the default, as uvicorn runs its workers
# -----------------------------------------------------------------------------


def primes(limit: int = 20_000) -> dict[str, int]:
    """Computes: as many at a time as there are workers. The route crosses to
    the workers' processes, so it is a function of a module."""
    found = sum(all(n % d for d in range(2, int(n**0.5) + 1)) for n in range(2, limit))
    return {"primes": found, "pid": os.getpid()}


def run_processes() -> None:
    server = (
        ServerBuilder(Logger("primes"), "primes")
        .with_port(0)
        .uvicorn.with_workers(WORKERS)
        .done()
        .routes.with_route("/primes", primes)
        .done()
        .build()
    )
    server.start_subprocess()
    try:
        pids = {answer["pid"] for answer in ask(server, "/primes")}
        print(f"{REQUESTS} requests answered by {len(pids)} processes: {sorted(pids)}")
    finally:
        server.stop()


# -----------------------------------------------------------------------------
# 2. Threads: the routes and the program share their objects
# -----------------------------------------------------------------------------


class Visits:
    """Counted by every worker, read by the program. The workers are threads,
    each with an event loop of its own: hence the lock."""

    def __init__(self) -> None:
        self.count = 0
        self._lock = threading.Lock()

    async def visit(self) -> dict[str, int]:
        with self._lock:
            self.count += 1
            return {"count": self.count}


def run_threads() -> None:
    visits = Visits()
    server = (
        ServerBuilder(Logger("visits"), "visits")
        .with_port(0)
        .uvicorn.with_workers(WORKERS, target=Target.LOCAL)
        .done()
        .routes.with_route("/visit", visits.visit)
        .done()
        .build()
    )
    server.start_subprocess()
    try:
        ask(server, "/visit")
        print(f"{REQUESTS} requests, {visits.count} visits counted in this process")
    finally:
        server.stop()


# -----------------------------------------------------------------------------
# 3. Inbox: the workers take the requests, this process does the heavy work
# -----------------------------------------------------------------------------


class Model:
    """Too large to load in each worker."""

    def __init__(self) -> None:
        time.sleep(0.1)  # loading

    def run(self, text: str) -> str:
        return text[::-1]


async def predict(request: Request, text: str = "hello") -> dict[str, Any]:
    """Hands the work to the main process and returns its answer."""
    result = await request.app.state.ipc_channel.submit(text)
    return {"result": result, "pid": os.getpid()}


def serve_requests(server: Server, model: Model) -> None:
    """Answer the requests of all the workers, each by its key, until the
    inbox is closed. More such threads, or a pool, would answer them in parallel."""
    assert server.inbox is not None
    for key, text in server.inbox:
        server.inbox.reply(key, model.run(text))


def run_inbox() -> None:
    server = (
        ServerBuilder(Logger("model"), "model")
        .with_port(0)
        .uvicorn.with_workers(WORKERS)
        .done()
        .subprocess.with_ipc()  # makes server.inbox, one for all the workers
        .done()
        .routes.with_route("/predict", predict)
        .done()
        .build()
    )
    assert server.inbox is not None
    serving = threading.Thread(target=serve_requests, args=(server, Model()))
    serving.start()
    try:
        server.start_subprocess()
        pids = {answer["pid"] for answer in ask(server, "/predict")}
        print(f"{len(pids)} processes took {REQUESTS} requests, {os.getpid()} did them")
    finally:
        server.stop()
        server.inbox.close()  # ends serve_requests()
        serving.join()


RUNS = {"processes": run_processes, "threads": run_threads, "inbox": run_inbox}


def main() -> int:
    """Main entry point."""
    if len(sys.argv) != 2 or sys.argv[1] not in RUNS:
        print(__doc__)
        return 2
    RUNS[sys.argv[1]]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
