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

    # Main process answers each request by the key it came under
    try:
        for key, request in server.inbox:
            server.inbox.reply(key, process(request))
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
    # IPC (required for subprocess mode): server.inbox
    .with_ipc()
    # Run on the application's started Runtime (optional)
    .with_runtime(rt)
    # Auto-restart on crash
    .with_auto_restart(True)
    .with_restart_delay(2.0)
    .with_max_restarts(10)
    # Seconds each run has to serve from its start, app build included, else
    # it counts as a failure; a Lazy factory that never returns is bounded on
    # the first run only, by start_subprocess()
    .with_start_timeout(60.0)
    # Log isolation
    .with_log_file("/var/log/api.log")
    # IPC tuning
    .with_response_timeout(30.0)  # Per-request timeout
    .with_max_pending(200)  # Max concurrent requests
    # Unread values a stream's reply Chan holds; None = unbounded
    .with_reply_capacity(64)
    .with_reply_key(lambda request: request.id)  # Reply by a key the request carries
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

The current run is read live: `server.port` (with port 0, the one the OS picked; the first
socket's where the host resolves to several addresses, each bound on a port of its own),
`server.pid`, `server.is_running`, and `server.process`, the run's `TaskProcess` (see
[runtime](runtime.md)). A restart runs a new process, so read them when needed. An interrupt
(SIGINT) reaching the server's process ends it cleanly, without a restart.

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


async def log_response(request, sent):
    logger.info(
        f"{request.url} {sent.status_code} {sent.size} B in {sent.seconds:.3f} s"
    )


server = (
    ServerBuilder(lg, "myapi")
    .with_on_request(log_request)
    .with_on_response(add_headers)
    .with_on_response_sent(log_response)
    .with_on_exception(log_error)
    .build()
)
```

`with_on_response_sent` callbacks only see responses: each gets a `SentResponse`, with the status,
the headers, the body's size, the seconds from the request to the response's end, and `complete`,
false when the response ended before its last body message (the client gone, or the app failed).
They run once the response has ended, streamed ones included, and cost a request almost nothing.
The request body is not readable there: by then the server reports the client gone, and
`request.body()` raises. They do not see the response to an unhandled error: Starlette sends that
500, or what a handler registered for `Exception` or 500 returns, past all of the app's middleware.
`with_on_exception` callbacks see those the route raises; one raised by middleware or a response
callback neither kind sees.

A `with_on_response` callback can change or replace the response, which costs each request a task
and a channel the body passes through: a few times the cost of a plain FastAPI route. To only look
at responses, use `with_on_response_sent`.

A body a `with_on_request` callback reads with `request.body()` or `.json()` is replayed to the
route, which can read it again. A `with_on_response` callback can read a body the route read only
if a request callback read it first.

#### Execution Order

Request, response and exception callbacks run **inside** custom middleware (added via
`routes.with_middleware()`), so they have access to state set by that middleware. Sent callbacks
run **outside** the middleware added through the builder, so they see the response as the client
got it, a rate limiter's 429 included, but for the response to an unhandled error:

```
Request flow:  sent callbacks → custom middleware → CORS → request callbacks → route handler
Response flow: route handler → response callbacks → CORS → custom middleware → sent callbacks
```

An exception callback sees the route's unhandled errors, a stream's that fails after its response
started included, and not a failing response callback's.

Due to Starlette's LIFO (Last In, First Out) middleware ordering, custom middleware (added last)
runs first on requests. This allows request callbacks to access authentication state, user context,
or other values injected by your middleware.

#### Error Handling

A callback that fails raises `CallbackError`, a `RuntimeError` naming the callback, with the
failure as its cause. An exception or sent callback that fails after the app failed leaves the
app's error to propagate, with its failure added as a note, and the others still run. Startup and
shutdown callbacks combine with `with_lifespan()`: startup callbacks run inside the lifespan
(`after_lifespan=False`: before it), shutdown callbacks after it, even when a startup callback
inside it failed. One registered with `after_lifespan=False` that fails ends the startup before
the lifespan enters: no shutdown callback runs.

### Logger Access in Subprocess Mode

In subprocess mode, the logger is on **`app.state.lg`**, set when the app is built. Route handlers
and middleware reach it through the request, as `request.app.state.lg`.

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
        request.app.state.lg.error("request timeout", extra={"error": str(e)})
        return JSONResponse({"error": "timeout"}, status_code=504)
```

#### Custom Middleware

```python
from starlette.middleware.base import BaseHTTPMiddleware


class TraceMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        lg = request.app.state.lg
        if lg and request.url.path.startswith("/v1/"):
            lg.trace("request", extra={"path": request.url.path})
        return await call_next(request)


# Register via builder
server = ServerBuilder(lg, "api").routes.with_middleware(TraceMiddleware).done().build()
```

### Exception Handlers in Subprocess Mode

Exception handlers containing `Logger` instances cannot be used directly in subprocess mode because
`Logger` cannot be pickled: `start_subprocess()` raises `StartError` naming the pickling error. Use
the `ExceptionHandler` base class to handle Logger serialization automatically:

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

