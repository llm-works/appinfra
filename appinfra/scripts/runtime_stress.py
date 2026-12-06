#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Stress appinfra.runtime and the service layer on this Python version: each
command repeats one scenario at random timings and checks that it always
ends: stopped where it watches its stop, lost where it does not, and the
stop back in time either way. A command exits 1 if a round went wrong; a round that hangs ends the
script with every thread's stack. ``all`` runs every command, and is the
command when none is named. Its progress is logged at debug, the default
level; at info, a result line for each command is all it prints, with a
warning for each round that went wrong.

    runtime_stress.py
    runtime_stress.py -n 10000
    runtime_stress.py -l info service -n 10000 -s 7

See runtime_stress_all.sh for every supported Python version.
"""

from __future__ import annotations

import argparse
import faulthandler
import platform
import random
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
# Walk upward from the script to find the directory containing appinfra/.
_script_dir = Path(__file__).resolve().parent
for _ancestor in (_script_dir, *_script_dir.parents):
    if (_ancestor / "appinfra").is_dir():
        sys.path.insert(0, str(_ancestor))
        break

from appinfra.app import AppBuilder  # noqa: E402
from appinfra.app.tools.base import Tool, ToolConfig  # noqa: E402
from appinfra.log import LogConfig, Logger, LoggerFactory  # noqa: E402
from appinfra.runtime import (  # noqa: E402
    Runtime,
    StoppedError,
    Task,
    TaskStopError,
    this_task,
)
from appinfra.service import ScheduledService, Service, Services, State  # noqa: E402

# How a round is reported, by the state its service ended in
_ENDS = {
    State.DONE: "returned",
    State.FAILED: "raised",
    State.STOPPED: "stopped",
    State.ABANDONED: "abandoned",
}

# Seconds a stop has to come back, whatever it stops
_DUE = 5.0

# Seconds one round may take before the script is taken for hung
_HUNG = 60.0

# How a round that went wrong is reported
_STUCK = "stuck"
_GAVE_UP = "stop gave up"
_RAISED = "stop raised"
_UNEXPECTED = "unexpected:"

# A command's own options, which follow its name
_OWN_OPTIONS = ("-n", "--rounds", "-s", "--seed")
_WRONG = (_STUCK, _GAVE_UP, _RAISED, _UNEXPECTED)


def _spin(steps: int) -> None:
    """Run *steps* steps of Python code: where a stop can come."""
    for _ in range(steps):
        pass


def _spin_until_stopped(steps: int) -> None:
    """Spin *steps* steps at a time until this task's token is stopped."""
    token = this_task().token
    while not token.is_set():
        _spin(steps)


def _steps(rng: random.Random) -> int:
    """How long one method of a round spins."""
    return rng.randrange(200, 4000)


class _Step(Service):
    """A service that spins in its setup() and teardown()."""

    def __init__(self, lg: Logger, name: str, steps: int) -> None:
        """Initialize service."""
        self._lg = lg
        self._name = name
        self._steps = steps

    @property
    def name(self) -> str:
        """The service's name."""
        return self._name

    def setup(self) -> None:
        """Spin."""
        _spin(self._steps)

    def teardown(self) -> None:
        """Spin."""
        _spin(self._steps)


class _Kid(_Step):
    """Runs until stopped."""

    def run(self) -> None:
        """Wait for the stop."""
        self.stopping.wait()


class _Parent(_Step):
    """Spawns a child, spins, then returns or fails by itself."""

    def __init__(self, lg: Logger, steps: int, fails: bool) -> None:
        """Initialize service."""
        super().__init__(lg, "parent", steps)
        self._fails = fails

    def run(self) -> int:  # type: ignore[override]
        """Spawn the child and end by itself."""
        self.spawn(_Kid(self._lg, "kid", self._steps))
        _spin(self._steps)
        if self._fails:
            raise ValueError("the run's")
        return 42


class _Ticker(ScheduledService, _Step):
    """Spins in each tick, until stopped."""

    interval = 0.0001

    def tick(self) -> None:
        """Spin."""
        _spin(self._steps)


