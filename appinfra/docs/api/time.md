# Time & Scheduling

Periodic task execution, scheduling, and time utilities.

## Ticker

Periodic task execution with configurable intervals. Supports four usage patterns: callback-based,
iterator, iterator with context manager, and non-blocking manual control.

```python
class Ticker:
    def __init__(
        self,
        lg: Logger,  # Logger instance
        handler: TickerHandler | Callable | None = None,  # Optional for iterator mode
        secs: float | None = None,  # Seconds between ticks
        initial: bool = True,  # Run initial tick immediately
        mode: TickerMode = TickerMode.FLEX,  # Timing mode (FLEX, STRICT, or SPACED)
        *,
        stop: StopLike | None = None,  # Ends run() and the iterator when set
    ): ...

    # Callback mode
    def run(self) -> None: ...  # Start ticker (blocking, requires handler)
    def stop(self) -> None: ...  # Stop ticker gracefully
    def is_running(self) -> bool: ...

    # Non-blocking API (for mixed event sources)
    def time_until_next_tick(
        self, now: float | None = None
    ) -> float: ...  # Seconds until next tick
    def try_tick(self, now: float | None = None) -> bool: ...  # Execute if ready

    # Context manager (installs signal handlers)
    def __enter__(self) -> Ticker: ...
    def __exit__(self, *args) -> None: ...

    # Iterator (yields tick count)
    def __iter__(self) -> Iterator[int]: ...
```

**Timing Modes:**

```python
from appinfra.time import TickerMode

TickerMode.FLEX  # Flexible timing: fixed-rate from tick start, no catch-up (default)
TickerMode.STRICT  # Strict timing: maintains average rate, catches up if tasks slow
TickerMode.SPACED  # Spaced timing: waits full interval from completion
```

- **FLEX** (default): Flexible timing - maintains interval from tick start but prevents catch-up if
  tasks run slow. Resets timing after late ticks. Use for rate limiting and preventing runaway
  execution.
- **STRICT**: Strict timing - maintains average tick rate by catching up if tasks run slow. Use when
  synchronizing to external clocks or maintaining precise intervals.
- **SPACED**: Spaced timing - waits full interval from task completion. Guarantees minimum spacing
  between operations. Use for rate-limited APIs, batch jobs, or ensuring recovery time between
  operations.

**Mode Comparison (secs=1.0):**

| Scenario | FLEX | STRICT | SPACED |
|----------|------|--------|--------|
| Task takes 0.2s | Next tick at t=1.0<br>(0.8s wait) | Next tick at t=1.0<br>(0.8s wait) | Next tick at t=1.2<br>(1.0s wait) |
| Task takes 1.2s | Next tick at t=1.2<br>(0s wait, resets) | Next tick at t=1.2<br>(then catches up) | Next tick at t=2.2<br>(1.0s wait) |
| Best for | Rate limiting,<br>prevent overload | External sync,<br>maintain rate | API throttling,<br>guaranteed gaps |

**Iterator Pattern (Recommended):**

```python
from appinfra.time import Ticker

# With context manager - handles SIGTERM/SIGINT gracefully
with Ticker(lg, secs=5.0) as ticker:
    for tick in ticker:
        print(f"Tick {tick}")
        do_work()
        # Stops on SIGTERM/SIGINT, once the tick is done

# Without context manager (manual stop required)
ticker = Ticker(lg, secs=5.0)
for tick in ticker:
    do_work()
    if done:
        ticker.stop()
```

A signal ends the loop alone, and the program goes on after the `with` block. Further ones are
dropped until the block ends. The block is for the main thread. See
[Ctrl-C and SIGTERM](interrupt.md).

**Callback Pattern (Simple Callable):**

```python
from appinfra.time import Ticker


def my_task():
    print("Task executed!")


ticker = Ticker(lg, my_task, secs=5.0)
ticker.run()  # Blocks, executes my_task every 5 seconds
```

**Callback Pattern (Handler Class):**

```python
from appinfra.time import Ticker, TickerHandler


class MyHandler(TickerHandler):
    def ticker_start(self, *args, **kwargs):
        print("Ticker starting...")

    def ticker_tick(self):
        print("Tick!")

    def ticker_stop(self):
        print("Ticker stopping...")


handler = MyHandler()
ticker = Ticker(lg, handler, secs=2.0)
ticker.run()
```

`ticker_stop()` is called once as `run()` ends, after the last tick and on the same thread: by
`stop()`, the `stop` given or, in a `with` block, a signal. A Ctrl-C outside such a block raises
`KeyboardInterrupt` through `run()` instead, without calling it. Nor is it called if
`ticker_start()` did not return: one that a stop cuts short closes what it has opened itself.

