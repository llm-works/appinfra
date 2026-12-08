# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Channels between tasks, like Go's chan, promises built on them, select over
both, and the latest value of a state."""

from .chan import Chan, Reply
from .correlator import Correlator
from .errors import ClosedError, ResponseError
from .latest import Latest
from .promise import Promise
from .select import Recv, Send, aselect, select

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
    "aselect",
    "select",
]
