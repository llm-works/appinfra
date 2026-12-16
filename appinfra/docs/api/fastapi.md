# FastAPI Server Framework

Production-ready FastAPI + Uvicorn server framework with subprocess isolation and Chan-based IPC.

## Installation

```bash
pip install appinfra[fastapi]
```

## Quick Start

### Simple Server (Direct Mode)

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.log import Logger


async def health():
    return {"status": "ok"}


lg = Logger("myapi")
server = (
    ServerBuilder(lg, "myapi")
    .with_port(8000)
    .routes.with_route("/health", health)
    .done()
    .build()
)

server.start()  # Blocking
```

### Subprocess Mode with IPC

For CPU-intensive work, run the API server in a subprocess while the main process handles
computation:

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.log import Logger
from appinfra.runtime.chan import ClosedError

# health and process at module scope: the server's process imports them


def main() -> None:
    lg = Logger("worker-api")
    server = (
        ServerBuilder(lg, "worker-api")
        .with_port(8000)
        .routes.with_route("/health", health)
        .done()
        .subprocess.with_ipc()
        .with_auto_restart(True)
        .done()
        .build()
    )

    server.start_subprocess()  # Non-blocking: returns once the server serves

    # Main process answers each request on the Chan it came with
    try:
        for request, reply in server.requests:
            response = process(request)
            try:
                reply.send(response)
            except ClosedError:
                pass  # the route stopped waiting for it
    finally:
        server.stop()


if __name__ == "__main__":  # the server's process imports this module again
    main()
```

**Note:** The Logger is required for queue-based subprocess logging. The subprocess inherits the
main process log level, so exception handlers using `self._lg` log at the correct level.

### Serving from an AppBuilder app

Build the server inside a tool's `run()`, where the tool's logger and the app's config exist:

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.tools.base import Tool, ToolConfig


class ServeTool(Tool):
    def __init__(self) -> None:
        super().__init__(
            config=ToolConfig(name="serve", help_text="Start the HTTP server")
        )

    def run(self, **kwargs) -> int:
        server = (
            ServerBuilder(self.lg, "myapi")
            .with_port(self.app.config.server.port)
            .build()
        )
        try:
            server.start()
        except KeyboardInterrupt:
            server.stop()
            return 130
        return 0
```

## ServerBuilder

Fluent builder for configuring FastAPI servers.

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.app.fastapi.config import ApiConfig
from appinfra.log import Logger

lg = Logger("myapi")
server = (
    ServerBuilder(lg, "myapi")
    # Server binding
    .with_host("0.0.0.0")
    .with_port(8000)
    # OpenAPI metadata
    .with_title("My API")
    .with_description("API description")
    .with_version("1.0.0")
    # Timeouts
    .with_timeout(30.0)
    # Bulk configuration
    .with_config(ApiConfig(...))
    # Serve /docs, /redoc and /openapi.json (off by default)
    .with_docs()
    .build()
)
```

### API Docs and OpenAPI Schema

The Swagger UI (`/docs`, with `/docs/oauth2-redirect`), ReDoc (`/redoc`) and the
OpenAPI schema (`/openapi.json`) are not served by default: the schema lists every
route, including internal and token-protected ones. `with_docs()` serves all three at
FastAPI's default paths; `with_docs(False)` drops them again. For other paths, set
`docs_url`, `redoc_url` and `openapi_url` on `ApiConfig`, where `None` drops a route.
Both docs pages load the schema, so they need `openapi_url` set to render.

### Route Configuration

Access via `.routes`:

```python
server = (
    ServerBuilder(lg, "myapi")
    .routes
    # Simple route
    .with_route("/health", health_handler)
    # Route with methods
    .with_route("/data", data_handler, methods=["POST", "PUT"])
    # Include a router
    .with_router(api_router, prefix="/api/v1", tags=["v1"])
    # CORS
    .with_cors(
        origins=["http://localhost:3000"],
        allow_credentials=True,
        allow_methods=["GET", "POST"],
    )
    # Middleware
    .with_middleware(CustomMiddleware, timeout=30)
    # Exception handlers
    .with_exception_handler(ValueError, error_handler)
    .done()
    .build()
)
```

