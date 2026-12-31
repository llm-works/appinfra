# Utilities

Core utilities including DotDict, Config, rate limiting, EWMA, size formatting, and YAML support.

## Config

Configuration loader with environment variable overrides.

```python
class Config(DotDict):
    def __init__(
        self,
        fname: str,
        enable_env_overrides: bool = True,
        env_prefix: str = "INFRA_",
        merge_strategy: str = "replace",
        allowed_paths: list[Path | str] | None = None,
    ): ...

    def get(self, path: str, default=None) -> Any: ...
    def get_env_overrides(self) -> dict: ...
```

**Usage:**

```python
from appinfra.config import Config

config = Config.from_path("etc/myapp.yaml")

# Access with dot notation
print(config.logging.level)
print(config.database.host)

# Get with fallback
port = config.get("database.port", default=5432)
```

**Environment Override Pattern:**

```bash
export INFRA_LOGGING_LEVEL=debug
export INFRA_DATABASE_PORT=5433
```

```python
config = Config.from_path("etc/myapp.yaml")
print(config.logging.level)  # "debug" (from env)
```

## DotDict

Dictionary subclass with attribute-style access and dot-notation paths.

Since DotDict subclasses `dict`, `isinstance(dotdict, dict)` returns `True`.

```python
class DotDict(dict[str, V]):
    def __init__(self, *args, **kwargs): ...  # Accepts dict as positional arg or kwargs

    def get(
        self, path: str, default=None
    ) -> Any: ...  # Dot-path access, returns None if not found
    def require(self, path: str) -> Any: ...  # Like get(), but raises if path missing
    def has(self, path: str) -> bool: ...  # Check if path exists
    def set(self, **kwargs) -> Self: ...
    def dict(self) -> dict: ...
    def to_dict(self) -> dict: ...  # Recursive conversion to plain dicts
```

**Type Parameter:**

DotDict is generic over its value type. Use `DotDict[V]` for type-safe collections:

```python
def get_metrics() -> DotDict[float]:
    return DotDict(latency=0.05, throughput=1000.0)


metrics = get_metrics()
x: float = metrics.latency  # Type checker knows this is float
```

Unparameterized `DotDict` is equivalent to `DotDict[Any]` for backward compatibility.

**Usage:**

```python
from appinfra.dot_dict import DotDict

# Initialize with keyword arguments
config = DotDict(database={"host": "localhost", "port": 5432})

# Or from dict (positional argument - matches built-in dict() API)
data = {"database": {"host": "localhost", "port": 5432}}
config = DotDict(data)

# Kwargs override positional dict values
config = DotDict({"port": 3000}, port=8080)  # port will be 8080

# isinstance check works (DotDict is a dict subclass)
isinstance(config, dict)  # True
isinstance(config.database, dict)  # True

# Attribute access
print(config.database.host)  # "localhost"

# Dictionary access
print(config["database"]["port"])  # 5432

# Dot-path get (cleaner than chained .get() calls)
# Instead of: config.get("database", {}).get("host", {}).get("port")
value = config.get("database.host")  # "localhost"
port = config.get("database.port", 5432)  # 5432
missing = config.get("database.missing")  # None

# Require - raises DotDictPathNotFoundError if path missing
from appinfra.dot_dict import DotDictPathNotFoundError

try:
    host = config.require("database.host")  # "localhost"
    user = config.require("database.user")  # Raises!
except DotDictPathNotFoundError as e:
    print(f"Missing required config: {e.path}")

# Check if path exists (useful when None could be a valid value)
if config.has("database.password"):
    password = config.get("database.password")

# Set values
config.database.username = "postgres"

# Convert to dict
data = config.dict()  # One level conversion
data = config.to_dict()  # Recursive conversion
```

## FieldDict

Typed DotDict with field declarations for IDE autocomplete and validation.

```python
class FieldDict(DotDict):
    # Subclass with field annotations
    pass


def field(*, default_factory: Callable[[], Any]) -> Any:
    """Declare field with mutable default (list, dict, set)."""
```

