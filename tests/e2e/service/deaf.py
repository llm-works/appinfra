# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A plain script with a service deaf to its stop: ``python -m
tests.e2e.service.deaf`` prints the service's pid, then ``up``; a first Ctrl-C
starts a stop the service ignores, a second kills it, and ``stopped`` follows."""

from __future__ import annotations

import os
import signal
import sys
import threading

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Config as RuntimeConfig
from appinfra.runtime import Runtime, Target
from appinfra.service import Config as ServicesConfig
from appinfra.service import Service, Services

# Longer than any wait of the test: only a second Ctrl-C ends the stop
STOP_TIMEOUT = 600.0


class Deaf(Service):
    """A service in a process of its own that ignores its stop."""

    default_target = Target.ISOLATED

    @property
    def name(self) -> str:
        """The service's name."""
        return "deaf"

    def setup(self) -> None:
        """Report the pid the test checks for."""
        print(f"pid {os.getpid()}", flush=True)

    def run(self) -> None:
        """Wait for nothing."""
        threading.Event().wait()


def main() -> int:
    """Start the service, and run until Ctrl-C has stopped it."""
    # A test's background job starts with SIGINT ignored; a terminal's does not
    signal.signal(signal.SIGINT, signal.default_int_handler)
    lg = LoggerFactory.create_root(LogConfig.from_params(level="info"))
    try:
        with Runtime(lg, RuntimeConfig(stop_timeout=STOP_TIMEOUT)) as rt:
            services = Services.start(rt, ServicesConfig())
            services.spawn(Deaf())
            services.wait_ready("deaf")
            print("up", flush=True)
            services.join()
    except KeyboardInterrupt:
        print("stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
