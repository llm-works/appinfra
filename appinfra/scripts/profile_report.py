#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Run a pytest command and report where its wall-clock time went (make test.profile).

    profile_report.py --dir DIR [--top N] -- COMMAND...

COMMAND must load check_pytest/pytest_profile.py; it runs with APPINFRA_PYTEST_PROFILE_FILE set
to DIR/events.jsonl, its output goes to DIR/pytest.log. The report gives how long the run's
phases took up to the process exit, how many workers were busy over time, the tests still
running once at most half the workers were busy, the longest tests and the modules taking
the most time. Exits with COMMAND's status.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Span:
    """One test, from the start of its setup to the end of its teardown."""

    nodeid: str
    worker: str
    start: float
    stop: float
    outcome: str

    @property
    def duration(self) -> float:
        """Return the seconds from setup to teardown."""
        return self.stop - self.start

    @property
    def module(self) -> str:
        """Return the test's file."""
        return self.nodeid.split("::", 1)[0]


@dataclass(frozen=True)
class Run:
    """A profiled run: wall-clock times of its launch, milestones, collections and tests."""

    launch: float
    ended: float
    marks: dict[str, float]
    collected: dict[str, float]
    tests: list[Span]
    # The xdist workers asked for, 0 if not recorded: a crashed worker's replacement is not
    # one more
    asked: int

    @property
    def workers(self) -> int:
        """Return how many processes ran tests at once."""
        if self.asked:
            return self.asked
        return max(len(self.collected), len({span.worker for span in self.tests}), 1)


def load(lines: Iterable[str], launch: float, ended: float) -> Run:
    """Read the events pytest_profile.py wrote."""
    marks: dict[str, float] = {}
    collected: dict[str, float] = {}
    tests: list[Span] = []
    asked = 0
    for line in lines:
        if not line.strip():
            continue
        record = json.loads(line)
        event = record["event"]
        if event == "test":
            tests.append(
                Span(
                    record["nodeid"],
                    record["worker"],
                    record["start"],
                    record["stop"],
                    record["outcome"],
                )
            )
        elif event == "collected":
            collected[record["worker"]] = record["t"]
        else:
            marks[event] = record["t"]
            asked = record.get("workers", asked)
    return Run(launch, ended, marks, collected, tests, asked)


_PHASES = [
    ("configured", "start-up: interpreter, plugins, conftest.py"),
    ("collected", "workers start and collect"),
    ("tests_end", "tests"),
    ("loop_end", "workers finish their sessions"),
    ("runtestloop_end", "after the test loop: coverage combine and report"),
    ("session_end", "session end: workers exit"),
    ("ended", "summary, unconfigure, process exit"),
]


def phases(run: Run) -> list[tuple[str, float, float]]:
    """Return (label, start, end) for each phase, in seconds from launch.

    A phase whose milestone was not recorded is left out; the next one covers its time.
    """
    points = dict(run.marks)
    if run.collected:
        # Once the workers asked for have collected: a crashed worker's replacement collects
        # later, while tests run
        points["collected"] = sorted(run.collected.values())[: run.workers][-1]
    if run.tests:
        points["tests_end"] = max(span.stop for span in run.tests)
    points["ended"] = run.ended
    result = []
    previous = run.launch
    for key, label in _PHASES:
        if key not in points:
            continue
        end = max(points[key], previous)
        result.append((label, previous - run.launch, end - run.launch))
        previous = end
    return result


def busy(tests: list[Span], start: float, end: float, width: float) -> list[float]:
    """Return the mean number of tests running in each interval of width seconds."""
    count = max(math.ceil((end - start) / width), 1)
    buckets = [0.0] * count
    for span in tests:
        first = max(int((span.start - start) / width), 0)
        last = min(int((span.stop - start) / width), count - 1)
        for i in range(first, last + 1):
            low = start + i * width
            overlap = min(span.stop, low + width) - max(span.start, low)
            buckets[i] += max(overlap, 0.0)
    return [total / width for total in buckets]


def idle_from(tests: list[Span], workers: int) -> float:
    """Return the time from which at most half the workers are busy until the last test ends."""
    edges = sorted([(s.start, 1) for s in tests] + [(s.stop, -1) for s in tests])
    running = 0
    since = min(s.start for s in tests)
    for t, step in edges:
        was_busy = running * 2 > workers
        running += step
        if was_busy and running * 2 <= workers:
            since = t  # the last such drop is the one that lasts to the end
    return since


def holdups(tests: list[Span], workers: int) -> tuple[float, list[Span]]:
    """Return when the idle stretch at the end began and the tests running in it, last-ending first."""
    since = idle_from(tests, workers)
    late = [span for span in tests if span.stop > since]
    return since, sorted(late, key=lambda span: span.stop, reverse=True)


def by_module(tests: list[Span]) -> list[tuple[str, int, float, float]]:
    """Return (module, tests, total seconds, longest test) per module, most total time first."""
    groups: dict[str, list[float]] = defaultdict(list)
    for span in tests:
        groups[span.module].append(span.duration)
    rows = [(module, len(d), sum(d), max(d)) for module, d in groups.items()]
    return sorted(rows, key=lambda row: row[2], reverse=True)