**Usage:**

```python
from appinfra import FieldDict, field


class RunResult(FieldDict):
    # Required fields (no default)
    status: str
    started_at: datetime
    completed_at: datetime

    # Optional fields (with defaults)
    method: str = "sft"
    error: str | None = None

    # Mutable defaults (use field() to avoid shared state)
    metrics: dict = field(default_factory=dict)

    # Computed fields via __post_init__
    def __post_init__(self):
        self.duration = (self.completed_at - self.started_at).total_seconds()


# Create instance
result = RunResult(status="completed", started_at=t0, completed_at=t1)

result.status  # IDE autocomplete works
result.method  # "sft" (default applied)
result.metrics  # {} (fresh dict per instance)

# Still a dict - no serialization needed
json.dumps(result)  # Just works
yaml.safe_dump(result)  # Just works
isinstance(result, dict)  # True
```

**Strict Mode:**

```python
class StrictConfig(FieldDict, strict=True):
    host: str
    port: int = 5432


StrictConfig(host="localhost")  # OK
StrictConfig(host="localhost", extra="field")  # TypeError: unknown field
```

**Key differences from dataclass:**

| Feature | dataclass | FieldDict |
|---------|-----------|-------------|
| Is a dict | No | Yes |
| JSON serialization | `asdict()` required | Just works |
| Attribute access | Yes | Yes |
| Dict access `obj["key"]` | No | Yes |
| Dot-path `obj.get("a.b")` | No | Yes |

## RateLimiter

Control operation frequency with blocking or non-blocking modes.

```python
class RateLimiter:
    def __init__(
        self,
        lg: Logger,  # Logger (required, first parameter)
        per_minute: float,  # Operations per minute (e.g., 1/60 for hourly)
        initial: bool = False,  # True = first call immediate, False = wait first interval
    ): ...

    def next(
        self, *, stop: StopLike | None = None
    ) -> float: ...  # Blocking: wait and return delay
    async def anext(self) -> float: ...  # The same in a coroutine
    def try_next(self) -> bool: ...  # Non-blocking: return True if allowed
    def time_until_next(
        self, now: float | None = None
    ) -> float: ...  # Seconds until next slot
```

By default, the first call waits one full interval before proceeding. Set `initial=True` for
immediate first execution (matches `Ticker(initial=...)` semantics).

**Blocking Mode (`next()`):**

```python
from appinfra.rate_limit import RateLimiter
from appinfra.log import Logger

lg = Logger("my_app")
limiter = RateLimiter(lg, per_minute=60)  # 1 operation per second

for i in range(10):
    limiter.next()  # Blocks/sleeps if rate limit exceeded
    do_operation()
```

