# Ctrl-C and SIGTERM

What appinfra does with SIGINT (Ctrl-C) and SIGTERM, what a program can rely on, and the cases in
which Python itself makes a signal unsafe. The handlers are in `appinfra.interrupt`.

## What a signal does in Python

The system interrupts the process, and Python takes a note. The signal's handler, a Python function,
runs later: on the main thread, between two steps of whatever that thread is running. Two things
follow, and every case below comes from one of them:

- **The handler can run anywhere.** The code it interrupts may hold a lock, or have a change half
  made. A handler that needs the same lock waits for itself. One that raises, as Ctrl-C's
  `KeyboardInterrupt` does, leaves that code where it stands.
- **The handler may run late.** While the main thread blocks in a call, no Python code runs there.
  Usually the signal wakes the call, but not always.

## The contract

A handler of appinfra does one of two things. It never takes a lock, logs, or sets a
`threading.Event`.

| Who | On a signal | A second one |
|-----|-------------|--------------|
| `App` | raises `KeyboardInterrupt`; exit code 130 for SIGINT, 143 for SIGTERM | ignored, but under [`AppBuilder.runtime()`](app-builder.md#runtime-block) it kills what still runs |
| `with Ticker(...)` | notes it; the loop ends once the tick is done, and the program goes on | dropped for a second, then passed to the handler from before the block |
| `Runtime`, `Services` | no handler of their own; they stop in order as a `KeyboardInterrupt` leaves their block | kills what still runs; see [Runtime](runtime.md#ctrl-c-and-sigterm) |

`App.sleep()` returns `True` after either kind of signal, one noted by a `Ticker` included.

`interrupt.Noted` is what a `Ticker` uses, for a loop that must not be cut short:

```python
from appinfra import interrupt

noted = interrupt.Noted()
noted.begin()  # on the main thread
try:
    # Until the event is set or a signal has come; 5 s between the calls
    while not noted.wait(stop_event, 5.0):
        do_work()
finally:
    noted.end()  # the handlers from before are back
```

## Supported

- One SIGINT or SIGTERM to a program whose main thread waits: in `rt.join()`, `services.join()`,
  `task.wait()`, `App.sleep()` or a `Ticker`'s loop. The program stops in order.
- A second one while that stop waits for its tasks, as from a person who presses Ctrl-C again.
- Signals during a tick of a `with Ticker(...)` loop, any number of them.

## Not supported

appinfra does not prevent these. Each needs a signal at an unlucky moment, often within
microseconds, so they are rare. They are also why a test that passes a thousand times can hang once.

| Scenario | What can happen | Why |
|----------|-----------------|-----|
| Python 3.14, a signal as the main thread enters a `with lock:`, e.g. in a loop that spawns tasks | The lock stays held, and the program hangs at its next use | [python/cpython#148874](https://github.com/python/cpython/issues/148874), fixed in 3.15; 3.14.11 still has it |
| A signal as the main thread is inside `Condition` or `Event.set()`, on any version | The same | Both are Python code that takes a lock |
| Two signals within milliseconds, as from a script | The second cuts off the cleanup the first began: a runtime's tasks run on until the program exits | A `with` block's exit can be interrupted too |
| The same under `asyncio.run()` | The program hangs | asyncio's loop can lose the next step of a task, which then never ends |
| A signal just before the main thread blocks, or one the system gives to another thread | Nothing, until the call returns or another signal comes | [python/cpython#49565](https://github.com/python/cpython/issues/49565). The waits of a runtime and of a `with Ticker` block look again every 0.1 s; asyncio's loop does not |

## Staying clear of them

- **Let the main thread wait.** Spawn from a task, not from a loop on the main thread, and have the
  main thread `join()`.
- **Send one signal, and SIGKILL after a while.** This is what systemd (`TimeoutStopSec`),
  Kubernetes (`terminationGracePeriodSeconds`) and `podman stop` do. The SIGKILL also ends a program
  that hangs.
- **With asyncio, open the runtime inside the loop**, `async with Runtime(lg) as rt:` in the
  function given to `asyncio.run()`. If each Ctrl-C must be seen at once, handle it with
  `loop.add_signal_handler()`, which wakes the loop and interrupts nothing:

  ```python
  async def main() -> None:
      task = asyncio.current_task()
      asyncio.get_running_loop().add_signal_handler(signal.SIGINT, task.cancel)
      async with Runtime(lg) as rt:
          ...
  ```

- **In a handler of the program's own**, set a plain variable or raise `KeyboardInterrupt`. Do not
  log, take a lock, or set a `threading.Event`.

## In tests

A test that provokes one of the cases above hangs now and then, whatever the code under test does:

- To test a handler, call it, or use `signal.raise_signal()` in the test's own code.
- To test how a program stops, run it as its own process and wait until it says that it is up. Give
  its main thread a moment to reach its wait, 0.2 s, before each signal, and wait for the program's
  end with a deadline.
- Do not send signals at random moments, two at once, or while the main thread spawns tasks.
