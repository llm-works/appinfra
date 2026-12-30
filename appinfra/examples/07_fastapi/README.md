# FastAPI Server Integration

HTTP server framework using FastAPI with subprocess isolation and service orchestration.

## Examples

### simple_server.py
An App with a server of one route, which it calls every second, until Ctrl-C. Start here. As any
App, it takes `-l debug`.

```bash
~/.venv/bin/python examples/07_fastapi/simple_server.py
```

### process_server.py
The same with the server in a process of its own, whose route asks the App's process for the answer.
HTTP is served while the App works, and a server that crashes is started again.

```bash
~/.venv/bin/python examples/07_fastapi/process_server.py
```

### workers.py
An App with N uvicorn workers on one port and M workers behind them for the heavy work. It sends
its server some requests, and logs how many processes took them and how many did the work.

| Command | Takes the requests | Does the work |
|---------|--------------------|---------------|
| `workers.py` | 4 uvicorn workers | the same 4 |
| `workers.py -w 1` | 4 uvicorn workers | 1 worker, such as one that holds a large model |
| `workers.py -u 2 -w 6` | 2 uvicorn workers | 6 workers |
| `workers.py --threads -w 4` | 4 uvicorn workers on threads of the App's process | 4 workers |

Add `-l debug` to log which process takes and which does each request.

**Key concepts:**
- `.uvicorn.with_workers(4)` - Each uvicorn worker in a process of its own, the default
- `.uvicorn.with_workers(4, target=Target.LOCAL)` - Each on a thread of the program
- `.subprocess.with_ipc()` - The routes of all of them send to the one `api.inbox`
- `Pool(Scheduler(rt, SchedulerPolicy(max_workers=M)), limit=M)` - The M workers behind it

---

## Features

- **Fluent Builder API** - Chainable configuration
- **Subprocess Isolation** - Server crashes don't affect main process
- **Auto-Restart** - Configurable automatic recovery
- **IPC Queues** - Type-safe request/response communication

## Best Practices

1. **Use subprocess mode for production** - Isolation and auto-restart
2. **Handle graceful shutdown** - Call `server.stop()` on SIGTERM/SIGINT
3. **Configure auto-restart limits** - Prevent infinite restart loops
4. **Use typed dataclasses for IPC** - Clear request/response contracts

## Troubleshooting

### Port already in use
```bash
lsof -i :25442   # simple_server.py; :25443 for process_server.py, :25446 for workers.py
kill -9 <PID>
```

### Subprocess not starting
- Check if uvicorn is installed: `pip install uvicorn`
- Verify multiprocessing spawn method is compatible

### IPC requests not answered
- Check the server was built with `.subprocess.with_ipc()`: without it, `server.inbox` is `None`
- Check the main process takes from `server.inbox` and replies to each key
- Check it replies before the route's timeout (`submit(..., timeout=...)`, default
  `IPCConfig.response_timeout`); `reply()` returns False once the inbox has ended the request.
  True does not confirm the route still waits: a reply that crosses its give-up is dropped in
  the subprocess

## Related Documentation

- [FastAPI API Reference](../../docs/api/fastapi.md) - Complete API documentation
- [Runtime](../../docs/api/runtime.md) - Process tasks, and `Lazy` for values built in the child
- [Main README](../README.md) - Full examples index