Given a [stop](#ending-a-wait), `next()` raises `StoppedError` once that is set, also where a slot
is free and it need not wait. Without one, nothing ends the wait early.

**In a Coroutine (`anext()`):**

```python
async def fetch(url):
    await limiter.anext()  # Holds no thread while it waits
    return await get(url)
```

Cancelling the coroutine ends the wait. `next()` raises `RuntimeError` where it would block an
event loop, and `asyncio.to_thread(limiter.next)` is no way around it: a cancel does not reach the
thread, which keeps its slot and waits on.

Threads and coroutines can share one limiter. Each gets a slot of its own, in the order they came.
One that is stopped or cancelled gives its slot up, and those behind it move up. One that comes an
interval or more late for its slot, as on a blocked event loop, loses it and goes to the back of the
line; the others keep theirs. Several late ones go an interval apart, not at once.

A coroutine whose event loop is blocked for an interval or more at a time, which at 100 operations a
second is 10 ms, can lose its slot again and again, and wait for as long as others use the limiter.
Keep blocking work off the loop. Above some 1000 operations a second a free loop is late enough, as
it can wake a coroutine a millisecond late: at 3000, one that shares the limiter with threads may
get no slot.

**Non-Blocking Mode (`try_next()`):**

For event loops that cannot block (e.g., message-processing loops):

```python
limiter = RateLimiter(lg, per_minute=60)

while running:
    process_messages()  # Handle SHUTDOWN signals, etc.

    if limiter.try_next():
        do_rate_limited_operation()
    # If rate limited, skip this cycle and retry on next iteration
```

**Event Loop with Timeout (`time_until_next()`):**

For event loops that need to multiplex rate limiting with other event sources:

```python
limiter = RateLimiter(lg, per_minute=60)

while running:
    timeout = limiter.time_until_next()  # Seconds until next slot
    msg = channel.recv(timeout=timeout)  # Block until message or timeout
    if msg:
        handle_message(msg)
    if limiter.try_next():
        do_rate_limited_operation()
```

## Backoff

Exponential backoff for retry logic with configurable delays and jitter.

```python
class Backoff:
    def __init__(
        self,
        lg: Logger,  # Logger (required, first parameter)
        base: float = 1.0,  # Initial delay (seconds, must be > 0)
        max_delay: float = 60.0,  # Maximum delay cap (must be > 0)
        factor: float = 2.0,  # Multiplier per attempt (must be >= 1)
        jitter: bool = True,  # Randomize to avoid thundering herd
    ): ...

    def wait(
        self, *, stop: StopLike | None = None
    ) -> float: ...  # Blocking: sleep and return actual delay
    def next_delay(self) -> float: ...  # Non-blocking: return delay, increment attempt
    def reset(self) -> None: ...  # Reset after success

    @property
    def attempts(self) -> int: ...  # Current attempt count
```

**Usage:**

```python
from appinfra.rate_limit import Backoff

backoff = Backoff(logger)

while True:
    try:
        response = call_endpoint()
        backoff.reset()  # Success - reset for next time
        return response
    except ConnectionError:
        backoff.wait()  # Exponential backoff: 1s, 2s, 4s, 8s... capped at 60s
```

Given a [stop](#ending-a-wait), `wait()` ends with `StoppedError` once that is set.

**Algorithm:**

```text
delay = min(base * (factor ** attempts), max_delay)
if jitter:
    delay = delay * random.uniform(0.0, 1.0)  # Full jitter
```

**Non-Blocking Mode:**

```python
backoff = Backoff(logger, base=1.0, max_delay=30.0)

delay = backoff.next_delay()  # Get delay without sleeping
# ... do something else ...
time.sleep(delay)  # Sleep manually when ready
```

In a coroutine, `wait()` would block the event loop:

```python
await asyncio.sleep(backoff.next_delay())
```

**Custom Configuration:**

```python
# Aggressive backoff for critical services
backoff = Backoff(logger, base=0.1, max_delay=5.0, factor=1.5, jitter=True)

# Conservative backoff for batch jobs
backoff = Backoff(logger, base=5.0, max_delay=300.0, factor=2.0, jitter=False)
```

## Ending a Wait

`RateLimiter.next()`, `Backoff.wait()`, [`Ticker`](time.md#ticker) and
[`Sched.run()`](time.md#sched-scheduler) take a `stop`. Once it is set, `next()` and `wait()` raise
`StoppedError`, and the loops of a `Ticker` or a `Sched` end, whether it is set during the wait or
before it. The default is None: nothing ends the wait early.

In a task of [`appinfra.runtime`](runtime.md) the stop is the task's own, so a cancel or a shutdown
ends the wait, and the task counts as stopped, not failed:

```python
from appinfra.runtime import this_task

limiter.next(stop=this_task().stop)
```

Elsewhere it is a `StopEvent`, a `threading.Event` that is set for good:

```python
from appinfra import StopEvent, StoppedError

stop = StopEvent()  # another thread calls stop.set()

try:
    while True:
        limiter.next(stop=stop)
        do_operation()
except StoppedError:
    pass
```

As any `threading.Event`, it is not to be set in a [signal handler](interrupt.md).

A stop works in its own process only. Pickling one raises `TypeError`, and a forked child has a copy
that is never set: make the stop in the process that waits on it.

Either kind of stop also ends the runtime's own waits that take `stop=`, on
[channels](runtime/channels.md) and on [tasks](runtime/tasks.md#stopsignal). A channel still hands
over a value that is there once stopped, so that a task can drain it.

`StopEvent`, `StoppedError` and `StopLike` come from `appinfra` or `appinfra.stop`. For waits of an
application's own:

| Name | Meaning |
|------|---------|
| `appinfra.stop.sleep(secs, stop=None)` | `time.sleep()`, ended by the stop with `StoppedError` |
| `StopLike` | the protocol of what is given as `stop=`: `is_set()`, and `on_set(wake)`, which calls *wake* once it is set and returns what takes that back. *wake* may run under a lock of the stop, so it only wakes the wait: it calls neither the stop nor what `on_set()` returned |

## EWMA

Exponentially Weighted Moving Average for streaming values.

```python
class EWMA:
    def __init__(self, age: float = 30.0): ...

    def add(self, value: float) -> None: ...  # Add sample
    def value(self) -> float: ...  # Get current average
    def reset(self, value: float = 0.0): ...  # Reset state
```

The `age` parameter controls smoothing:
- Higher age = smoother output, slower to react to changes
- Lower age = noisier output, faster to react to changes

**Usage:**

```python
from appinfra.ewma import EWMA

# Track average request latency with 30-second smoothing
latency = EWMA(age=30.0)
latency.add(0.05)  # 50ms
latency.add(0.08)  # 80ms
latency.add(0.03)  # 30ms
print(f"Average latency: {latency.value():.3f}s")

# Reset to start fresh
latency.reset()
```

**How it works:**

EWMA uses the formula: `avg = (new * decay) + (avg * (1 - decay))` where `decay = 2 / (age + 1)`.

The first sample sets the initial value directly. Subsequent samples blend with exponential
weighting, giving more weight to recent values.

## Size Formatting

Format byte sizes as human-readable strings.

```python
from appinfra.size import size_str, size_to_bytes

# Format bytes to string
size_str(1024)  # "1KB"
size_str(1536)  # "1.5KB"
size_str(1048576)  # "1MB"
size_str(500)  # "500B"

# Precise mode (3 decimal places of a unit above bytes)
size_str(1536, precise=True)  # "1.500KB"
size_str(815, precise=True)  # "815B": no part of a byte, a fraction rounded

# SI units (1000-based instead of 1024)
size_str(1500, binary=False)  # "1.5KB"

# A space between the number and its unit
size_str(1536, space=True)  # "1.5 KB"

# Parse size string back to bytes
size_to_bytes("1.5MB")  # 1572864
size_to_bytes("500B")  # 500
size_to_bytes("1GiB")  # 1073741824 (IEC suffixes supported)

# A whole number, or a string of digits, is bytes, since a config value may be either
size_to_bytes(4096)  # 4096
size_to_bytes("4096")  # 4096
size_to_bytes("4096", strict=True)  # raises InvalidSizeError: strict wants a unit
```

`InvalidSizeError` is a `ValueError`; a size `validate_size()` refuses (negative, over 1 EiB)
raises it too.

**Options:**

| Parameter | Default | Description |
|-----------|---------|-------------|
| `precise` | `False` | Show 3 decimal places |
| `binary`  | `True`  | Use 1024-based (binary) vs 1000-based (SI) |
| `space`   | `False` | Put a space between the number and its unit |

**Validation:**

```python
from appinfra.size import validate_size, InvalidSizeError

validate_size(1024)  # True
validate_size(-1)  # False
validate_size("1KB")  # False (not a number)

try:
    size_str(-1)
except InvalidSizeError as e:
    print(f"Invalid: {e}")
```

## YAML Utilities

YAML loading with custom tag support.

```python
from appinfra.yaml import load, load_file, Loader
from pathlib import Path

# Load YAML file with automatic file context for includes
config = load_file("config.yaml")

# Or load from a stream with explicit file context
with open("config.yaml") as f:
    config = load(f, current_file=Path("config.yaml"))
```

### load_file

Convenience wrapper that sets up file context automatically for relative include resolution:

```python
from appinfra.yaml import load_file

# Load with automatic relative path resolution for !include
config = load_file("etc/config.yaml")

# With source tracking
config, sources = load_file("etc/config.yaml", track_sources=True)
```

This is equivalent to:

```python
path = Path("etc/config.yaml")
with open(path) as f:
    config = load(f, current_file=path)
```

### Custom Tags

**`!include`** - Include other YAML files:

```yaml
# Key-level include (as a value)
database: !include "./database.yaml"           # Include entire file
settings: !include "config.yaml#app.settings"  # Include specific section

# Document-level include (merge at root)
!include "./base.yaml"

app_name: myapp
server:
  port: 8080
```

Document-level includes (at column 0) merge included content with the main document. The included
file provides defaults; main document content overrides. Nested includes are supported.

**`!include?`** - Optional include (returns `{}` if file missing):

```yaml
# Key-level optional include
overrides: !include? "./.env.yaml"           # {} if missing
settings: !include? "local.yaml#settings"    # {} if missing

# Document-level optional include
!include? "./local-overrides.yaml"

app_name: myapp
```

Optional includes are useful for environment-specific overrides that don't exist in all deployments.
Unlike `!include`, missing files don't raise errors - they silently return an empty dict.

**`!env`** - Resolve an environment variable, with an optional default:

```yaml
api_key: !env GOOGLE_API_KEY           # Required - raises if unset
timeout: !env TIMEOUT:30               # Falls back to '30' if unset
debug_key: !env? DEBUG_API_KEY         # Optional - None if unset
log_level: !env? LOG_LEVEL:INFO        # Optional with default
```

Resolution consults the loader's `env_overrides` map first (passed by callers like
`Config`), then falls back to `os.environ`. Values are returned as plain strings.

**`!secret`** - Only valid as part of a chain with `!env`:

```yaml
password: !env DB_PASSWORD !secret     # Postfix form
api_key:  !secret !env API_KEY         # Prefix form (equivalent)
token:    !env? TOKEN !secret          # Optional - None if TOKEN unset
```

Both orderings resolve `!env` first, then wrap the resolved value in an
`Envelope` (`appinfra.envelope.Envelope`, also `appinfra.Envelope`) that masks
itself in every string form (`str`, `repr`, `format`, `%`, f-strings all
produce `'***'`). The plaintext is only reachable via `.reveal()`:

```python
from appinfra.yaml import load

config = load(open("app.yaml"), env_overrides={"DB_PASSWORD": "hunter2"})
config["password"]  # Envelope('***')
str(config["password"])  # '***'
f"{config['password']}"  # '***'
config["password"].reveal()  # 'hunter2'  ← only path to plaintext
```

Solo `!secret ${VAR}` raises `yaml.YAMLError` at parse time — the plain-string
result of the old form leaked in logs. Migrate to `!env VAR !secret`.

`Envelope` values survive `!deep !include` merges without coercing back to
plain `str`, so masked secrets loaded from an included file remain masked in
the merged config.

A `${path}` reference to a secret carries its `Envelope`, so the secret
travels to the code that reveals it. Text a secret is spliced into is a secret
as a whole: a database URL built from a secret password loads as an `Envelope`
of the full URL, and `PG` opens it when it creates the engine:

```yaml
dbserver:
  pass: !env DB_PASSWORD !secret
dbs:
  main:
    url: postgresql://app:${dbserver.pass}@db.local:5432/main   # Envelope('***')
```

A value that is not declared `!secret` stays plain text.

**Secrets from other sources.** A secret is wrapped where it enters the
program; nothing detects or masks plaintext after the fact. Outside yaml that
is one call:

```python
token = Envelope(os.environ["API_TOKEN"])  # environment
parser.add_argument("--token", type=Envelope)  # CLI argument
```

An `Envelope` keeps a secret out of logs, prints and config dumps. It does not
hide it in memory: `os.environ`, a database driver holding an open connection,
and the composed text a secret was spliced into keep the plaintext for as long
as they live.

**Taking `str | Envelope`.** `Envelope` is immutable and, like `str(s) is s`,
`Envelope(e)` returns `e` itself. Code that accepts either form normalizes with
the constructor and opens the value with `reveal()`, the only method that
returns plaintext:

```python
from appinfra import Envelope


def connect(dsn: str | Envelope) -> None:
    raw_dsn = Envelope(dsn).reveal()  # str → wrapped, Envelope → same
    ...
```

Any other type raises `TypeError`, `None` included. For a setting that may be
absent, `Envelope.optional(value)` returns `None` for `None` and
`Envelope(value)` otherwise. `copy` and `deepcopy` return the same
`Envelope`. `Envelope` is not a `str` subclass and is unhashable — do not use
as a dict key or set member.

**In a pydantic model.** `Envelope` is a field type of its own, with no
`arbitrary_types_allowed`. A str is wrapped on validation and an `Envelope`
passes through. A python-mode dump keeps the `Envelope`; a JSON dump and the
JSON schema treat it like `pydantic.SecretStr`: the value is written as `'***'`
and cannot be loaded back, and the schema is a `writeOnly` password string.

```python
import os

from pydantic import BaseModel

from appinfra import Envelope


class Settings(BaseModel):
    api_token: Envelope


settings = Settings(api_token=os.environ["API_TOKEN"])
settings.model_dump_json()  # '{"api_token":"***"}'
```

**`!path`** - Resolve paths relative to config file location with tilde expansion:

```yaml
models_dir: !path ../.models       # Resolves to absolute path
data_dir: !path /absolute/path     # Absolute paths unchanged
cache: !path ./cache               # Relative to config file
home_cache: !path ~/.cache/myapp   # Expands ~ to home directory
```

**`!duration`** and **`!size`** - Read a duration as float seconds and a size as int bytes:

```yaml
stop_timeout: !duration 5s         # 5.0
idle_timeout: !duration 1h30m      # 5400.0; units d, h, m, s, ms, μs
retry_delay: !duration 0.25        # 0.25: a number is seconds already
log_buffer: !size 256KB            # 262144: KB is 1024, as KiB is
max_bytes: !size 4096              # 4096: a whole number is bytes already
timeout: !env TIMEOUT !duration    # From the environment; !duration !env TIMEOUT too
limit: !env? LIMIT:1MB !size       # Optional, with a default; None if unset with none
```

A value that is not a duration or a size (`!duration soon`, `!size -1`) raises `yaml.YAMLError`
with its location. Without a tag, `5s` is the string `"5s"`. A `Config` reads an `INFRA_*`
override of a tagged value as the same kind: `INFRA_SVC_TIMEOUT=10s` gives `10.0`, and `null`
clears it.

For a pydantic model, the field types `appinfra.config.Duration` and `appinfra.config.Size`
take a number or a string of their kind, so `"5s"` needs no tag there. `Size` reads `KB` as
1024; pydantic's own `ByteSize` reads it as 1000.

**`!deep`** - Deep merge with YAML merge keys (recursive instead of shallow):

```yaml
# Standard merge (<<: *anchor) does SHALLOW merge - nested dicts replaced entirely
# Deep merge (<<: !deep *anchor) recursively merges nested dicts
# NOTE: !include always deep merges (no !deep prefix needed)

templates:
  defaults: &defaults
    timeout: 30
    options:
      retries: 3
      backoff: 1.5

services:
  api:
    <<: !deep *defaults    # Deep merge
    options:
      cache: true          # options = {retries: 3, backoff: 1.5, cache: true}

  worker:
    <<: *defaults          # Standard shallow merge
    options:
      cache: true          # options = {cache: true} (retries, backoff lost!)
```

**Supported syntaxes:**

```yaml
# Single anchor - use !deep for deep merge
<<: !deep *template

# All items deep merged
<<: !deep [*template_a, *template_b]

# Mixed: shallow for *a, deep for *b
<<: [*behavior, !deep *settings]

# Multiple merge keys (each independent)
<<: *behavior           # shallow
<<: !deep *settings     # deep

# Includes always deep merge (no !deep needed)
<<: !include "./base.yaml"
```

**`!deep !include` (overlay pattern)** - Include where included values win:

```yaml
# Normal !include: document values override included values (inheritance)
# !deep !include: included values override document values (overlay)

config:
  factory: default_backend
  options:
    timeout: 30

<<: !deep !include? "./.env.yaml"  # Overlay wins for conflicts
```

If `.env.yaml` contains `config: {factory: custom_backend}`, the result is
`config.factory == "custom_backend"` (overlay wins), while `config.options.timeout == 30` is
preserved from the document (deep merge preserves nested keys not present in the overlay).

Use this pattern for local config overrides that should take precedence over checked-in defaults.

**User-scoped overlays (`~/…`)** - Includes may reference paths under the user's home directory
(e.g. `~/.myapp.yaml`), but only when the loader has been told to trust the specific file:

```yaml
# etc/myapp.yaml
db:
  host: default-host
  port: 5432
<<: !deep !include? "~/.myapp.yaml"     # merged only if allowlisted
```

```python
from appinfra.config import Config

cfg = Config(
    "etc/myapp.yaml",
    allowed_paths=["~/.myapp.yaml"],  # explicit, per-path grant
)
```

`allowed_paths` is a list of specific files the loader may reach outside `origin`. Each entry
is `~`-expanded and resolved once; an include path bypasses the guard only if it resolves to an
exact match. Allowlisting one file does not permit siblings — any include path not on the list
still hits the guard. Omit `allowed_paths` and a `~/…` include is blocked only when it
resolves outside `origin`.

**`!reset`** - Bypass deep merge for specific keys:

```yaml
# When deep merging, use !reset to completely replace a nested value
# instead of recursively merging it

templates:
  defaults: &defaults
    options:
      retries: 3
      backoff: 1.5
      timeout: 30

services:
  api:
    <<: !deep *defaults
    options:
      cache: true    # Deep merged: {retries: 3, backoff: 1.5, timeout: 30, cache: true}

  worker:
    <<: !deep *defaults
    options: !reset      # Complete replacement: {cache: true}
      cache: true
```

## Path Resolution

Path resolution in configuration files requires the explicit `!path` YAML tag. Without the tag,
paths remain as literal strings:

```yaml
# Config at /app/etc/config.yaml
logging:
  file: ./logs/app.log           # Stays as "./logs/app.log" (literal string)
  resolved: !path ./logs/app.log # Resolved to /app/etc/logs/app.log

cache:
  dir: ~/.cache/myapp            # Stays as "~/.cache/myapp" (literal string)
  resolved: !path ~/.cache/myapp # Expands to /home/user/.cache/myapp
```

```python
from appinfra.config import Config

config = Config.from_path("/app/etc/config.yaml")
print(config.logging.file)  # "./logs/app.log" (literal)
print(config.logging.resolved)  # "/app/etc/logs/app.log" (absolute)
```

**The `!path` tag:**
- Resolves relative paths (`./`, `../`) to absolute paths based on config file location
- Expands tilde (`~`) to the user's home directory
- Leaves absolute paths and URLs unchanged

## Utility Functions

```python
from appinfra.utils import pretty, is_int

# Pretty print data structures
data = {"name": "John", "nested": {"key": "value"}}
print(pretty(data))

# Check if value is integer-like
is_int("123")  # True
is_int("12.3")  # False
```

## Deprecation Decorator

```python
from appinfra.deprecation import deprecated


@deprecated(version="0.2.0", replacement="new_function")
def old_function():
    return "old result"


old_function()  # Warning: old_function is deprecated since 0.2.0
```

## See Also

- [Environment Variables Guide](../guides/environment-variables.md)
- [Configuration examples](../../examples/)
