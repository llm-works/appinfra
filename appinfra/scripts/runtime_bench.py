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
over Chans. Last, what values of several kinds and sizes cost to send to another
process: how many arrive per second, and how soon one does, by each way a Chan has,
next to a multiprocessing.Queue. --only prints one of the three topics. See
appinfra.runtime.bench and appinfra.service.bench.

The runtimes measured, and their Schedulers, are configured as etc/infra.yaml's default
one, which a variable overrides: INFRA_RUNTIME_DEFAULT_PROCESS_WIRE names the wire of the
links measured.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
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
    Factory,
    Runtime,
    SchedulerConfig,
    Target,
    TaskDone,
    this_task,
)
from appinfra.runtime.bench import (  # noqa: E402
    LOADS,
    Latencies,
    least_round_trip,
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
    ("SCHED service", "async, on warm Scheduler workers"),
    ("—", "not measured: a process's parts, sync/SCHED memory, sync trips"),
]
# The same for the link's table
_LINK_NOTES = [
    ("rate", "values the other process took per second, sent without a pause"),
    ("latency", "from sending one value alone until the other process has it, p50"),
    ("post(), send()", "to a Chan homed in the other process; send() is answered"),
    ("recv()", "by the other process, from a Chan homed at the sender"),
    ("16 tasks", "sending at once, or receiving with recv(); no latency"),
    ("lists of 100", "rate: the values in them; latency: a whole list"),
]
# The columns of each table, by topic, in the order printed, as (kind, head):
# each slowest first
_TABLES = {
    "tasks": [
        ("process", "process task"),
        ("thread", "thread task"),
        ("loop", "loop task"),
    ],
    "services": [
        ("sched", "SCHED service"),
        ("sync", "sync service"),
        ("async", "async service"),
    ],
}
_LINK = "link"  # the last topic, and the kind of its jobs
_LEAST = "200 B"  # the load the least round trip is measured with


# The item counts the command line sets: flag, name, default and help
_COUNTS = [
    ("-n", "--count", 20_000, "loop tasks to run, and round trips for every column"),
    ("-s", "--services", 5_000, "async services to run"),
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
            "--only", choices=[*_TABLES, _LINK], help="measure this topic alone"
        )
        self.parser.add_argument(
            "--no-color", action="store_true", help="plain text, no colors"
        )

    def run_no_tool(self) -> int:
        """Run the measurements, each a process task of its own and at most
        --cores at once, and print their numbers."""
        topics = [self.args.only] if self.args.only else [*_TABLES, _LINK]
        sizes = self._sizes()
        kinds = [kind for t in topics if t in _TABLES for kind, _ in _TABLES[t]]
        measured = {*kinds, _LINK} if _LINK in topics else {*kinds}
        jobs = [
            (name, *sizes[kind])
            for name in _JOBS
            if (kind := name.split()[0]) in measured
        ]
        setup = self._setup()
        self._log_start(len(jobs), setup)
        results = _run_jobs(setup, jobs, self.args.cores)
        if results is None:
            return 1
        self.lg.info("jobs finished")
        columns = {kind: _column(kind, sizes, results) for kind in kinds}
        paint = _Paint(_use_color(self.args.no_color))
        _report(self.args.count, columns, paint)
        if _LINK in topics:
            _report_link(results, paint)
        return 0

    def _sizes(self) -> dict[str, tuple[int, int]]:
        """How many items, and how many round trips, each kind is measured with."""
        a = self.args
        items = {"process": a.processes, "thread": a.threads, "loop": a.count}
        items |= {"async": a.services, "sync": a.threads, "sched": a.services}
        items |= {_LINK: a.count}
        return {kind: (count, a.count) for kind, count in items.items()}

    def _setup(self) -> _Setup:
        """What to measure with: the config's default runtime and its Scheduler,
        but LOCAL whatever it says, as the tasks measured run in their own process."""
        factory = Factory(self.lg, self.config.get("runtime") or {})
        config = factory.runtime_config()
        config = dataclasses.replace(config, default_target=Target.LOCAL)
        return _Setup(self.lg, config, factory.scheduler_config())

    def _log_start(self, jobs: int, setup: _Setup) -> None:
        """Log what is about to be measured, in *jobs* jobs, with *setup*."""
        a = self.args
        self.lg.info(
            "measuring",
            extra={
                "jobs": jobs,
                "cores": a.cores,
                "processes": a.processes,
                "threads": a.threads,
                "services": a.services,
                "count": a.count,
                "wire": setup.config.process.wire,
                "scheduler": setup.scheduler.kind.value,
            },
        )


