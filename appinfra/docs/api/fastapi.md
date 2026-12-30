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

An app with a [runtime](app-builder.md#runtime-block) runs the server as one of its services
instead, declared on the builder:

```python
def api(lg, config):
    return (
        ServerBuilder(lg, "api")
        .with_port(config.server.port)
        .routes.with_route("/items", items)
        .done()
        .build_service(depends_on=("store",))
    )


app = (
    AppBuilder("myapp")
    .runtime()
    .with_service(Store())
    .with_service(api)
    .done()
    .tools(WaitTool(), main="wait")  # run(): self.app.services.join()
    .build()
)
```

The app starts the server once `store` is ready, and stops it before `store`, on a Ctrl-C too. The
tool only waits. `examples/13_runtime/fastapi_app.py` is a runnable one.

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
    # A subprocess, its routes' requests in server.inbox
    .with_ipc()
    # Run on the application's started Runtime (optional)
    .with_runtime(rt)
    # Log isolation
    .with_log_file("/var/log/api.log")
    # IPC tuning
    .with_response_timeout(30.0)  # Per-request timeout
    .with_max_pending(200)  # Max concurrent requests
    # Bytes of one answer its client may leave unread; None = no limit
    .with_max_unread(4 << 20)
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
(see [runtime](runtime/processes.md#process-tasks)), started with the runtime's start method.
`start_subprocess()` returns once uvicorn has bound its port, and raises `StartError` if the
process ends first, or `StartTimeoutError` (a `StartError` and a `TimeoutError`) if it does not
bind in time. A run that fails is started again under the [restart settings](#restarts); one
that ends cleanly is not, unless it is one of several [workers](#workers). `stop(timeout)` calls
off a restart not made yet, stops the task, and kills a process still running at the timeout.
Without `with_runtime()`, `start_subprocess()` starts a runtime of the server's own, which `stop()`
stops; with one, `stop()` leaves the runtime running.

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
`server.is_running`, and `server.processes`, a `TaskProcess` for each [worker](#workers) running
now (see [runtime](runtime/processes.md#process-tasks)): the pid of one is `process.detail().pid`.
A restart runs a new process, so read them when needed. An interrupt (SIGINT) reaching the
server's process ends it cleanly, without a restart unless it is one of several workers.

### Restarts

For a server in a subprocess, and for one run as a [service](#the-server-as-a-service):

```python
server = (
    ServerBuilder(lg, "myapi")
    .with_auto_restart(True)  # Restart a run that fails (the default)
    .with_restart_delay(2.0)
    .with_max_restarts(10)  # In a row; 0 = no limit
    # Seconds each run has to serve from its start, app build included, else
    # it counts as a failure; a Lazy factory that never returns is bounded on
    # the first run only, by start_subprocess()
    .with_start_timeout(60.0)
    .subprocess.with_ipc()
    .done()
    .build()
)
```

### The server as a service

`build_service()` makes a service in place of a `Server`, for an app's `with_service()` or for
`Services.spawn()` (see [service](service.md)). The `Services` starts, restarts and stops it as any
other:

```python
api = (
    ServerBuilder(lg, "api")
    .with_port(8000)
    .routes.with_route("/items", items)
    .done()
    .build_service(depends_on=("store",))
)
services.spawn(api)
services.wait_ready("api", timeout=30.0)
```

- It has the builder's name, and is ready once it serves. `depends_on` names the services its
  routes need: it starts once they are ready, and is stopped before them.
- It runs on a thread of the program, so its routes share the program's objects. uvicorn's own log
  lines, such as each request's, go to the console, not to the program's log handlers.
- With `.subprocess.with_ipc()` it runs in a process of its own. The routes' requests come to
  `api.inbox`, which outlives a restart. In an app, build it in the tool's `run()` then, and spawn
  it on `self.app.services`: a function given to `with_service()` is called again for each restart,
  and would make a new inbox.
- With several [workers](#workers) it is still one service, which runs them: what depends on it
  starts once all of them serve. They need a `stop_share` of 1.0 for the time to stop it has.
- A stop while it starts cancels the startup callbacks. Work one has put on a thread
  (`asyncio.to_thread()`) cannot be cancelled: the stop waits for it, up to its timeout.
- A configuration it cannot serve by raises `ConfigError` in `build_service()`.
- It does not report its port, so it needs a fixed one: nothing tells which one port 0 became.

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

A lifespan yields nothing, or a mapping, which becomes `request.state`. Any other value fails the
startup.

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
failure as its cause. An exception or sent callback that fails after the app failed, or a shutdown
callback after the startup failed, leaves the first error to propagate, with its failure added as a
note, and the others still run. Startup and shutdown callbacks combine with `with_lifespan()`:
startup callbacks run inside the lifespan (`after_lifespan=False`: before it), shutdown callbacks
after it, even when a startup callback inside it failed. One registered with `after_lifespan=False`
that fails ends the startup before the lifespan enters: no shutdown callback runs.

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

Wrap such values in [`Lazy`](runtime/processes.md#lazy) to defer construction to the child process:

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
[`appinfra.runtime.Lazy`](runtime/processes.md#lazy) for the full contract.

### Uvicorn Configuration

Access via `.uvicorn`:

```python
server = (
    ServerBuilder(lg, "myapi")
    .uvicorn.with_workers(4)  # see Workers
    .with_log_level("info")
    .with_access_log(True)
    .with_ssl("/path/to/key.pem", "/path/to/cert.pem")
    .with_timeout_keep_alive(30)
    .with_timeout_graceful_shutdown(3)  # see Subprocess Shutdown
    .with_limit_concurrency(100)
    .with_limit_max_requests(1000)
    .with_backlog(4096)
    # Or bulk config
    .with_config(UvicornConfig(...))
    .done()
    .build()
)
```

### Workers

`with_workers(N)`, or `workers: N` in the config, serves one port by N uvicorn workers. Each is a
service of its own, `api-1` to `api-N` for a service named `api`, in a process of its own as
uvicorn's workers are. `start()`, `start_subprocess()` and `build_service()` all run them.

| Load | Setup |
|------|-------|
| One uvicorn keeps up | the default, one worker |
| Routes that compute | `with_workers(4)`: four processes, four requests computed at a time |
| Routes that share the program's objects | `with_workers(4, target=Target.LOCAL)`: four threads of the program, each with an event loop of its own. Computing, they are no faster than one |
| Heavy work for a number of workers of its own, such as one that holds a large model | `with_workers(4)` and `.subprocess.with_ipc()`: every worker's routes send to the one `server.inbox`, and the program has a [`Pool`](runtime/scopes.md#pool) of M workers do what comes to it |

`examples/07_fastapi/workers.py` runs the last three, for any N and M.

- The server is ready, and `start_subprocess()` returns, once all of them serve. If one does not
  come up at first, the start fails and none is left running.
- A worker that ends is started again while the others serve: after a crash, and after a clean end
  too, such as at `limit_max_requests`. The [restart settings](#restarts) count for each. One with
  no restart left is given up; the server ends once the last one is.
- From two workers on, unless on threads, the routes share nothing with the program: a module's
  variable it sets is not set for them, an object it passes them arrives as a copy, and neither
  raises an error. They reach the program by IPC.
- Counted for each worker, so N times as much for the server: the limits of `with_rate_limiter()`,
  `limit_concurrency`, `limit_max_requests` and IPC's `max_pending`. Startup and shutdown callbacks
  run in each.
- `server.stop(timeout)` gives each worker the whole timeout. A stop of the `Services` or runtime
  they run in, as an app's shutdown is, leaves less to each level down (see
  [A cancel's timeout](runtime/stopping.md#a-cancels-timeout)), and the workers are one level
  further down than a single server: at the defaults an open request is cut off after 1 s instead
  of `timeout_graceful_shutdown`'s 2 s, and its worker killed. A `stop_share` of 1.0 leaves them the
  time a single server has.
- Threads with IPC, fewer workers than 1, or another target raise `ConfigError`.

An app with a server of several workers among its services sets it in its config:

```yaml
runtime:
  default:
    stop_share: 1.0
```

## Server

Runtime server instance returned by `ServerBuilder.build()`.

```python
server = ServerBuilder(lg, "myapi").build()

# Properties
server.name  # Server name
server.config  # ApiConfig
server.app  # An app to test against, built on first access; each start serves its own
server.is_subprocess_mode  # True with IPC, or several workers in processes
server.inbox  # A runtime Inbox: requests by key, answered from any thread (with IPC)
server.port  # Port served on; in subprocess mode, the current run's (its first socket's)
server.processes  # TaskProcess of each worker running now (subprocess mode)
server.is_running  # True while one of them is alive, or worker threads serve

# Methods
server.start()  # Blocking; subprocess mode: until it ends for good, raising its failure
server.start_subprocess()  # Start the subprocess, or the workers (returns once serving)
server.stop()  # Stop what start_subprocess() started
```

`start()` in the caller's process raises `StartError` if the server does not come up: its port is
taken, say, or a startup callback fails. Its cause is the error behind it: the bind's `OSError`, or
what the app's startup raised. "server started" is logged once it listens, with the port it bound.
It can run on a thread, but `stop()` does not end it there, and nothing starts it again after a
failure: for a server beside a program's other work, use
[`build_service()`](#the-server-as-a-service).

### Subprocess Shutdown

The server subprocess exits when:

- `server.stop()` stops the subprocess's task. A subprocess still running after `timeout`
  (default 5s) gets SIGKILL; `stop()` waits up to the runtime's `kill_timeout` (default 1s) more for
  it to exit, and raises `TimeoutError` if it has not. It can take up to 1s more to stop the
  server's follower of its runs.
- The parent process exits, including by SIGKILL. The subprocess checks for this every 0.1s, so an
  orphaned server releases its port instead of running on.
- It receives SIGTERM or SIGINT (uvicorn's own signal handling). After SIGINT it ends cleanly and
  is not restarted, unless it is one of several workers.

Handlers waiting in `ipc.submit()` or `ipc.stream()` do not hold the shutdown for the response
timeout. A stop and the parent's death both stop the subprocess's run, failing their wait at once
with `StoppedError` (from `appinfra.runtime`); a call still out on a dead parent's link fails with
`ClosedError` (from `appinfra.runtime.chan`). Unhandled, either becomes a 500; an exception
handler can map it to another status such as 503.

As it shuts down, in either mode, uvicorn accepts no more requests. Those open have
`UvicornConfig.timeout_graceful_shutdown` seconds to end, 2 by default; it then cancels them and
runs the shutdown callbacks. For longer responses raise it, and `stop()`'s `timeout` with it, which
is to leave time for the callbacks. A runtime shut down with the server still running gives the
subprocess less, 2.9s by default: see [A cancel's timeout](runtime/stopping.md#a-cancels-timeout).
With `None` there is no limit: one client that stops reading holds the shutdown until `stop()` kills
the subprocess, its callbacks not run, or in in-process mode for as long as it stays connected.

## IPCChannel

Async IPC for FastAPI route handlers to communicate with the main process, which takes each request
from `server.inbox`, a runtime [`Inbox`](runtime/channels.md#inbox), and replies to it by its key.
Messages need no ids.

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
request too, and `RuntimeError` when `max_pending` requests are already in flight. A request given
up still counts until the main process has confirmed or dropped it: with the main process stuck,
`RuntimeError` follows once `max_pending` have timed out. A request the main process failed
(`inbox.fail(key, error)`) raises that error, from `submit()` and from `stream()`. Both raise
`StoppedError` once the server is being stopped, unless their next value has come already: what was
replied before a stop still reaches its client, within the
[time open requests have](#subprocess-shutdown).

`submit()` takes one reply, the first. One that gives up, timed out or cancelled, ends its request:
`inbox.gone(key)` is set, and a later reply returns `False`.

### Streaming Responses

`stream()` yields each value the main process replies with, up to and including its final one, the
first not replied with `final=False`. Return it in an `IPCStreamingResponse`, which closes it as
the response ends, its client gone included: the main process's replies to it return `False` from
then on, instead of sending values nobody reads. Starlette's `StreamingResponse` leaves it open
until it is garbage collected, and the main process goes on replying to it until then. A stream
that fails raises in the route: its response is broken off, and does not end as if it were whole.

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

### Slow Clients

What a client has not read yet waits in the subprocess. A value is sent, whatever its size, while
less than `IPCConfig.max_unread` bytes of its request's answer wait there (16 MB by default, `None`
for no limit). `inbox.reply()` does not wait for a client: a value with more to come that finds that
much unread ends the request. The client gets what was sent, then its response is broken off;
`reply()` returns `False`, and `inbox.gone(key)` is set. A client that reads slowly thus holds up
neither the thread that replies nor any other request, and the memory it takes is bounded, by the
limit and the size of single values.

A producer that is to wait for a slow client instead gives a timeout: `inbox.reply(key, value,
final=False, timeout=30.0)` waits up to 30 s for room, then ends the request and raises
`TimeoutError`. That holds up its thread, so it is for a producer with a thread per stream;
`inbox.areply()` waits in a coroutine. The final value always goes, so a single reply may be of any
size.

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
  `stream()` raises. The exception must pickle, and its class be importable in both processes; in
  place of one that does not pickle, the route gets a `RuntimeError` naming it.
- Both may be called from any thread or event loop, and neither waits, but for a `reply()` given a
  timeout (see [Slow Clients](#slow-clients)). A value that does not pickle raises from `reply()`,
  and the request goes on.
- Both return `False` once the request has ended: a final reply or a failure was sent, its route
  gave up on it, its client went or read too slowly, or the subprocess run it came from ended.
- `inbox.gone(key)` is a `StopSignal` set as its route or client goes, for work that is to end then
  without a reply to find out by.

The key is one the inbox issues (1, 2, ...), or, with `.subprocess.with_reply_key()`, one the
request carries, such as its id: code that only has a reply in hand then replies by the id in it.
Such a key must never repeat, however long the server runs: one the route makes, such as a uuid4,
never one a client chose. A request with the key of one still pending is refused: its route gets a
`ValueError`.

One thread can serve many requests at once, streaming each as its values are ready:

```python
from appinfra.runtime import ChanClosedError, Inbox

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
        except ChanClosedError:
            return
        for chunk in engine.step():  # a chunk for each stream, with its request's id
            if chunk.error:
                inbox.fail(chunk.id, GenerationError(chunk.error))
            elif not inbox.reply(chunk.id, chunk, final=chunk.is_final):
                engine.cancel(chunk.id)  # its client has gone, or stopped reading
```

A worker that answers one request at a time iterates the inbox:

```python
def run_worker(inbox: Inbox) -> None:
    """Answer each request in turn; ends once the inbox is closed."""
    for key, request in inbox:
        try:
            result = do_inference(request.prompt, request.max_tokens)
            # In the try as well: it raises if the result does not pickle
            inbox.reply(key, WorkResponse(result=result))
        except Exception as e:
            inbox.reply(key, WorkResponse(result="", error=str(e)))
```

`inbox.close()` ends the loops once the requests already sent are taken; those taken can still be
replied to. Every run of the subprocess sends to the same inbox: after a restart the loop goes on as
it was, and the requests of the run that ended, or of a stopped server, have ended.
`inbox.pending_count` counts the requests taken and not ended.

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

`examples/07_fastapi/process_server.py` is a small one that runs as it is.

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
    response_timeout=60.0,  # Default timeout (when no IPC)
    log_file="/var/log/api.log",  # Subprocess log file
    # In a subprocess or as a service
    auto_restart=True,  # Restart a run that fails
    restart_delay=1.0,  # Delay before restart
    max_restarts=5,  # Max restarts (0=unlimited)
    start_timeout=30.0,  # Seconds each run has to serve, app build included
    # Nested configs
    uvicorn=UvicornConfig(...),
    ipc=IPCConfig(...),  # IPC's settings; with_ipc() turns it on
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
    workers=1,  # uvicorn workers on the port; 2 or more run in processes
    timeout_keep_alive=5,  # Keep-alive timeout
    timeout_graceful_shutdown=2,  # Seconds open requests have at shutdown; None = no limit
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
    max_unread=16 << 20,  # Bytes a client may leave unread; None = no limit
)
```

In YAML, under `ipc:`, `max_unread` takes a size: `max_unread: !size 16MB`. `response_timeout`,
`max_pending` and `max_unread` are the limits of `server.inbox`, an
[`InboxConfig`](runtime/channels.md#inbox)'s: one that is not a positive number raises `ConfigError`
from `build()`.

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
