# Network

TCP and HTTP server components for building network services with background processing.

## Overview

The network module provides server infrastructure for applications that need to serve HTTP requests
while performing background tasks. Supports single-process and multiprocessing modes with ticker
integration.

**Use cases:**
- Web APIs with periodic data updates
- Monitoring services with health checks
- Data processing servers with background workers

## TCPServer

Main server class with flexible execution modes.

```python
class TCPServer:
    def __init__(
        self,
        lg: Logger,
        port: int,
        handler: HTTPRequestHandler,
        ticker: Ticker | None = None,
    ): ...

    def run(self) -> int: ...
```

**Parameters:**

| Parameter | Description |
|-----------|-------------|
| `lg` | Logger instance for server operations |
| `port` | Port number to listen on |
| `handler` | Request handler instance |
| `ticker` | Optional ticker for background processing |

**Execution Modes:**

- **Single-process mode** (no ticker): Runs everything in current process, uses threading
- **Multiprocessing mode** (with ticker): Runs ticker in separate process for better isolation

## HTTPRequestHandler

Base class for handling HTTP requests.

```python
class HTTPRequestHandler:
    def do_GET(self, instance) -> None: ...
    def do_HEAD(self, instance) -> None: ...
    def do_POST(self, instance) -> None: ...
```

The `instance` parameter is the actual request handler with access to:
- `instance.send_response(code)` - Send HTTP status
- `instance.send_header(name, value)` - Send header
- `instance.end_headers()` - End header section
- `instance.wfile` - Output stream for response body
- `instance.rfile` - Input stream for request body
- `instance.headers` - Request headers

## Basic HTTP Server

```python
from appinfra.net import TCPServer, HTTPRequestHandler
from appinfra.log import LoggingBuilder


class MyHandler(HTTPRequestHandler):
    def do_GET(self, instance):
        instance.send_response(200)
        instance.send_header("Content-type", "text/html")
        instance.end_headers()
        instance.wfile.write(b"Hello, World!")


logger = LoggingBuilder("server").with_level("info").with_console_handler().build()
server = TCPServer(logger, 8080, MyHandler())
server.run()
```

## Server with Background Ticker

Combine HTTP serving with periodic background tasks:

```python
from appinfra.net import TCPServer, HTTPRequestHandler
from appinfra.time import Ticker, TickerHandler
import json


class MyTickerHandler(Ticker, TickerHandler, HTTPRequestHandler):
    def __init__(self, lg):
        self._lg = lg
        Ticker.__init__(self, self, secs=5)  # Tick every 5 seconds

    def ticker_start(self, *args, **kwargs):
        """Initialize shared state for multiprocessing."""
        # Extract manager from positional args (passed by TCPServer in multiprocessing mode)
        manager = args[0] if args else kwargs.get("manager")
        if manager is not None:
            # Multiprocessing mode - use manager for shared state
            self._lock = manager.Lock()
            self._state = manager.dict()
            self._state["ticks"] = 0
        else:
            # Single-process mode - use threading
            import threading

            self._lock = threading.Lock()
            self._state = {"ticks": 0}

    def ticker_tick(self):
        """Handle periodic background tasks."""
        with self._lock:
            self._state["ticks"] += 1
            ticks = self._state["ticks"]
        self._lg.info(f"Background task executed (tick {ticks})")

    def do_GET(self, instance):
        """Handle HTTP requests."""
        with self._lock:
            ticks = self._state["ticks"]
        instance.send_response(200)
        instance.send_header("Content-type", "application/json")
        instance.end_headers()
        instance.wfile.write(json.dumps({"status": "ok", "ticks": ticks}).encode())


# Create and run server with ticker
handler = MyTickerHandler(logger)
server = TCPServer(logger, 8080, handler, handler)
server.run()  # Runs in multiprocessing mode
```

**Mode Selection:**

- Multiprocessing mode is automatically used when a `Ticker` instance is passed to `TCPServer`
- Single-process mode is used when `ticker=None`
- The `manager` parameter in `ticker_start` is `None` in single-process mode and a
  `multiprocessing.Manager()` instance in multiprocessing mode
- Inheritance order matters for MRO: `Ticker, TickerHandler, HTTPRequestHandler`

## REST API Example

```python
import json


class ApiHandler(HTTPRequestHandler):
    def do_GET(self, instance):
        """Handle GET requests."""
        instance.send_response(200)
        instance.send_header("Content-type", "application/json")
        instance.end_headers()
        instance.wfile.write(b'{"message": "Hello, World!"}')

    def do_POST(self, instance):
        """Handle POST requests."""
        if "Content-Length" not in instance.headers:
            instance.send_response(411)  # Length Required
            instance.end_headers()
            return

        content_length = int(instance.headers["Content-Length"])
        post_data = instance.rfile.read(content_length)

        # Process post_data...
        data = json.loads(post_data)

        instance.send_response(200)
        instance.send_header("Content-type", "application/json")
        instance.end_headers()
        instance.wfile.write(b'{"status": "processed"}')
```