It cannot end a tick that still runs, as it comes after it. A tick that waits long takes a
[stop](utilities.md#ending-a-wait) itself, which may be the one the ticker is given. It need not
catch the `StoppedError` then, nor need `ticker_start()` and `ticker_before_first_tick()`. The
ticker logs anything else a tick raises as an error, and goes on.

**Running in Background Thread:**

```python
import threading

ticker = Ticker(lg, handler, secs=10.0)
thread = threading.Thread(target=ticker.run, daemon=True)
thread.start()

# Later...
ticker.stop()
thread.join()
```

`stop()` only asks the loop to end. Without the `join()`, a program that exits drops the daemon
thread, and `ticker_stop()` may never be called.

**With a Stop from Outside:**

```python
from appinfra.runtime import this_task

# In a runtime task: the loop ends as the task is cancelled
for tick in Ticker(lg, secs=10.0, stop=this_task().stop):
    do_work()
```

The [stop](utilities.md#ending-a-wait) ends the wait for the next tick at once, and a tick under
way is finished first. It may be shared: `ticker.stop()` ends its own ticker alone.

**Non-Blocking Pattern (Mixed Event Sources):**

```python
from appinfra.time import Ticker, TickerMode

# For event loops with messages and scheduled tasks
ticker = Ticker(lg, secs=30, mode=TickerMode.FLEX)

while running:
    # Use ticker for timeout calculation
    timeout = ticker.time_until_next_tick()
    msg = channel.recv(timeout=timeout)

    if msg:
        handle_message(msg)

    # Try to tick - only executes if interval elapsed
    if ticker.try_tick():
        run_scheduled_cycle()
```

**Non-Blocking Without Handler (Timing Oracle):**

```python
# No handler - manual control over tick execution
ticker = Ticker(lg, secs=5.0)

while running:
    if ticker.try_tick():
        print("Time to execute scheduled work!")
        do_scheduled_work()

    # Do other work...
    time.sleep(0.1)
```

**Drift-Free with Shared Timestamp:**

```python
# Share timestamp between calls for maximum accuracy
ticker = Ticker(lg, secs=1.0)

while running:
    now = time.monotonic()  # IMPORTANT: Must use time.monotonic()
    timeout = ticker.time_until_next_tick(now=now)

    # ... use timeout ...

    if ticker.try_tick(now=now):
        do_work()
```

**Important Notes:**

- Ticker uses `time.monotonic()` internally for drift-free, accurate timing
- If passing `now` parameter, it **must** be from `time.monotonic()`, not `time.time()`
- Using `time.time()` will cause incorrect behavior due to clock adjustments (NTP, DST)

## Sched (Scheduler)

Scheduled task execution at specific times (daily, weekly, monthly, hourly, minutely).

```python
class Sched:
    def __init__(
        self,
        lg: Logger,  # Logger instance
        period: str | Period,  # DAILY, WEEKLY, MONTHLY, HOURLY, MINUTELY
        when: str,  # Time spec: "HH:MM" or offset for hourly/minutely
        weekday: int | None = None,  # For WEEKLY (0=Monday, 6=Sunday)
        sleep_interval: int = 10,  # Seconds between checks
        tz: str | tzinfo | None = None,  # Zone `when` is read in; None for local time
    ): ...

    def run(
        self, msg_intvl_secs=3600, instant=False, *, stop=None
    ) -> Generator[float]: ...
    def sync(self, instant=False) -> tuple[bool, float]: ...
    def stop(self) -> None: ...
    def get_status(self) -> dict: ...

    # Properties
    next_t: float | None  # Next execution timestamp
    period: Period  # Scheduling period
    is_running: bool  # Whether scheduler is running
```

**Daily Execution:**

```python
import logging
from appinfra.time import Sched, Period

lg = logging.getLogger(__name__)

# Daily at 3:00 AM
sched = Sched(lg, Period.DAILY, "03:00")

for timestamp in sched.run():
    print(f"Executed at {timestamp}")
    generate_daily_report()
```

**Weekly Execution:**

```python
from appinfra.time import Sched, Period

# Weekly on Monday at 9:00 AM
sched = Sched(lg, Period.WEEKLY, "09:00", weekday=0)

for timestamp in sched.run():
    run_weekly_backup()
```

**In a Given Timezone:**

`when` and `weekday` are read in the process's local zone unless `tz` names another, as an IANA
name or a `tzinfo`. A run keeps its wall-clock time across daylight saving changes in that zone.

```python
from appinfra.time import Sched, Period

# Daily at 11:00 New York time, also in a process that runs in UTC
sched = Sched(lg, Period.DAILY, "11:00", tz="America/New_York")
```

**Hourly/Minutely Execution:**

```python
from appinfra.time import Sched, Period

# Every hour at 15 minutes past
sched = Sched(lg, Period.HOURLY, "15")

# Every minute at 30 seconds past
sched = Sched(lg, Period.MINUTELY, "30")
```

**With Context Manager:**

```python
with Sched(lg, Period.HOURLY, "30") as sched:
    for timestamp in sched.run():
        collect_metrics()
        # sched.stop() called automatically on exit
```

`stop()` ends the loop after the sleep under way, up to `sleep_interval` later. A
[stop](utilities.md#ending-a-wait) given to `run(stop=...)` ends it at once: once it is set, no run
starts.

**Manual Sync (Non-blocking):**

```python
sched = Sched(lg, Period.DAILY, "09:00")

while True:
    triggered, delay = sched.sync()
    if triggered:
        run_task()
    time.sleep(1)
```

## ETA (Progress Tracking)

Estimated time to completion using EWMA-smoothed rate calculation.

```python
class ETA:
    def __init__(
        self,
        total: float = 100.0,  # Total units (default 100 for percentage)
        age: float = 30.0,  # EWMA smoothing parameter
    ): ...

    def update(
        self, completed: float
    ) -> None: ...  # Update progress (absolute, not delta)
    def remaining_secs(self) -> float | None: ...  # Estimated seconds remaining
    def rate(self) -> float: ...  # Current rate (units/sec)
    def percent(self) -> float: ...  # Completion percentage (0-100)
```

**Basic Usage (Item Count):**

```python
from appinfra.time import ETA

# Track progress of 1000 items
eta = ETA(total=1000)
for i, item in enumerate(items):
    process(item)
    eta.update(i + 1)

    remaining = eta.remaining_secs()
    if remaining is not None:
        print(f"{eta.percent():.1f}% - {remaining:.0f}s remaining")
```

**Percentage-Based Tracking:**

```python
from appinfra.time import ETA

# Default total=100 for percentage tracking
eta = ETA()
eta.update(25.0)  # 25% complete
eta.update(50.0)  # 50% complete

print(f"Rate: {eta.rate():.1f} %/sec")
print(f"ETA: {eta.remaining_secs():.0f}s")
```

**With Custom Smoothing:**

```python
# Lower age = faster response to rate changes (noisier)
eta = ETA(total=1000, age=10.0)

# Higher age = smoother estimates (slower to react)
eta = ETA(total=1000, age=60.0)
```

**Notes:**
- `update()` takes absolute progress, not deltas
- `remaining_secs()` returns `None` until rate can be calculated
- Handles variable update intervals automatically

## Duration Formatting

```python
from appinfra.time import delta_str, delta_to_secs

# Format seconds to string
print(delta_str(3661))  # "1h1m1s"
print(delta_str(90.123))  # "1m30s"
print(delta_str(9.123))  # "9.123s"

# Full precision mode
print(delta_str(3661.5, precise=True))  # "1h01m01.500s"

# A space between each number and its unit
print(delta_str(3661, space=True))  # "1 h 1 m 1 s"
print(delta_str(0.000027, space=True))  # "27 μs"

# Different formats
print(delta_str(3661, format="short"))  # "1h1m1s"
print(delta_str(3661, format="long"))  # "1 hour 1 minute 1 second"

# Parse duration string to seconds
seconds = delta_to_secs("1h 30m")  # 5400
seconds = delta_to_secs("2d")  # 172800
```

`delta_to_secs()` also takes a number, or a string holding one, as seconds, since a config value may
be either. `strict=True` wants a unit. A value `validate_duration()` refuses raises
`InvalidDurationError`, a `ValueError`:

```python
delta_to_secs(30)  # 30.0
delta_to_secs("30")  # 30.0
delta_to_secs("30", strict=True)  # raises InvalidDurationError
```

## Date Iteration

```python
from appinfra.time import iter_dates
from datetime import date

# Iterate over date range (memory-efficient)
for d in iter_dates(date(2025, 12, 1), date(2025, 12, 10)):
    print(d)  # 2025-12-01, 2025-12-02, ...
```

## Duration Validation

```python
from appinfra.time import validate_duration, InvalidDurationError

try:
    validate_duration("1h 30m")  # Valid
    validate_duration("invalid")  # Raises InvalidDurationError
except InvalidDurationError as e:
    print(f"Invalid duration: {e}")
```

## Period Enum

```python
from appinfra.time import Period

Period.MINUTELY  # Every minute
Period.HOURLY  # Every hour
Period.DAILY  # Every day
Period.WEEKLY  # Every week
Period.MONTHLY  # Every month
```

## See Also

- [Application Framework](app.md) - Use with app lifecycle
- [Hot-Reload Logging](../guides/hot-reload-logging.md) - Using Ticker with subprocess context