class _Deaf(_Step):
    """Runs until *release* is set, whatever its token says."""

    def __init__(self, lg: Logger, steps: int) -> None:
        """Initialize service."""
        super().__init__(lg, "deaf", steps)
        self.release = threading.Event()
        self.ran = False

    def run(self) -> None:
        """Spawn a child and wait for the release."""
        # Told to stop already, the spawn raises StoppedError and the run ends
        self.spawn(_Kid(self._lg, "kid", self._steps))
        self.ran = True
        self.release.wait()


def _stop_service(
    lg: Logger, service: Service, delay: float, timeout: float, ends: tuple[State, ...]
) -> str:
    """Spawn *service* and close its Services, then its runtime, *delay*
    seconds on, each given *timeout*; how it ended, or what went wrong.

    The stop must be back within _DUE seconds past *timeout*, and the service
    in one of *ends*.
    """
    rt = Runtime(lg)
    rt.start()
    services = Services(lg, rt, on=rt, stop_timeout=timeout)
    handle = services.spawn(service)
    time.sleep(delay)
    began = time.monotonic()
    try:
        services.close()
        rt.shutdown(timeout=timeout)
    except TaskStopError:
        return _GAVE_UP
    except Exception as e:
        return f"{_RAISED} {type(e).__name__}: {e}"
    state = handle.state
    if time.monotonic() - began > timeout + _DUE:
        return f"{_STUCK}: the stop came back late"
    if state not in _ENDS:
        return f"{_STUCK} in {state.name}"
    if state not in ends:
        return f"{_UNEXPECTED} {_ENDS[state]}"
    return _ENDS[state]


def _ended(task: Task) -> str:
    """How *task* ended, waited for up to _DUE seconds."""
    try:
        task.wait(_DUE)
    except StoppedError:
        return "stopped"
    except TimeoutError:
        return _STUCK
    return "returned"