# ANSI styles, as runtime_bench.py's: a section's mark and title in bold bright cyan, its
# detail, units and secondary text muted; bars cyan, a failed test's mark red
_TITLE, _BOLD, _MUTED, _BAR, _FAILED = "1;96", "1", "2", "36", "31"


_ANSI = re.compile(r"\033\[[0-9;]*m")
# Columns a fitted line leaves free at the right edge
_MARGIN = 2


class Paint:
    """Styles text and fits it to a terminal's width, or leaves it as it is."""

    def __init__(self, on: bool, width: int | None) -> None:
        self._on = on
        self._width = width

    @property
    def width(self) -> int | None:
        """Return the terminal's width, None when lines are not fitted."""
        return self._width

    def __call__(self, text: str, style: str) -> str:
        """Return text in the ANSI style, if styling is on."""
        return f"\033[{style}m{text}\033[0m" if self._on and text else text

    def fit(self, text: str, used: str) -> str:
        """Return text cut from the start ("…" and its end) to fit the line after used.

        The line ends _MARGIN columns short of the width.
        """
        if self._width is None:
            return text
        room = max(self._width - _MARGIN - len(_ANSI.sub("", used)), 10)
        return text if len(text) <= room else "…" + text[len(text) - room + 1 :]


def use_color(no_color: bool) -> bool:
    """Color on a terminal unless --no-color or NO_COLOR (https://no-color.org/)."""
    return not no_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()


def terminal_width() -> int | None:
    """Return the terminal's width, or None when the output goes elsewhere (lines whole)."""
    return shutil.get_terminal_size().columns if sys.stdout.isatty() else None


def title_rule(paint: Paint, title: str) -> str:
    """Return a run's title as a rule across the line: 80 columns without a terminal."""
    width = (paint.width or 80) - _MARGIN
    rule = f"━━ {title} "
    return paint(rule + "━" * max(width - len(rule), 2), _TITLE)


def _heading(paint: Paint, title: str, detail: str) -> str:
    """Return a section's heading: its mark and title, then its detail."""
    return f"{paint(f'● {title}', _TITLE)}  {paint(detail, _MUTED)}"


def _secs(paint: Paint, value: float, width: int, digits: int = 2) -> str:
    """Return seconds right-aligned in width columns, the unit muted."""
    return f"{value:{width - 1}.{digits}f}{paint('s', _MUTED)}"