### Subprocess Configuration

Access via `.subprocess`:

```python
from appinfra.app.fastapi.config import IPCConfig

server = (
    ServerBuilder(lg, "myapi")
    .subprocess
    # IPC (required for subprocess mode): server.requests
    .with_ipc()
    # Run on the application's started Runtime (optional)
    .with_runtime(rt)
    # Auto-restart on crash
    .with_auto_restart(True)
    .with_restart_delay(2.0)
    .with_max_restarts(10)
    # Log isolation
    .with_log_file("/var/log/api.log")
    # IPC tuning
    .with_response_timeout(30.0)  # Per-request timeout
    .with_max_pending(200)  # Max concurrent requests; the requests Chan's capacity
    .with_reply_capacity(64)  # Unread values a reply Chan holds; None = unbounded
    .with_health_reporting(True)  # Include IPC in health endpoint
    # Or bulk config
    .with_config(IPCConfig(...))
    .done()
    .build()
)
```

#### The runtime the server runs in

In subprocess mode the server runs uvicorn as a process task of an `appinfra.runtime.Runtime`
(see [runtime](runtime.md#processes)), started with the runtime's start method.
`start_subprocess()` returns once uvicorn has bound its port, and raises `StartError` if the
process ends first, or `StartTimeoutError` (a `StartError` and a `TimeoutError`) if it does not
bind in time. A run that fails is started again under the restart settings above; one
that ends cleanly is not. `stop(timeout)` calls off a restart not made yet, stops the task, and
kills a process still running at the timeout. Without `with_runtime()`, `start_subprocess()`
starts a runtime of the server's own, which `stop()` stops; with one, `stop()` leaves the
runtime running.

A server started from inside a runtime task runs on once that task ends, until `stop()` or its
runtime's shutdown. A stop of a task blocked in `start()` stops the server. An application starts
it in its startup hooks and stops it in its shutdown hooks, where it lives as long as the
application.

`start_subprocess()`, `start()` in subprocess mode, and `stop()` block their caller, so in a
coroutine each raises `RuntimeError` before it starts or stops anything. There, run it with
`await asyncio.to_thread(server.stop)`.

The server's process imports the main module again, so a script builds and starts the
server under `if __name__ == "__main__":`; its handlers stay at module scope, where that import
finds them. Unguarded, the import reaches `start_subprocess()` again and multiprocessing refuses
it with `RuntimeError`.

`with_ipc()` makes the queues from `appinfra.runtime.process_context()`, the context the
process starts in. Anything else shared with the server's process, such as a `Value` read by a
lifecycle callback, must come from that context too: one from another context fails in the child
with `RuntimeError: A SemLock created in a fork context is being shared with a process in a spawn
context`.

The current run is read live: `server.port` (with port 0, the one the OS picked), `server.pid`,
`server.is_running`, and `server.process`, the run's `TaskProcess` (see [runtime](runtime.md)). A
restart runs a new process, so read them when needed. An interrupt (SIGINT) reaching the server's
process ends it cleanly, without a restart.

### Rate Limiting

Add per-IP or global rate limiting via `with_rate_limiter()`. Uses a raw ASGI middleware (not
BaseHTTPMiddleware) for correct behavior with streaming and background tasks.

```python
from appinfra.app.fastapi.ratelimit import TokenBucketLimiter

server = (
    ServerBuilder(lg, "myapi")
    .with_rate_limiter(
        TokenBucketLimiter(rate="60/min", burst=10),
        exempt_paths=["/health"],
    )
    .routes.with_route("/health", health)
    .done()
    .build()
)
```

**TokenBucketLimiter options:**

| Option | Description |
|--------|-------------|
| `rate` | Max requests per window. String (`"60/min"`) or int (requires `window`). |
| `window` | Window in seconds (default: 60). Ignored when rate is a string. |
| `burst` | Max burst capacity (default: same as rate). |
| `proxy_header` | Header for real client IP (e.g., `"X-Forwarded-For"`, `"CF-Connecting-IP"`). |
| `key_func` | Custom key extraction: `Callable[[scope], str]`. Overrides proxy_header. |
| `stale_ttl` | Seconds before idle entries are cleaned up (default: window * 2). |

**Multiple limiters** can be chained. Each runs independently - first to deny wins:

```python
server = (
    ServerBuilder(lg, "myapi")
    # Global: 1000 req/min across all clients
    .with_rate_limiter(
        TokenBucketLimiter(rate="1000/min", key_func=lambda s: "global"),
        exempt_paths=["/health"],
    )
    # Per-IP: 60 req/min per client
    .with_rate_limiter(
        TokenBucketLimiter(rate="60/min"),
        exempt_paths=["/health"],
    )
    .build()
)
```

Denied requests receive a `429 Too Many Requests` response with `Retry-After` header. Allowed
responses include `X-RateLimit-Limit` and `X-RateLimit-Remaining` headers.

### Lifecycle Callbacks

Register callbacks for application lifecycle events:

```python
from contextlib import asynccontextmanager


# Startup/shutdown callbacks
async def init_db(app):
    app.state.db = await create_db_pool()


async def close_db(app):
    await app.state.db.close()


server = (
    ServerBuilder(lg, "myapi")
    .with_on_startup(init_db, name="init_db")
    .with_on_shutdown(close_db, name="close_db")
    .build()
)
```

Or use FastAPI's modern lifespan pattern:

```python
@asynccontextmanager
async def lifespan(app):
    # Startup
    app.state.db = await create_db_pool()
    yield
    # Shutdown
    await app.state.db.close()


server = ServerBuilder(lg, "myapi").with_lifespan(lifespan).build()
```

**Note:** Using both `with_lifespan()` and startup/shutdown callbacks raises `ConfigError` at build
time. Choose one approach: either use a lifespan context manager or individual callbacks.

#### Request/Response Callbacks

Run callbacks on every request:

```python
async def log_request(request):
    logger.info(f"{request.method} {request.url}")


async def add_headers(request, response):
    response.headers["X-Request-ID"] = str(uuid4())
    return response  # Must return response


async def log_error(request, exc):
    logger.error(f"Error handling {request.url}: {exc}")


server = (
    ServerBuilder(lg, "myapi")
    .with_on_request(log_request)
    .with_on_response(add_headers)
    .with_on_exception(log_error)
    .build()
)
```

**Note:** Due to BaseHTTPMiddleware limitations, reading the request body in `with_on_request`
callbacks (via `request.body()` or `request.json()`) will prevent the route handler from reading it
again. For body access, use custom middleware via `routes.with_middleware()` instead.

#### Execution Order

Request/response callbacks run **inside** custom middleware (added via `routes.with_middleware()`).
This means callbacks have access to state set by your middleware:

```
Request flow:  custom middleware → CORS → request callbacks → route handler
Response flow: route handler → response callbacks → CORS → custom middleware
```

Due to Starlette's LIFO (Last In, First Out) middleware ordering, custom middleware (added last)
runs first on requests. This allows request callbacks to access authentication state, user context,
or other values injected by your middleware.

#### Error Handling

- **Startup failures:** Raises `CallbackError` with callback name for debugging
- **Shutdown failures:** Logs error (if logger available), then raises `CallbackError`
- **Configuration conflicts:** Using both `with_lifespan()` and startup/shutdown callbacks raises
  `ConfigError` at build time

### Logger Access in Subprocess Mode

In subprocess mode, the logger is stored on **`app.state.lg`** at startup and accessed differently
depending on context:

- **`app.state.lg`** - App-scoped logger, set at startup. Middleware accesses this via
  `request.app.state.lg` since they receive a request object.
- **`request.state.lg`** - Per-request copy, set by middleware. Use in **route handlers**.

#### Route Handlers

```python
from fastapi import Request
from starlette.responses import JSONResponse


@router.post("/process")
async def process(request: Request):
    try:
        result = await do_work()
        return {"result": result}
    except TimeoutError as e:
        request.state.lg.error("request timeout", extra={"error": str(e)})
        return JSONResponse({"error": "timeout"}, status_code=504)
```

#### Custom Middleware

Middleware runs before the logger injection middleware, so `request.state.lg` is not yet set.
Use `request.app.state.lg` instead:

```python
from starlette.middleware.base import BaseHTTPMiddleware


class TraceMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        lg = request.app.state.lg  # Use app.state, not request.state
        if lg and request.url.path.startswith("/v1/"):
            lg.trace("request", extra={"path": request.url.path})
        return await call_next(request)


# Register via builder
server = ServerBuilder(lg, "api").routes.with_middleware(TraceMiddleware).done().build()
```

**Why the difference?** Due to Starlette's middleware ordering (LIFO), custom middleware added via
`with_middleware()` runs before the logger injection middleware. The logger is stored on
`app.state.lg` at startup, making it immediately available to all middleware.

### Exception Handlers in Subprocess Mode

Exception handlers containing `Logger` instances cannot be used directly in subprocess mode because
`Logger` cannot be pickled. Build-time validation will raise `ConfigError` if an unpicklable
handler is detected. Use the `ExceptionHandler` base class to handle Logger serialization
automatically:

```python
from appinfra.app.fastapi import ServerBuilder, ExceptionHandler
from appinfra.log import Logger
from starlette.responses import JSONResponse


class TimeoutHandler(ExceptionHandler):
    async def handle(self, request, exc: TimeoutError):
        # self._lg is automatically injected after unpickling
        self._lg.warning("request timeout", extra={"path": str(request.url.path)})
        return JSONResponse({"error": "timeout"}, status_code=504)


lg = Logger("api")
server = (
    ServerBuilder(lg, "api")
    .routes.with_exception_handler(TimeoutError, TimeoutHandler(lg))
    .done()
    .subprocess.with_ipc()
    .done()
    .build()
)
```

**How it works:**
1. `ExceptionHandler.__getstate__()` strips Logger during pickle (subprocess spawn)
2. Framework calls `set_logger()` with subprocess Logger after unpickling
3. Handler's `handle()` method can use `self._lg` normally

**Build-time validation:** If a handler cannot be pickled and doesn't implement `LoggerInjectable`,
`build()` raises `RuntimeError` with guidance on how to fix it.

For custom implementations, implement the `LoggerInjectable` protocol (`set_logger()` method) and
handle `__getstate__`/`__setstate__` yourself.

### Nested Closures in Subprocess Mode

The server's process is a process task: its arguments, and the definitions they hold, are
pickled as it starts. Route handlers, routers, middleware, callbacks —
anything constructed via a nested function or local class — cannot cross that boundary: the
pickle protocol rejects any callable whose qualname contains `<locals>`.

Wrap such values in [`Lazy`](runtime.md#lazy) to defer construction to the child process:

```python
from appinfra.app.fastapi import ServerBuilder, Lazy


# In myapp/routes.py (module-level, importable by qualname)
def build_health(config):
    async def health():
        return {"ready": config.ready_flag.value}

    return health


# Wire site
server = (
    ServerBuilder(lg, "api")
    .routes.with_route("/health", Lazy("myapp.routes:build_health", HealthConfig(...)))
    .done()
    .subprocess.with_ipc()
    .done()
    .build()
)
```

Every FastAPI definition accepts `Callable | Lazy` (including `with_router`, `with_middleware`,
`with_on_startup`, `with_on_shutdown`, `with_lifespan`, `with_on_request`, `with_on_response`,
`with_on_exception`, `with_exception_handler`, and `with_rate_limiter`). The factory runs in the
child during `FastAPIAdapter.build()`, so the closure never pickles.

**Unsupported:** parent state created *after* subprocess spawn (e.g. an `mp.Value` shared
post-spawn) cannot cross `spawn` at all — `Lazy` is not a workaround for that. See
[`appinfra.runtime.Lazy`](runtime.md#lazy) for the full contract.

### Uvicorn Configuration

Access via `.uvicorn`:

```python
server = (
    ServerBuilder(lg, "myapi")
    .uvicorn.with_workers(1)  # subprocess mode requires 1
    .with_log_level("info")
    .with_access_log(True)
    .with_ssl("/path/to/key.pem", "/path/to/cert.pem")
    .with_timeout_keep_alive(30)
    .with_limit_concurrency(100)
    .with_limit_max_requests(1000)
    .with_backlog(4096)
    # Or bulk config
    .with_config(UvicornConfig(...))
    .done()
    .build()
)
```

Subprocess mode requires `workers=1`: uvicorn runs multiple workers only from an import string,
and the subprocess passes it the built app. Other values make `start_subprocess()` raise
`ConfigError` before any process starts.

## Server

Runtime server instance returned by `ServerBuilder.build()`.

```python
server = ServerBuilder(lg, "myapi").build()

# Properties
server.name  # Server name
server.config  # ApiConfig
server.app  # FastAPI instance (built on first access)
server.is_subprocess_mode  # True if IPC is configured
server.requests  # Chan of (request, reply Chan), homed here (subprocess mode)
server.port  # Port served on; in subprocess mode, the one the current run bound
server.process  # Current run's TaskProcess, or None (subprocess mode)
server.pid  # Current run's pid, or None (subprocess mode)
server.is_running  # True while the current run's subprocess is alive

# Methods
server.start()  # Blocking; subprocess mode: until it ends for good, raising its failure
server.start_subprocess()  # Start in subprocess (non-blocking, returns once serving)
server.stop()  # Stop subprocess
```

### Subprocess Shutdown

The server subprocess exits when:

- `server.stop()` stops the subprocess's task. A subprocess still running after `timeout`
  (default 5s) gets SIGKILL; `stop()` waits up to the runtime's `kill_timeout` (default 1s) more for
  it to exit, and raises `TimeoutError` if it has not.
- The parent process exits, including by SIGKILL. The subprocess checks for this every 0.1s, so an
  orphaned server releases its port instead of running on.
- It receives SIGTERM or SIGINT (uvicorn's own signal handling). After SIGINT it ends cleanly and
  is not restarted.

Handlers waiting in `ipc.submit()` or `ipc.stream()` do not hold the shutdown for the response
timeout. A stop and the parent's death both stop the subprocess's run, failing their wait at once
with `StoppedError` (from `appinfra.runtime`); a call still out on a dead parent's link fails with
`ClosedError` (from `appinfra.runtime.chan`). Unhandled, either becomes a 500; an exception
handler can map it to another status such as 503.

## IPCChannel

Async IPC for FastAPI route handlers to communicate with the main process. Each request goes to
the main process on `server.requests`, a Chan homed there, together with a reply Chan made
in the subprocess; the main process answers on that reply Chan. No ids, no polling.

```python
from fastapi import Request


async def process_handler(request: Request):
    ipc: IPCChannel = request.app.state.ipc_channel

    # Any value that pickles; the reply is whatever the main process sends back
    return await ipc.submit(
        WorkRequest(data="..."),
        timeout=30.0,  # Optional, defaults to config
    )
```

`submit()` raises `TimeoutError` when no reply comes within the timeout, which covers sending the
request too, and `RuntimeError` when `max_pending` requests are already in flight. A reply Chan is
closed once its handler stops waiting, so the main process `send()`ing after that gets
`ClosedError` instead of sending a value nobody reads.

### Streaming Responses

`stream()` yields each value the main process sends on the reply Chan, until the main process closes
it:

```python
from fastapi.responses import StreamingResponse


async def stream_handler(request: Request):
    ipc: IPCChannel = request.app.state.ipc_channel

    async def generate():
        async for chunk in ipc.stream(WorkRequest(prompt="...")):
            yield chunk

    return StreamingResponse(generate())
```

### Reply Capacity

Each reply Chan holds up to `IPCConfig.reply_capacity` values (64 by default) that its route has
not read yet. The reply Chan lives in the subprocess, so the main process holds a proxy of it: every
`send()` waits for the subprocess's answer, and also for room once the route falls that far behind.
A main process that must not wait for a slow client sends with `timeout=0`, and handles
`TimeoutError`: keep the value for later, or give up on the stream. With `reply_capacity=None`
the reply Chan is unbounded, and the main process can `post()` values without waiting at all
(`post()` raises `TypeError` on a bounded reply Chan, so a main process that posts needs `None`); a
client that stops reading then leaves the values it has not read in the subprocess's memory, as
many as the main process sends. A `post()` is not answered, so one to a reply Chan its route has
closed is dropped without an error: a main process that posts, and must stop once the route has
gone, `send()`s now and then (`ClosedError` once it has gone), or learns of the disconnect its
own way.

Memory: each reply Chan holds up to `reply_capacity` values, and keeps those its route did not read
after the route stops, until the main process lets go of the reply Chan. The bound is
`reply_capacity` values per request in flight (at most `max_pending`) and per reply Chan the main
process still holds; dropping a reply Chan once its stream is over, or once a `send()` raised
`ClosedError`, frees its values. With `reply_capacity=None` a reply Chan has no bound: it holds
what the main process posts and its route has not read.

Values the main process sends or posts on a reply Chan before it closes the reply Chan reach the
route before the close, so the stream ends after its last value.

## IPC Pattern Guide

Complete guide to implementing the subprocess IPC pattern.

### Message Protocol

Messages are plain picklable values, with no fields required by the framework: the reply Chan that
travels with each request is what routes its answer back.

```python
from dataclasses import dataclass


@dataclass
class WorkRequest:
    prompt: str
    max_tokens: int


@dataclass
class WorkResponse:
    result: str
    error: str | None = None
```

### Handler Pattern

Handlers access IPCChannel via `request.app.state.ipc_channel`:

```python
from fastapi import APIRouter, Request, HTTPException

router = APIRouter()


@router.post("/generate")
async def generate(body: GenerateRequest, request: Request):
    ipc = request.app.state.ipc_channel
    work_request = WorkRequest(prompt=body.prompt, max_tokens=body.max_tokens)

    # Submit and wait for response
    response = await ipc.submit(work_request, timeout=60.0)

    if response.error:
        raise HTTPException(status_code=500, detail=response.error)
    return {"result": response.result}
```

For streaming responses:

```python
from fastapi.responses import StreamingResponse


@router.post("/stream")
async def stream(body: GenerateRequest, request: Request):
    ipc = request.app.state.ipc_channel
    work_request = WorkRequest(prompt=body.prompt, max_tokens=body.max_tokens)

    async def generate():
        async for chunk in ipc.stream(work_request):
            yield chunk

    return StreamingResponse(generate(), media_type="text/plain")
```

### Main Process Loop

The main process receives each request with its reply Chan, and answers there:

```python
from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError


def run_worker(requests: Chan) -> None:
    """Main process worker loop: ends once the requests Chan is closed."""
    for request, reply in requests:
        try:
            response = WorkResponse(
                result=do_inference(request.prompt, request.max_tokens)
            )
        except Exception as e:
            response = WorkResponse(result="", error=str(e))
        try:
            reply.send(response, timeout=5.0)
        except ClosedError:
            pass  # the handler stopped waiting: timed out, or its server ended


def run_stream_worker(requests: Chan) -> None:
    """For stream(): any number of values, then close() ends the stream."""
    for request, reply in requests:
        try:
            for token in generate_tokens(request.prompt):
                reply.send(token, timeout=5.0)
        except ClosedError:
            pass  # the route stopped reading: stop generating
        finally:
            reply.close()  # ends the stream; a no-op once closed
```

Every run of the subprocess sends to the same `server.requests`: after a restart the loop goes on
as it was, and a reply to a request from a run that died raises `ClosedError`.

### Complete Example

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.log import Logger

# router and run_worker as above, at module scope: the server's process
# imports them


def main() -> None:
    # Build server with IPC (the builder makes server.requests)
    lg = Logger("worker-api")
    server = (
        ServerBuilder(lg, "worker-api")
        .with_port(8000)
        .subprocess.with_ipc()
        .with_response_timeout(60.0)
        .with_auto_restart(True)
        .done()
        .routes.with_router(router)  # Router with /generate, /stream endpoints
        .done()
        .build()
    )

    # Start server subprocess (non-blocking)
    server.start_subprocess()

    # Main process handles compute-intensive work
    try:
        run_worker(server.requests)
    finally:
        server.stop()


if __name__ == "__main__":
    main()
```

See `examples/07_fastapi/fastapi_server.py` for a complete working implementation.

## Configuration Classes

### ApiConfig

Main server configuration:

```python
from appinfra.app.fastapi import ApiConfig, UvicornConfig, IPCConfig

config = ApiConfig(
    # Server binding
    host="0.0.0.0",  # Bind address
    port=8000,  # Bind port
    # OpenAPI metadata
    title="My API",  # API title
    description="...",  # API description
    version="1.0.0",  # API version
    # Subprocess settings
    response_timeout=60.0,  # Default timeout (when no IPC)
    log_file="/var/log/api.log",  # Subprocess log file
    auto_restart=True,  # Restart on crash
    restart_delay=1.0,  # Delay before restart
    max_restarts=5,  # Max restarts (0=unlimited)
    # Nested configs
    uvicorn=UvicornConfig(...),
    ipc=IPCConfig(...),  # None = direct mode
    # FastAPI's native OpenTelemetry options, over appinfra's default
    telemetry={"tracing": False},
)
```

`telemetry` is passed to `FastAPI(telemetry=...)`: `tracing`, `metrics`, `logs` and
`operation_spans` switch FastAPI's own spans, metrics and log records. A mapping given goes over
appinfra's default, `logs` off: on opentelemetry-api 1.46 FastAPI's log records fail every request
with `TypeError`. An option neither names keeps FastAPI's default. FastAPI before 0.142 has no
native telemetry: there, a `telemetry` other than appinfra's default raises `ConfigError` when
the app is built, or in subprocess mode before the subprocess starts.

### UvicornConfig

Uvicorn server settings:

```python
from appinfra.app.fastapi import UvicornConfig

config = UvicornConfig(
    workers=4,  # Worker processes
    timeout_keep_alive=5,  # Keep-alive timeout
    limit_concurrency=None,  # Max concurrent connections
    limit_max_requests=None,  # Max requests per worker
    backlog=2048,  # Socket backlog
    log_level="warning",  # Log level
    access_log=False,  # Access logging
    ssl_keyfile=None,  # SSL key path
    ssl_certfile=None,  # SSL cert path
)
```

### IPCConfig

IPC behavior settings:

```python
from appinfra.app.fastapi import IPCConfig

config = IPCConfig(
    response_timeout=60.0,  # Default request timeout
    max_pending=100,  # Max pending requests; the requests Chan's capacity
    enable_health_reporting=True,  # IPC status in health endpoint
    reply_capacity=64,  # Unread values a reply Chan holds; None = unbounded
)
```

## Architecture

```
┌─────────────────┐  server.requests  ┌──────────────────┐
│   Main Process  │ ◄──────────────── │   FastAPI        │
│                 │ (request, reply)  │   Subprocess     │
│  - Heavy compute│ ────────────────► │                  │
│  - ML inference │   reply.send()    │  - HTTP handling │
│  - Data loading │                   │  - Routing       │
└─────────────────┘                   │  - Validation    │
                                      └──────────────────┘
```

**Why subprocess isolation?**

- Python GIL: CPU-bound work in main process doesn't block HTTP handling
- Memory isolation: API server crashes don't affect main process
- Auto-restart: Server recovers from crashes automatically
- Log isolation: Separate log files for debugging

## See Also

- [Application Framework](app.md) - Core application classes
- [AppBuilder](app-builder.md) - Fluent builder API
