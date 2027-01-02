# Runtime: Channels

Part of the [Runtime](../runtime.md) reference.

## Chan

`Chan[T](capacity)` is a one-way FIFO channel between tasks of either kind. A send waits while
`capacity` values are buffered; with capacity 0 a send waits for a receiver to take the value.
With capacity `None` the buffer has no bound and a send never waits: for senders that must not,
such as a callback or sync code on the event loop; on a channel of another process such a sender
calls `post()` ([below](#channels-across-processes)). Nothing then slows a fast sender down; its
values pile up until received. `len(ch)` tells the receiver how many wait, so it can decide what
a depth means: log it, alert, or slow its senders.

| Thread code | Coroutine | Meaning |
|-------------|-----------|---------|
| `ch.send(v, timeout=None, *, stop=None)` | `await ch.asend(v, timeout=None, *, stop=None)` | send, waiting for room |
| `ch.post(v)` | `ch.post(v)` | send on an unbounded channel, waiting for nothing |
| `ch.flush()` | `ch.flush()` | on a channel of another process: wait until what was posted is written |
| `ch.recv(timeout=None, *, stop=None)` | `await ch.arecv(timeout=None, *, stop=None)` | receive, waiting for a value |
| `for v in ch:` | `async for v in ch:` | receive until closed and drained |
| `ch.close()` | | end the channel |
| `len(ch)` | | values waiting to be received |

- `timeout=0` means do not wait (`TimeoutError` when the call would have to wait)
- after `close()`, a receive still gets the buffered values, then raises `ChanClosedError`; a
  send raises `ChanClosedError`. A value handed to a receiver that is cancelled before it resumes
  comes back to the channel, closed or not, and a later receive takes it. A receive does not wait
  for it: once every receiver of a closed channel has stopped, such a value is lost
- an `asend()` that is cancelled, or an `aselect()` with a `ChanSend`, may have sent its value all
  the same. `asyncio.wait_for()` and `asyncio.timeout()` cancel it too, so their `TimeoutError` does
  not tell either. With `timeout=` or `stop=` it is known: `TimeoutError` and `StoppedError` mean
  the value was not sent
- `send()`, `recv()`, `asend()`, `arecv()`, `call()`, `acall()`, `select()` and `aselect()` take
  `stop=`, a [`StopSignal`](tasks.md#stopsignal) or a [`StopEvent`](../utilities.md#ending-a-wait):
  the wait ends with `StoppedError` once it is set. Without it a wait goes on past a stop of the
  waiting task. One that need not wait completes either way, so a stopped task still drains what is
  there
- on an event loop's thread, `send()` and `recv()` take only `timeout=0`: coroutines await
  `asend()` and `arecv()`. A `send()` on an unbounded channel is allowed there with any timeout,
  as it never waits
- `post(v)` is for an unbounded channel only, and raises `TypeError` on one with a capacity. On
  a channel of this process it is `send(v)`. It matters for a channel of another process, below:
  there `send()` waits for the home's answer, and `post()` does not

## Select

`select(*cases, timeout=None, stop=None)` waits until one of several channel operations can
complete, completes exactly that one, and returns its position and the value received (`None` for
a send). Among cases ready at once, one is chosen at random. `aselect()` is the same in a
coroutine; cancelled, it may have completed a send ([Chan](#chan)).

```python
from appinfra.runtime import Chan, ChanClosedError, ChanRecv, aselect


async def merge(a: Chan[str], b: Chan[str]) -> list[str]:
    cases, seen = [ChanRecv(a), ChanRecv(b)], []
    while cases:
        try:
            i, v = await aselect(*cases, timeout=5.0)
        except ChanClosedError as e:
            del cases[e.index]  # that input is done
            continue
        seen.append(v)
    return seen
```

With `timeout=0`, a select that cannot complete at once raises `TimeoutError`:

```python
try:
    select(ChanSend(out, v), timeout=0)
except TimeoutError:
    dropped += 1
```

A closed channel's case raises `ChanClosedError`, its `index` naming the case.

`ChanRecv` takes a [`Promise`](#promise) too. Its case completes once the promise is settled or
failed, and gives the promise itself, whose `wait(0)` returns the value or raises the error. The
select never raises a promise's error, so its own `TimeoutError`, `StoppedError` and
`ChanClosedError` keep their meaning. A promise stays ready once settled, for every select on it.
It is not a `ChanSend` case: `TypeError`.

```python
def serve(requests: Chan[str], ended: Promise[int]) -> int:
    while True:
        i, got = select(ChanRecv(requests), ChanRecv(ended))
        if i == 1:
            return got.wait(0)  # what `ended` was settled with, or its error
        handle(got)
```

A case on a [channel handed to a process task](#channels-across-processes) works in the channel's
home only. In another process, making the case raises `TypeError`: a select completes exactly one
case, and a proxy's operations are decided in its home. What a select there would do takes
another shape:

- waiting for data or a stop: `recv(stop=this_task().stop)` ends with `StoppedError` once the
  task is stopped
- waiting on several inputs: one channel carrying tagged values, `(source, value)`, instead of a
  channel per input
- receiving from a proxy among other cases: a thread task that receives from the proxy and sends
  each value on to a local `Chan`, which the select then waits on

A send on a proxy has no such shape: a select cannot choose it against other cases, so it is made
on its own.

The forwarding task takes each value off the proxy before the select chooses: that receive is not
one of the select's cases, and no other receiver of the proxy gets the value, whichever case the
select completes. A stop of the task while it passes a value on ends a `send()` given `stop=` with
`StoppedError`, the value still in its hands: the task handles that value, which nothing else
will receive.

## Latest

`Latest(value)` holds one value, the newest, for any number of readers: a state, such as a load
or a phase, where a `Chan` carries events that must each arrive. A reader that waits is woken at
every `set()`, and may miss a value that another follows.

```python
from appinfra.runtime import Latest

load = Latest(0)
load.set(3)
load.wait(lambda n: n < 5, timeout=10.0)  # 3
```

| Member | Meaning |
|--------|---------|
| `get()` | the value now |
| `set(value)` | replace the value and wake every reader; ignored once closed |
| `wait(until, timeout=None, *, stop=None)` | block until `until(value)` is true; return that value |
| `await latest.awaited(until, timeout=None, *, stop=None)` | the same in a coroutine, on any event loop |
| `follow(chan)` | have each value received from *chan* set it, and the end of *chan* close it; returns a function that ends the following |
| `close()`, `is_closed()` | keep the value for good; whether it is |

- a wait given `stop=` ends with `StoppedError` once that signal is set, and any wait with
  `ChanClosedError` once it is closed on a value `until` is not true of
- it stays in its process. `follow()` is how one process reads another's state: the one sends on
  a `Chan`, the other has a `Latest` follow it. The end of the process the `Chan` was made in
  closes the `Latest`; so does a value that cannot cross, and the waits raise its error

## Promise

A value settled one time and waited for by any number of callers, in any process of the runtime.
The first `settle()` or `fail()` is final; a later one is ignored.

| Member | Meaning |
|--------|---------|
| `settle(value)` | settle with *value*, unless it is settled already. Never waits |
| `fail(error)` | settle with *error*, which every wait raises, unless it is settled already. Never waits |
| `is_settled()` | `True` once settled |
| `wait(timeout=None, *, stop=None)` | block until settled; return the value or raise the error. `TimeoutError` if it is not settled in time; with a *timeout* of 0 it answers at once |
| `await promise` | the same in a coroutine, on any event loop; bounded with `asyncio.wait_for()` |

A `Promise` is built on a `Chan` and behaves as one where the two meet:

- `wait()` takes `stop=`, as a wait on a channel does: it ends with `StoppedError` once that is set
- [`select()`](#select) waits on it among other cases, as `ChanRecv(promise)`, in the process it
  was made in
- it crosses into a process task as a `Chan` does, in the task's arguments or inside a value sent
  on a `Chan`. A copy there settles it and waits for it; the value is kept in the process the
  promise was made in, and each copy fetches it once
- a copy that settles it with a value that cannot cross, one that does not pickle there or does
  not unpickle where the promise was made, settles it with a `RuntimeError` naming why. A value
  settled in the promise's own process is kept as it is: if it cannot cross, each wait in
  another process raises the error pickling or unpickling it raised (`pickle.PicklingError` if
  it does not pickle there), and the waits in its own process still get it
- once the process it was made in has ended, `wait()` and `is_settled()` in a copy that has not
  read the outcome yet raise `ChanClosedError`, and a settle is dropped; a copy that has read it
  keeps it
- in another process than its own, `is_settled()` and `wait(0)` are refused on an event loop's
  thread, as a `Chan`'s calls are: `await promise` is for there

Settled by a task that waits for another, it holds one outcome for every reader: whichever
settles it first, the task's end or the code that gives up at a deadline. A task that ends just
after `join()` times out can still settle it first:

```python
ended = Promise[int]()


def settle() -> None:
    try:
        ended.settle(task.wait())
    except BaseException as e:  # the task's outcome, whatever it raised
        ended.fail(e)


rt.spawn(settle).detach()
task.cancel()
if not task.join(5.0):
    ended.fail(TimeoutError("gave up"))  # ignored if the task's end settled it first
```

## Channels across processes

Any `Chan` can be handed to a process task. It lives in the process that made it, its home.
Handed to a process task, in its arguments or inside a value sent to another process, it arrives
in the child as a proxy of the same channel, used there as here: `send`, `recv`, iteration,
`close`, and the coroutine forms.

```python
from appinfra.runtime import Chan, Runtime, Target


def squares(out: Chan[int], n: int) -> None:  # module level: the child imports it
    for i in range(n):
        out.send(i * i, timeout=10.0)
    out.close()


if __name__ == "__main__":
    with Runtime(lg) as rt:
        out: Chan[int] = Chan(4)
        child = rt.spawn(squares, out, 3, target=Target.ISOLATED)
        assert list(out) == [0, 1, 4]
        child.wait(timeout=10.0)
```

Request and reply needs no ids: each request carries the Chan its reply comes back on.

```python
requests: Chan[tuple[int, Chan[int]]] = Chan(16)
rt.spawn(
    serve, requests, target=Target.ISOLATED
)  # def serve(requests): for n, reply in requests: ...
reply: Chan[int] = Chan(1)
requests.send((21, reply), timeout=5.0)
result = reply.recv(timeout=5.0)
```

- the channel's semantics are the same in every process: capacity, including 0, many senders
  and receivers, close; the buffer and the waits are in the home, a proxy's calls go there
- a value is copied only as it crosses: a receiver in the home gets the value itself, as sent;
  one in another process gets a copy, pickled as the value crosses. A proxy's send pickles its
  value at once, so a value that cannot cross fails at that sender. A value sent in the home
  that cannot cross fails the receiver in another process that takes it, with
  `pickle.PicklingError`, and is lost; its sender is not told, and the home logs the error
- a value sent from another process that does not unpickle in the home raises at its sender, and
  is logged as an error in the home
- a proxy can be handed on to a third process: a `Chan` made in one child and used in another. Its
  calls go to its home over a link of the two children, which the main process sets up the first
  time one of them needs it and records; it carries none of their traffic. A value carrying such a
  Chan is handled where it arrives once the Chan's home has named it there, and what follows it on
  the same link waits meanwhile, a cancel or a new task for a `Scheduler`'s worker included: a home
  slow to answer holds all of it up (see [Work that holds the
  GIL](threads.md#work-that-holds-the-gil)). If the process that handed it on ends before its home
  learns of it, the value is lost where it arrives, as one that does not unpickle there, with
  `ChanClosedError`. A link ends with either of its processes, and is set up again for a process
  started anew. It costs a descriptor in each of the two; a child that never uses another child's
  Chan has none. If the main process cannot set the link up, out of descriptors, each value carrying
  such a Chan between the two is lost the same way, with that `OSError`; nothing is retried, and the
  next value that needs the link asks for it again. A `send()` or `asend()` of such a value to a
  Chan homed in another process raises the error at its sender, which may send it again; into a Chan
  of the sender's own process the value is lost at its receiver, as above
- a Chan's traffic goes through its home's process: one homed in the main process is served by
  that process's I/O thread for every child that uses it. For heavy traffic between children,
  home the Chan in one of them
- handing on works between the processes of one runtime, the main process and the children it
  started. A Chan of a process of another runtime, a second `Runtime` in the main process or
  one made in a child, raises `TypeError` where it is sent
- `Chan(n, process=False)` stays in its home: handed to a process task, the task fails with a
  `TypeError` naming `process=False`; inside a value sent to another process, it is a value
  that cannot cross, as above: a proxy's send raises that `TypeError` at the sender, and a value
  sent in the home fails the receiver with `pickle.PicklingError`. For a channel meant to stay
  local, so that its crossing raises
- a close on any side closes the channel for all of them; the home exiting fails the calls of
  every proxy with `ChanClosedError`; a proxy's process exiting drops its waiting calls, and the
  values it already sent stay. A process task's child that returns or raises writes what it
  posted before its link closes; one killed may lose what it did not `flush()`
- values a proxy sends or posts before its `close()` reach the home before the close, so a
  receiver gets each of them, then `ChanClosedError`. That holds for a `post()` too, which waits
  for nothing, and through a proxy handed on to a third process. It covers calls made on one
  thread, or ordered before the close; a send racing the close from another thread may come
  after it, and is refused
- order is kept per sending process: what one process sends a home arrives in the order sent,
  while what two processes send it may interleave. One order holds across processes: a task's
  end, as the main process sends it (a `TaskDone` on a `done` Chan), reaches a home after
  everything that task's process sent there
- on an event loop's thread a proxy refuses `send()`, `recv()` and `len()`, `timeout=0`
  included: coroutines `await asend()` and `arecv()`. Its `close()` only posts, and is taken there
- `post(v)` on a proxy of an unbounded channel sends without waiting, from any thread or event
  loop: sync code on a loop, a callback. The value is handed to the link and not answered.
  `timeout` bounds the wait for room; `post()` also skips the wait for the home's answer, and
  with it any report that the value did not arrive:

  | | waits for room | waits for the home's answer | sender told of a closed home or a value that does not unpickle |
  |---|---|---|---|
  | `send(v)` | yes | yes | yes |
  | `send(v, timeout=0)` | no | yes | yes |
  | `post(v)` | no: unbounded only | no | no: the value is dropped there |

  A value that does not unpickle in the home is logged there as an error; one sent after the
  home closed is dropped without a log. A value that does not pickle raises at the call, and
  once the link to the home has ended `post()` raises `ChanClosedError`; a post racing that end
  is dropped instead. For a sender that must know its value arrived, `send()` or `asend()`
- `flush()` on a proxy waits until what its process posted is written to the link, so that it
  arrives though the process then dies. It is not told of a value the home drops, and raises
  `ChanClosedError` if the link ends first. Any thread may call it but the runtime's I/O thread: on
  an event loop's thread it blocks the loop, some 50 µs, or as long as the link is backed up. In
  the home it does nothing
- limits of `post()`: as any send on an unbounded channel it has no back-pressure, so values a
  receiver does not keep up with pile up in the home's memory. A bounded channel of another
  process has no send that never waits: `send(v, timeout=0)` still waits for the home's answer,
  and is refused on an event loop's thread
- `select` works on a channel in its home; on a proxy, in another process, it raises
  `TypeError`: a select must complete exactly one case, and a proxy's are decided in its home

## Request and reply

`chan.call(make, timeout=None, *, stop=None)` sends a request and waits for its answer. It builds
a `ChanReply`, the request's return address, and sends `make(reply)`: the request, carrying it.
The task that handles the request answers through it, once.

```python
from dataclasses import dataclass

from appinfra.runtime import Chan, ChanReply, this_task


@dataclass
class Size:
    reply: ChanReply[int]


def handle(requests: Chan[Size]) -> None:
    while True:
        request = requests.recv(stop=this_task().stop)
        request.reply.answer(len(store))  # or request.reply.fail(KeyError("store"))


requests: Chan[Size] = Chan(None)
rt.spawn(handle, requests)
size = requests.call(Size, timeout=5.0)  # await requests.acall(Size), in a coroutine
```

- `call()` returns the answer, or raises the error the request was failed with. Its timeout
  bounds the send and the wait together: `TimeoutError` at the timeout, and `StoppedError` once
  the signal given as `stop=` is set, as for any Chan wait. `await acall()` is the same in a
  coroutine. A call that ends with `TimeoutError` or `StoppedError`, or an `acall()` that is
  cancelled, may have sent its request: the handler may still act on it
- `answer(value)` and `fail(error)` never wait, on any thread or event loop. An answer to a
  caller in another process is posted to it: the answerer does not wait for that process. A
  second answer through the same `ChanReply` raises `RuntimeError`; one through another copy of
  it, in another process, is dropped, as is one to a caller whose process has gone
- an answer that cannot cross back reaches the caller as a `RuntimeError` naming why: one that
  does not pickle in the answerer's process, or does not unpickle in the caller's, its class not
  importable there say. The same holds for a value and an error, and whether or not the
  answerer's process is still running
- a request and its reply cross into process tasks as Chans do, either way: a process task
  calls a server in its parent as the parent calls one in it

A caller that sends at one point and waits at another makes the `ChanReply()` itself: `wait()`
gives the answer, a later `wait()` the same one, and `await reply` waits in a coroutine.

A handler with many requests under way at once, or with answers of more than one value, takes them
from an [`Inbox`](#inbox).

## Inbox

An `Inbox` gives each request with a key, and the request is answered by that key: from any thread
or event loop, in any order, with one value or a stream of them. Its callers hold an `InboxClient`,
in the same process or in others.

```python
from contextlib import aclosing

from appinfra.runtime import Inbox, InboxClient, InboxConfig, Target


# where requests are made: here a task in a process of its own
async def ask(client: InboxClient) -> None:
    size = await client.asubmit("size", timeout=5.0)  # one answer
    async with aclosing(client.astream("items")) as items:  # one of many values
        async for item in items:
            if item is not None:
                print(item, "of", size)


# where they are handled
inbox = Inbox(InboxConfig())
rt.spawn(ask, inbox.client(), target=Target.ISOLATED)

for key, request in inbox:  # until inbox.close()
    if request == "size":
        inbox.reply(key, len(store))
    elif request == "items":
        for item in store:
            inbox.reply(key, item, final=False)
        inbox.reply(key, None)  # ends the stream, of an empty store too
    else:
        inbox.fail(key, KeyError(request))
```

- `reply(key, value)` ends the request, `reply(key, value, final=False)` has more to come, and
  `fail(key, error)` ends it with an error, raised at the caller after the values before it. None
  of them waits, but for a `reply()` given a `timeout` (below), and each returns `False` once the
  request has ended
- a stream ends with a value or an error. One that may be empty, or whose last value is not known as
  it is sent, ends with a value both sides agree on, as the `None` above
- `gone(key)` is a `StopSignal` set once the caller has left: it timed out, was stopped, closed its
  stream, or its process died. Given as `stop=` to the work's own waits, it ends work nobody waits
  for. A caller in another process may have left before its request is taken: the request can still
  be given, its signal set a moment later
- `max_unread` limits what one caller leaves unread, counted as each value's pickled size and 512
  bytes. A value with more to come that finds that much unread ends the request: the caller gets
  what was sent, then a `BacklogError`, and `reply()` returns `False`. A value that finds less is
  sent, whatever its size. Given a `timeout`, `reply()` waits for room instead, in a coroutine
  `await inbox.areply()`, and raises `TimeoutError` as it ends the request. The last value always
  goes, so one answer may be of any size. What is unread is held in the caller's process
- keys are numbers the `Inbox` issues, or what `Inbox(config, key=...)` reads from each request: its
  id, say. A request whose key another pending one has is refused, a `ValueError` at its caller.
  **An application's own keys must never repeat, however long it runs**: a late answer to a request
  that ended would go to the next one of that key. A `uuid4` made with the request is safe; a
  counter that restarts with its process, or an id a client chose, is not
- `submit()` and `stream()` are for threads, `asubmit()` and `astream()` for coroutines. `timeout`
  bounds all of a `submit()` and each value of a `stream()`, by default `response_timeout`; `stop=`
  ends the wait as for a Chan. Both hold though the `Inbox` is in another process that is stopped,
  or whose GIL is held: a request whose caller gave up meanwhile may still be given once that
  process runs again
- a client with `max_pending` requests unanswered raises `RuntimeError`. One whose caller gave up
  counts until the `Inbox`'s process has confirmed or dropped it, or ended. Each `inbox.client()`,
  and each copy in another process, counts its own
- no more than `max_pending` requests, of all clients, wait to be taken: while the handler takes
  none, a further one waits to be sent, within its `timeout`. One whose caller gave up keeps its
  place until the handler takes it
- values and errors are pickled, in one process too. A value that does not pickle raises from
  `reply()`, and the request goes on; in place of such an error the caller gets a `RuntimeError`
  naming it. One that does not unpickle at the caller, its class not importable there say, is a
  `RuntimeError` naming why
- `close()` takes no more requests; those taken can still be answered. A later request raises
  `ChanClosedError`, as does one to an `Inbox` whose process has ended. A caller already waiting as
  that process dies is not told: its wait ends at its timeout, or by its `stop`

The limits are an `InboxConfig`'s, given in code or read from a runtime section's `inbox` by
`Factory.inbox(name, key)` (see [Configuration](../runtime.md#configuration)). A client carries them
with it.

## Correlator

A reply Chan in the request, a [`ChanReply`](#request-and-reply), is the reply's return address,
and it works wherever both ends can hold Chans. Over a transport that carries something else, a
socket to a peer written in any language, the reply is found by a key it shares with its request
instead: a correlation identifier. `Correlator` does that matching over a message stream the
caller owns.

```python
from appinfra.runtime import Correlator

c: Correlator[Envelope] = Correlator(
    transport.send,  # send(message, timeout)
    key=lambda m: m.id,
    failed=lambda m: m.error is not None,
    final=lambda m: m.is_final,
)
# the thread that reads the transport hands each arrival over:
#     c.deliver(message)
reply = c.submit(Envelope(id=new_id(), body=...), timeout=5.0)
for chunk in c.stream(Envelope(id=new_id(), body=...), timeout=5.0):
    ...
request = c.recv(timeout=1.0)  # a message no call waits on: the peer's own request
c.send(answer_to(request))
```

- a message whose key a `submit()` or `stream()` waits on goes to that call; any other, and a
  reply arriving after its call timed out or was stopped, goes to the inbox `recv()` reads
- the call's route exists before the request is sent, so a reply arriving during the send finds
  it; two calls cannot wait on one key (`ValueError`)
- `deliver()` never waits, so the reading thread never stalls; the inbox has no bound
- `submit()`'s timeout bounds the send and the wait together, `stream()`'s each chunk; a reply
  for which `failed` is true raises `ChanResponseError`, its `response` the reply
- `stream()` sends when its first chunk is asked for; leaving early ends the call when the
  iterator closes: at once for a loop over `stream()` itself, at `close()` for one kept in a
  variable
- `close()` fails the waiting calls and any after with `ChanClosedError`, drops later arrivals,
  and lets `recv()` drain the inbox first; the transport stays the caller's
- `submit()`, `stream()` and `recv()` take `stop=`, as a Chan wait does; it does not reach the
  transport's send
