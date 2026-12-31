# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

For API stability guarantees and deprecation policy, see
[API Stability Policy](appinfra/docs/guides/api-stability.md).

## [Unreleased]

### Added
- `appinfra.net.reaches_listener(host, port, *, bind_host, bind_port, dual_stack=False)`:
  whether an address reaches a given listener, compared by resolved IP (with `resolve_ips()` and
  `is_local_ip()`); the FastAPI `Server` offers it for itself as `is_own_address(host, port)`.
- YAML tags `!duration` (float seconds) and `!size` (int bytes, KB = 1024), chainable with `!env`
  (`!env VAR !duration`); an `INFRA_*` override of a tagged value is read as its kind. The
  pydantic field types `appinfra.config.Duration` and `Size` take a number or such a string.
- `delta_str(..., space=True)` and `size_str(..., space=True)`: a space between each number and
  its unit (`"1 h 1 m 1 s"`, `"27 μs"`, `"1.5 KB"`); `delta_to_secs()` reads that form too, as
  `size_to_bytes()` already did.
- `After(spawner, promise)`: a gate in front of a spawner, as a `Pool` is; each task spawned
  through it is pending, holding no thread, slot or worker, until the promise is settled, and
  ends stopped without its call if the promise fails.
- `Task.ended()`: a context manager giving a `Promise` of the task's `TaskDone`, so any holder of
  the handle can `select()` its end with other waits, not only the spawner through `done=`.
- `await this_task().call(fn, *args)`: calls a plain or an async function as part of the task, a
  plain one on a thread, so code that runs callables of either kind is written once.
  `@sync_lane` marks an async function doing its work so: one thread for its calls, and on a
  `Scheduler` it counts toward `max_threads`.
- `APPINFRA_DEV_CHECK_INLINE_FAILURES`: `make check.all` prints each failed check's cause below
  the summary, as `make check` does, for runs whose `.build/check/` logs are out of reach.
- `appinfra.service`, rebuilt on `appinfra.runtime`: each service is a task (`ServiceTask`), run
  where the runtime's `default_target` says, ready as its `run()` begins or on its `ready()`.
  `Services`, itself a task, keeps names unique, starts a service once those in its `depends_on`
  are ready (pending until then, on no worker; `DependencyError` if one ends first) and stops it
  before them. A start takes as long as it takes; a wait on it has a timeout of its own, and
  neither a restart policy nor a warning covers one that never finishes.
- `services.spawn(service, target=..., restart=RestartPolicy(...))`: a `Services` restarts a
  service as its policy says, each run under its name, which `services.wait_ready(name)` follows;
  `spawn()` also takes a factory, for a new service per run, `services.remove(name)` ends one for
  good, and `Target.ISOLATED` runs it in a process of its own.
- `Service.retire()`: a service ends itself for good, from its run or another thread. It sets
  `stopping`, and the service is not restarted, whatever its `RestartPolicy` and however it ends.
- `Chan.post(value)`: send on an unbounded channel without waiting, from any thread or event loop,
  a channel of another process included. There the value is not answered: one the home has closed
  for, or cannot unpickle, is dropped without telling the sender. A bounded channel raises
  `TypeError`.
- `Chan.flush()`: on a channel of another process, wait until what was posted is written to the
  link, so that it arrives though the sender's process then dies.
- `Inbox`, in `appinfra.runtime`: requests from any process, each answered by its key with one value
  or a stream, from any thread or event loop. It tells when a caller has left, and limits what a
  slow one leaves unread. `Factory.inbox()` reads its limits from a runtime section.
- `ServerBuilder.build_service()`: a FastAPI server as a service, for an App's
  `runtime().with_service()` or a `Services`, on a thread or, with IPC, in a subprocess.
- A FastAPI server runs the `workers` configured, on one port: `.uvicorn.with_workers(4)` in
  processes, `target=Target.LOCAL` on threads. Each is restarted on its own while the others serve.
  Before, a server with more than one did not start.
- `Services.tasks`: the services' runs still running.
- `IPCConfig.max_unread` (`with_max_unread()`, 16 MB): the bytes of one answer a FastAPI client may
  leave unread before its request is ended; `None` for no limit.
- `IPCStreamingResponse` (in `appinfra.app.fastapi`): a `StreamingResponse` for an `ipc.stream()`
  that closes it as the response ends, its client gone included.
- `Task.cancel(timeout)` and `Scope.cancel(timeout)` kill what still runs once `timeout` has run
  out, and reach the tasks of the scopes a task owns, each level down given a share of it
  (`ReducedTimeout`, by default 0.7) or the same (`FlatTimeout`), in other processes too;
  `Shutdown` is the protocol of either, and of a `Runtime`.