class _Stress(Tool):
    """A command: one scenario, repeated. A subclass gives its name, its help
    and one round."""

    name = ""
    help_text = ""

    def __init__(self, parent: Any = None) -> None:
        """Initialize tool."""
        super().__init__(parent, ToolConfig(name=self.name, help_text=self.help_text))

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """The rounds to run and the seed of their timings."""
        parser.add_argument("-n", "--rounds", type=int, default=3000)
        parser.add_argument("-s", "--seed", type=int, default=1)

    def run(self, **kwargs: Any) -> int:
        """Run the rounds and print how they ended; 1 if one went wrong."""
        return self.stress(self.lg, self.args.rounds, self.args.seed)

    def stress(self, lg: Logger, rounds: int, seed: int) -> int:
        """Run *rounds* rounds and print how they ended; 1 if one went wrong."""
        python = f"{platform.python_implementation()} {platform.python_version()}"
        run = {"command": self.name, "python": python, "rounds": rounds, "seed": seed}
        lg.debug("stressing", extra=run)
        ends = self._rounds(lg, rounds, seed)
        wrong = sum(n for end, n in ends.items() if end.startswith(_WRONG))
        if wrong:
            lg.error("rounds went wrong", extra=run | {"wrong": wrong} | ends)
        else:
            lg.debug("every round ended", extra=run | ends)
        summary = ", ".join(f"{end} {n}" for end, n in sorted(ends.items()))
        verdict = f"FAILED ({wrong})" if wrong else "ok"
        print(f"{python}  {self.name:<10} {verdict:<12} {summary}")
        return 1 if wrong else 0

    def _rounds(self, lg: Logger, rounds: int, seed: int) -> Counter[str]:
        """Run the rounds, a line of progress every tenth; how many ended in each way."""
        rng = random.Random(seed)
        ends: Counter[str] = Counter()
        # The services and tasks log each failure and stop they are put
        # through: theirs is a logger that shows errors alone
        quiet = LoggerFactory.create_or_replace(
            "/stressed", LogConfig.from_params(level="error")
        )
        for n in range(rounds):
            faulthandler.dump_traceback_later(_HUNG, exit=True)
            end = self.round(quiet, rng, n)
            ends[end] += 1
            if end.startswith(_WRONG):
                lg.warning("round went wrong", extra={"round": n, "end": end})
            if (n + 1) % max(rounds // 10, 1) == 0:
                lg.debug("progress", extra={"command": self.name, "rounds": n + 1})
        faulthandler.cancel_dump_traceback_later()
        return ends

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """Run round *n*; how it ended."""
        raise NotImplementedError


class ServiceStop(_Stress):
    """Stop a service with a child, at any point of its life."""

    name = "service"
    help_text = "stop a service that has a child"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """A parent, failing every fourth time, stopped up to 1.5 ms on."""
        parent = _Parent(lg, _steps(rng), fails=n % 4 == 0)
        own_end = State.FAILED if n % 4 == 0 else State.DONE
        ends = (State.STOPPED, own_end)
        return _stop_service(lg, parent, rng.random() * 0.0015, _DUE, ends)


class ScheduledStop(_Stress):
    """Stop a scheduled service, in or between its ticks."""

    name = "scheduled"
    help_text = "stop a scheduled service"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """A ticker, stopped up to 1.5 ms on."""
        ticker = _Ticker(lg, "ticker", _steps(rng))
        ends = (State.STOPPED,)
        return _stop_service(lg, ticker, rng.random() * 0.0015, _DUE, ends)


class ThreadStop(_Stress):
    """Stop a thread task as it starts, runs or ends."""

    name = "thread"
    help_text = "stop a task on a thread"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """A spinning thread task that watches its token, stopped up to 0.5 ms on."""
        rt = Runtime(lg)
        rt.start()
        task = rt.spawn(_spin_until_stopped, _steps(rng))
        time.sleep(rng.random() * 0.0005)
        task.cancel()
        end = _ended(task)
        try:
            rt.shutdown(1.0)
        except TaskStopError:
            return _GAVE_UP
        return _UNEXPECTED + " lost" if task.lost else end


class DeafStop(_Stress):
    """Stop a service that ignores its stop: abandoned, the stop back in time."""

    name = "deaf"
    help_text = "stop a service that ignores its stop"

    def round(self, lg: Logger, rng: random.Random, n: int) -> str:
        """A deaf parent, stopped up to 1.5 ms on and given up to 2 ms."""
        deaf = _Deaf(lg, _steps(rng))
        delay, timeout = rng.random() * 0.0015, rng.random() * 0.002
        try:
            end = _stop_service(
                lg, deaf, delay, timeout, (State.ABANDONED, State.STOPPED)
            )
            # Stopped only if the stop came before its run began to wait
            if end == "stopped" and deaf.ran:
                return f"{_UNEXPECTED} stopped in its wait"
            return end
        finally:
            deaf.release.set()


_COMMANDS: tuple[type[_Stress], ...] = (
    ServiceStop,
    ScheduledStop,
    ThreadStop,
    DeafStop,
)


class All(_Stress):
    """Run every command with the same rounds and seed."""

    name = "all"
    help_text = "every command"

    def run(self, **kwargs: Any) -> int:
        """Run each command; 1 if a round of any went wrong."""
        results = [
            command(self).stress(self.lg, self.args.rounds, self.args.seed)
            for command in _COMMANDS
        ]
        return max(results)


def _app() -> Any:
    """The app, a tool for each command."""
    tools = AppBuilder("runtime_stress").with_description(
        "Repeat a runtime scenario at random timings; every round must end"
    )
    tools = tools.logging(level="debug").cli(log_level=True, quiet=True).tools
    for command in (*_COMMANDS, All):
        tools = tools.with_tool(command())
    return tools.done().build()


def _with_command(args: list[str]) -> list[str]:
    """*args*, with ``all`` put in where no command is named: before the
    first of a command's own options, which follow it."""
    names = {command.name for command in (*_COMMANDS, All)}
    if names & set(args) or {"-h", "--help"} & set(args):
        return args
    own = [i for i, arg in enumerate(args) if arg in _OWN_OPTIONS]
    at = own[0] if own else len(args)
    return [*args[:at], All.name, *args[at:]]


if __name__ == "__main__":
    sys.argv[1:] = _with_command(sys.argv[1:])
    # Threads take turns every 5 ms by default: longer than a round's task
    # spins, so the thread that stops it would get its turn after the end
    sys.setswitchinterval(0.00002)
    sys.exit(_app().main())