@dataclass(frozen=True)
class _Setup:
    """What a measurement runs with: its logger, and the configs of its runtime
    and of the Scheduler of one that has workers."""

    lg: Logger
    config: Config
    scheduler: SchedulerConfig


# A measurement's fields of its column, by name
JobResult = dict[str, float | Latencies | None]
# A measurement: from its setup, the number of items and the number of round trips
Job = Callable[[_Setup, int, int], JobResult]


def _on_runtime(setup: _Setup, measure: Callable[[Runtime, int], Any], n: int) -> Any:
    """*measure*(runtime, *n*), on a runtime of its own."""
    with Runtime(setup.lg, setup.config) as rt:
        return measure(rt, n)


def _pair(first: str, second: str, values: tuple[float, float]) -> JobResult:
    """Two rates, as the fields *first* and *second*."""
    return {first: values[0], second: values[1]}


def _task_memory(
    setup: _Setup, cost_of: Callable[[Runtime, int], Any], n: int
) -> JobResult:
    """Memory per loop or thread task: net, and its part without appinfra and
    appinfra's."""
    cost = _on_runtime(setup, cost_of, n)
    return {"net": cost.net, "base": cost.base, "appinfra": cost.runtime}


def _service_memory(setup: _Setup, n: int, trips: int) -> JobResult:
    """Memory per idle async service: net, and its part without appinfra and
    appinfra's."""
    cost = _on_runtime(setup, lambda rt, n: service_cost(rt, setup.lg, n), n)
    return {"net": cost.net, "base": cost.base, "appinfra": cost.runtime}


def _on_sched(setup: _Setup, measure: Callable[[Runtime, int], Any], n: int) -> Any:
    """*measure*(runtime, *n*), on a runtime of its own with Scheduler workers,
    each one up before, and to the end whatever idle_timeout the config has:
    their start is paid once, not by what is measured."""
    lg, kind = setup.lg, setup.scheduler.kind
    policy = dataclasses.replace(setup.scheduler.policy, idle_timeout=float("inf"))
    with Runtime(
        lg, setup.config, spawner=lambda rt: Scheduler(rt, policy, kind=kind)
    ) as rt:
        # A worker of its own for each while fewer than max_workers run
        service_rates(rt, lg, policy.max_workers, Idle, target=Target.SCHED)
        return measure(rt, n)


# Runs a measurement on a runtime of its own: _on_runtime or _on_sched
Runner = Callable[[_Setup, Callable[[Runtime, int], Any], int], Any]