def _bar(paint: Paint, value: float, scale: float, width: int) -> str:
    """Return a bar padded to width, value/scale of it full."""
    eighths = round(min(value / scale, 1.0) * width * 8) if scale > 0 else 0
    bar = "█" * (eighths // 8) + ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[eighths % 8]
    return paint(bar, _BAR) + " " * (width - len(bar))


def render_phases(run: Run, paint: Paint) -> list[str]:
    """Return the phase table."""
    total = run.ended - run.launch
    lines = [_heading(paint, "Phases", f"wall clock, {total:.2f}s from launch to exit")]
    rows = phases(run)
    for i, (label, start, end) in enumerate(rows, 1):
        share = (end - start) / total * 100 if total > 0 else 0.0
        lines.append(
            f"{_lead(i, len(rows))}{_secs(paint, end - start, 7)}  "
            f"{share:3.0f}{paint('%', _MUTED)}  "
            f"{_bar(paint, end - start, total, 20)}  {label}"
        )
    return lines


def _lead(number: int, count: int) -> str:
    """Return a list row's start: its number, aligned for count rows."""
    return f"  {number:>{len(str(count))}}. "


def render_busy(run: Run, paint: Paint) -> list[str]:
    """Return the busy-workers timeline: the share of the workers running a test."""
    if not run.tests:
        return []
    start = min(span.start for span in run.tests)
    end = max(span.stop for span in run.tests)
    width = max(1.0, math.ceil((end - start) / 40))
    workers = run.workers
    detail = (
        f"each row {width:g}s, from the first test: share of the time the {workers} "
        f"worker{'s' if workers > 1 else ''} spent running tests"
    )
    lines = [_heading(paint, "Workers busy", detail)]
    for i, mean in enumerate(busy(run.tests, start, end, width)):
        lines.append(
            f"  {_secs(paint, i * width, 6, 0)}  {mean / workers * 100:4.0f}"
            f"{paint('%', _MUTED)}  {_bar(paint, mean, workers, 32)}"
        )
    return lines


def render_summary(run: Run, paint: Paint) -> list[str]:
    """Return the totals: tests, their summed time and how evenly the workers shared it."""
    if not run.tests:
        return ["No test ran."]
    total = sum(span.duration for span in run.tests)
    took = max(s.stop for s in run.tests) - min(s.start for s in run.tests)
    failed = sum(1 for s in run.tests if s.outcome == "failed")
    perfect = total / run.workers
    rows = [
        (
            "tests",
            str(len(run.tests)),
            paint(f"{failed} failed", _FAILED) if failed else "",
        ),
        ("workers", str(run.workers), ""),
        ("test time", f"{total:.1f}s", paint("summed over the tests", _MUTED)),
        ("spread", f"{perfect:.1f}s", paint("test time over the workers", _MUTED)),
        (
            "took",
            f"{took:.1f}s",
            paint("first test's start to last test's end", _MUTED),
        ),
    ]
    if took > 0:
        rows.append(
            ("busy", f"{perfect / took:.0%}", paint("spread over took", _MUTED))
        )
    lines = [_heading(paint, "Summary", "")]
    return lines + [f"  {label:<11}{value:<8}{note}" for label, value, note in rows]


def render_holdups(run: Run, paint: Paint, top: int) -> list[str]:
    """Return the tests that ran while most workers sat idle at the end."""
    if not run.tests:
        return []
    since, late = holdups(run.tests, run.workers)
    end = max(span.stop for span in run.tests)
    detail = f"at most half the workers busy for the last {end - since:.2f}s"
    lines = [_heading(paint, "Holding up the finish", detail)]
    return lines + _span_lines(paint, late[:top])


def render_longest(run: Run, paint: Paint, top: int) -> list[str]:
    """Return the longest tests, worst first."""
    longest = sorted(run.tests, key=lambda span: span.duration, reverse=True)[:top]
    lines = [_heading(paint, "Longest tests", f"top {len(longest)}")]
    return lines + _span_lines(paint, longest)


def render_modules(run: Run, paint: Paint, top: int) -> list[str]:
    """Return the modules taking the most test time."""
    rows = by_module(run.tests)[:top]
    lines = [_heading(paint, "Modules by total test time", f"top {len(rows)}")]
    for i, (module, count, total, longest) in enumerate(rows, 1):
        head = (
            f"{_lead(i, len(rows))}{_secs(paint, total, 8)}  {count:5d}"
            f"{paint(' tests', _MUTED)}  {paint('longest', _MUTED)} "
            f"{_secs(paint, longest, 6)}  "
        )
        lines.append(head + paint.fit(module, head))
    return lines


def _span_lines(paint: Paint, spans: list[Span]) -> list[str]:
    """Return the numbered lines of the tests."""
    return [_span_line(paint, s, _lead(i, len(spans))) for i, s in enumerate(spans, 1)]


def _span_line(paint: Paint, span: Span, lead: str) -> str:
    """Return one test's line after lead: how long it ran, its worker and node id."""
    mark = "  " + paint("✗", _FAILED) if span.outcome == "failed" else ""
    worker = paint(f"{span.worker:>5s}", _MUTED)
    head = f"{lead}{_secs(paint, span.duration, 7)}  {worker}  "
    path, sep, name = paint.fit(span.nodeid, head + mark).rpartition("::")
    nodeid = paint(path + sep, _MUTED) + name
    return f"{head}{nodeid}{mark}"


def render(run: Run, paint: Paint, top: int) -> str:
    """Return the whole report."""
    sections = [
        render_summary(run, paint),
        render_phases(run, paint),
        render_busy(run, paint),
        render_holdups(run, paint, top),
        render_longest(run, paint, top),
        render_modules(run, paint, top),
    ]
    # rstrip: a bar ending a line is padded like one followed by text
    text = "\n\n".join("\n".join(line.rstrip() for line in s) for s in sections if s)
    return text + "\n"


def run_profiled(command: list[str], directory: Path) -> tuple[int, Run]:
    """Run the command with the profile plugin recording; return its status and the run."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".gitignore").write_text("*\n")
    events = directory / "events.jsonl"
    events.unlink(missing_ok=True)
    env = {**os.environ, "APPINFRA_PYTEST_PROFILE_FILE": str(events)}
    with open(directory / "pytest.log", "w") as log:
        launch = time.time()
        status = subprocess.call(command, env=env, stdout=log, stderr=subprocess.STDOUT)
        ended = time.time()
    lines = events.read_text().splitlines() if events.exists() else []
    return status, load(lines, launch, ended)


def _last_line(path: Path) -> str:
    """Return the file's last non-empty line: pytest's result line."""
    lines = [
        line for line in path.read_text(errors="replace").splitlines() if line.strip()
    ]
    return lines[-1] if lines else ""


def main(argv: list[str] | None = None) -> int:
    """Run the command, print its result line and the report; return its status."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument(
        "--dir", type=Path, required=True, help="where the log and events go"
    )
    parser.add_argument("--top", type=int, default=15, help="rows in each ranking")
    parser.add_argument("--no-color", action="store_true", help="plain text, no colors")
    parser.add_argument("--title", help="the run's name, printed before it starts")
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="-- then the pytest command"
    )
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command given")
    paint = Paint(use_color(args.no_color), terminal_width())
    if args.title:
        print(title_rule(paint, args.title), flush=True)
    status, run = run_profiled(command, args.dir)
    print(_last_line(args.dir / "pytest.log"))
    print(paint(f"pytest output: {args.dir / 'pytest.log'}", _MUTED) + "\n")
    print(render(run, paint, args.top), end="")
    return status


if __name__ == "__main__":
    sys.exit(main())