## Addresses

Whether a `host:port` reaches a given listener, compared by resolved IP rather than by host
spelling. A service that is also a client of a configured upstream uses it to refuse an upstream
that is itself.

```python
from appinfra.net import is_local_ip, reaches_listener, resolve_ips

resolve_ips("localhost")  # {"127.0.0.1", "::1"}; empty if it does not resolve
is_local_ip("10.0.0.5")  # True if it can be bound: an address of this machine
# True if gpu-box is this machine
reaches_listener("gpu-box", 8000, bind_host="0.0.0.0", bind_port=8000)
```

`resolve_ips()` gives a scoped IPv6 address, such as a link-local one, as `ip%index`
(`fe80::1234%2`), with the interface's index, not its name.

`reaches_listener(host, port, *, bind_host, bind_port, dual_stack=False)` takes the port actually
bound, not 0. A bind to `0.0.0.0` answers on every local IPv4 address, `::` on every local IPv6
address, `""` on both; any other bind host only on the addresses it resolves to. A `::` listener
with `IPV6_V6ONLY` off (`socket.create_server(..., dualstack_ipv6=True)`) answers IPv4 as well:
pass `dual_stack=True`. asyncio, and so uvicorn, binds `::` IPv6-only. A connect to `0.0.0.0` or
`::` reaches the loopback of its IP version (`127.0.0.1`, `::1`).

The FastAPI `Server` applies it to each address and port its run bound, as its sockets report them
(on port 0, a host that resolves to several addresses gets a port for each):
`server.is_own_address(host, port)`. With port 0 configured, it raises `RuntimeError` while no
run has reported the port the OS picked: before a run serves, between a crash and its restart, and
always in in-process mode (`start()` without IPC), where `is_own_address` does not support port 0.
Both block on name resolution; in a coroutine, `Server.is_own_address` is refused (use
`asyncio.to_thread`). A host that does not resolve reaches nothing.

### What the check covers

It answers for this machine's own network stack, by address:

- loopback addresses, and connects to `0.0.0.0` or `::`
- wildcard binds by IP version, and `::` with `dual_stack`
- IPv4-mapped IPv6 addresses (`::ffff:127.0.0.1` is `127.0.0.1`)
- host names that resolve to an address of this machine
- any spelling of a numeric address (`0:0:0:0:0:0:0:0` is `::`)
- scoped IPv6 addresses, compared with their interface

It does not see past that stack, and answers by address alone in these cases:

- `ip_nonlocal_bind`: `is_local_ip()` probes by binding a socket, so with it set any address
  counts as local
- network namespaces: a container's `127.0.0.1` is not the host's, and a listener in another
  namespace is not seen
- proxies, NAT and port forwarding: an address that forwards to the listener does not count as
  reaching it
- `Server.port` with several sockets: on port 0, a host with several addresses gets a port for
  each, and `port` gives the first socket's; `is_own_address` checks them all

## Exception Classes

```python
from appinfra.net import (
    ServerError,  # Base exception for server errors
    ServerStartupError,  # Server failed to start
    ServerShutdownError,  # Server failed to shutdown gracefully
    HandlerError,  # Request handler error
)
```

**Error Handling:**

```python
from appinfra.net import TCPServer, ServerStartupError

try:
    server = TCPServer(logger, 8080, handler)
    server.run()
except ServerStartupError as e:
    logger.error(f"Failed to start server: {e}")
```

## Thread Safety

- **Single-process mode**: Uses threading for concurrent request handling
- **Multiprocessing mode**: Uses `multiprocessing.Manager()` for shared state between processes
- **Request handling**: Each request is handled in its own thread/process context

## Graceful Shutdown

The server handles shutdown signals (SIGTERM, SIGINT) for clean resource cleanup:

```python
server = TCPServer(logger, 8080, handler)
# Server runs until interrupted
exit_code = server.run()
# Resources are cleaned up automatically
```

## Integration with AppBuilder

For FastAPI-style applications, use the FastAPI integration instead:

```python
from appinfra.app.fastapi import ServerBuilder

server = ServerBuilder(lg, "api").with_port(8000).build()
```

See [FastAPI Integration](fastapi.md) for subprocess-based FastAPI servers.

## See Also

- [FastAPI Integration](fastapi.md) - FastAPI with subprocess isolation
- [Time & Scheduling](time.md) - Ticker for background tasks
- [Application Framework](app.md) - Full application lifecycle
