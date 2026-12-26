# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A program's services stopped by a signal, each run as its own process: a
Ctrl-C to its process group or a SIGTERM to it ends them in dependency order,
in child processes and Scheduler workers too; a second Ctrl-C kills."""

from __future__ import annotations

import contextlib
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# Seconds a program may take to start, or to stop once told; reached only if
# it hangs
DUE = 60.0

# Seconds from a program's line to the signal it is sent: its main thread is then
# in a wait, not on the way there, where a signal can hang it (docs/api/interrupt.md)
SETTLE = 0.2

SERVICES = ("web", "api", "indexer", "db")


class Program:
    """A program in a session of its own, its output read line by line."""

    def __init__(self, module: str, *args: str) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", module, *args],
            cwd=REPO,
            env={**os.environ, "PYTHONPATH": str(REPO)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        """Pass the output on, line by line; None at its end."""
        assert self.process.stdout is not None
        with self.process.stdout:
            for line in self.process.stdout:
                self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def wait_for(self, matches: Callable[[str], bool]) -> str:
        """The first line that *matches*; fails at the output's end or DUE."""
        deadline = time.monotonic() + DUE
        while (left := deadline - time.monotonic()) > 0:
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                break
            if line is None:
                pytest.fail(f"the program ended, exit {self.process.wait()}")
            if matches(line):
                return line
        pytest.fail(f"no such line within {DUE} s")

    def exit_code(self) -> int:
        """The exit code; fails if the program has not ended within DUE."""
        try:
            return self.process.wait(timeout=DUE)
        except subprocess.TimeoutExpired:
            pytest.fail(f"the program did not exit within {DUE} s")

    def end(self) -> None:
        """Kill what is left of it, and wait for its output's end."""
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
        self._reader.join(DUE)


def interrupt(program: Program) -> None:
    """Ctrl-C, as a terminal sends it: to the whole process group."""
    time.sleep(SETTLE)
    os.killpg(program.process.pid, signal.SIGINT)


def terminate(program: Program) -> None:
    """SIGTERM to the main process, as a container's stop or kill <pid>."""
    time.sleep(SETTLE)
    program.process.send_signal(signal.SIGTERM)


def stop_ordered(
    module: str, markers: Path, stop: Callable[[Program], None]
) -> tuple[int, dict[str, str]]:
    """Run *module* on *markers*, *stop* it once up: its exit code, and what
    each service marked as it finalized."""
    program = Program(module, str(markers), "-l", "warning")
    try:
        program.wait_for(lambda line: line == "up")
        stop(program)
        code = program.exit_code()
    finally:
        program.end()
    marked = {s: (markers / s).read_text() for s in SERVICES if (markers / s).exists()}
    return code, marked


@pytest.mark.parametrize(
    ("stop", "code"), [(interrupt, 130), (terminate, 143)], ids=["ctrl-c", "sigterm"]
)
def test_a_signal_stops_the_services_in_dependency_order(
    tmp_path: Path, stop: Callable[[Program], None], code: int
) -> None:
    """Under the App framework: each service runs until its dependents have
    finalized, those in child processes and a Scheduler worker included."""
    exit_code, marked = stop_ordered("tests.e2e.service.ordered", tmp_path, stop)
    assert marked == dict.fromkeys(SERVICES, "in order")
    assert exit_code == code


def gone(pid: int) -> bool:
    """Whether *pid* has ended and been reaped, within DUE."""
    deadline = time.monotonic() + DUE
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


def test_a_second_ctrl_c_kills_a_service_deaf_to_its_stop() -> None:
    """The first Ctrl-C starts a stop the service ignores; the second kills
    it, and the program leaves its with block."""
    program = Program("tests.e2e.service.deaf")
    pid = 0
    try:
        pid = int(program.wait_for(lambda line: line.startswith("pid ")).split()[1])
        program.wait_for(lambda line: line == "up")
        interrupt(program)
        program.wait_for(lambda line: "interrupt again to kill" in line)
        interrupt(program)
        program.wait_for(lambda line: line == "stopped")
        assert program.exit_code() == 0
        assert gone(pid)
    finally:
        if pid:  # a group of its own: the program's end does not reach it
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        program.end()


@pytest.mark.parametrize(
    ("stop", "code"), [(interrupt, 130), (terminate, 143)], ids=["ctrl-c", "sigterm"]
)
def test_a_signal_stops_the_services_an_app_declares(
    tmp_path: Path, stop: Callable[[Program], None], code: int
) -> None:
    """In dependency order, on the runtime of AppBuilder.runtime(), having
    told that a second one kills; the shutdown hooks run after."""
    program = Program("tests.e2e.service.declared", str(tmp_path))
    try:
        program.wait_for(lambda line: line == "up")
        stop(program)
        program.wait_for(lambda line: "interrupt again to kill" in line)
        program.wait_for(lambda line: line == "hook")
        assert program.exit_code() == code
    finally:
        program.end()
    marked = {path.name: path.read_text() for path in tmp_path.iterdir()}
    assert marked == dict.fromkeys(SERVICES, "in order")


def test_a_first_signal_after_the_tool_returned_kills_no_service(
    tmp_path: Path,
) -> None:
    """The services are stopping already: they finish in order, and the exit
    code is the signal's."""
    program = Program("tests.e2e.service.declared", str(tmp_path), "returns")
    try:
        program.wait_for(lambda line: line == "hook")
        assert program.exit_code() == 143
    finally:
        program.end()
    marked = {path.name: path.read_text() for path in tmp_path.iterdir()}
    assert marked == dict.fromkeys(SERVICES, "in order")


@pytest.mark.parametrize(
    ("stop", "code"), [(interrupt, 130), (terminate, 143)], ids=["ctrl-c", "sigterm"]
)
def test_a_second_signal_kills_a_declared_service_deaf_to_its_stop(
    tmp_path: Path, stop: Callable[[Program], None], code: int
) -> None:
    """With no code for it in the program; the shutdown hooks still run."""
    program = Program("tests.e2e.service.declared", str(tmp_path), "deaf")
    pid = 0
    try:
        pid = int(program.wait_for(lambda line: line.startswith("pid ")).split()[1])
        program.wait_for(lambda line: line == "up")
        stop(program)
        program.wait_for(lambda line: line == "told")
        stop(program)
        program.wait_for(lambda line: line == "hook")
        assert program.exit_code() == code
        assert gone(pid)
    finally:
        if pid:  # a group of its own: the program's end does not reach it
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        program.end()
