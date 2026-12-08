#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Stress appinfra.runtime on this Python version: each command repeats one
scenario at random timings and checks that it always ends, stopped where it
watches its stop, and the stop back in time. A command exits 1 if a round went
wrong; a round that hangs ends the script with every thread's stack. ``all``
runs every command, and is the command when none is named. Its progress is
logged at debug, the default level; at info, a result line for each command is
all it prints, with a warning for each round that went wrong.

    runtime_stress.py
    runtime_stress.py -n 10000
    runtime_stress.py -l info thread -n 10000 -s 7

See runtime_stress_all.sh for every supported Python version.
"""

from __future__ import annotations

import argparse
import faulthandler
import platform
import random
import sys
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
    this_task,
)

# Seconds a stop has to come back, whatever it stops
_DUE = 5.0

# Seconds one round may take before the script is taken for hung
_HUNG = 60.0

# How a round that went wrong is reported
_STUCK = "stuck"
_RAISED = "stop raised"
_UNEXPECTED = "unexpected:"

# A command's own options, which follow its name
_OWN_OPTIONS = ("-n", "--rounds", "-s", "--seed")
_WRONG = (_STUCK, _RAISED, _UNEXPECTED)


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
        # The tasks log each failure and stop they are put through: theirs is
        # a logger that shows errors alone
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
        rt.shutdown(1.0)
        return _UNEXPECTED + " lost" if task.lost else end


_COMMANDS: tuple[type[_Stress], ...] = (ThreadStop,)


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
