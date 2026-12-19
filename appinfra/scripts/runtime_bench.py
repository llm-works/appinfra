#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Print what idle tasks cost on this machine and Python version, side by side: a task
of each kind on appinfra.runtime (on the event loop, on a thread of its own, in a
process of its own), and services of appinfra.service: async on the loop, sync on a
thread of their own, and async on Scheduler workers. For each, the net memory cost
(and for loop tasks, threads and async services on the loop, the part without
appinfra and appinfra's), the rate they start and stop, alone and by one stop of a
runtime, or a Services, of their own, and the request/reply rate between two of them
over Chans. Last, what a value costs to send to a Chan homed in another process,
next to a multiprocessing.Queue. See appinfra.runtime.bench and
appinfra.service.bench.
"""

from __future__ import annotations

import argparse
import os
import platform
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
# Walk upward from the script to find the directory containing appinfra/.
_script_dir = Path(__file__).resolve().parent
for _ancestor in (_script_dir, *_script_dir.parents):
    if (_ancestor / "appinfra").is_dir():
        sys.path.insert(0, str(_ancestor))
        break

from appinfra import size_str  # noqa: E402
from appinfra.app import App, AppBuilder  # noqa: E402
from appinfra.log import Logger  # noqa: E402
from appinfra.runtime import (  # noqa: E402
    Chan,
    Config,
    Runtime,
    SchedulerPolicy,
    Target,
    TaskDone,
    this_task,
)
from appinfra.runtime.bench import (  # noqa: E402
    Latencies,
    link_rates,
    loop_cost,
    loop_latencies,
    loop_rates,
    loop_round_trip_rate,
    loop_runtime_rates,
    process_cost,
    process_latencies,
    process_rates,
    process_round_trip_rate,
    process_runtime_rates,
    thread_cost,
    thread_latencies,
    thread_rates,
    thread_round_trip_rate,
    thread_runtime_rates,
)
from appinfra.runtime.scheduler import Scheduler  # noqa: E402
from appinfra.service.bench import (  # noqa: E402
    Idle,
    IdleSync,
    ServiceMaker,
    Stamp,
    StampSync,
    service_cost,
    service_latencies,
    service_rates,
    service_round_trip_rate,
    service_stop_all_rate,
)
from appinfra.time import delta_str  # noqa: E402


@dataclass(frozen=True)
class _Column:
    """The numbers of one column: bytes per item, rates per second, and the
    start latencies. A number a column has no measurement for is None,
    printed as a dash: a process has no part without appinfra to tell apart,
    and the bench measures neither the memory of sync and SCHED services nor
    request/reply between sync ones."""

    count: int
    net: float | None = None
    base: float | None = None
    appinfra: float | None = None
    start: float | None = None
    latency: Latencies | None = None
    stop: float | None = None
    stop_all: float | None = None
    trips: float | None = None


# Spawns each column's start latencies are taken over, whatever its item
# count: one at a time, and enough to resolve a 99th percentile
_SAMPLES = 1_000

# Leads each topic's heading, to find it among the rows
_TOPIC = "●"
# ANSI styles: a topic's heading, mark and title, in bold bright cyan, the
# column heads bold, the legend under the numbers muted
_TITLE, _BOLD, _MUTED = "1;96", "1", "2"


class _Paint:
    """Styles text for a terminal, or leaves it plain."""

    def __init__(self, on: bool) -> None:
        self._on = on

    def __call__(self, text: str, style: str) -> str:
        """*text* in the ANSI *style*, if styling is on."""
        return f"\033[{style}m{text}\033[0m" if self._on else text


def _use_color(no_color: bool) -> bool:
    """Color on a terminal unless --no-color or NO_COLOR (https://no-color.org/)."""
    return not no_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()


# What each row measures, printed under the table
_NOTES = [
    ("net cost", "per idle item; a process: its child's private memory (Linux)"),
    ("base", "a plain asyncio task or thread, parked alike; no thread stack"),
    ("start", "spawn() of all at once, until each runs (a service: is ready)"),
    ("start latency", f"{_SAMPLES:,} spawn()s, one at a time, to the call or run()"),
    ("stop, each", "cancel() of each, then wait()"),
    ("stop, all", "one stop() of the runtime; for services, of the Services"),
    ("request/reply", "round trips over Chans between two of them"),
    ("SCHED service", "async, on warm Scheduler workers; one per async slot at most"),
    ("—", "not measured: a process's parts, sync/SCHED memory, sync trips"),
]
# The same for the link's rows
_LINK_NOTES = [
    ("sender", "what one value costs the thread that sends it"),
    ("delivered", "values the other process had taken, per second"),
    ("Chan.send()", "a round trip per value: its sender column is one"),
    ("least", "a pickled ping-pong over a socket pair, no event loop at either end"),
]
# The columns of each table, in the order printed, as (kind, head): tasks,
# then services, each slowest first
_TABLES = [
    [("process", "process task"), ("thread", "thread task"), ("loop", "loop task")],
    [
        ("sched", "SCHED service"),
        ("sync", "sync service"),
        ("async", "async service"),
    ],
]


# The item counts the command line sets: flag, name, default and help
_COUNTS = [
    ("-n", "--count", 20_000, "loop tasks to run, and round trips for every column"),
    (
        "-s",
        "--services",
        5_000,
        "async services to run; on Scheduler workers, at most one per async slot",
    ),
    ("-t", "--threads", 1_000, "thread tasks, and sync services, to run"),
    ("-p", "--processes", 20, "process tasks to run"),
]


def _positive(value: str) -> int:
    """An argparse type: an integer of at least 1."""
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {count}")
    return count


class Bench(App):
    """The benchmark, as the app's one command: it has no tools, so it takes
    no subcommand."""

    def add_args(self) -> None:
        """The standard arguments, and how many items to measure."""
        super().add_args()
        for short, name, default, text in _COUNTS:
            self.parser.add_argument(
                short, name, type=_positive, default=default, help=text
            )
        self.parser.add_argument(
            "-c",
            "--cores",
            type=_positive,
            default=1,
            help="measurements to run at once, each in a process of its own: "
            "faster, but ones sharing the machine read lower rates",
        )
        self.parser.add_argument(
            "--no-color", action="store_true", help="plain text, no colors"
        )

    def run_no_tool(self) -> int:
        """Run the measurements, each a process task of its own and at most
        --cores at once, and print their numbers."""
        a = self.args
        sizes = {"process": (a.processes, a.count), "thread": (a.threads, a.count)}
        sizes |= {"loop": (a.count, a.count), "async": (a.services, a.count)}
        sizes |= {
            "sync": (a.threads, a.count),
            "sched": (_sched_size(a.services), a.count),
            "link": (a.count, a.count),
        }
        jobs = [(name, *sizes[name.split()[0]]) for name in _JOBS]
        self.lg.info(
            "measuring",
            extra={
                "jobs": len(jobs),
                "cores": a.cores,
                "processes": a.processes,
                "threads": a.threads,
                "services": a.services,
                "count": a.count,
            },
        )
        results = _run_jobs(self.lg, jobs, a.cores)
        if results is None:
            return 1
        self.lg.info("jobs finished")
        columns = {kind: _column(kind, sizes, results) for kind in _KINDS}
        paint = _Paint(_use_color(a.no_color))
        _report(a.count, columns, paint)
        _report_link(a.count, results["link rates"], paint)
        return 0


# A measurement's fields of its column, by name
JobResult = dict[str, float | Latencies | None]
# A measurement: from a logger, the number of items and the number of round trips
Job = Callable[[Logger, int, int], JobResult]


def _on_runtime(lg: Logger, measure: Callable[[Runtime, int], Any], n: int) -> Any:
    """*measure*(runtime, *n*), on a runtime of its own."""
    # LOCAL whatever the default: the tasks measured run in this process
    with Runtime(lg, Config(default_target=Target.LOCAL)) as rt:
        return measure(rt, n)


def _pair(first: str, second: str, values: tuple[float, float]) -> JobResult:
    """Two rates, as the fields *first* and *second*."""
    return {first: values[0], second: values[1]}


def _task_memory(
    lg: Logger, cost_of: Callable[[Runtime, int], Any], n: int
) -> JobResult:
    """Memory per loop or thread task: net, and its part without appinfra and
    appinfra's."""
    cost = _on_runtime(lg, cost_of, n)
    return {"net": cost.net, "base": cost.base, "appinfra": cost.runtime}


def _service_memory(lg: Logger, n: int, trips: int) -> JobResult:
    """Memory per idle async service: net, and its part without appinfra and
    appinfra's."""
    cost = _on_runtime(lg, lambda rt, n: service_cost(rt, lg, n), n)
    return {"net": cost.net, "base": cost.base, "appinfra": cost.runtime}


# The Scheduler workers' policy, and what caps the SCHED column's count
_SCHED_POLICY = SchedulerPolicy()


def _on_sched(lg: Logger, measure: Callable[[Runtime, int], Any], n: int) -> Any:
    """*measure*(runtime, *n*), on a runtime of its own with Scheduler workers,
    each one up before: their start is paid once, not by what is measured."""
    config = Config(default_target=Target.LOCAL)
    with Runtime(lg, config, spawner=lambda rt: Scheduler(rt, _SCHED_POLICY)) as rt:
        # A worker of its own for each while fewer than max_workers run
        service_rates(rt, lg, _SCHED_POLICY.max_workers, Idle, target=Target.SCHED)
        return measure(rt, n)


def _sched_size(services: int) -> int:
    """Services on Scheduler workers: *services*, at most one per async slot,
    which an idle one holds for good."""
    return min(services, _SCHED_POLICY.max_workers * _SCHED_POLICY.async_slots)


# Runs a measurement on a runtime of its own: _on_runtime or _on_sched
Runner = Callable[[Logger, Callable[[Runtime, int], Any], int], Any]


def _service_rates(
    lg: Logger, n: int, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Services *make* makes, on *target*, spawned until ready, and stopped by
    a cancel() of each."""

    def measure(rt: Runtime, n: int) -> tuple[float, float]:
        return service_rates(rt, lg, n, make, target=target)

    return _pair("start", "stop", on(lg, measure, n))


def _service_stop_all(
    lg: Logger, n: int, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Services *make* makes, on *target*, stopped by one cancel() of their
    Services."""

    def measure(rt: Runtime, n: int) -> float:
        return service_stop_all_rate(rt, lg, n, make, target=target)

    return {"stop_all": on(lg, measure, n)}


def _service_latency(
    lg: Logger, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Start latencies of services *make* makes, on *target*, over _SAMPLES
    spawns."""

    def measure(rt: Runtime, n: int) -> Latencies:
        return service_latencies(rt, lg, n, make, target=target)

    return {"latency": on(lg, measure, _SAMPLES)}


def _service_trips(lg: Logger, trips: int, on: Runner, target: Target) -> JobResult:
    """Round trips between two async services on *target*."""

    def measure(rt: Runtime, trips: int) -> float:
        return service_round_trip_rate(rt, lg, trips, target=target)

    return {"trips": on(lg, measure, trips)}


def _latencies(lg: Logger, measure: Callable[[Runtime, int], Latencies]) -> JobResult:
    """The start latencies *measure* takes over _SAMPLES spawns."""
    return {"latency": _on_runtime(lg, measure, _SAMPLES)}


def _process_memory(lg: Logger, n: int, trips: int) -> JobResult:
    """Memory per process task: what each more one costs, its child's private
    memory where the OS tells it apart (Linux), else its resident set."""
    cost = _on_runtime(lg, process_cost, n)
    return {"net": cost.resident if cost.private is None else cost.private}


def _link(lg: Logger, n: int, trips: int) -> JobResult:
    """What *n* values cost to send to a child: each way's seconds per value at
    the sender and values per second delivered, and the least a round trip takes."""
    rates = _on_runtime(lg, link_rates, n)
    fields: JobResult = {
        "least round trip": rates.least_round_trip,
        "size": rates.size,
    }
    for way in _LINK_WAYS:
        stream = getattr(rates, way)
        fields |= {f"{way} sender": stream.sender, f"{way} delivered": stream.delivered}
    return fields


# The ways a value is sent to another process, as (LinkRates field, row label)
_LINK_WAYS = {
    "queue": "multiprocessing.Queue",
    "post": "Chan.post()",
    "send": "Chan.send()",
}

# The measurements by name, the longest first, so the short ones fill in
# around them instead of the long ones starting last
_JOBS: dict[str, Job] = {
    # A runtime of their own: its stop is what stop, all measures
    "process runtime": lambda lg, n, _: {"stop_all": process_runtime_rates(lg, n)[1]},
    "process rates": lambda lg, n, _: _pair(
        "start", "stop", _on_runtime(lg, process_rates, n)
    ),
    "link rates": _link,
    "async latency": lambda lg, n, _: _service_latency(
        lg, Stamp, _on_runtime, Target.LOCAL
    ),
    "sched latency": lambda lg, n, _: _service_latency(
        lg, Stamp, _on_sched, Target.SCHED
    ),
    "sync latency": lambda lg, n, _: _service_latency(
        lg, StampSync, _on_runtime, Target.LOCAL
    ),
    "sched rates": lambda lg, n, _: _service_rates(
        lg, n, Idle, _on_sched, Target.SCHED
    ),
    "sched stop": lambda lg, n, _: _service_stop_all(
        lg, n, Idle, _on_sched, Target.SCHED
    ),
    "sched trips": lambda lg, _, t: _service_trips(lg, t, _on_sched, Target.SCHED),
    "loop runtime": lambda lg, n, _: {"stop_all": loop_runtime_rates(lg, n)[1]},
    "process memory": _process_memory,
    "thread runtime": lambda lg, n, _: {"stop_all": thread_runtime_rates(lg, n)[1]},
    "thread rates": lambda lg, n, _: _pair(
        "start", "stop", _on_runtime(lg, thread_rates, n)
    ),
    "loop rates": lambda lg, n, _: _pair(
        "start", "stop", _on_runtime(lg, loop_rates, n)
    ),
    "async memory": _service_memory,
    "async stop": lambda lg, n, _: _service_stop_all(
        lg, n, Idle, _on_runtime, Target.LOCAL
    ),
    "async rates": lambda lg, n, _: _service_rates(
        lg, n, Idle, _on_runtime, Target.LOCAL
    ),
    "sync stop": lambda lg, n, _: _service_stop_all(
        lg, n, IdleSync, _on_runtime, Target.LOCAL
    ),
    "sync rates": lambda lg, n, _: _service_rates(
        lg, n, IdleSync, _on_runtime, Target.LOCAL
    ),
    "process latency": lambda lg, n, _: _latencies(lg, process_latencies),
    "loop latency": lambda lg, n, _: _latencies(lg, loop_latencies),
    "thread latency": lambda lg, n, _: _latencies(lg, thread_latencies),
    "loop memory": lambda lg, n, _: _task_memory(lg, loop_cost, n),
    "thread memory": lambda lg, n, _: _task_memory(lg, thread_cost, n),
    "process trips": lambda lg, _, t: {
        "trips": _on_runtime(lg, process_round_trip_rate, t)
    },
    "thread trips": lambda lg, _, t: {
        "trips": _on_runtime(lg, thread_round_trip_rate, t)
    },
    "loop trips": lambda lg, _, t: {"trips": _on_runtime(lg, loop_round_trip_rate, t)},
    "async trips": lambda lg, _, t: _service_trips(lg, t, _on_runtime, Target.LOCAL),
}
# The kinds, by column, in the order printed
_KINDS = [kind for table in _TABLES for kind, _ in table]


def _job(name: str, count: int, trips: int) -> JobResult:
    """In a process task's child: run the measurement *name*, logging through
    the task's logger, whose records the bench's handlers emit."""
    lg = this_task().lg
    if name.startswith(("process", "link")):
        # The fork server starts with this process's first process task: a
        # cost paid once, not by every task, so not in what is measured
        with Runtime(lg) as rt:
            rt.spawn(int, target=Target.ISOLATED).wait(timeout=120.0)
    lg.debug("measuring", extra={"job": name, "items": count, "round_trips": trips})
    return _JOBS[name](lg, count, trips)


def _run_jobs(
    lg: Logger, jobs: list[tuple[str, int, int]], cores: int
) -> dict[str, JobResult] | None:
    """Run each of *jobs* as a process task, at most *cores* at once, and
    return their results by name; None, logged, if one failed."""
    results: dict[str, JobResult] = {}
    pending = list(jobs)
    ends: Chan[TaskDone] = Chan(None)
    with Runtime(lg) as rt:
        for _ in range(min(cores, len(pending))):
            _spawn_job(rt, pending.pop(0), ends)
        while len(results) < len(jobs):
            end = ends.recv()
            if end.error is not None:
                lg.error(
                    "measurement failed",
                    extra={"job": end.name, "exception": end.error},
                )
                return None
            results[str(end.name)] = end.result
            _log_column(lg, jobs, results, str(end.name))
            if pending:
                _spawn_job(rt, pending.pop(0), ends)
    return results


def _log_column(
    lg: Logger,
    jobs: list[tuple[str, int, int]],
    results: dict[str, JobResult],
    name: str,
) -> None:
    """Log the column of the job *name*, just measured, if it was the
    column's last."""
    kind = name.split()[0]
    of_kind = [job for job in jobs if job[0].split()[0] == kind]
    if all(job[0] in results for job in of_kind):
        lg.info("measured", extra={"column": kind, "items": of_kind[0][1]})


def _spawn_job(rt: Runtime, job: tuple[str, int, int], ends: Chan[TaskDone]) -> None:
    """Spawn *job* on *rt* as a process task, its end sent on *ends*; it
    logs under a logger named after it."""
    name, count, trips = job
    rt.spawn(
        _job,
        name,
        count,
        trips,
        name=name,
        done=ends,
        target=Target.ISOLATED,
        derive_lg=name.replace(" ", "-"),
    )


def _column(
    kind: str, sizes: dict[str, tuple[int, int]], results: dict[str, JobResult]
) -> _Column:
    """The column of *kind*, from its measurements' results."""
    fields: JobResult = {}
    for name, result in results.items():
        if name.split()[0] == kind:
            fields |= result
    return _Column(count=sizes[kind][0], **fields)  # type: ignore[arg-type]


def _cell(value: float | None, unit: str) -> str:
    """A value as numbers and units by turns, a space between them for
    _aligned() to split at, or a dash for none. Bytes in binary units; a part
    measured as a difference can come out below zero, which size_str() refuses.
    Seconds in the unit that fits each."""
    if value is None:
        return "—"
    if unit == "B":
        size = round(value)  # A mean per item: a fraction of a byte says nothing
        shown = size_str(abs(size), precise=True, space=True)
        return f"-{shown}" if size < 0 else shown
    if unit == "s":
        return delta_str(value, space=True)
    return f"{value:,.0f} {unit}"


def _aligned(cell: str, width: int, paint: _Paint) -> str:
    """*cell* set right in *width* columns, its spaces dropped and its units
    muted: the parts of a cell are a number, its unit, a number, and so on."""
    parts = cell.split(" ")
    text = "".join(paint(p, _MUTED) if i % 2 else p for i, p in enumerate(parts))
    return " " * (width - sum(map(len, parts))) + text


def _rows(columns: list[_Column]) -> list[tuple[str, list[str]]]:
    """The table's rows: a label, and the value of each column."""
    rows = [
        ("net cost per item", "net", "B"),
        ("  base", "base", "B"),
        ("  appinfra", "appinfra", "B"),
        ("start", "start", "/s"),
        ("start latency p50", "latency.p50", "s"),
        ("  p99", "latency.p99", "s"),
        ("  max", "latency.max", "s"),
        ("stop, each", "stop", "/s"),
        ("stop, all", "stop_all", "/s"),
        ("request/reply", "trips", "/s"),
    ]
    return [
        (label, [_cell(_value(c, f), unit) for c in columns]) for label, f, unit in rows
    ]


def _value(column: _Column, path: str) -> float | None:
    """The value at *path* of *column*: None where the column has none."""
    value: Any = column
    for name in path.split("."):
        value = getattr(value, name)
        if value is None:
            return None
    return float(value)


def _heading(paint: _Paint, text: str) -> str:
    """A topic's heading: its mark, then *text* as its title."""
    return f"\n{paint(f'{_TOPIC} {text}', _TITLE)}\n"


def _report(trips: int, columns: dict[str, _Column], paint: _Paint) -> None:
    """Print the numbers of one run, from its *columns* by kind: a table of
    the task kinds, then one of the services, a column for each."""
    python = f"{platform.python_implementation()} {platform.python_version()}"
    print(f"\n{python}; {trips:,} round trips each")
    for pairs in _TABLES:
        heads = [head for _, head in pairs]
        table = [columns[kind] for kind, _ in pairs]
        counts = ", ".join(f"{c.count:,} {h}s" for h, c in zip(heads, table))
        print(_heading(paint, f"Idle {counts}"))
        print(f"  {'':<20}" + paint("".join(f"{h:>15}" for h in heads), _BOLD))
        for label, cells in _rows(table):
            print(f"  {label:<20}" + "".join(_aligned(c, 15, paint) for c in cells))
    print()
    for label, note in _NOTES:
        print(paint(f"  {label:<16}{note}", _MUTED))


def _report_link(count: int, link: JobResult, paint: _Paint) -> None:
    """Print what a value cost to send to a child, each way, and the round
    trip of a send() next to the least one costs."""
    size = size_str(_number(link["size"]) or 0, space=True)
    text = f"Link: {count:,} values of {size} from one process to another"
    print(_heading(paint, text))
    heads = f"{'sender, per value':>20}{'delivered':>15}"
    print(f"  {'':<24}" + paint(heads, _BOLD))
    for way, label in _LINK_WAYS.items():
        sender = _aligned(_micros(link[f"{way} sender"]), 20, paint)
        delivered = _cell(_number(link[f"{way} delivered"]), "/s")
        print(f"  {label:<24}{sender}{_aligned(delivered, 15, paint)}")
    least = _aligned(_micros(link["least round trip"]), 20, paint)
    print(f"  {'round trip, least':<24}{least}\n")
    for label, note in _LINK_NOTES:
        print(paint(f"  {label:<16}{note}", _MUTED))
    print()


def _micros(value: float | Latencies | None) -> str:
    """Seconds as microseconds to a tenth: delta_str() rounds them to whole ones."""
    seconds = _number(value)
    return "—" if seconds is None else f"{seconds * 1e6:,.1f} μs"


def _number(value: float | Latencies | None) -> float | None:
    """A job's field that is a number, as one."""
    return None if value is None or isinstance(value, Latencies) else float(value)


app = (
    AppBuilder("runtime_bench")
    .with_main_cls(Bench)
    .with_description("What idle tasks of each kind cost")
    .logging(level="info")
    .cli(log_level=True, quiet=True)
    .build()
)


if __name__ == "__main__":
    sys.exit(app.main())
