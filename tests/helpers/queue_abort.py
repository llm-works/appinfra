# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Run as a process of its own: the link benchmark's Queue stream, aborted
with values still waiting to reach a child that reads none. The process
should end with the abort's error, not wait for them at exit."""

from __future__ import annotations

import threading
from typing import Any

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Chan, Runtime
from appinfra.runtime.bench import link as link_module


def stall(plan: Any, source: Any, handover: Any, reached: Chan[float]) -> None:
    """In the child: say it runs, then read nothing until killed."""
    reached.send(0.0)
    threading.Event().wait()


def aborted(rt: Any, plan: Any, put: Any, reached: Any) -> None:
    """Queue more values than a pipe holds, then abort."""
    for _ in range(20_000):
        put()
    raise RuntimeError("aborted")


if __name__ == "__main__":
    link_module.take = stall  # type: ignore[assignment]
    link_module._rate = aborted  # type: ignore[assignment]
    lg = LoggerFactory.create_root(LogConfig.from_params(level="error"))
    with Runtime(lg) as rt:
        plan = link_module._Plan("queue", tasks=1, each=1, samples=0)
        link_module._stream(rt, link_module.Load(bytes(200)), plan)
