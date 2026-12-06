# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Channels between tasks, like Go's chan, promises built on them, and select
over both."""

from .chan import Chan, Reply
from .correlator import Correlator
from .errors import ClosedError, ResponseError
from .promise import Promise
from .select import Recv, Send, aselect, select

__all__ = [
    "Chan",
    "ClosedError",
    "Correlator",
    "Promise",
    "Reply",
    "ResponseError",
    "Recv",
    "Send",
    "aselect",
    "select",
]