For custom implementations, implement the `LoggerInjectable` protocol (`set_logger()` method) and
handle `__getstate__`/`__setstate__` yourself. Any object given to the builder that implements it,
not only an exception handler, gets the subprocess Logger.

### Nested Closures in Subprocess Mode

The server's process is a process task: its arguments, the builder's calls among them, are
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

Every builder call accepts `Callable | Lazy` (including `with_router`, `with_middleware`,
`with_on_startup`, `with_on_shutdown`, `with_lifespan`, `with_on_request`, `with_on_response`,
`with_on_response_sent`, `with_on_exception`, `with_exception_handler`, and `with_rate_limiter`).
The child replays the builder's calls on its own FastAPI app, running each factory first, so the
closure never pickles.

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
    .with_timeout_graceful_shutdown(2)  # see Subprocess Shutdown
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
server.inbox  # Inbox: requests by key, replied to from any thread (subprocess mode)
server.port  # Port served on; in subprocess mode, the current run's (its first socket's)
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
  it to exit, and raises `TimeoutError` if it has not. It can take up to 1s more to stop the
  server's follower of its runs.
- The parent process exits, including by SIGKILL. The subprocess checks for this every 0.1s, so an
  orphaned server releases its port instead of running on.
- It receives SIGTERM or SIGINT (uvicorn's own signal handling). After SIGINT it ends cleanly and
  is not restarted.

Handlers waiting in `ipc.submit()` or `ipc.stream()` do not hold the shutdown for the response
timeout. A stop and the parent's death both stop the subprocess's run, failing their wait at once
with `StoppedError` (from `appinfra.runtime`); a call still out on a dead parent's link fails with
`ClosedError` (from `appinfra.runtime.chan`). Unhandled, either becomes a 500; an exception
handler can map it to another status such as 503.

uvicorn waits for open requests before it runs the shutdown callbacks, by default without a limit:
one client that stops reading holds it until `stop()` kills the subprocess, and the callbacks do not
run. `UvicornConfig.timeout_graceful_shutdown`, uvicorn's own setting, limits that wait in seconds;
set it below `stop()`'s `timeout`, with time left for the callbacks. A runtime shut down with the
server still running gives the subprocess less, 2.9s by default: see
[A cancel's timeout](runtime.md#a-cancels-timeout).

## IPCChannel

Async IPC for FastAPI route handlers to communicate with the main process, which takes each
request from `server.inbox` and replies to it by its key. Messages need no ids.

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
request too, and `RuntimeError` when `max_pending` requests are already in flight. A request the
main process failed (`inbox.fail(key, error)`) raises that error, from `submit()` and from
`stream()`.

`submit()` takes one reply: the first the main process sends ends the request, whatever its
`final`. It goes back as a `ChanReply` answer, one message with no round trip. A `submit()` that
gives up, timed out or cancelled, tells the main process so: once `inbox.recv()` has taken that,
the request has ended. A reply sent before then is dropped in the subprocess. The give-up is best
effort: with the requests Chan full it is dropped, and the request stays until its reply.

### Streaming Responses

`stream()` yields each value the main process replies with, up to and including its final one, the
first not replied with `final=False`. Each stream has a reply Chan of its own, closed once the
stream is closed; the main process's replies to it return False from then on, instead of sending
values nobody reads. Return it in an `IPCStreamingResponse`, which closes it as the response ends,
its client gone included. Starlette's `StreamingResponse` leaves it open until it is garbage
collected, and the main process goes on replying to it until then. A stream the main process ends
before its final value, a failure whose error does not pickle say, raises `ClosedError` in the
route: its response does not end as if it were whole.

```python
from appinfra.app.fastapi import IPCStreamingResponse


async def stream_handler(request: Request):
    ipc: IPCChannel = request.app.state.ipc_channel
    return IPCStreamingResponse(ipc.stream(WorkRequest(prompt="...")))
```

A body that changes each value wraps the stream in `contextlib.aclosing()`, so that closing the
body closes the stream too:

```python
from contextlib import aclosing


async def sse_handler(request: Request):
    ipc: IPCChannel = request.app.state.ipc_channel

    async def events():
        async with aclosing(ipc.stream(WorkRequest(prompt="..."))) as chunks:
            async for chunk in chunks:
                yield f"data: {chunk}\n\n"

    return IPCStreamingResponse(events(), media_type="text/event-stream")
```

### Reply Capacity

Each stream's reply Chan, in the subprocess, holds up to `IPCConfig.reply_capacity` values (64 by
default) that its route has not read yet. `inbox.reply()` does not wait for room there: a value
that finds the reply Chan full is kept in the main process, with those after it for that request,
and sent in order once there is room. `inbox.recv()` sends what is kept as it waits for a request,
every 10 ms while there is any; a main process that is not in `recv()` calls `inbox.flush()`. A
client that reads slowly thus holds up neither the thread that replies nor any other request.

Memory: a request holds up to `reply_capacity` values in the subprocess and, past that, whatever
its producer replies with and its client has not read, in the main process, without a bound. Both
are freed when the request ends: with its final reply sent, or once its client has gone, which a
flush finds, or a reply while nothing is kept for the request. `inbox.kept(key)` counts the values
kept for a request: a producer of unbounded streams for clients that may stall bounds them with
it, ending a request past a limit of its own with `inbox.fail()`.

Throughput: each stream value is a round trip to the subprocess, made one at a time across all
streams, so more producer threads do not stream more values. A `submit()` reply is one message.

## IPC Pattern Guide

Complete guide to implementing the subprocess IPC pattern.

### Message Protocol

Messages are plain picklable values, with no fields required by the framework: the key each request
comes under in the main process is what routes its replies back.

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
from appinfra.app.fastapi import IPCStreamingResponse


@router.post("/stream")
async def stream(body: GenerateRequest, request: Request):
    ipc = request.app.state.ipc_channel
    work_request = WorkRequest(prompt=body.prompt, max_tokens=body.max_tokens)
    return IPCStreamingResponse(ipc.stream(work_request), media_type="text/plain")
```

### Main Process Loop

The main process takes each request from `server.inbox` under a key, and replies to it by that key:

- `inbox.reply(key, value)` sends a value and ends the request. A stream passes `final=False`
  with every value but its last: the route's `stream()` ends after the final one, and its
  `submit()` returns the first value.
- `inbox.fail(key, error)` ends the request with an exception, which the route's `submit()` or
  `stream()` raises. The exception must pickle, and its class be importable in both processes.
- Both may be called from any thread but an event loop's, where they raise `RuntimeError`, as
  `recv()` and `flush()` do: a stream value waits for the subprocess to take it. Neither waits
  for a client (see [Reply Capacity](#reply-capacity)). A stream value must pickle on its own,
  with no Chan in it: one that does not raises from `reply()`, and the stream goes on.
- Both return False once the request has ended: a final reply or a failure was sent, its route
  gave up on it or its client went, or the subprocess run it came from ended. A producer stops
  working on that request then.

The key is one the inbox issues (1, 2, ...), or, with `.subprocess.with_reply_key()`, one the
request carries, such as its id: code that only has a reply in hand then replies by the id in it.
A key must be unique to each request: one the route makes, such as a uuid4, never one a client
chose. The inbox does not check it: a key used twice gives undefined behaviour.

One thread can serve many requests at once, streaming each as its values are ready:

```python
from appinfra.app.fastapi import Inbox
from appinfra.runtime.chan import ClosedError

# Built with .subprocess.with_ipc().with_reply_key(lambda request: request.id)


def run_engine(inbox: Inbox, engine: Engine) -> None:
    """Take requests as they come, and step every stream in flight; ends once
    the inbox is closed."""
    while True:
        try:
            _, request = inbox.recv(timeout=0 if engine.busy else None)
            engine.add(request)
        except TimeoutError:
            pass  # none waiting: step the streams in flight
        except ClosedError:
            return
        for chunk in engine.step():  # a chunk for each stream, with its request's id
            if chunk.error:
                inbox.fail(chunk.id, GenerationError(chunk.error))
            elif not inbox.reply(chunk.id, chunk, final=chunk.is_final):
                engine.cancel(chunk.id)  # its client has gone: stop generating
```

A worker that answers one request at a time iterates the inbox:

```python
def run_worker(inbox: Inbox) -> None:
    """Answer each request in turn; ends once the inbox is closed."""
    for key, request in inbox:
        try:
            response = WorkResponse(
                result=do_inference(request.prompt, request.max_tokens)
            )
        except Exception as e:
            response = WorkResponse(result="", error=str(e))
        inbox.reply(key, response)
```

`inbox.close()` ends the loops once the requests already sent are taken; those taken can still be
replied to, and `inbox.flush()` sends what is kept for them. Every run of the subprocess sends to
the same inbox: after a restart the loop goes on as it was, and the requests of the run that ended,
or of a stopped server, have ended. `inbox.pending_count` counts the requests taken and not ended.

### Complete Example

```python
from appinfra.app.fastapi import ServerBuilder
from appinfra.log import Logger

# router and run_worker as above, at module scope: the server's process
# imports them


def main() -> None:
    # Build server with IPC (the builder makes server.inbox)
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
        run_worker(server.inbox)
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
    start_timeout=30.0,  # Seconds each run has to serve, app build included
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
    timeout_graceful_shutdown=None,  # Seconds to wait for open requests at shutdown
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
    max_pending=100,  # Max pending requests
    enable_health_reporting=True,  # IPC status in health endpoint
    reply_capacity=64,  # Unread values a stream's reply Chan holds; None = unbounded
)
```

## Architecture

```
┌─────────────────┐   server.inbox    ┌──────────────────┐
│   Main Process  │ ◄──────────────── │   FastAPI        │
│                 │  (key, request)   │   Subprocess     │
│  - Heavy compute│ ────────────────► │                  │
│  - ML inference │   inbox.reply()   │  - HTTP handling │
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