- A `TimeoutPolicy` carries a `kill_timeout` (the config's unless given), and `ReducedTimeout`
  gives a level down its share for timeout and `kill_timeout` together: they fit within that
  share, which leaves its owner the rest of its timeout.
- `TimeoutPolicy.give(ctx)`, for a policy of one's own: the seconds one task has in all, from its
  `TimeoutContext`: its name, kind, level, what is beneath it, its owner's time, and the config's
  values the cancel overrides.
- Runtime config `stop_share` (0.7): the share a cancel given seconds, or nothing, hands each
  level down.
- `Task.state`, a `TaskState`: whether a task is pending, running or stopping, or how it
  ended (succeeded, failed, stopped, lost, or ended where the outcome is not told), read from its
  handle without waiting.
- `Scope(..., task_type=)`: each task of the scope is an object of a `Task` subclass, so a layer
  built on tasks hands out the task itself with its own state on it. Each process its tasks run in
  makes its own objects of the class, fields at their defaults; for a task run in another process,
  or a scope made in a task of a scope that runs in one, the class is defined at module level, or
  a spawn raises `TypeError`.
- `Scope.on_cancel(cancel)`, for a subclass to override: says when each task of the scope is told
  of a cancel, with `ScopeCancel.hold(task, below=...)` and `tell(task)`, so tasks can stop in an
  order. A task held gets no more time: the runtime still ends it at its deadline.
- `Task.wait_accepted(timeout, stop=)` and `await task.accepted` wait until a task is placed where
  it runs: at once for a task of the runtime, once a worker has it for a `Scheduler`'s, and once
  the main runtime has placed it for one a process task's child asked for.
- `pgserver.bind` sets the host address the port of the local dev server (`make pg.server.up`,
  `appinfra pg up`) listens on. `pgserver.pass`, set through `INFRA_PGSERVER_PASS`, makes the
  server require that password on its port; it takes effect on the next start, existing volumes
  included.
- `appinfra.cas.Vector`: a list of object ids stored in shared, content-defined chunks, so each
  new version (append, splice, `assign` of a whole list) stores about what changed; `diff`
  between versions. Stores must accept the new `vector` object type; `Object.links()` may report
  `None` (any type) for a vector's elements. See `docs/api/cas.md`.
- `Repo.batch()` stores several objects with one lock hold and one link lookup, through the new
  `Store.object_types` and `Store.write_objects`; their defaults loop over the single-object calls.
- `appinfra.runtime`, Go-style concurrency: `Runtime.spawn()` runs a function as a task on a
  shared event loop, a thread of its own or a child process (an async function too), a peer of
  the task that spawned it; `this_task()`, `StopSignal` (a task's stop, `this_task().stop`, which
  ends the channel waits given it as `stop=`),
  `@uninterrupted` (an async function a stop does not cancel: it has its signal alone),
  `Task.kill()` (the hard stop of a process or an async function that did not comply with its
  stop; one still running after it, as a thread is, is declared lost, `Task.lost`: it has
  ended for the runtime, with a `TaskLostError`, and is left running),
  `Runtime.cancel()`, `kill()` and `join()` (a runtime on the `Shutdown` protocol, as a task
  and a scope are: `join()` waits for the tasks, then closes the runtime; a `with Runtime(...)`
  block ends with `cancel().join()`; `ajoin()` and `async with` in a coroutine), `Chan`
  and `select()` (a `Chan` crosses into process tasks, also from one to another, its values
  copied only as they cross; `Chan(n, process=False)` stays local), `Latest` (the newest
  value, read and waited on by any number of readers), `Chan.call()` (sends a request and
  waits for its answer, a `ChanReply` answered without waiting, also across processes),
  `Correlator` for request and reply over a caller's transport, `Group` (tasks waited for
  together, at most so many at once), `Scope` (tasks stopped together, each spawned by its
  `spawn()`, or on any spawner with it as `scope=`, and the tasks those spawn: `cancel()`,
  `kill()`, `join()`; a cancel of its owner, a task or another `Scope`, reaches them), `Promise` (a
  value settled one time and waited for by any number of callers, across processes as a `Chan`,
  and a `select()` case as `ChanRecv(promise)`),
  `Pool` (a gate in
  front of anything that spawns, at most so many of its tasks at once, the rest pending:
  `spawn()` never waits, and past an optional `capacity`, the most that may be pending, raises
  `PoolFullError`; one may bound the tasks of several `Scope`s), `Scheduler` (tasks in
  worker processes, one core each, placed and scaled by a `SchedulerPolicy`, open to
  subclassing; no worker starts before a task comes, unless `min_workers` is set;
  `spawn(target=Target.ISOLATED)` gives a task a worker of its own, outside `max_workers`; a
  `SCHED` or `ISOLATED` spawn in a worker is the scheduler's too, unless the runtime has a
  spawner of its own; the policy's `max_threads` and `max_coroutines` limit the tasks in each
  worker, past which `spawn()` raises `SchedulerFullError`; a `Pool` in front makes tasks wait
  instead; itself a `Task`, stopped by its `cancel()`, or with a `Scope` given as `scope=`, and
  on a thread or in a process of its own with `kind=TaskKind.THREAD` or `TaskKind.PROCESS`; made by
  `Runtime(lg, spawner=...)`, it places every task spawned with `SCHED`, but one spawned on
  another `Scheduler`),
  `Target` (where `spawn()` runs a task: `LOCAL` in the caller's process, `SCHED` in a worker of
  a `Scheduler`, refused by `spawn()` with no `Scheduler` to place it (no spawner, and not in a
  `Scheduler`'s worker), `ISOLATED` in a process of its own; with no target, the config's
  `default_target`, `LOCAL` unless set; asked for in a process task, a
  `SCHED` or `ISOLATED` task is spawned from the main process, by what spawned that process
  task, or with a runtime's own spawner, by that one if `SCHED` and by the runtime if
  `ISOLATED`, and outlives it, unless spawned in a `Scope` made there),
  `Config`, and `Factory` (by name from a runtime section: `runtime()`, which starts with a
  `Scheduler` of its own and `default_target` `SCHED`, `scheduler()` and `pool()`;
  `SchedulerConfig` reads a scheduler section). A runtime from `Factory` logs as `runtime`;
  `Factory(lg).runtime()` needs no config. See `docs/api/runtime.md`.
- `make test.profile`: runs every suite `make check` runs but performance, one pytest run after
  another, and reports where each run's wall-clock time went: phases to the process exit, busy
  workers over time, the tests holding up the finish, the longest tests and modules.
  `APPINFRA_DEV_TEST_PROFILE_ARGS` picks the runs and caps their workers (`-c 1 unit`).
- Ctrl-C reaches only the main process, whose `with Runtime` stops every task in order,
  services by their dependencies wherever they run (under the App framework, a SIGTERM too); a
  second Ctrl-C kills what still runs. Children lead process groups of their own unless
  `process.own_process_group` is `false`. See `examples/13_runtime/ctrl_c.py`.
- `AppBuilder.runtime(name="default")` gives the App a runtime, with services on it by
  `.with_service()`: started before the tool, stopped after it or on a signal, a second one
  killing what still runs. A tool reaches them as `app.runtime` and `app.services`, names that an
  `App` subclass can no longer set as attributes.
- `RateLimiter.next()`, `Backoff.wait()`, `Ticker` and `Sched.run()` take a `stop` that ends their
  wait: a runtime task's `this_task().stop`, or an `appinfra.StopEvent`, which the runtime's own
  waits take too. A caller that leaves a `RateLimiter` gives its slot to those behind it.
- `await RateLimiter.anext()`: `next()` for a coroutine. It holds no thread, and a cancel ends it.

### Changed
- **Breaking:** `RateLimiter.next()` raises `RuntimeError` where it would block an event loop;
  `await anext()` there.
- `RateLimiter.next()` no longer waits in `time.sleep()`: a test that patches that to skip the wait
  now waits for real, or hangs if the patch moves its own clock. The `fake_clock` fixture of
  `appinfra.testing` covers the wait, and now `Sched` too.
- **Breaking:** a `Ticker` calls its handler's `ticker_stop()` as `run()` ends, after the last tick
  and on its thread, also for a signal in a `with` block. `stop()` no longer does: join a daemon
  thread after it, or the exit may skip `ticker_stop()`. Nor can that end a tick that still runs:
  one that waits long takes a `stop` itself.
- `make check`'s test runs freeze the collected tests and their results out of the garbage
  collector's reach, which cuts the 2–3s their pytest-xdist workers spent exiting and halves the
  time of the coverage report.
- `make check`'s coverage run combines its coverage data files in parallel before pytest-cov
  reads them: about 1.5s less for a run whose tests start many measured subprocesses. The
  report then analyzes each source file once, where pytest-cov 7.1 does it twice.
- **Breaking:** `Services.remove(name, timeout=None)` cancels the run as `Task.cancel(timeout)`
  does: the runtime kills one not ended in time (its `stop_timeout` by default; 0: at once).
  `timeout` no longer bounds the wait for the manager's answer.
- **Breaking:** a `Services` owns its services' scope, so a stop of the runtime stops them as
  `services.cancel(timeout)` does: each once the services depending on it have ended.
  `service.Config` is removed, with its `stop_timeout` (30 s) and `target`: `Services.start(rt)`
  takes none, and the runtime's `default_target` places the services. The cancel's timeout bounds
  the stop, the runtime's `stop_timeout` (5 s) if none is given. At 5 s, the first to stop in a
  chain of three has 1.0 s, where the former `Manager` gave each service 5 s: a longer drain needs
  a longer one. `Services.start()` returns once its task runs. The spawner it is given spawns the
  services alone: a `Pool` of N runs N of them.
- `Runtime.join()` closes the runtime once its tasks have ended, in stages of 200 ms and what those
  before left: its spawner with the workers, which `cancel()` leaves running until then (one that
  takes over 150 ms to exit is killed), the ends still on their way, the event loop, the I/O and the
  log thread. A spawner made in a `Scope` is a `ValueError` as the runtime starts.
- A `Chan` made in one child process and used in another goes over a link of the two, which the
  main process sets up and records; it no longer carries their calls, so traffic between
  children grows with their number (16 pairs: ~24k round trips/s before, ~120k now).
- **Breaking:** a `Chan` of a process of another runtime cannot be handed on: sending one raises
  `TypeError`. It was relayed by the process holding both links.
- **Breaking:** `delta_to_secs()` and `size_to_bytes()` also take a number, or a string of one,
  as seconds or bytes (`strict=True` wants a unit), and refuse what `validate_duration()` /
  `validate_size()` refuse. Their first argument is positional-only (it was `duration_str` /
  `size_str_input`). `InvalidDurationError` and `InvalidSizeError` are now `ValueError`s.
- `etc/lg.yaml`'s file handler rotates by size (`rotating_file`, `max_bytes: !size 50MB`); its
  former `max_size` key was never read.
- **Breaking:** a log handler running on the log thread (`appinfra-rt-log`), for a child process's
  records, refuses the runtime's blocking calls with `RuntimeError`, as on the I/O thread.
- **Breaking:** a FastAPI server that shuts down gives open requests 2 s to end, then cancels them
  and runs its shutdown callbacks; it waited without a limit.
  `UvicornConfig.timeout_graceful_shutdown` (`with_timeout_graceful_shutdown()`), uvicorn's
  setting, changes the seconds; `None` for no limit.
- **Breaking:** `Service` and `ScheduledService` of `appinfra.service` keep their names, not their
  contract: `execute()` is `run()`, `teardown()` is `finalize()`, readiness is announced with
  `ready()`, and `is_healthy()` is gone.
- A task spawned with `done=` is no longer detached: `wait()` and `await` return its outcome, which
  is also sent on the channel. A failure sent there is not logged.
- `ApiConfig.telemetry` (the `api.telemetry` key of `etc/fastapi.yaml`) passes FastAPI's native
  OpenTelemetry options, over appinfra's default of `logs` off. They need FastAPI 0.142 or
  later: on an older FastAPI, a `telemetry` other than the default raises `ConfigError` when the
  app is built, or before the subprocess starts.
- `make check` runs examples with the project's pytest `filterwarnings` ignores applied: a warning
  the test suite ignores does not fail an example.
- The FastAPI `Server`'s `start_subprocess()`, `start()` in subprocess mode, and `stop()` raise
  `RuntimeError` in a coroutine, before they start or stop anything; they block, so run them
  with `asyncio.to_thread()` there.
- The config watcher's stop thread is named `appinfra-cfg-stop` (was `config-watcher-stop`),
  after the `appinfra-<pkg>-<role>` convention appinfra's threads follow.
- The FastAPI server's subprocess starts through `forkserver` by default, as every process task
  does, instead of multiprocessing's default (`fork` on Linux before Python 3.14). The runtime
  sets the fork server's process-wide preload.
- **Breaking:** the FastAPI server's subprocess is a process task of an `appinfra.runtime.Runtime`
  (its own, or `.subprocess.with_runtime()`'s); `UvicornService` is removed. `start_subprocess()`
  returns `None` and raises `StartError` if the run does not serve (`StartTimeoutError`, also a
  `TimeoutError`, if not in time); `server.processes` and `is_running` give what runs now.
- **Breaking:** the FastAPI server's IPC runs on a runtime `Inbox`: `server.inbox` yields each
  `(key, request)`, answered with `inbox.reply(key, value)` (`final=False` to stream) or
  `inbox.fail(key, error)` from any thread or event loop, never waiting for a client,
  replacing `server.request_queue` and `server.response_queue`. `.subprocess.with_reply_key()`
  keys requests by a field unique to each. `IPCConfig.poll_interval`,
  `.subprocess.with_poll_interval()` and `IPCChannel.start_polling()`/`stop_polling()` are gone.
- **Breaking:** `IPCChannel.submit_stream()` is renamed `stream()`.
- **Breaking:** `with_auto_restart()`, `with_restart_delay()` and `with_max_restarts()` move from
  `ServerBuilder.subprocess` to `ServerBuilder`: they also apply to a server run as a service.
- The FastAPI server's blocking `start()` in subprocess mode raises what the server failed with
  once it has no restart left, instead of returning.
- **Breaking:** the FastAPI server's `start()` in the caller's process raises `StartError` if the
  server does not come up, instead of `SystemExit`, and `ConfigError` for a configuration the other
  modes refuse too; "server started" is logged once it listens, with the port it bound, which
  `Server.port` gives too with port 0.
- **Breaking:** `ServerBuilder.with_lifespan()` needs an `@asynccontextmanager` function that yields
  a mapping or nothing, with or without callbacks. A bare async generator worked without them, any
  other value was dropped with them; both fail the startup now.
- The FastAPI server's subprocess is a service of an `appinfra.service.Services`, restarted by the
  `RestartPolicy` its restart settings give: each run, not only the first, has `start_timeout`
  (`with_start_timeout()`, default 30 s) from its start, the app's build included, to serve or
  fails, counted as a failure; a run lost after its kill is not restarted. A `Lazy` factory
  that never returns is bounded on the first run only, by `start_subprocess()`.
- **Breaking:** the FastAPI server's app is built from the `ServerBuilder` calls, recorded and
  replayed in the subprocess; `Server` takes `steps=` instead of `adapter=`, and `FastAPIAdapter`
  and its Definition classes are removed. A handler that cannot be pickled fails
  `start_subprocess()` with `StartError` naming why, instead of `build()`. `CallbackError` is a
  `RuntimeError`, and request and response callbacks raise it. Any `LoggerInjectable` builder
  argument, not only an exception handler, gets the subprocess logger.
- **Breaking:** the FastAPI subprocess no longer sets `request.state.lg` on each request; routes
  read the logger from `request.app.state.lg`. The middleware that set it cut the server's request
  rate by about three quarters.
- `ServerBuilder.with_on_response_sent()` awaits a callback once each response has ended, with its
  status, headers, size, duration and whether it completed; not the 500 path of an unhandled error;
  exception callbacks see one the route raises. Request and exception callbacks no longer cost each
  request a task; response callbacks still do, to hand over a replaceable response.
- FastAPI exception callbacks also see a streamed response that fails after it started; one that
  fails no longer replaces the route's error, noted on it instead.
- **Breaking:** `appinfra.log.LogConfigReloader` is renamed `ConfigReloader`.
- `make check.ci` gives each pytest run `APPINFRA_PYTEST_WORKERS` workers (default: one per CPU),
  since its stages run one after another; `make check` keeps its worker shares.
- `make test.coverage` (and its `.v` / `.html` / `.json` variants) and `make check` measure with
  `sys.monitoring` on Python 3.12+ only where it can measure the run: not with coverage
  plugins, dynamic contexts, or branch measurement before Python 3.14.
- **Breaking:** the local dev server listens on `127.0.0.1` by default instead of every
  interface; `pgserver.bind: 0.0.0.0` lets other hosts reach it.
- **Breaking:** the `pg.*` targets load their config file when they run, as the application
  does: `!include` resolves and `INFRA_PGSERVER_*` overrides apply. An `INFRA_*` override the
  file does not declare stops the target.
- **Breaking:** `make examples.check` probes `ci-requires: pg` examples at the `pgserver` host
  and port of the config; with neither it nor `INFRA_PGSERVER_PORT` naming one, they are
  skipped instead of probed at `127.0.0.1:25432`.
- `pg.server.up.repl` and `pg.standby` are always defined; without `pgserver.replica.enabled`
  they stop with a message naming the setting.
- **Breaking:** `make pg.clean` drops the databases of the `dbs` entries with `create_db: true` on
  the `pgserver`, where it dropped none without `APPINFRA_PG_DATABASES`; it lists them, then asks.
  `appinfra pg clean --db` takes the name of such an entry, not of a database. Both work inside
  the server's container, which has to be running.
- **Breaking:** the local dev server needs PostgreSQL 18 or later. `make pg.server.up` and
  `pg.server.reboot` refuse an older image, and leave an existing older server as it is: its data is
  in a volume a new container does not get. `appinfra/etc/README.md` has the steps to move it.
- **Breaking:** `make clean.full` asks a second time before it removes the postgres server, and
  `make pg.server.clean` lists what goes before it asks, as `appinfra pg erase` does, now with
  `--yes` too. `APPINFRA_YES` still answers every question. With no server there, neither asks for
  it, and steps a project added to `pg.server.clean.internal` do not run.
- `make pg.info` and `appinfra pg info` list the 10 largest tables of all databases but `postgres`
  together, where they listed 10 for each, and name a database they cannot read. A table with a
  capital letter in its name no longer hides the others of its database.
- **Breaking:** `cq spdx` requires the `[project] license` expression of `pyproject.toml`
  (`Apache-2.0` without one), matched whole, instead of always `Apache-2.0`; `--license`
  overrides it. `--fix` leaves files declaring another license unchanged and exits 1.
- `make deps` shows the newest release in green when CI already installs it.
- `make deps` names the package that caps another (`capped by web (1 major)`), and marks a `ci`
  version outside the range `*`. The `ci` column shows `?`, not `index`, for a local install.
- `make deps` colors the column to change like the status: `installed` to upgrade, `ceil` to raise.
  `ceil` shows its `<`, as in `<0.58`: that version is the first one not allowed.
- `cq dup`, part of `make check`, takes about half the time: pylint no longer builds the modules
  that the checked classes inherit from.
- The `check` extra requires `packaging>=24.2` (was `>=22.0`): `cq spdx` validates license
  expressions with it.
- The `check` extra requires `coverage>=7.10.7` (was `>=7.4.0`) and `pytest-cov>=6.1.0` (was
  `>=4.0.0`), the oldest releases that `make check`'s coverage plugins and their tests support.
- The `check` extra requires `pytest>=9.1.0` (was `>=8.3.0`): with older ones a race in pytest's
  temp folder cleanup can fail `make check` in a project that makes warnings errors.
- Console and file logs show an exception logged as `extra={"exception": e}` the way Python
  prints it, the traceback above the error; they now include its notes, causes and, for a group,
  its members.
- A library's plain stdlib child logger with a level of its own, under a logger that
  `LoggerFactory.create()` took over, now logs from that level on, also below the config's. A
  level on the handler holds it.
- Dependency ceilings raised: the `fastapi` extra allows FastAPI below 0.169 (was 0.163) and
  uvicorn below 0.58 (was 0.55); the `check` extra allows pylint below 4.3 (was 4.2).

### Removed
- **Breaking:** the `respect_max_ticks` parameter of `RateLimiter.next()`, which took a slot
  without waiting for it. In a coroutine, `await anext()` waits without blocking the event loop.
- **Breaking:** the former `appinfra.service` package: runners, `Manager`, channels, transports
  and their factories; the package of that name is new (see Added). In place of its channels,
  `appinfra.runtime` has `Chan`, and `Correlator` for request and reply over a caller's transport.
- **Breaking:** `appinfra.subprocess`: `Lazy` is `appinfra.runtime.Lazy`; `SubprocessContext`,
  `App.subprocess_context()` and `ApiConfig.etc_dir`/`config_file` are gone. A runtime process
  task stops with its `cancel()`; its logging follows a reload when started after it.
- **Breaking:** the FastAPI server's start method (`ApiConfig.start_method`,
  `.subprocess.with_start_method()`): its subprocess starts as every process task does.
- **Breaking:** the MkDocs build: the `docs.serve`, `docs.build`, `docs.check` and `docs.deploy`
  Make targets, their `APPINFRA_DOCS_CONFIG_FILE` and `APPINFRA_DOCS_OUTPUT_DIR` settings (set in
  a makefile, either now stops make as unknown) and the `docs` extra.
- **Breaking:** queue-mode logging: `LogQueueListener`, `MPQueueHandler`, `Logger.with_queue()`,
  `queue_config()` and `from_queue_config()`. A runtime process task's child logs through the
  parent's handlers; a process started otherwise uses independent mode (`LoggingBuilder.to_dict()`).
- **Breaking:** without pydantic, `appinfra.config` no longer exports placeholder
  `InfraConfig`, `LoggingConfig`, `DatabaseConfig` and a no-op `validate_config`; check
  `PYDANTIC_AVAILABLE`. `appinfra.config.schemas` needs pydantic to import.
- **Breaking:** `appinfra.observability` (`ObservabilityHooks`, `HookEvent`, `HookContext`) and
  `ObservabilityError`: nothing in appinfra triggered its events. There is no replacement: a
  project that drives these hooks itself stays on 0.15 or keeps a callback registry of its own.
- **Breaking:** `CallbackRegistry`, `listens_for` and `CallbackError` of `appinfra.log`, and with
  them the third parameter of `Logger`; `extra` and `suppress_format_errors` are now given by name.
  Add a `logging.Handler` to the root logger instead (see "Reacting to Log Records" in the logging
  docs).
- **Breaking:** the `global_level` parameters of `appinfra.log.handler_factory`. A handler's config
  keeps the level it was given; the logger's level applies in the logger.
- **Breaking:** the Make settings `APPINFRA_PG_USER`, `APPINFRA_PG_HOST` and
  `APPINFRA_PG_DATABASES`. Set `user` and `host` under `pgserver` (or `INFRA_PGSERVER_USER` and
  `INFRA_PGSERVER_HOST`), and `create_db: true` on the `dbs` entries `make pg.clean` is to drop.

### Fixed
- A reload of the logging config, `LoggerFactory.reconfigure()` and a runtime topic level no longer
  overwrite a handler's own level. One with `level: info` now stays at info as the logger goes to
  debug; without a `level` it follows the logger, and its own `level` attribute is `NOTSET`.
- In a new project, `logging.level: debug` shows debug records on the console: the scaffolded config
  also had `level: info` on the console handler. Remove that line in projects already created.
- A signal during a `with Ticker(...)` block could hang the program: its handler set a
  `threading.Event`. It now only notes the signal, and the loop ends once the tick is done. See
  `docs/api/interrupt.md`.
- An in-process FastAPI server no longer closes the program's log handlers as it starts: a log
  file opened with mode `w` got no more lines.
- A `rotating_file` or `timed_rotating_file` log handler from config takes its path as `file:`,
  as a `file` handler does; it raised `LogConfigError` before.
- A runtime whose I/O thread or log thread dies fails: its tasks are cancelled, and `spawn()` and
  `join()` raise the new `RuntimeFailedError`, the thread's exception its cause. Process
  tasks spawned after the log thread's end used to never end.
- A `database` log handler from config writes to the database its `db:` names in `dbs`, with its
  `table:` and `critical_flush:` settings; it raised `LogConfigError` before.
- A process task's child logging faster than the parent's handlers waits for them, as a log call
  does in one process; its records no longer pile up in memory without bound. How far it may run
  ahead is `ProcessConfig.log_buffer` (`process.log_buffer`, 256 KiB by default).
- `make clean` removes coverage's per-process data files (`.coverage.<host>.pid<N>.<random>`).
- `make deps`: the available column shows the newest release whenever it is newer than the
  installed one, within the range or not. It showed only releases outside the range, so a package
  behind that CI does not install showed the release it is behind in no column.
- A task killed before its function is called ends as stopped at once, never lost: a thread not
  yet run, an async function behind a held loop, a process task whose child is not being started,
  a Scheduler job no worker has. It was lost after `kill_timeout`, and then its call never began.
- A Scheduler worker no longer keeps, for its whole life, the id of each job whose cancel or kill
  reached it just after the job ended.
- A `Pool` or `Group` in front of a spawner that spawns on another thread cancels the task that
  spawner launched as it raises `RuntimeError`. The task ran on, unbounded, its handle lost.
- A process task's child or a Scheduler worker carrying a derived logger logs at the level that
  logger lets through. It had every level enabled, trace included, and sent those records to
  handlers in the parent that set no level of their own.
- Requests to a FastAPI app `ServerBuilder` builds no longer fail with `TypeError` under
  opentelemetry-api 1.46: FastAPI's OTel log records, which fail there, are off by default
  (`ApiConfig.telemetry`).
- A FastAPI server runs the startup and shutdown hooks of a router given to `with_router()` once,
  not twice where no callback or lifespan was registered, and what a lifespan yields reaches
  `request.state` with callbacks registered too.
- A FastAPI shutdown callback that fails after a failed startup no longer hides the startup's error
  or keeps the other shutdown callbacks from running: its failure is a note on that error.
- `cas.Vector.splice()` no longer drops elements when an edit's last new chunk ends exactly where
  the root's entries begin, e.g. an insert at the start of a one-leaf vector.
- `Ticker.run()` in FLEX mode, the default, ticks as documented and as `try_tick()` does: an
  interval after each tick's start, or at once after a tick that overran it. It waited a full
  interval after each tick ended, so slow ticks lowered its rate.
- `Backoff` stays at `max_delay` for any number of attempts: with the default factor, the 1025th
  without a `reset()` raised `OverflowError`.
- `size_str()` shows a size below a kilobyte as whole bytes, a fraction rounded: `precise=True`
  printed `815.000B`, and a fraction showed as `500.7B`.
- `make pg.server.up.repl` starts from any project, not only from the appinfra repo: the
  primary mounted its `pg_hba.conf` from a path under the project directory.
- `pg.sh reboot` and the `pg.*` waits find the server however many other containers the runtime
  lists: `reboot` could report "no server running" in replicated mode, and the down-wait report
  the server down too early.
- Installing appinfra no longer adds a setuptools plugin to the environment, so a build of the
  appinfra repo without isolation no longer rewrites the tracked `appinfra/_build_info.py`.
  The `_build_info.py` in the wheel carries the SPDX header.
- The API reference and type checkers describe the real pydantic config models: each is defined
  once, no longer next to a placeholder of the same name.
- Timeouts from `safe_compile`/`safe_match`, shutdown phases and the database handler's critical
  flush are no longer lost when they fire inside a finalizer or gc callback, or are caught inside
  the block: the block raises.
- The local dev server works with a `pgserver.user` other than `postgres`: its first start creates
  that user as the superuser. When an existing server lacks the user, `make pg.server.up` says so
  at once; it timed out after 30s without a reason. Servers created before have `postgres`.
- `make pg.server.down`, `pg.server.wait.down` and `pg.server.clean` fail with the container
  runtime's error when it does not answer, instead of reporting the server as down or erased.
  `pg.server.clean` also fails when a volume of the server cannot be removed.
- `make pg.server.down` also removes a stopped replication server, and keeps its data. It failed
  after 30s or, under Podman with PostgreSQL 17 or older, deleted the data with the containers.
- `make pg.info` no longer reports a running server as down when the shell's `PGDATABASE` names a
  database it does not have.
- `appinfra pg erase` asks for confirmation after `appinfra pg down` too; under Podman it erased the
  server's data right away. It erases nothing when it cannot query the runtime.
- `appinfra pg erase` and `make pg.server.clean` also remove the volumes without a name of the
  server's containers, where PostgreSQL 17 and older keep the data; it stayed on disk.
- `make check` no longer fails now and then, with every test passed, in a project whose pytest
  `filterwarnings` makes warnings errors: two pytest runs cleaning up the same old temp folder made
  pytest warn `(rm_rf) error removing`.

## [0.15.0] - 2026-11-11

### Added
- `Sched` takes `tz`, an IANA zone name or a `tzinfo`: its times are read in that zone, daylight
  saving included, instead of the process's local one.
- `make deps --ci-extras dev,runtime` (via `APPINFRA_DEV_DEPS_ARGS`) names the optional groups CI
  installs: the ci column shows `-` for packages only the other groups need. A group that requires
  the project's own extras brings those in, as pip does.
- Test structure health in `make check` reports misfiled unit tests: those seen writing files,
  starting processes, opening sockets or databases, installing signal handlers or running the
  project itself, with the evidence. `@pytest.mark.suite_exempt(reason=...)` exempts a test;
  see the test-suites guide.
- The CAS conformance suite comes in two parts, `StoreSerialConformance` and
  `StoreConcurrencyConformance`, so a store's single-threaded tests can run in the unit suite and
  its multi-threaded ones in integration. `StoreConformance` still runs both.
- `APPINFRA_PYTEST_BOUND_SUITES` binds suites to their `tests/<suite>/` directory: `make check`
  and `test.<suite>` collect them from it alone, and a test of a bound suite elsewhere is an error.
- A FastAPI server in subprocess mode accepts port 0: the subprocess binds a port the OS picks,
  and `Server.port` gives it once `start_subprocess()` returns.
- `APPINFRA_PYTEST_CHECK_WORKERS` (default `0.25`) and `APPINFRA_PYTEST_COVERAGE_WORKERS` (default
  `0.5`) set `make check`'s workers per standalone suite and for the coverage run: a fraction is a
  share of the CPUs, a whole number a worker count.

### Changed
- **Breaking:** `make check` keeps its coverage data in its run directory instead of `.coverage`
  in the project root.
- **Breaking:** the package declares its license as the SPDX expression `Apache-2.0`; building
  from source needs setuptools 77.0.3 or later.
- `cq dead` also counts methods under SQLAlchemy's `validates`, `reconstructor` and
  `listens_for` as used.
- A sleep no longer counts against a unit test's suite: waiting on real time is a timing problem
  in every suite, solved with the fake clock.
- **Breaking:** a unit test runs on one thread: a test that starts a thread, hands work to one or
  waits on one, directly or through the code under test, belongs to the integration suite. Test
  structure health reports a unit test seen starting a thread as misfiled.
- A `tests/<suite>/` directory holding only `__init__.py` or `conftest.py` no longer counts as
  having tests: `make check` reports the suite as "no tests" without starting pytest.
- A FastAPI server's subprocess, its logger and its runner errors are named after the server,
  `uvicorn-<name>`, instead of its port.
- A check in `make check` lists its first few distinct warnings, then one row counting the rest
  with the path of the kept log.

### Removed
- **Breaking:** `APPINFRA_PYTEST_PERF_DIR`: performance tests live in `tests/performance/`; add
  `performance` to `APPINFRA_PYTEST_BOUND_SUITES` to collect only that directory.

### Fixed
- `start_subprocess()` waits for its own uvicorn server to start: another process listening on the
  port no longer counts as the server being up while the app's startup runs.
- `appinfra doctor` run outside make finds the package from the `[project]` name of
  `pyproject.toml` when neither `--pkg-name` nor `APPINFRA_DEV_PKG_NAME` is given.
- `make check`'s display stays in place when it is taller than the terminal or when the process
  has no controlling terminal: finished checks no longer overwrite other rows.

## [0.14.1] - 2026-11-03

### Added
- `Envelope` works as a pydantic field type without `arbitrary_types_allowed`: a str is wrapped,
  and JSON dumps and schemas mask it like `pydantic.SecretStr`.
- `cq dead` counts methods under pydantic's validator and serializer decorators as used;
  `--keep-decorator` (`APPINFRA_DEV_CQ_DEAD_KEEP_DECORATORS`) adds other registering decorators.
- `appinfra.testing` provides `FakeClock` and the `fake_clock` fixture: time-based code runs on a
  virtual clock whose sleeps return at once, and `fake_clock.patch("myapp.retry")` adds a
  project's own modules. See the pytest plugin guide.

### Changed
- The `hotreload` extra accepts watchdog up to 7.x and the `ui` extra accepts rich up to 15.x.
  With watchdog 7, `ConfigWatcher.start()` raises `FileNotFoundError` for a watched config in a
  missing directory, where it used to watch nothing.
- A setting from the environment or the command line may no longer contain `$`: make stops with
  an error instead of expanding it (a URL spells `$` as `%24`).

### Fixed
- `APPINFRA_PYTEST_ARGS` reaches pytest in the `make test*` targets and in `make check`'s test
  runs; it was ignored. An xdist worker option in it is an error: `make test*` take workers from
  `APPINFRA_PYTEST_WORKERS`, `make check` sets its own.
- `APPINFRA_DEV_CQ_EXCLUDE` patterns reach `make check` and `make cq.*` as written; a quote in one
  no longer breaks the code quality check.
- `make check` stops with a clear error on a malformed package name, threshold, ruff rule list or
  perf test directory, where the value used to break a command; a coverage target above 100 is
  rejected, as make already did.
- Test structure health no longer reports a unit test as leaking an environment variable that a
  library sets while being imported (torch, vllm and others configure themselves on first import).
- `PG.dispose()` keeps the cached `ScopedPG` instances, so a scoped instance used after a dispose
  is closed again by the next one instead of keeping its pool open until exit.

## [0.14.0] - 2026-11-01

### Added
- `make deps` reports each dependency's installed version against the version a fresh install
  (CI) gets and the newest release outside its range, then `pip check`'s conflicts;
  `make deps.deep` shows the whole dependency tree. The `check` extra now includes `packaging`.
- `appinfra.pytest_suites`, an opt-in pytest plugin (`pytest_plugins = ["appinfra.pytest_suites"]`)
  that gives each test the suite of its nearest marker or its `tests/<suite>/` directory, and stops
  collection on a test with no suite or two. See the test suites guide.
- `make check` shows a Test structure health line when `APPINFRA_DEV_TEST_HEALTH` is `warn` or
  `strict` (default `false`) in a project that loads `appinfra.pytest_suites`: the share of tests in
  their directory's suite, classes holding too many tests of another suite, and leaking unit tests.
- `start_method=` on `ProcessRunner`, `RunnerFactory`, the process channel factories and the FastAPI
  subprocess builder (`with_start_method()`); spawn or forkserver keeps restarts from forking off
  the monitor thread. `ProcessRunner.process` and `start_subprocess()` are typed `BaseProcess`.
- `appinfra cq dup` reports duplicated code blocks (pylint's duplicate-code; pylint joins the
  `check` extra). `appinfra cq dead` reports private definitions nothing refers to. `# cq: keep
  <reason>` exempts a finding, on the definition line or within every copy of a block. `make
  check` runs them per `APPINFRA_DEV_CQ_DUP` / `APPINFRA_DEV_CQ_DEAD`:
  `false`, `warn` (default) or `strict`.
- `APPINFRA_DEV_CQ_LINT_SELECT`: extra ruff rule codes that `make check` reports under Linting as
  warnings, without failing (default `C90,SIM,RET,PIE,PERF,FURB,C4`).
- `make check` names, in a row below its checklist, a test that left a non-daemon thread running
  at exit; the thread's stack goes to the kept log. Such a thread holds a pytest-xdist worker
  until it ends, for up to 10s.
- `make check` shows the warnings of checks that passed in rows below its checklist: in tests, at
  interpreter exit (any category, and exceptions finalizers raise), in examples, and tools' own
  warning lines. With a bare `error` in the project's `filterwarnings` they fail the check.
- `APPINFRA_PYTEST_PERF_DIR`: the directory `make check` and `make test.perf` collect
  performance tests from (default `tests`).
- `PG.dispose()` closes the pooled connections of a `PG` and of its cached `ScopedPG`s.

### Changed
- `make test.all` (and `make test`, now the same) runs every suite but performance in one parallel
  pytest run, then the performance tests serially; additions to `test.unit::` and the other suite
  targets no longer run as part of it. `make test` no longer runs performance tests in parallel.
- `APPINFRA_PYTEST_WORKERS` defaults to `auto`, so the `make test*` targets run on pytest-xdist as
  `make check` does; an empty value in `Makefile.local` runs pytest in-process.
- `make install` creates a missing `share/` (0755) in a virtualenv; other prefixes still need one.
- **Breaking:** `appinfra.yaml.SecretStr` is now `appinfra.envelope.Envelope`, also exported as
  `appinfra.Envelope`; `!secret` loads as an `Envelope`. No alias is kept. `Envelope(e)` returns
  `e`, replacing `ensure()`, but raises on `None`; `Envelope.optional(x)` passes `None` through.
- **Breaking:** `appinfra.security` is removed (`SecretMasker`, `SecretMaskingFilter`,
  `get_masker`). Declare secrets with `!secret`, or wrap them in an `Envelope` where they enter
  the program.
- **Breaking:** a `${path}` reference to a secret now carries its `Envelope` instead of `'***'`;
  text a secret is spliced into, such as a database URL, is an `Envelope` as a whole. `PG`, the db
  manager, SQLite and `appinfra pg url --db` accept such a URL.
- `make check` prints its result last, after the failures, kept logs, skips and `[i]` notes.
  Warnings show in bright yellow, failures in red.
- **Breaking:** `make check.summary` is now `make check.ci`: `make check`'s checks and warning
  policy as plain text, with pytest running in parallel. `make check.raw` applies no warning policy.
- `make check` runs the Performance group on one pytest-xdist worker instead of several.
- `make check`: the "Function size check" row is now "Code quality check" and also runs
  `cq dup` and `cq dead` when enabled; the "Running code quality checks..." banner is gone. A
  cq tool that fails to run only warns, unless that tool is set to strict.
- A bare `make` shows the help screen instead of `make config`'s output.
- **Breaking:** `make env` is removed. `make config` shows the interpreter and its source, and
  every `APPINFRA_*` setting with its value and source, read from make's own variables.
- `make setup` installs the tools `make check` runs (the new `check` extra of appinfra 0.14.0 or
  later: ruff, mypy, pytest, coverage, interrogate, pylint) in every project, not only those its
  own dependencies list.
- The `check` extra requires ruff 0.16 or later, the first release whose `ruff format --check`
  also checks the Python code blocks in Markdown files.
- The package type-checks under `mypy --strict`, which `make check` enforces. `App.tool` and
  `App.argument` return precisely typed decorators.
- **Breaking:** `appinfra.cli.tools.code_quality`, `check_functions` and `check_spdx` moved to
  `appinfra.cli.tools.cq` (`tool`, `functions`, `spdx`).
- **Breaking:** `GitRuntimeSource()` no longer takes `check_dirty`; the parameter had no effect.
- **Breaking:** the framework's Make and tooling variables are renamed from `INFRA_*` to
  `APPINFRA_*` (`APPINFRA_DEV_PKG_NAME`, `APPINFRA_PYTEST_WORKERS`, ...); every `INFRA_*` variable
  is now a config override. Old names are not read: set in a Makefile they are ignored;
  exported, they fail the config load as undeclared overrides. `Config` rejects an `env_prefix`
  that overlaps `APPINFRA_`.
- **Breaking:** every other framework name moves into `APPINFRA_*` (settings) or `_APPINFRA_*`
  (internal): `ETC_DIR` → `APPINFRA_ETC_DIR`, `PYTHON_ENVS` → `APPINFRA_PYTHON_ENVS`,
  `run_pytest(_serial)` → `APPINFRA_RUN_PYTEST(_SERIAL)`, and the scaffold's `INFRA_ROOT` →
  `APPINFRA_SCRIPTS` (the scripts directory). The Postgres module's `PG_*` variables (`PG_PORT`,
  `PG_HOST`, `PG_INCLUDED`, ...) become internal `_APPINFRA_PG_*`. The interpreter is `PYTHON`
  alone; `INFRA_ENV_PYTHON` is removed. Old names are ignored.