def _service_rates(
    setup: _Setup, n: int, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Services *make* makes, on *target*, spawned until ready, and stopped by
    a cancel() of each."""

    def measure(rt: Runtime, n: int) -> tuple[float, float]:
        return service_rates(rt, setup.lg, n, make, target=target)

    return _pair("start", "stop", on(setup, measure, n))


def _service_stop_all(
    setup: _Setup, n: int, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Services *make* makes, on *target*, stopped by one cancel() of their
    Services."""

    def measure(rt: Runtime, n: int) -> float:
        return service_stop_all_rate(rt, setup.lg, n, make, target=target)

    return {"stop_all": on(setup, measure, n)}


def _service_latency(
    setup: _Setup, make: ServiceMaker, on: Runner, target: Target
) -> JobResult:
    """Start latencies of services *make* makes, on *target*, over _SAMPLES
    spawns."""

    def measure(rt: Runtime, n: int) -> Latencies:
        return service_latencies(rt, setup.lg, n, make, target=target)

    return {"latency": on(setup, measure, _SAMPLES)}


def _service_trips(setup: _Setup, trips: int, on: Runner, target: Target) -> JobResult:
    """Round trips between two async services on *target*."""

    def measure(rt: Runtime, trips: int) -> float:
        return service_round_trip_rate(rt, setup.lg, trips, target=target)

    return {"trips": on(setup, measure, trips)}


def _latencies(
    setup: _Setup, measure: Callable[[Runtime, int], Latencies]
) -> JobResult:
    """The start latencies *measure* takes over _SAMPLES spawns."""
    return {"latency": _on_runtime(setup, measure, _SAMPLES)}


def _process_memory(setup: _Setup, n: int, trips: int) -> JobResult:
    """Memory per process task: what each more one costs, its child's private
    memory where the OS tells it apart (Linux), else its resident set."""
    cost = _on_runtime(setup, process_cost, n)
    return {"net": cost.resident if cost.private is None else cost.private}


# The ways a value is sent to another process, as (LinkRates field, column
# head), the one that is not a Chan last, to compare with
_LINK_WAYS = {
    "post": "Chan.post()",
    "send": "Chan.send()",
    "recv": "Chan.recv()",
    "queue": "mp.Queue",
}


def _link(load: str, setup: _Setup, n: int, trips: int) -> JobResult:
    """The load named *load* sent to a child, some *n* values by each way: the
    values per second that arrived, and the seconds until one sent alone has."""
    rates = _on_runtime(setup, lambda rt, n: link_rates(rt, LOADS[load](), n), n)
    fields: JobResult = {}
    for way in _LINK_WAYS:
        stream = getattr(rates, way)
        fields |= {f"{way} rate": stream.rate, f"{way} latency": stream.latency}
    return fields


# The measurements by name, the longest first, so the short ones fill in
# around them instead of the long ones starting last
_JOBS: dict[str, Job] = {
    # A runtime of their own: its stop is what stop, all measures
    "process runtime": lambda s, n, _: {
        "stop_all": process_runtime_rates(s.lg, s.config, n)[1]
    },
    "process rates": lambda s, n, _: _pair(
        "start", "stop", _on_runtime(s, process_rates, n)
    ),
    # The largest load takes longest
    **{f"{_LINK} {x}": functools.partial(_link, x) for x in reversed(LOADS)},
    "async latency": lambda s, n, _: _service_latency(
        s, Stamp, _on_runtime, Target.LOCAL
    ),
    "sched latency": lambda s, n, _: _service_latency(
        s, Stamp, _on_sched, Target.SCHED
    ),
    "sync latency": lambda s, n, _: _service_latency(
        s, StampSync, _on_runtime, Target.LOCAL
    ),
    "sched rates": lambda s, n, _: _service_rates(s, n, Idle, _on_sched, Target.SCHED),
    "sched stop": lambda s, n, _: _service_stop_all(
        s, n, Idle, _on_sched, Target.SCHED
    ),
    "sched trips": lambda s, _, t: _service_trips(s, t, _on_sched, Target.SCHED),
    "loop runtime": lambda s, n, _: {
        "stop_all": loop_runtime_rates(s.lg, s.config, n)[1]
    },
    "process memory": _process_memory,
    "thread runtime": lambda s, n, _: {
        "stop_all": thread_runtime_rates(s.lg, s.config, n)[1]
    },
    "thread rates": lambda s, n, _: _pair(
        "start", "stop", _on_runtime(s, thread_rates, n)
    ),
    "loop rates": lambda s, n, _: _pair("start", "stop", _on_runtime(s, loop_rates, n)),
    "async memory": _service_memory,
    "async stop": lambda s, n, _: _service_stop_all(
        s, n, Idle, _on_runtime, Target.LOCAL
    ),
    "async rates": lambda s, n, _: _service_rates(
        s, n, Idle, _on_runtime, Target.LOCAL
    ),
    "sync stop": lambda s, n, _: _service_stop_all(
        s, n, IdleSync, _on_runtime, Target.LOCAL
    ),
    "sync rates": lambda s, n, _: _service_rates(
        s, n, IdleSync, _on_runtime, Target.LOCAL
    ),
    "process latency": lambda s, n, _: _latencies(s, process_latencies),
    "loop latency": lambda s, n, _: _latencies(s, loop_latencies),
    "thread latency": lambda s, n, _: _latencies(s, thread_latencies),
    "loop memory": lambda s, n, _: _task_memory(s, loop_cost, n),
    "thread memory": lambda s, n, _: _task_memory(s, thread_cost, n),
    "process trips": lambda s, _, t: {
        "trips": _on_runtime(s, process_round_trip_rate, t)
    },
    "thread trips": lambda s, _, t: {
        "trips": _on_runtime(s, thread_round_trip_rate, t)
    },
    "loop trips": lambda s, _, t: {"trips": _on_runtime(s, loop_round_trip_rate, t)},
    "async trips": lambda s, _, t: _service_trips(s, t, _on_runtime, Target.LOCAL),
    f"{_LINK} least": lambda s, _, t: {
        "trip": least_round_trip(t, LOADS[_LEAST]().value)
    },
}


def _job(
    name: str, count: int, trips: int, config: Config, scheduler: SchedulerConfig
) -> JobResult:
    """In a process task's child: run the measurement *name* on a runtime of
    *config*, its workers *scheduler*'s, logging through the task's logger, whose
    records the bench's handlers emit."""
    setup = _Setup(this_task().lg, config, scheduler)
    if name.startswith(("process", _LINK)):
        # The fork server starts with this process's first process task: a
        # cost paid once, not by every task, so not in what is measured
        with Runtime(setup.lg, config) as rt:
            rt.spawn(int, target=Target.ISOLATED).wait(timeout=120.0)
    setup.lg.debug(
        "measuring", extra={"job": name, "items": count, "round_trips": trips}
    )
    return _JOBS[name](setup, count, trips)


def _run_jobs(
    setup: _Setup, jobs: list[tuple[str, int, int]], cores: int
) -> dict[str, JobResult] | None:
    """Run each of *jobs* as a process task, at most *cores* at once, and
    return their results by name; None, logged, if one failed."""
    lg = setup.lg
    results: dict[str, JobResult] = {}
    pending = list(jobs)
    ends: Chan[TaskDone] = Chan(None)
    with Runtime(lg) as rt:  # not measured: on the defaults
        for _ in range(min(cores, len(pending))):
            _spawn_job(rt, pending.pop(0), setup, ends)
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
                _spawn_job(rt, pending.pop(0), setup, ends)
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


def _spawn_job(
    rt: Runtime, job: tuple[str, int, int], setup: _Setup, ends: Chan[TaskDone]
) -> None:
    """Spawn *job*, which measures with the configs of *setup*, on *rt* as a process
    task, its end sent on *ends*; it logs under a logger named after it."""
    name, count, trips = job
    rt.spawn(
        _job,
        name,
        count,
        trips,
        setup.config,
        setup.scheduler,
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
    the task kinds, then one of the services, a column for each; those with
    no columns are left out."""
    python = f"{platform.python_implementation()} {platform.python_version()}"
    print(f"\n{python}" + (f"; {trips:,} round trips each" if columns else ""))
    if not columns:
        return
    for pairs in _TABLES.values():
        if pairs[0][0] not in columns:
            continue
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


def _report_link(results: dict[str, JobResult], paint: _Paint) -> None:
    """Print what values cost to send to a child: a row for each load, a
    column for each way."""
    text = "Link: values from one process to another, rate and latency"
    print(_heading(paint, text))
    width = max(map(len, LOADS))
    heads = "".join(f"    {head:>15}" for head in _LINK_WAYS.values())
    print(f"  {'':<{width}}" + paint(heads, _BOLD))
    for load in LOADS:
        link = results[f"{_LINK} {load}"]
        cells = [_link_cell(link, way, paint) for way in _LINK_WAYS]
        print("    ".join([f"  {load:<{width}}", *cells]))
    print()
    for label, note in _LINK_NOTES:
        print(paint(f"  {label:<16}{note}", _MUTED))
    least = _brief(_number(results[f"{_LINK} least"]["trip"]), _TIMES).replace(" ", "")
    note = f"{least} for {_LEAST} there and an answer back, over a plain socket pair"
    print(paint(f"  {'least':<16}{note}\n", _MUTED))


def _link_cell(link: JobResult, way: str, paint: _Paint) -> str:
    """The rate and the latency of *way*, 15 characters wide."""
    rate = _brief(_number(link[f"{way} rate"]), _RATES)
    latency = _brief(_number(link[f"{way} latency"]), _TIMES)
    return f"{_aligned(rate, 7, paint)}  {_aligned(latency, 6, paint)}"


# The units _brief() picks from, the largest first
_RATES = [(1e6, "M/s"), (1e3, "k/s"), (1.0, "/s")]
_TIMES = [(1.0, "s"), (1e-3, "ms"), (1e-6, "μs")]


def _brief(value: float | None, units: list[tuple[float, str]]) -> str:
    """A value to three digits in the largest of *units* it reaches, as
    _aligned() takes it; a dash for none."""
    if value is None:
        return "—"
    scale, unit = next((u for u in units if value >= u[0]), units[-1])
    shown = value / scale
    digits = 0 if shown >= 99.95 else 1 if shown >= 9.995 else 2
    return f"{shown:.{digits}f} {unit}"


def _number(value: float | Latencies | None) -> float | None:
    """A job's field that is a number, as one."""
    return None if value is None or isinstance(value, Latencies) else float(value)


app = (
    AppBuilder("runtime_bench")
    .with_main_cls(Bench)
    .with_description("What idle tasks of each kind cost")
    .config.with_spec("llm-works", "appinfra", filename="infra.yaml")
    .done()
    .logging(level="info")
    .cli(log_level=True, quiet=True)
    .build()
)


if __name__ == "__main__":
    sys.exit(app.main())
