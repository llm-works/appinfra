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
#                             Latest's lock, and a frame posted
#   3. Chan._lock, Latest._lock
#                             under a Chan's: its waiters are woken, which may
#                             take 4 to 6. Several Chans' at once only in
#                             select, sorted by id()
#   4. _Select._lock          under a Chan's, or alone
#   5. Home._lock             after a Chan's, never before: dropped before a
#                             Chan's is taken (Home._cancel(), close())
#   6. Conn._cond             IO._lock under it
#   7. IO._lock               last: nothing is called while it is held
#
# Posting a frame (Endpoint._post()) takes no lock but IO's: it is safe under
# any of the others.
#
# Leaves, under which no other lock is taken but IO's through a post:
# LinkCodec._lock, Peers._cond, _ANSWERING and Inbox._lock. A lock of chan's user that rt-io
# takes, in a control, a watcher or a post, must be a leaf too.
# _Answer._lock, of inbox.py, comes before 3: it is held to post to a Chan and to
# close a Latest.
# ThreadWaiter._lock is not a mutex: it parks its thread, and wake() releases it.

from .chan import Chan, Reply
from .correlator import Correlator
from .errors import BacklogError, ClosedError, ResponseError, StoppedError
from .inbox import Inbox, InboxClient, InboxConfig
from .latest import Latest
from .promise import Promise
from .select import Recv, Send, aselect, select
from .stop import StopSignal

__all__ = [
    "BacklogError",
    "Chan",
    "ClosedError",
    "Correlator",
    "Inbox",
    "InboxClient",
    "InboxConfig",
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