- **Breaking:** without `PYTHON` set, make uses `python3` on `PATH` (an activated venv, conda or
  pyenv), not `~/.venv/bin/python`. To keep that interpreter, set
  `PYTHON := $(HOME)/.venv/bin/python` in `Makefile.local`.
- **Breaking:** a make of one appinfra project run inside another's make (e.g. a submodule's
  `test.all`) stops, since the inherited settings would replace its own; run it with a clean
  environment: `env -i HOME="$$HOME" PATH="$$PATH" $(MAKE) -C <dir> <target>`.
- **Breaking:** `INFRA_NO_CONFIRM` is removed; `APPINFRA_YES` answers every confirmation, the
  `areyousure` prompt of destructive Make targets included.
- **Breaking:** every on/off setting (`APPINFRA_DRY_RUN`, `APPINFRA_DEV_CQ_STRICT`, `APPINFRA_YES`,
  ...) takes `true`, `1`, `y`, `yes` or `false`, `0`, `n`, `no`, in any case; any other value is
  an error. Dry run used to take only `1`, the others only `true`.
- **Breaking:** make checks every setting's value against its type (mode, percent, integer,
  worker count), and an `APPINFRA_*` name that is not an appinfra setting stops make (from the
  environment, it warns).
- **Breaking:** settings follow one precedence: command line, environment, `Makefile.local`
  (assigned with `:=`), project Makefile (with `?=`), defaults. An environment value now
  outranks a `Makefile.local` assignment; a `:=` in the project Makefile pins its value.
