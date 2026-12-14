# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Channels between tasks, like Go's chan, promises built on them, select over
both, the latest value of a state, and the stop signal their waits take."""

# Lock order, for chan/. A thread takes a lock only while it holds
# none that comes after it here, and no lock is held across a wait or a call
# into the caller's code:
#
#   1. Correlator._lock       under it: a route's Chan
#   2. Endpoint._lock         under it: a waiter is settled, which may take a
#                             Latest's or a Relays' lock, and a frame posted
#   3. Relays._lock           never held across a call to a far link
#   4. Chan._lock, Latest._lock
#                             under a Chan's: its waiters are woken, which may
#                             take 5 to 7. Several Chans' at once only in
#                             select, sorted by id()
#   5. _Select._lock          under a Chan's, or alone
#   6. Home._lock             after a Chan's, never before: dropped before a
#                             Chan's is taken (Home._cancel(), close())
#   7. Conn._cond             IO._lock under it
#   8. IO._lock               last: nothing is called while it is held
#
# Posting a frame (Endpoint._post()) takes no lock but IO's: it is safe under
# any of the others.
#
# Leaves, under which no other lock is taken but IO's through a post:
# LinkCodec._lock and _ANSWERING. Those of the runtime are leaves too:
# core/crossing.py's _Sink._lock, _ChildControls._lock and _once()'s;
# core/task.py's _ACCEPTING, which rt-io takes as a task is accepted, nothing
# called while it is held; and Slot._lock, of scheduler/slot.py, which rt-io
# takes as a task ends: a frame is posted under it. It is reentrant, as a
# garbage collection may take it where it is held.
# ThreadWaiter._lock is not a mutex: it parks its thread, and wake() releases it.

from .chan import Chan, Reply
from .correlator import Correlator
from .errors import ClosedError, ResponseError, StoppedError
from .latest import Latest
from .promise import Promise
from .select import Recv, Send, aselect, select
from .stop import StopSignal

__all__ = [
    "Chan",
    "ClosedError",
    "Correlator",
    "Latest",
    "Promise",
    "Reply",
    "ResponseError",
    "Recv",
    "Send",
    "StopSignal",
    "StoppedError",
    "aselect",
    "select",
]