- **Breaking:** an `APPINFRA_*` or `PYTHON` that the environment or the command line sets empty
  stops make; it used to run the setting empty, hiding `Makefile.local` and the default.
- A `Ticker.stop()` while the ticker is not running is kept: the next `run()` returns at once,
  without calling the handler. A `stop()` right after starting the `run()` thread used to be lost.
- **Breaking:** the `sql` extra requires SQLAlchemy 2.1 and installs psycopg 3 (`psycopg[binary]`)
  instead of psycopg2; SQLAlchemy 2.1 maps `postgresql://` URLs to psycopg 3. Code that imports
  psycopg2 itself must depend on it directly.
- The `check` extra requires mypy 2, whose stricter checks can report new errors in a project.
- The `fastapi` extra caps fastapi below 0.163 and uvicorn below 0.55 (both were below 1.0): both
  break APIs in minor releases.
- The `dev` extra installs `httpx2` in place of `httpx`, and Starlette 1.2 or later, whose test
  client uses `httpx2`.
- **Breaking:** the database `Interface` declares `dispose()` as abstract; a subclass must
  implement it to be instantiated.

### Fixed
- `Sched` keeps daily and weekly runs on their local time across DST changes and monthly runs on
  the 1st; they moved by an hour at each change and by days each month. A schedule set up in the
  repeated fall-back hour no longer fires in a burst, and one that falls behind runs once.
- `make install` and `make reinstall` check every environment before changing any: an environment
  that cannot take the wheel no longer leaves the others uninstalled or half installed.
  `make reinstall` asks for confirmation once.
- `password(confirm=True)` accepts a matching confirmation; with questionary installed it always
  reported a mismatch and prompted again.
- `JSONLoggingBuilder` and `DatabaseLoggingBuilder` apply the location color; a database handler
  that fails to build raises `LogConfigError`, as with the other builders.
- The database log handler's critical flush fires on its trigger fields in a `Logger` call's
  `extra`; such records used to wait in the batch, and only exceptions were written at once.
- `StoreConformance`'s racing-prune test no longer stalls for seconds under load, and it races
  writers against prune in every run.
- `Ticker.stop()` ends a scheduled `run()` right away; it used to return only when the current
  interval ran out.
- `Ticker` calls the handler's `ticker_stop()` once per run; a repeated `stop()` during a run
  called it again.
- JSON and database log output include the traceback of an exception logged as
  `extra={"exception": e}` or sent through the multiprocess queue; the database handler used to
  drop a record with an exception in `extra`.
- `INFRA_TEST_LOGGING_LEVEL` overrides `test.logging.level`; `Config` used to skip it.
- A project from `appinfra scaffold` passes its own `make lint` and `make check`, and the
  framework style finds an installed appinfra; it used to look in the wrong directory.
- `make` no longer prints a docs config error on every call when the docs config is missing.
- `make help`, and a bare `make`, work with the make 3.81 that macOS ships; they failed with an
  awk syntax error.
- `TCPServer` in single-process mode refuses a `Ticker` handler at startup with a message pointing
  to `ticker=`; it failed with an `AttributeError`, calling a `Ticker.start()` that does not exist.
- A `Ticker` can be pickled, so `TCPServer(..., ticker=)` starts its ticker process under the spawn
  and forkserver start methods (macOS, Python 3.14 on Linux); it failed on the ticker's lock.
- A process service can hold its end of the channel from `create_process_runner_with_channel()`
  under the spawn and forkserver start methods; `ProcessRunner` failed to pickle the channel's lock.
- A process using `create_process_runner_with_channel()` exits when requests to its service are
  still unread; it used to hang at exit, waiting to deliver them to the already stopped service.
- `ProcessRunner`'s monitor restarts a service that raised or exited non-zero, as the FastAPI
  subprocess server relies on; it used to end the runner in `DONE` or `FAILED` without a restart.
  A service process that raised now exits with code 1, and a failed restart logs a warning.
  The FastAPI server's blocking `start()` waits through restarts; `max_restarts=0` is unlimited.
- The `appinfra.db.pg.testing` fixtures (`pg_isolated`, `pg_migrate_factory`,
  `make_migrate_fixture`) close their pooled connections at teardown; psycopg used to report each
  one with a `ResourceWarning` at garbage collection.
- `pg_migrate_factory` and `make_migrate_fixture` work in a schema of their own
  (`<pg_test_schema>_m<n>`); they used to reset and drop the worker schema `pg_isolated` relies
  on, so its later tables landed in `public`.
- A schema or extension name longer than 63 characters is refused; PostgreSQL truncated it
  silently, so two long schema names could share one schema.
- `Manager.close_all()` also closes the connections of each `PG`'s cached `ScopedPG`s.
- `SubprocessContext` puts back the SIGTERM and SIGINT handlers it replaced; a reused worker
  process that had run a task in one no longer ended on SIGTERM.
- The database log handler writes a critical record logged from a worker thread; it used to lose
  it. Its critical-flush timeout and the shutdown phase timeouts honour sub-second values.
- `safe_compile`, `safe_match`, `safe_search` and `safe_findall` work from a worker thread, without
  a timeout, and honour a sub-second timeout. Off the main thread they failed with
  `UnboundLocalError`, and they left their own SIGALRM handler installed.

## [0.13.0] - 2026-10-25

### Added
- `appinfra.cas`: content-addressed store of blobs, trees and commits with compare-and-set
  refs, ancestry and pruning; in-memory and file stores. See `docs/api/cas.md`.
- `ChannelResponseError` (a `ChannelError`): raised by `submit()` and `submit_stream()` for a
  response with `error` set; its `response` attribute holds the full message.
- `LoggerFactory.names()`: the names of the loggers the factory created in this process. The
  `appinfra.testing` pytest plugin uses it in a new autouse fixture, `destroy_test_loggers`, that
  destroys the loggers each test leaves behind, so the next test can create the same names.
- `make check` keeps the full output of each failed check in `.build/check/`, named after the
  check, and prints its path; each run starts with the directory empty.
- `make check` names a test still running after `INFRA_PYTEST_HANG_DUMP_SECONDS` (default 120)
  in a row below its checklist, with the stacks of its process in the check's kept log; the
  test is not stopped.
- `run_examples.py --full-output` prints a failed example's whole stdout and stderr; `make check`
  uses it, so the kept Examples log holds them.

### Changed
- **Breaking:** servers built with `ServerBuilder` no longer serve `/docs`, `/redoc`
  and `/openapi.json`. `with_docs()` turns them back on; the paths are set by the
  new `ApiConfig` fields `docs_url`, `redoc_url` and `openapi_url`.
- **Breaking:** channel and transport `send()` take `timeout=None`. On a full bounded
  queue, a channel's `send()` raises the new `ChannelFullError` after the timeout
  (`timeout=0` does not wait), and `ChannelClosedError` if the channel closes meanwhile.
  Custom transports must accept and honor `timeout`.
- **Breaking:** `LoggerFactory.create()`, `create_root()` and logging builders' `build()`
  raise `LoggerExistsError` for a name an appinfra logger in this process holds; a library's
  stdlib logger under the name is taken over in place. New: `reconfigure()`,
  `destroy()`, `destroy_if_exists()`, `create_or_replace()`. `App.setup_logging_from_config()`
  is removed; an app destroys its root logger at shutdown.
- **Breaking:** `App.subprocess_context()` is a context manager only: it creates the process's root
  logger on entry and destroys it on exit, so a worker can enter it once per task.
- Tool loggers follow the tool tree: a subtool added with `add_tool()` gets the group's tool as
  parent and logs as `/<tool>/<subtool>`; a tool outside an app logs as `/<tool name>`. Both
  logged as `/` before.
- The FastAPI and TCP server examples listen on 25442/25443 and 25444 instead of 8000/8001 and
  9001, next to the pg ports.

### Fixed
- `select_scrollable` and `select_table`: Esc followed quickly by `q` or Enter no longer
  raises "Return value already set" in the event loop.
- The FastAPI server subprocess exits when its parent dies, and `Server.stop()` no longer
  waits its full timeout before SIGTERM. Requests waiting on IPC fail at once with
  `ChannelClosedError` instead of holding the shutdown.
- `AsyncProcessQueueTransport` raises `ChannelClosedError`, not `ValueError`, for a send
  or receive that was still queued when the channel closed.
- `InvalidLogLevelError` and `ReservedKeyError` keep their message when pickled, as when a
  worker process raises one to its parent.
- App shutdown puts back the SIGTERM and SIGINT handlers it installed, so the process, and
  children it forks afterwards, no longer turn those signals into `KeyboardInterrupt`.
- Interrupting `make check`, or a fail-fast stop, kills pytest, its workers and the examples
  runner instead of leaving them running after `make check` exits.

## [0.12.0] - 2026-10-10

### Changed
- `origin=` on `ConfigSpec` and `.config.with_spec()` accepts a relative path,
  anchored to the file that literally holds the call (`origin=".."` is one dir
  above it). Absolute paths unchanged.
- **Breaking:** `make setup` installs dependencies only and never the project
  itself, in every project including appinfra; `INFRA_DEV_SETUP_EXTRAS` is
  removed. `make check` runs against the source tree without `make install`.
- **Breaking:** log output without colors is the colored output minus ANSI codes:
  `key[value]` instead of `[key:value]`, nested dicts nested the same way, the
  `after` timing first, insertion order kept, and full tracebacks.
- **Breaking:** `PG.session()` and `SQLite.session()` no longer expire ORM objects
  when they commit, so objects returned from the block stay readable instead of
  raising `DetachedInstanceError`. Set `expire_on_commit: true` in the database
  config to restore expiry.

### Removed
- **Breaking:** the `cicd.*` Make targets (`Makefile.cicd`) and `test.ci`. The CI
  workflows run the Docker image through `docker compose` directly.

### Fixed
- The Examples step of `make check` imports the project from the source tree,
  as `make examples.check` does, so it passes without the project installed.
- `make setup` no longer pulls the published package from the index for
  extras that reference the project itself (e.g. `pkg[extra]` in pkg's own
  extras); the dependencies come from the checked-out source.
- `ChannelTimeoutError` and `HealthTimeoutError` also subclass the builtin
  `TimeoutError`, so timeouts reach `except TimeoutError` handlers.
- `extra={"exception": e}` renders the traceback of `e` itself, also when logged
  outside its `except` block, instead of whichever exception is currently active.

## [0.11.1] - 2026-09-08

### Added
- `appinfra.ui.status` (Python) and `appinfra/scripts/_ui.sh` (bash): shared
  status primitives — one color palette and five status marks (pending, running,
  ok, warn, fail) so terminal output reads consistently across every tool the
  framework provides.

### Changed
- **Breaking:** `origin` replaces `project_root` as the include-boundary argument on
  `Config`, `Config.from_path`, `ConfigWatcher`, `SubprocessContext`, `yaml.load`,
  `yaml.load_file`, `YAMLConfigLoader` and the `ConfigFile` field. An explicit `origin` on
  `ConfigSpec` / `.config.with_spec()` is now also the include boundary.
- `make check` UI: the coverage subcheck absorbs standalone suites its marker
  set covers (e.g. "Unit & E2E & Coverage tests"), runs first with `NPROC/2`
  xdist workers, and shows per-subcheck elapsed time when ≥ 5 s. Suites whose
  marker set declares no tests skip pytest entirely and land at `[ ] (no tests)`.
- `make check` pytest lanes now run with `--dist=worksteal`, and the coverage
  subcheck sets `COVERAGE_CORE=sysmon` on Python 3.12+ for a lower-overhead
  tracer.
- Minimum versions bumped: `coverage>=7.4.0` (required for `COVERAGE_CORE=sysmon`)
  and `pytest-xdist>=3.2.0` (required for `--dist=worksteal`).
- `appinfra pg up/down` output: honest headers ("Starting pgserver 'X' (mode,
  port N)" / "Stopping pgserver 'X' (mode)" / "already up|down — verifying");
  `container` vs `containers` pluralizes correctly.

### Fixed
- `ConfigSpec(origin=...)` with a path that does not exist anchors on that path; it was
  treated as a file and anchored on its parent.
- `appinfra pg <verb>` on an unconfigured pgserver prints a user-facing message
  and exits 0 for idempotent verbs (`down`, `info`, `logs`), 2 for others,
  instead of leaking pg.sh's `_INFRA_PG_CONTAINER_NAME` wire-protocol guard.
- `SchemaManager` sets `search_path` on every connection checkout (was on
  `connect` only), so a session reusing a pooled connection whose
  `search_path` was overwritten between uses can no longer end up querying the
  wrong schema.
- `appinfra pg` under podman prefers the `podman-compose` binary when on
  `PATH`, skipping the `podman compose` shim's "Executing external compose
  provider" banner.
- `appinfra pg down` on an already-stopped cluster no longer surfaces podman's
  benign "no such container/pod" errors; only that specific message shape is
  filtered, other stderr passes through.

## [0.11.0] - 2026-09-07

### Added
- `ConfigSpec(namespace, name, ...)` and `ConfigFile`: declare where a config's packaged
  base lives and resolve the file to load under the protocol chain, `--config` and a
  project-local walk-up included; `Config` accepts the resolved file. See
  [Config Spec](appinfra/docs/api/config.md#config-spec).
- `AppBuilder.config` block: `with_spec`, `with_overrides`, `with_value`,
  `with_hot_reload`, and a keyword form `.config(namespace=..., name=..., hot_reload=True)`.
  See [AppBuilder.config](appinfra/docs/api/config.md#appbuilderconfig).
- `Config.from_path(path)` and `Config.from_spec(namespace, name, **layout)`: load one file
  by path, or resolve under the protocol with `ConfigSpec`'s identity and layout keywords and
  load. Neither takes `--etc-dir` / `--config`; build the spec and `resolve()` for that.
- `INFRA_PYTEST_WORKERS` Makefile variable (default empty): pytest-xdist worker count for
  `make test.*` targets. `run_pytest_serial` macro for custom targets that must stay in-process.
- `make examples.check`: runs eligible scripts under `examples/` and fails on errors or
  timeouts. CI runs it in the container lane.
- `INFRA_DEV_CHECK_EXAMPLES` Makefile variable (default `false`): include examples in
  `make check`. Files requiring Postgres or a free port are skipped when unavailable.
- Faceted `AppBuilder`: `.cli` (standard flags, presentation, custom arguments), `.lifecycle`
  (hooks), `.tools.with_main`, and a keyword form on every block; `.logging` is the standalone
  `LoggingBuilder` bound to the app, so its whole API is available there. One block is open at
  a time; a block left open fails `build()` with the block name and the line that opened it.
  See [AppBuilder](appinfra/docs/api/app-builder.md).
- `LoggingBuilder.with_topic_level` / `with_topic_levels`, `LoggerFactory.create_root(extra=)`,
  and a keyword form on `ServerBuilder.uvicorn`.
- `Logger.set_extra(fields)` replaces a logger's pre-populated extra fields; a repeated
  `LoggerFactory.create_root(extra=)` applies them to the existing root.
- `HookManager.iter_hooks()` yields every hook with its event and registration metadata.
- `AppBuilder.cli.with_all_flags()` enables every standard flag (`help` included), the
  counterpart of `without_flags()`. The `version` flag is skipped when no version is
  configured. `without_flag(name)` disables one flag, singular of `without_flags()`.

### Changed
- `-v/--version` is the `.cli` block's `version` flag and prints the `.version` block's text;
  `.version.with_semver` no longer adds the argument on its own.
- `LoggingBuilder.with_config(dict)` is `with_options(dict)`, and a `None` value is rejected
  with `TypeError`; leave the key out to keep the config file's value.
- `AppBuilder.build()` runs once; a second call on the same builder raises `ValueError`.
- `.cli.with_flag(name, **presentation)` enables the flag it presents; the removed
  `with_standard_arg` only overrode presentation and was ignored for a disabled flag.
- `ConsoleHandlerConfig.to_dict()` raises `NotImplementedError` for a stream other than
  `sys.stdout` / `sys.stderr`; `LoggingBuilder.to_dict()` skips such a handler for the
  subprocess instead of recording it as stdout.
- `ServerBuilder.subprocess.with_auto_restart(enabled)` sets only the switch; the delay and
  the attempt limit are `with_restart_delay(seconds)` and `with_max_restarts(count)`.
- `with_hook_builder` keeps each hook's priority, `once` and condition.
- `AppBuilder.with_config_spec(namespace, package, base_config)` is
  `.config.with_spec(namespace, name)`; the packaged base is derived from the name and
  each layout deviation is a keyword (`origin`, `etc_dir`, `filename`, `path`).
- `AppBuilder.with_config(obj)` is `.config.with_overrides(mapping)`;
  `.logging.with_hot_reload` is `.config.with_hot_reload`, and works with a declared spec.
- `--etc-dir` resolves `<etc-dir>/<base filename>` instead of `<package>.yaml`; identical
  for packages whose base follows rule 2.
- Apps without a config spec load no file: `--config` selects a file only under a declared
  spec, and `App.etc_dir` is the explicit `--etc-dir` (validated) or `None`. With a spec,
  `App.etc_dir` is the resolved file's directory.
- `appinfra etc-path --local` prints the directory of the config file the run resolved to.
- `INFRA_DEFAULT_CONFIG_FILE` only affects the `pg.*` and `docs.*` Make targets; the Python
  loader does not read it.
- `pgserver` defaults: `name` `infra-pg` → `llm-works-pg`, `port` `7432` →
  `25432`, `replica.port` `7433` → `25433`. Shared `pgserver.name` lets
  multiple consumers attach to one running container instead of colliding on
  the port bind. `INFRA_PGSERVER_*` overrides unchanged.
- `pg-info.sh` replaced by `pg.sh info` — first step of a single dispatcher for
  pg lifecycle operations. `make pg.info` / `pg.info.short` output unchanged;
  the shim reads a `_INFRA_PG_*` env contract exported from Makefile.pg
  (internal wire, not part of the public `INFRA_PG_*` / `INFRA_PGSERVER_*`
  surface).
- `appinfra pg erase` (and `make pg.*` equivalents) is scoped to the target
  instance — containers, volumes, networks; images are left in place with
  a post-erase note on manual reclaim.
- `appinfra pg erase` shows a preview and prompts for typed confirmation;
  `--yes` skips (required in non-interactive contexts).

### Removed
- `AppBuilder.with_name`, `with_version`, `with_standard_args`, `with_standard_arg`,
  `without_standard_args`, `with_main_tool` and `.advanced`: the name is the constructor
  argument, the rest moved to the `.cli`, `.version`, `.tools` and `.lifecycle` blocks.
- `ServerPlugin` and `ServeTool` from `appinfra.app.fastapi`: build the server inside a
  tool's `run()` instead; see [FastAPI Server](appinfra/docs/api/fastapi.md).
- `.logging.with_format` (nothing read the value), the app-side `ServerConfig` / `LoggingConfig`
  and `.server.with_middleware*` / `with_cors_origins` / `with_ssl` (never reached the app), and
  `ValidationBuilder` / `ValidationRule` (never applied).
- `AppBuilder.with_config_file` and the etc-dir fallback chain behind it (`resolve_etc_dir`,
  `get_etc_dir`, `get_project_root`, `get_config_file_path`, `get_default_config`,
  `PROJECT_ROOT`, `ETC_DIR`, `DEFAULT_CONFIG_FILE`, `DEFAULT_CONFIG_FILENAME`): declare the
  source with `.config.with_spec(namespace, name)`; the file loads under the protocol chain.
- `App.setup_config`, `App.loaded_config_paths` and `appinfra.app.create_config`: read
  `app.config` after setup, and `app.config_path` for the file it came from.
- `ConfigBuilder`, `ServerConfigBuilder`, `LoggingConfigBuilder` and their `create_*_builder`
  factories from `appinfra.app.builder`: unreferenced duplicates of the `AppBuilder` blocks.
- `appinfra.config.resolve_config_source`, `xdg_candidates`, `include_root_for` and
  `find_project_local`: folded into `ConfigSpec` as `resolve()`, `xdg_candidates()`,
  `include_root` and `project_local()`.

### Fixed
- `appinfra scaffold` writes the base config to `<name>/etc/infra.yaml` inside the package and
  lists it as package data, so the generated app resolves it under the config protocol and starts.
- `appinfra pg` and `make pg.*` targets exit with install guidance when
  no container runtime is on `PATH`.
- `make pg.server.up` readiness wait probes over TCP. On a fresh volume the
  socket probe reported ready against the image's temporary init server.
- `ThreadRunner.wait_healthy()` reliably raises `RunError` for a service that
  exits during startup on Python 3.13+, instead of sometimes reporting RUNNING.
- `ConfigWatcher.stop()` returns within 2s on macOS when called right after
  `start()`; watchdog's FSEvents emitter could otherwise block it forever
  (https://github.com/gorakhargosh/watchdog/issues/64).
- `AppBuilder.build()` configures plugins before anything is realized from the builder, so
  what a plugin sets on any block in `configure()`, tools, hooks, routes, config, flags or
  tracked packages, reaches the app.
- Console handler `format_*` options in YAML (`format_pretty_print` and the like) reach the
  handler; they were dropped when the handler was created from config.
- Database log handler: batched inserts with rows that differ in optional
  columns (`extra_data`, `exception_info`) no longer fail on a missing bind
  parameter.
- Examples updated to current API and verified via `make examples.check`.
- `App.main()` on an app with no registered tools calls `run_no_tool()` instead
  of raising `AttributeError` on the missing `tool` argument.
- Database log handler: batches always insert through a single `executemany`.
  The bulk-insert attempt that preceded it could never succeed and was removed.

## [0.10.5] - 2026-09-03

### Added
- `appinfra.config.xdg_candidates(namespace, package)`: pure helper that
  enumerates config file candidates in XDG search order (per-package
  before unified within each dir; `$XDG_CONFIG_HOME` before
  `$XDG_CONFIG_DIRS`). See
  [Config Protocol](appinfra/docs/guides/config-protocol.md).
- `Config(project_root=...)`: override the include-authorization boundary.
  Required for user overlays that `!include` a bundled base whose own
  siblings must resolve inside the package. Corrected in the v1 guide.
- `appinfra.config.include_root_for(base_config)`: helper returning the
  base file's `etc/` dir — the tight include-authorization boundary for
  overlays.
- `appinfra.config.resolve_config_source(namespace, package, base,
  custom_etc_dir=None)`: one-call v1 precedence chain (`--etc-dir` > XDG >
  bundled base), returning `(path, project_root)`.
- `AppBuilder.with_config_spec(namespace, package, base_config)`: v1
  config auto-loading. Compose with `.with_standard_args(etc_dir=True)` to
  expose the `--etc-dir` escape hatch; mutually exclusive with
  `with_config_file`.
- Config Protocol guide: rule 6 documents `--etc-dir` as user-authoritative
  over XDG when the CLI exposes it.

### Changed
- `yaml.load`/`yaml.load_file`/`Config`: relative and absolute
  `!include*` paths follow distinct authorization rules against
  `project_root` and `allowed_paths` (see docstrings).
- `Config` project-root derivation uses `etc/*.yaml` marker discovery.

## [0.10.4] - 2026-09-02

### Added
- `allowed_paths` on `yaml.load`, `yaml.load_file`, and `Config`: explicit
  per-path allowlist that lets `!include*` reach specific files (e.g.
  `["~/.myapp.yaml"]`) even when outside `project_root`. `!include*` also
  now `~`-expands its path unconditionally (parity with `!path`). `!path` is
  unchanged.

### Fixed
- `make check.raw` no longer reports a spurious failure when a pytest marker
  bucket collects zero tests. Empty collection now renders as gray-skip,
  matching `make check`.

## [0.10.3] - 2026-08-31

### Added
- `appinfra.subprocess.Lazy`: factory wrapper that defers value construction until after
  the pickle boundary, enabling FastAPI subprocess mode on Python 3.14+ with `forkserver`/`spawn`.

### Fixed
- Dev version string now PEP 440 compliant (`0.10.2.dev0+g...` format).

## [0.10.2] - 2026-08-29

### Added
- Python 3.14 support. CI matrix extended to include 3.14 alongside 3.11–3.13;
  `pyproject.toml` classifiers now declare the tested range.
- `examples/quickstart.py`: minimal `AppBuilder` + `@app.tool` runnable example
  mirroring the README, suitable as a first-user starting point.

### Fixed
- Minor logging cleanup at framework init.

### Removed
- `_PositionalFilteringGroup.add_argument_group()` (private): argparse never
  supported semantic nesting of argument groups and Python 3.14 hard-rejects the
  call. Top-level `add_argument_group` on the parser wrapper is unchanged.

## [0.10.1] - 2026-08-27

### Added
- `App.sleep(seconds)`: shutdown-aware sleep for worker threads. Returns `True` if a shutdown
  signal fired during the wait, `False` if the full time was slept. Drop-in for `time.sleep`
  so SIGTERM does not stall worker shutdowns.
- `cq spdx` subcommand: checks tracked source files (`*.py`, `*.pyi`, `*.sh`, Makefiles,
  Dockerfile) for SPDX license markers. `--fix` prepends the header; package attribution
  auto-derived from `pyproject.toml`. Reusable in downstream Apache-2.0 repos.
- `INFRA_DEV_CQ_SPDX` Makefile variable (default `false`): when `true`, adds a `cq spdx`
  step to `make check`. Enabled in appinfra's top-level Makefile.
- DCO (Developer Certificate of Origin) sign-off section in the contributing guide.
  Every commit must carry `Signed-off-by:`; enforcement via GitHub App at the org level.

## [0.10.0] - 2026-08-17

### Added
- `LifecycleManager.start_t`: read-only property exposing the monotonic timestamp from
  `initialize()` for elapsed-time measurement.

### Changed
- Default PostgreSQL version bumped from 16 to 18. Affects `etc/pg.yaml` (`pgserver.version`)
  and the CICD docker-compose image. Downstream projects pinning to 16 in their own
  `pg.yaml` are unaffected; those relying on the shipped default get 18. Compatible with
  psql clients v14+.
- macOS: now validated in CI (full test suite passing on darwin).

### Fixed
- `appinfra.db.pg.PG`: `create_db=True` now takes effect at construction rather than
  only on explicit `.connect()` or `.migrate()`.
- `appinfra.db.pg.vector`: `Vector` is now resolved lazily via PEP 562 `__getattr__`.
  Consumers of `appinfra.db` that don't use vector features avoid the pgvector/numpy
  import chain. Import paths are unchanged.
- Documentation: code examples updated to match current API signatures (`PG`, `Manager`,
  `Config` imports and constructor patterns). Added coverage for `SecretStr.ensure()`,
  `LifecycleManager.start_t`, standard CLI opt-in, and container runtime env vars.

## [0.9.0] - 2026-07-16

### Added
- `appinfra.db.pg.ensure_object` / `with_object_lock`: race-safe first-touch DDL via
  transaction-scoped Postgres advisory lock.
- Generic tag chain composition for YAML loader: `!policy !source ARG` or `!source ARG !policy`
  syntax normalizes to `!chain:source+policy`. Initial chains: `!deep !include(?)`.
- `SecretStr` wrapper in `appinfra.yaml` for masked-by-default secret values; plaintext via
  `.reveal()`. `SecretStr.ensure(v)` coerces `str | SecretStr` to `SecretStr` at boundaries.
- `!env VAR !secret` chain: resolves `VAR` via `env_overrides` / `os.environ`, returns `SecretStr`.
- `!env` now consults the loader's `env_overrides` map before `os.environ`.

### Changed
- **Breaking:** Solo `!secret ${VAR}` is rejected at parse time. Use `!env VAR !secret`.
- **Breaking:** Removed `HasMaskedStr` protocol from `appinfra.log.serialize`. Use `SecretStr`.
- **Breaking:** Removed `SecretLiteralWarning` from `appinfra.yaml` public API (dead code).
- **Breaking:** `pgserver.postgres_conf` is now a curated whitelist (`max_connections`,
  `shared_preload_libraries`, `work_mem`, `autovacuum`). Unknown keys error with supported set.
- **Breaking:** `INFRA_*` env overrides on undeclared yaml paths raise `UndeclaredConfigPathError`.
  Declare defaults in yaml first.

### Fixed
- `INFRA_*` env overrides on declared list fields preserve list type for single-value overrides.
- `make pg.server.up` with `postgres_conf` now works under podman-compose.
- Replication primary now applies whitelisted `postgres_conf` entries.
- pgserver persists `PGDATA` on a named volume; `pg.server.down` no longer destroys data.
- pgserver volume mounts are pg18-compatible (`/var/lib/postgresql`).
- `make pg.server.up.repl` standby starts on pg18+ (PGDATA parent now traversable).
- `pg.server.clean` removes volumes for any `pgserver.name`, not only the default.
- JSON log extras render opaque types (e.g., `sqlalchemy.engine.url.URL`) via `str()`.
- `SecretStr` values survive `!deep !include` merge without coercing to plain `str`.

## [0.8.0] - 2026-06-04

### Added
- `AppBuilder.with_standard_arg(name, **argparse_kwargs)` overrides any argparse kwarg
  (`default`, `help`, `metavar`, ...) of a standard CLI arg without subclassing `App`. Example:
  `.with_standard_args(log_level=True).with_standard_arg("log_level", default="DEBUG")`.
- `App.etc_dir` property exposes the framework-resolved etc directory for the current run.
  Populated when `etc_dir` is opted in via `with_standard_args(etc_dir=True)`, even without
  `with_config_file()`. See `examples/04_configuration/etc_dir_only_example.py`.
- `PG.session(autocommit=True)` mode for AUTOCOMMIT isolation — avoids BEGIN/COMMIT round-trips
  for better performance on read-heavy workloads. Each statement commits immediately.
- `-c/--config` CLI argument for config file selection — works standalone (direct path) or with
  `with_config_file()` (overrides filename within etc-dir); absolute paths and `./` prefixed paths
  load directly, plain filenames resolve from etc-dir or cwd
- `log` alias for `with_standard_args()` — `with_standard_args(log=True)` enables all 7 log-related
  args at once (`log_level`, `log_location`, `log_micros`, `log_topic`, `log_colors`, `log_json`,
  `quiet`)
- `help` standard arg — controls whether `-h/--help` is added (default: True)
- `config_file` standard arg — controls whether `-c/--config` is added (default: False)
- `pg.clean.internal` Makefile target — no-confirmation entry point for dropping all configured
  databases. Lets downstream projects compose database cleanup into their own higher-level
  targets without re-prompting. Mirrors the existing `cicd.erase.internal` /
  `pg.server.clean.internal` pattern.
- `INFRA_CONTAINER_CMD` / `INFRA_COMPOSE_CMD` configuration — parameterizes the container runtime
  used by `pg.*` / `cicd.*` Makefile targets and the helper shell scripts. Defaults to `docker` /
  `docker compose`; set to `podman` / `podman compose` in `Makefile.local` to run the local-dev
  container layer under Podman.
- `INFRA_NO_CONFIRM=1` env var — bypasses the `areyousure` confirmation prompt for destructive
  Make targets (`pg.server.down`, `pg.server.clean`, `cicd.erase`, `install`, ...). For CI and
  non-interactive scripts.
- CI: `check-no-db` job verifies that `make check` passes on a clean runner with no postgres,
  docker, or podman — the path a fresh contributor takes on first clone. Catches regressions
  where tests forget to skip on PG-unavailable, or imports require runtime services.

### Removed
- `make release` and `make release.check` — targeted a non-existent `master` branch and
  bypassed the documented release flow (release PR to develop, `--no-ff` merge to main,
  semver tag, CHANGELOG promotion). Use the documented protocol instead.
- `pg.do_clean` Makefile target — unfinished extension stub (typo'd `$(pg_databases)`,
  hardcoded `proxy` database, kept `areyousure` despite being intended as a no-confirm
  variant). Replaced by `pg.clean.internal`.

### Changed
- **Breaking:** `PG.session()` is now a context manager that auto-commits on success, rolls back on
  exception, and always closes. Code using `session = pg.session()` must change to
  `with pg.session() as session:`. Use `pg._create_session()` if you need raw session access
  (internal use only). New `autocommit=True` parameter enables AUTOCOMMIT isolation for read-heavy
  workloads.
- **Breaking:** `ScopedPG` now uses a dedicated connection pool per schema (was: shared pool with
  `SET LOCAL search_path` per transaction). This ensures consistent schema isolation for all
  operations. `ScopedPG` instances are cached by schema name on the parent PG to avoid creating
  redundant pools. The `session(autocommit=True)` parameter is forwarded to the internal PG.
- **Breaking:** Standard CLI args are now disabled by default (except `help`). Apps must explicitly
  opt-in via `with_standard_args()`. This makes minimal apps truly minimal (`-h` only). Use
  `with_standard_args()` with no arguments to enable all, or selectively enable with
  `with_standard_args(log=True, etc_dir=True)`.
- `with_config_file(from_etc_dir=True)` now automatically enables the `etc_dir` standard arg, so
  `--etc-dir` is available without explicit opt-in when using deferred config loading
- PG-dependent tests now skip via a single `@pytest.mark.require_pg` marker with reason
  `pg-unavailable`, so `make check` shows one aggregated banner instead of per-test skip noise
- Internal refactor of `appinfra/yaml/__init__.py`: 7 per-load parameters consolidated behind a
  `_LoadContext` dataclass so private helpers no longer re-thread the bag (worst signature went
  from 10 to 4 params). Public `load()` / `load_file()` signatures unchanged
- `make install` now builds a wheel (`pip wheel . --no-deps -w dist/`) and publishes it to each
  `$VENV/share/$INFRA_DEV_PKG_NAME/wheels/` with mode derived from `$VENV/share/` (refuses to
  install when `$VENV/share/` does not exist). Consumers (container builds, ops handoff) read
  from the stable per-venv path instead of the dev checkout
- `pg.clean.internal` validates each database name against `^[A-Za-z_][A-Za-z0-9_]*$` and skips
  unsafe entries; valid names are passed as quoted identifiers to `DROP DATABASE`. Closes a
  small SQL-interpolation sharp edge in the existing loop body
- `pg.server.up`, `pg.server.down`, `pg.server.reboot`, and `pg.server.up.repl` now block on
  readiness/teardown (up to 30s) before returning, instead of returning immediately after
  `compose up -d` / `down`. Eliminates flaky "not ready" failures in chained targets. The
  underlying `pg.server.wait.up` auto-detects single vs replication mode. Downstream callers
  with their own readiness loop will see harmless double-waits.

### Fixed
- `SchemaManager` connect listener now commits after `SET search_path` — fixes search_path being
  rolled back by SQLAlchemy's pool reset when a connection is returned without an explicit commit
- `SchemaManager` no longer executes redundant `SET search_path` on every connection checkout —
  the `connect` listener already sets it when connections are created, eliminating an extra
  network round-trip per query (significant for high-latency connections like VPN tunnels)
- `make check` no longer spams `STATUS_DIR/skips: No such file or directory` under fail-fast —
  `record_skips` rewritten from `grep | while` (loop ran in a grandchild subshell that outlived
  `kill -KILL` on its bg job) to `mapfile` + `for`, with a `wait` in cleanup before `rm -rf`
- `make setup` is now stable — `appinfra scripts-path` was emitting a "build info" log line on
  stdout, mangling `$(…)` so the install_deps.py path test failed; setup now uses
  `appinfra -q scripts-path` and adds `sql,service` to `INFRA_DEV_SETUP_EXTRAS` as a fallback
- `make setup` can now bootstrap when PyYAML is missing — `Makefile.config` probes for `yaml`
  once and exposes `_INFRA_PYYAML_OK`; `Makefile.pg` and `Makefile.docs` gate their parse-time
  `$(shell ...)` calls on it so setup completes from a fresh venv
- `make env` now prints `INFRA_DOCS_CONFIG_FILE` / `INFRA_PG_CONFIG_FILE` values; previously
  referenced the undefined names `INFRA_DOCS_CONFIG` / `INFRA_PG_CONFIG`, so the output was empty
- `Makefile.cicd` now self-resolves its include path via `cicd_local := $(dir $(realpath ...))`
  (the same pattern `Makefile.pg` already uses); previously depended on the caller defining a
  `$(local)` variable, silently breaking downstream consumers that included `Makefile.cicd`
  standalone

## [0.7.0] - 2026-05-07

### Added
- `!env` YAML tag for environment variable resolution at parse time — `!env VAR` (required, raises
  if missing), `!env VAR:default` (fallback value), `!env? VAR` (optional, returns None if missing)
- `DotDict` is now generic — use `DotDict[V]` for type-safe homogeneous value collections (e.g.,
  `DotDict[float]`); unparameterized `DotDict` defaults to `DotDict[Any]` via PEP 696, so bare
  `DotDict` works with strict mypy without requiring explicit `DotDict[Any]`
- `ReservedKeyError` exception — raised immediately when reserved LogRecord keys (e.g., `name`,
  `message`, `levelname`) are used in log `extra` dict, preventing silent overwrites
- `RateLimiter.time_until_next()` — returns seconds until next slot is available, for event loops
  that need timeout values without consuming a slot (matches `Ticker.time_until_next_tick()`)
- `make reinstall` target — runs uninstall then install to clean orphaned files after removing
  source files from a package

### Changed
- **Breaking:** `LifecycleCallbackDefinition` now has `after_lifespan: bool = True` — startup
  callbacks run AFTER user lifespan enters by default, so user dependencies (database, message
  queues) are initialized before "server started" logs; set `after_lifespan=False` for the old
  behavior where callbacks run before lifespan
- `Config` internal attributes (`_enable_env_overrides`, `_config_path`, etc.) are now stored as
  true object attributes rather than dict entries — they no longer appear in `keys()` or iteration
- `make check` now shows error output inline for non-pytest failures (last 30 lines), in addition
  to the existing pytest failure summary; fail-fast behavior is preserved

### Fixed
- `after` field in log `extra` dict is now only treated as timing at top level; nested dicts with
  an `after` key are formatted normally (field name preserved, no time conversion)
- `%` characters in nested dict values are no longer double-escaped; `{'costs': {'pct': '99%'}}`
  now correctly logs as `99%` instead of `99%%`
- `pg_test_schema` fixture race condition when parallel test suites share schema names; each suite
  now uses unique prefix via `INFRA_CHECK_PYTEST_SUITE` env var (unit_gw0, integ_gw0, e2e_gw0, etc.)

## [0.6.1] - 2026-04-14

### Added
- `!include?` YAML tag for optional includes — returns `{}` if file is missing instead of raising
- `!deep !include` / `!deep !include?` syntax for overlay pattern — included values win over
  document values (opposite of `!deep *anchor` where document wins)
- `AppBuilder.with_config_file(optional=True)` parameter — skips missing config files instead of
  raising
- `load_file(path)` convenience function — loads YAML with automatic file context for includes

### Changed
- **Breaking:** `!include` YAML tag now raises an error if the included file is missing. Previously,
  missing includes were silently ignored. Use `!include?` for optional includes that return `{}`
  when the file is missing.
- **Breaking:** `with_config_file()` now raises `FileNotFoundError` if the config file is missing.
  Previously, missing files were silently ignored. Use `optional=True` for the old behavior.

## [0.6.0] - 2026-04-13

### Added
- `RateLimiter(initial=...)` parameter — controls whether first call waits or goes through
  immediately
- Guide: [Decorator API with Config Files](appinfra/docs/guides/decorator-config-pattern.md)
- HTTP rate limiting middleware for FastAPI (`appinfra.app.fastapi.ratelimit`) with
  `TokenBucketLimiter`
- Service execution framework (`appinfra.service`) — runners, channels, and lifecycle management
  for background services
- `Channel` and `AsyncChannel` are now protocols — custom transports can implement the interface
  directly
- `Service.lg` property for accessing the logger instance

### Changed
- **Breaking:** Removed `tool()` and `argument` decorator methods from `AppBuilder`. Use
  `@app.tool()` / `@app.argument()` on the built `App` instead — build first, then decorate.
  See [Decorator API with Config Files](appinfra/docs/guides/decorator-config-pattern.md).
- **Breaking**: `Channel` and `AsyncChannel` are now **protocols** — smart transports (ZMQ, gRPC)
  can implement the interface directly; the concrete implementations are `BufferedChannel` and
  `AsyncBufferedChannel` which wrap a `Transport` with correlation and redelivery;
  `ThreadChannel`, `ProcessChannel`, `AsyncThreadChannel`, `AsyncProcessChannel` removed —
  use `QueueChannelFactory`/`ProcessQueueChannelFactory` or `BufferedChannel(transport)`;
  `isinstance(x, Channel)` still works (`@runtime_checkable`)
- **Breaking**: `ChannelFactory` replaced by `QueueChannelFactory`, `ProcessQueueChannelFactory`,
  `AsyncQueueChannelFactory`, `AsyncProcessQueueChannelFactory` — each with a single
  `create_pair()` method
- **Breaking**: `ChannelPairFactory` protocol uses single `create_pair()` method instead of
  separate `create_thread_pair()`/`create_process_pair()`
- **Breaking:** `IPCChannel.submit()` no longer takes a separate `request_id` parameter. The ID is
  now extracted from the request object's `id` attribute. This simplifies the API and prevents
  mismatches between the request ID and the request object.
  - Old: `await ipc.submit(request_id, request, timeout=30.0)`
  - New: `await ipc.submit(request, timeout=30.0)` (request must have `.id` attribute)
- FastAPI subprocess mode now uses `ProcessRunner` from the service package instead of the internal
  `SubprocessManager`. This provides better integration with the service execution framework and
  enables monitor-based auto-restart.

### Fixed
- `python -m appinfra.version.build_info` now includes `MODIFIED` field, matching setuptools hook
- `make check` reported `cq.strict` target even when `INFRA_DEV_CQ_STRICT=false`
- Documentation index files referenced non-existent `exceptions.md` (renamed to `errors.md` in v0.5.0)
- Missing API doc reference for `fastapi.md` in `docs/api/index.md`
- Missing guides in `docs/index.md`: api-stability, framework-integration, pytest-plugin
- Missing example sections in `docs/index.md` and `examples/README.md` for examples 07-12

## [0.5.0] - 2026-03-14

### Fixed
- `make check` now shows failing test names and error details when tests fail
  (previously only showed pass/fail count with no details)
- `RateLimiter` is now thread-safe: concurrent calls from multiple threads no longer
  cause race conditions that could result in exceeding the rate limit
- `RateLimiter` no longer allows burst at startup: first request now waits like
  subsequent requests, preventing thundering herd when multiple threads start
  simultaneously

### Changed
- **BREAKING:** Renamed error classes for consistency (shorter names):
  - `ApplicationError` → `AppError` (appinfra.app.errors)
  - `ConfigurationError` → `ConfigError` (appinfra.app.errors)
  - `LogConfigurationError` → `LogConfigError` (appinfra.log.errors)
  - `InvalidConfigurationError` → `InvalidConfigError` (appinfra.time.sched)
- **BREAKING:** Renamed exception modules from `exceptions.py` to `errors.py` for consistency:
  - `appinfra.exceptions` → `appinfra.errors`
  - `appinfra.log.exceptions` → `appinfra.log.errors`
  - `appinfra.net.exceptions` → `appinfra.net.errors`
  - Update imports: `from appinfra.exceptions import ...` → `from appinfra.errors import ...`
- **BREAKING:** FastAPI `ServerBuilder` and `Server` now require `lg: Logger` as first parameter:
  - Before: `ServerBuilder("name")` / `Server(name="name", ...)`
  - After: `ServerBuilder(lg, "name")` / `Server(lg, name="name", ...)`
  - Enables queue-based subprocess logging that inherits main process log level
  - Exception handlers using `self._lg` now log at correct level in subprocess mode
- **BREAKING:** FastAPI lifecycle callback failures now raise `CallbackError` instead of being swallowed:
  - Startup, shutdown, and exception callbacks that fail now propagate errors
  - Errors are logged first if logger is available, then `CallbackError` is raised
- **BREAKING:** Using both `with_lifespan()` and `with_on_startup()`/`with_on_shutdown()` now raises
  `ConfigError` instead of logging a warning and ignoring callbacks

### Added
- `ScopedPG` for per-operation schema selection without engine-level binding:
  - `pg.scoped("schema_name")` returns a `ScopedPG` instance
  - Sessions have `search_path` set at session level, not via engine event listeners
  - Single PG instance can serve multiple schemas (no instance caching needed)
  - `scoped.session()` is a context manager with automatic commit/rollback/close
  - `scoped.ensure_schema()` creates schema if it doesn't exist
- FastAPI: `ExceptionHandler` base class for subprocess mode with Logger support:
  - Handles Logger pickle/unpickle automatically; subclass and implement `handle()`
  - Build-time validation catches unpicklable handlers with clear error messages
- FastAPI: Queue-based subprocess logging forwards logs to main process:
  - Subprocess Logger inherits level from main process (e.g., debug, info, warning)
  - Uses `Logger.queue_config()` and `Logger.from_queue_config()` pattern
- FastAPI: Logger injection in subprocess mode:
  - Route handlers: access via `request.state.lg` (set per-request by middleware)
  - Middleware: access via `request.app.state.lg` (set at startup, available immediately)
  - Due to middleware ordering, custom middleware runs before logger injection middleware
- FastAPI: New error classes `CallbackError` and `ConfigError` for cleaner error handling
- `!deep` YAML tag for recursive deep merging with YAML merge keys (`<<`):
  - Standard merge keys do shallow merge (nested dicts replaced entirely)
  - `!deep` enables deep merge where nested dicts are recursively merged
  - Supported syntaxes:
    - `<<: !deep *anchor` - deep merge single anchor
    - `<<: !deep [*a, *b]` - deep merge all items in list
    - `<<: [*a, !deep *b]` - mixed shallow/deep per item
    - Multiple `<<:` keys with independent shallow/deep control
  - Example: template `{nested: {a: 1}}` + override `{nested: {b: 2}}` = `{nested: {a: 1, b: 2}}`
- `!include` now always deep merges when used with merge keys (`<<: !include "file.yaml"`)
- `!reset` YAML tag to bypass deep merge for specific keys:
  - Use when you want to completely replace a value instead of deep merging
  - Example: `options: !reset` followed by indented content replaces entire `options`

### Fixed
- Added `setuptools` to dev dependencies (required by `sphinx.setup_command`)
- Test for `!path` YAML tag now uses non-existent paths to avoid symlink resolution issues
- `PG` testing fixtures now handle `create_db` race conditions with pytest-xdist:
  - Uses PostgreSQL advisory locks to coordinate database creation across workers
  - Prevents "database already exists" errors when multiple workers start simultaneously
- `MPQueueHandler` now recursively sanitizes exceptions in `__infra__extra` for pickling.
  Previously only handled the `exception` key; now handles any key and nested structures.

## [0.4.1] - 2026-02-25

### Added
- `FieldDict` - typed DotDict with field declarations for IDE autocomplete:
  - Required/optional fields with defaults, `field(default_factory=...)` for mutable defaults
  - `__post_init__` hook for computed fields, optional `strict=True` mode
- `appinfra.testing` pytest plugin with `expected_skip` marker for acceptable skips:
  - Prefixes skip reasons with `[expected]` for filtering in `check.sh`
  - See `appinfra docs show pytest-plugin` for usage
- `check.sh` now displays skip summary with grouped reasons:
  - Shows count and reasons for skipped tests at end of check output
  - Expected skips (marked with `[expected]`) are filtered from warnings
  - Helps identify unintentional test skips that need attention
- `make check.nt` target for running code quality checks without tests:
  - Runs formatting, linting, type checking, docstring coverage
  - Skips all test suites (unit, integration, e2e, security, performance)
  - Useful for quick feedback during development

### Fixed
- `make install` and `make install.e` now clean build artifacts before installing:
  - Removes `*.egg-info`, `.dist`, `.build`, `dist`, `build` directories
  - Prevents stale cached files from being reinstalled after `make uninstall`
- Test directory `tests/infra/app/fastapi/` renamed to `tests/infra/app/fastapi_tests/`:
  - Prevents package shadowing when pytest-xdist adds test directories to `sys.path`
  - Eliminates spurious "FastAPI not available" skips in parallel test runs

## [0.4.0] - 2026-02-20

### Fixed
- `INFRA_DEV_SKIP_TARGETS` now works for pytest targets in `Makefile.pytest`:
  - Supported targets: `test.unit`, `test.integration`, `test.e2e`, `test.perf`, `test.security`
  - Skipping a target also skips its verbose variant (e.g., `test.e2e` skips `test.e2e.v`)
  - Use case: Projects needing custom test configurations (e.g., GPU tests with `-n 0`)

### Added
- `appinfra.py` top-level entry point for running CLI during development:
  - Ensures local source takes precedence over installed package
  - Run with `./appinfra.py` instead of `python ./appinfra/cli/cli.py`
- `DependencyError` exception for clear error messages when optional dependencies are missing:
  - Shows which package is missing and how to install it
  - Example: `Database logging requires 'sqlalchemy' which is not installed. Install it with: pip install appinfra[sql]`
- `[sql]` optional extra for database features (sqlalchemy, sqlalchemy-utils, psycopg2-binary):
  - Core appinfra no longer requires sqlalchemy - install only if using database features
  - Enables faster CLI startup and smaller install footprint for non-database use cases
  - Database logging (`log.builder.database`) and database module (`db`) require this extra
- `[all]` optional extra that includes all other extras (dev, docs, sql, ui, fastapi, validation, hotreload):
  - Single install command for full development environment: `pip install appinfra[all]`
- `Backoff` class for exponential backoff retry logic:
  - Configurable base delay, max delay, growth factor, and jitter
  - `wait()` method for blocking backoff (sleeps and returns delay)
  - `next_delay()` method for non-blocking usage (returns delay, increments attempt)
  - `reset()` method to reset attempt counter after successful operations
  - Full jitter pattern (delay * 0.0-1.0) to avoid thundering herd problems
- Non-blocking `RateLimiter.try_next()` method for event loops that cannot block:
  - Returns `True` if operation is allowed (updates `last_t`), `False` if rate limited
  - Does not modify state when returning `False` (safe to call repeatedly)
  - Mirrors `Ticker.try_tick()` semantics: "attempt if ready, skip if not"
  - Use case: Rate-limit retries in message-processing loops without blocking signal handling
- Non-consuming `RateLimiter.can_proceed()` method for availability checks:
  - Returns `True` if rate limit would allow an operation, `False` if rate limited
  - Does NOT consume a rate limit slot (never modifies `last_t`)
  - Safe to call repeatedly - multiple calls return the same value
  - Use case: Event loops that need to check availability without committing to an operation
- Non-blocking Ticker API for mixed event sources (`time_until_next_tick()` and `try_tick()`):
  - `time_until_next_tick(now=None)` returns seconds until next tick (use as timeout for event loops)
  - `try_tick(now=None)` executes tick if ready, returns `bool` (works with or without handler)
  - Both methods accept optional `now` parameter for drift-free operation with shared timestamps
  - Supports timing oracle mode without handler: `if ticker.try_tick(): do_work()`
  - Example: `msg = channel.recv(timeout=ticker.time_until_next_tick()); ticker.try_tick()`
- `TickerMode` enum for timing behavior control:
  - `FLEX` (default): Flexible timing - fixed-rate from tick start, no catch-up (resets if late)
  - `STRICT`: Strict timing - maintains average rate by catching up if tasks run slow
  - `SPACED`: Spaced timing - waits full interval from task completion for guaranteed minimum spacing
- Monotonic time for drift-free ticker operation:
  - All Ticker timing now uses `time.monotonic()` instead of `time.time()`
  - Immune to NTP adjustments, daylight saving time changes, and system clock modifications
  - Guaranteed monotonic progression for accurate interval timing
  - Works correctly with Python's `sched.scheduler`

### Changed
- Coverage output directory renamed from `.coverage/` to `.cover/`:
  - Avoids conflict with pytest-cov's `.coverage` SQLite database file
  - Updated in Makefile.pytest, docker-compose.yml, and GitHub workflows
- Code quality checker (`appinfra cq cf`) now excludes hidden directories by default:
  - Skips `.build/`, `.cover/`, `.venv/`, and other dotfile directories
  - Skips `__pycache__/` directories
  - Prevents false positives from build artifacts
- Linter configuration (ruff, mypy) now excludes build artifact directories:
  - `.build`, `.dist`, `.cover`, `.htmlcov`, `.site`
- Type annotation cleanup (internal):
  - Replaced string-quoted self-returns with `typing.Self` across builder classes
  - Removed unnecessary `from __future__ import annotations` from ~20 files
  - Enabled ruff rule UP037 to enforce unquoted type annotations
  - Standardized forward reference handling via future annotations only where needed
- Ticker timing is now drift-free by capturing `time.monotonic()` once per tick
  - Accurate: 3600 ticks in exactly 3600 seconds (for `secs=1`)
  - No accumulated drift from multiple time queries per tick

### Fixed
- `@builder.tool` decorator now compatible with `with_main_tool()`:
  - `DecoratedTool.set_args()` now accepts `skip_positional` parameter matching base `Tool` class
  - Previously raised `TypeError: got an unexpected keyword argument 'skip_positional'`
- RateLimiter API docs corrected to match actual implementation (`per_minute`/`next()` instead of
  incorrect `max_calls`/`period`/`acquire()`)
- Ticker API mode mixing protection: `try_tick()` and `run()` cannot be mixed on the same instance
  - Prevents state corruption from shared `_first` flag between different API modes
  - Clear error message: "Cannot call run() after using try_tick()"
- `make type` and `make check` now use separate mypy cache directories for package vs examples:
  - Package uses `.mypy_cache/pkg/`, examples use `.mypy_cache/examples/`
  - Prevents cache invalidation caused by different mypy flags between the two runs
  - Reduces repeated type check time from ~17s to ~1s (cache now works correctly)

## [0.3.5] - 2026-02-11

### Added
- Standard CLI arguments for agent-friendly log output:
  - `--log-json` - Output logs in JSON format (overrides YAML handler `format: text`)
  - `--no-log-colors` - Disable colored log output (overrides YAML handler `colors: true`)
  - Both flags apply to all console handlers defined in config, not just the first one
  - Available by default; disable with `.with_standard_args(log_json=False, log_colors=False)`
- `ConsoleHandlerConfig.colors` parameter for handler-specific color control. When set, overrides
  the global `LogConfig.colors` setting for that specific handler.
- Configuration precedence guide (`docs/guides/configuration-precedence.md`) documenting the full
  override hierarchy: CLI args > Environment variables > YAML config > Defaults. Also covers
  topic-level priorities (API=10, CLI=5, YAML=1) and handler override behavior.
- Docstring coverage checking via `interrogate`:
  - `make cq.docstring` - Report docstring coverage without failing
  - `make cq.docstring.strict` - Fail if below threshold
  - Integrated into `make check` with percentage display (e.g., `95.30% ≥ 95%`)
  - Configurable via `INFRA_DEV_DOCSTRING_THRESHOLD` (default: 80, set to 0 to disable)

### Changed
- `DotDict.__init__()` now accepts dict as positional argument, matching built-in `dict()` API:
  - `DotDict({"a": 1, "b": 2})` now works alongside existing `DotDict(a=1, b=2)`
  - Kwargs override positional dict values when both are provided
  - Backward compatible - existing code using only kwargs continues to work
- Default coverage threshold lowered from 95% to 80% (`INFRA_PYTEST_COVERAGE_THRESHOLD`)
  - Projects can override to higher thresholds as needed
  - appinfra itself still uses 95% for both test and docstring coverage

### Fixed
- Environment variable overrides with hyphenated YAML keys now handle edge cases correctly:
  - Fixed `AttributeError` crash when env vars target non-dict YAML values (scalars, lists, null)
  - Fixed ambiguous key matching - `INFRA_SERVICES_WEB_SERVER_PORT` now correctly prioritizes
    exact matches (`web_server`) over shorter matches (`web`)
  - Scalar and null values are now replaced with dicts when env vars create nested paths
  - List values remain unchanged when env vars attempt nested overrides (cannot traverse into lists)
  - Added comprehensive test coverage (23 new tests) for edge cases and backward compatibility
- Coverage display formatting now consistent across all projects:
  - Both actual and target percentages show 1 decimal place (e.g., `89.9% ≥ 90.0%`)
  - Uses pessimistic floor rounding to prevent misleading displays (89.99% shows as 89.9%, not 90.0%)
  - Previously varied between 0-2 decimals depending on pytest output
- PG config normalization - plain dict configs now converted to DotDict instead of SimpleNamespace,
  providing consistent dot-notation access across all config types

## [0.3.4] - 2026-02-03

### Added
- Documentation for merge policy and release process in contributing guide
- Multiprocess logging support (`appinfra.log.mp`) for child processes:
  - **Queue mode**: `MPQueueHandler` in subprocesses sends records to parent via `LogQueueListener`
  - **Independent mode**: `LoggingBuilder.to_dict()`/`from_dict()` for self-sufficient subprocess logging
  - `Logger.with_queue(queue, name)` convenience method for subprocess queue handlers
  - Automatic exception formatting before pickling (traceback preserved across processes)
  - Database handlers are excluded from serialization (not supported in multiprocess mode)
- Simplified queue config API for multiprocess logging:
  - `Logger.queue_config(queue)` - Creates a picklable config dict containing queue, level, and
    `LogLevelManager` rules. One call captures everything workers need.
  - `Logger.from_queue_config(config, name)` - Creates a subprocess logger from the config. Pattern-based
    level rules are restored and applied based on the logger name.
  - `LogLevelManager.to_dict()` / `from_dict()` - Serialize and restore topic-based level rules for
    multiprocess scenarios
- `ErrorContext` and `IncludeContext` dataclasses in `appinfra.yaml` for error location tracking

### Changed
- Refactored `appinfra.yaml` from single module to package for better maintainability.
  Public API unchanged - all existing imports (`load`, `Loader`, `deep_merge`, `ErrorContext`,
  `IncludeContext`, `SecretLiteralWarning`) continue to work.

### Fixed
- Examples now work when run from the repository. Path setup was incorrect (`parents[2]` instead
  of `parents[3]`), causing the local `yaml/` module to shadow PyYAML. Also added missing path
  setup to 3 examples and removed stale `02a_app_using_framework` directory.
- YAML `!include` directive errors now logged with file location instead of failing silently.
  Previously, when `AppBuilder.with_config_file()` loaded a config with a bad `!include`
  (missing file, circular include, etc.), the error was silently swallowed, resulting in empty
  config sections with no indication of what went wrong. Now errors are stored during config
  loading and logged with file path, line number, and column once the logger is initialized.
- Variable interpolation in section includes (`!include './file.yaml#section'`) now works
  correctly. Previously, `${sibling.key}` references to other sections in the same source file
  would fail because section extraction happened before variable resolution. Now variables are
  resolved within the full file context before extracting the section.

## [0.3.3] - 2026-01-29

### Added
- PostgreSQL schema isolation for parallel test execution and multi-tenant applications. Each `PG`
  instance can use a dedicated schema (e.g., `test_gw0`, `test_gw1`) to isolate data. Useful for
  running tests with pytest-xdist without race conditions.
  - `PG(logger, config, schema="my_schema")` - Initialize with schema isolation
  - `pg.schema` property - Get configured schema name
  - `pg.create_schema()` - Create the schema if it doesn't exist
  - Tables are created in the schema during `pg.migrate()`
  - Queries are routed via `search_path` (includes `public` for extension visibility)
- `SchemaManager` class for direct schema management (`appinfra.db.pg.SchemaManager`)
- Pytest fixtures module for schema-isolated testing (`appinfra.db.pg.testing`):
  - `pg_test_schema` - Generates unique schema name per pytest-xdist worker
  - `pg_isolated` - Session-scoped PG with schema isolation
  - `pg_session_isolated` - Per-test session with auto commit/rollback
  - `pg_clean_schema` - Fresh schema for each test
  - `pg_migrate_factory` - Context manager factory for PG with migrations (recommended)
  - `make_migrate_fixture(Base)` - Legacy factory for migration fixtures
- `schema` field in database config for declarative schema isolation

### Fixed
- `make check` fail-fast now immediately kills remaining background jobs when a check fails.
  Previously, fail-fast only stopped waiting for results while other checks (especially tests)
  continued running in the background until script exit.
- `PytestAssertRewriteWarning` when using `appinfra.db.pg.testing` with `make_migrate_fixture`.
  The new `pg_migrate_factory` fixture avoids the warning by not requiring imports from the module.

## [0.3.2] - 2026-01-25

### Added
- PEP 561 `py.typed` marker file for type checker support. Downstream packages can now use appinfra's
  type annotations with mypy/pyright without `--ignore-missing-imports`.
- Documentation for argparse positional argument ordering limitation in `app.md`
- `INFRA_DEV_MYPY_FLAGS` variable for passing extra flags to mypy (e.g., `--follow-imports=skip`
  for projects with large dependencies like torch/transformers that cause mypy to hang)
- `INFRA_DEV_SKIP_TARGETS` variable to skip built-in targets (`fmt`, `lint`, `type`, `cq`) so
  projects can provide their own implementations (e.g., custom mypy flags per directory)

### Changed
- `Tool.lg` property now returns `Logger` instead of `Logger | None`. Raises `MissingLoggerError`
  if accessed before `setup()`. This eliminates the need for defensive `if self.lg:` checks or
  `assert self.lg is not None` in tool code. The logger is always available after `setup()` runs.

### Fixed
- `check.sh` now runs E2E and Performance tests sequentially using `-n 0` instead of `-n 1`.
  Previously, `-n 1` still used pytest-xdist with a single worker, which behaves differently than
  true sequential execution.
- `check.sh` now respects `PYTEST_PARALLEL` for E2E and Performance test commands, allowing parallel
  execution when explicitly enabled.

## [0.3.1] - 2026-01-20

### Added
- Lifecycle callback support for FastAPI ServerBuilder:
  - `with_on_startup(callback)` - Run async callbacks when app starts
  - `with_on_shutdown(callback)` - Run async callbacks when app shuts down (continues on errors)
  - `with_lifespan(context_manager)` - Use FastAPI's modern lifespan pattern
  - `with_on_request(callback)` - Run callbacks before each request (after custom middleware)
  - `with_on_response(callback)` - Run callbacks after each request (can modify response)
  - `with_on_exception(callback)` - Run callbacks on unhandled exceptions
- Request/response callbacks run inside custom middleware, allowing access to auth state and other
  middleware-injected context
- Startup callback failures now include callback name in error message for easier debugging
- Shutdown callbacks continue executing even if earlier callbacks fail (errors are logged)
- `INFRA_DEV_CQ_EXCLUDE` variable for excluding directories from function size checks. Set glob
  patterns (e.g., `INFRA_DEV_CQ_EXCLUDE := examples/* scripts/*`) to skip specified paths in both
  `make cq` and `make check`.

### Fixed
- `with_on_startup()` no longer breaks IPC response queue in subprocess mode. Previously, using
  lifecycle callbacks with `.subprocess.with_ipc()` caused responses to never be delivered because
  FastAPI ignores `on_event()` handlers when a lifespan is present. IPC polling is now integrated
  directly into the adapter's lifespan context manager.
- `with_main_tool()` no longer causes positional argument conflicts with subcommands. Previously,
  main tool positional args were hoisted to the root parser, consuming arguments before the
  subcommand name could be recognized (e.g., `./app query "file"` would fail because `"query"` was
  consumed by the main tool's positional arg). Now only optional arguments are hoisted.
- YAML merge keys (`<<: *anchor`) now work correctly when source tracking is enabled. Previously,
  Config class would fail with `ConstructorError` when loading YAML files using anchors and merge
  keys.

## [0.3.0] - 2026-01-15

### Added
- Custom Docker image support for PostgreSQL server via `pgserver.image` config field. Enables using
extension images like `pgvector/pgvector:pg16` or `timescale/timescaledb:latest-pg16`. When `image`
is specified, `version` becomes optional. The image must be PostgreSQL-compatible (based on official
  `postgres` image) as docker-compose passes postgres-specific CLI arguments.
- PostgreSQL server configuration via `pgserver.postgres_conf` dict for passing `-c key=value`
  parameters to postgres. Supports strings, integers, booleans (converted to on/off), and lists
  (joined with commas for `shared_preload_libraries` etc.).
- Declarative PostgreSQL extension support via `dbs.<name>.extensions` list. Extensions are created
  with `CREATE EXTENSION IF NOT EXISTS` during `PG.migrate()`. Extension names are validated to
  prevent SQL injection.
- Lifecycle hooks for PG class: `pg.on_before_migrate(callback)` and `pg.on_after_migrate(callback)`
  for custom setup/teardown during migrations. Callbacks receive a SQLAlchemy connection object.

### Changed
- Removed hardcoded PostgreSQL parameters from docker-compose files. Server now starts with
  PostgreSQL defaults unless `postgres_conf` is specified. Recommended settings are documented.

### Fixed
- `appinfra.db.pg.PG` now accepts dict configs by normalizing them to `SimpleNamespace` at
  initialization. Previously, dict configs would silently fail because `getattr()` on a dict returns
  the default value instead of the dict key value.
- `DotDict` now correctly prioritizes data over inherited dict methods. Previously, keys like
  `copy`, `pop`, or `update` would return the dict method instead of the stored value.

## [0.2.1] - 2026-01-11

### Fixed
- `appinfra.db.pg` now uses consistent attribute access pattern (`getattr`) throughout instead of
  dict-style `.get()`. This allows using SimpleNamespace, dataclasses, or any object with attributes
as config. Affected: `ConfigValidator`, `PG.readonly`, `PG.migrate()`,
`ConnectionManager.connect()`.

## [0.2.0] - 2026-01-11

### Added
- API documentation for CLI framework (`cli.md`), configuration (`config.md`), network (`net.md`),
  observability (`observability.md`), security (`security.md`), and subprocess (`subprocess.md`)
- Configurable coverage threshold via `INFRA_PYTEST_COVERAGE_THRESHOLD` (default: 95.0, set to 0 to disable)
- SQLite database support (`appinfra.db.sqlite`) for lightweight/embedded use cases
- pgvector extension support (`appinfra.db.pg.vector`) for embedding storage and similarity search
- SQLite integration fixtures for fast DB tests (no external server needed)
- Session-start cleanup for stale debug tables (prevents orphaned tables from accumulating)
- Session detachment utilities (`appinfra.db.utils`) for background processing
- Test for debug table retention-on-failure behavior
- YAML frontmatter support for `appinfra docs search` - docs can include searchable keywords/aliases
- Fuzzy matching for `appinfra docs search` via `--fuzzy` flag with configurable `--threshold`
- Root-level SECURITY.md symlink for GitHub security integration discoverability
- CodeRabbit AI code review integration (`.coderabbit.yaml`) for automated PR reviews
- CODEOWNERS file requiring @serendip-ml approval for all changes

### Changed
- Restructure `docs/README.md` as focused user guide with Architecture and Packages sections
- Default PostgreSQL version changed from 17 to 16 (psql client compatibility issues with PG17)
- Database names standardized to `infra_main` and `infra_test` to avoid global name conflicts
- Replace `exec()` with `importlib.util` in version/info.py for safer module loading

### Removed
- **BREAKING:** Remove automatic path resolution from `Config` class. The `resolve_paths` parameter
  has been removed. Path resolution now requires the explicit `!path` YAML tag. This provides a
  cleaner mental model: without `!path`, paths remain as literal strings; with `!path`, paths are
  resolved relative to the config file and tilde (`~`) is expanded. Migration: add `!path` tag to
  config values that need path resolution (e.g., `file: !path ./logs/app.log`).

### Fixed
- Fix flaky integration tests with pytest-xdist by skipping stale table cleanup on worker processes
- Fix documentation links to use actual paths instead of symlinks (GitHub doesn't follow symlinks)
- Suppress passlib `crypt` module deprecation warning (upstream issue, Python 3.13 compatibility)
- Coverage directory handling in Makefile (properly cleans existing .coverage file/directory)

## [0.1.3] - 2026-01-05

### Added
- `DotDict.require()` method - raises `DotDictPathNotFoundError` if path not found

### Changed
- `DotDict` now subclasses `dict` - `isinstance(dotdict, dict)` returns `True`
- Removed SECURITY.md symlink from repository root (still available via `appinfra docs`)

### Fixed
- LICENSE now displays properly on GitHub (converted from symlink to real file)
- `appinfra docs show LICENSE` command now works correctly
- Removed obsolete symlink resolution step from release workflow
- CONTRIBUTING.md symlink now points directly to `appinfra/docs/` for single-click navigation

### Documentation
- Added missing `select_table` parameters (`default_index`, `column_spacing`) to UI docs
- Added shared arguments pattern for tool hierarchies (base class and mixin patterns)

## [0.1.2] - 2026-01-05

### Fixed
- Wheel builds now work correctly (reversed symlink direction: real files in `appinfra/`, symlinks at root)
- Duplicate CI checks on develop branch PRs
- Docker build context and paths for new project structure
- Coverage job configuration (postgres service, cleanup, output paths)

### Changed
- Restructured CI workflow: lint gate runs first, then parallel test matrix
- Shortened workflow and job names for cleaner GitHub UI
- Consolidated coverage output under `.coverage/` directory
- Aligned `make cicd.test` with GitHub CI workflow

## [0.1.1] - 2026-01-03

### Added
- README as PyPI project description

### Changed
- Lowered performance test threshold for CI environments

## [0.1.0] - 2026-01-02

### Added
- Advanced logging system with structured output, custom levels (TRACE/TRACE2), and multiple handlers
- PostgreSQL database layer with connection pooling, query logging, and migration support
- Application framework with fluent AppBuilder API, tool registry, and lifecycle management
- Time utilities: Ticker (periodic execution), Scheduler (cron-like), Delta (duration formatting), DateRange
- Network components: TCP/HTTP server with single-process and multiprocessing modes
- Core utilities: DotDict, LRU cache, rate limiting, YAML configuration with environment overrides
- Comprehensive test suite with 95% coverage across unit, integration, performance, security, and e2e tests
- Documentation for all major components and configuration patterns
- Security best practices and vulnerability reporting policy

### Changed
- Package renamed to `appinfra` (install and import both use `appinfra`)

[Unreleased]: https://github.com/llm-works/appinfra/compare/v0.15.0...HEAD
[0.15.0]: https://github.com/llm-works/appinfra/compare/v0.14.1...v0.15.0
[0.14.1]: https://github.com/llm-works/appinfra/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/llm-works/appinfra/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/llm-works/appinfra/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/llm-works/appinfra/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/llm-works/appinfra/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/llm-works/appinfra/compare/v0.10.5...v0.11.0
[0.10.5]: https://github.com/llm-works/appinfra/compare/v0.10.4...v0.10.5
[0.10.4]: https://github.com/llm-works/appinfra/compare/v0.10.3...v0.10.4
[0.10.3]: https://github.com/llm-works/appinfra/compare/v0.10.2...v0.10.3
[0.10.2]: https://github.com/llm-works/appinfra/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/llm-works/appinfra/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/llm-works/appinfra/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/llm-works/appinfra/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/llm-works/appinfra/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/llm-works/appinfra/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/llm-works/appinfra/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/llm-works/appinfra/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/llm-works/appinfra/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/llm-works/appinfra/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/llm-works/appinfra/compare/v0.3.5...v0.4.0
[0.3.5]: https://github.com/llm-works/appinfra/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/llm-works/appinfra/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/llm-works/appinfra/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/llm-works/appinfra/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/llm-works/appinfra/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/llm-works/appinfra/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/llm-works/appinfra/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/llm-works/appinfra/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/llm-works/appinfra/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/llm-works/appinfra/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/llm-works/appinfra/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/llm-works/appinfra/releases/tag/v0.1.0
