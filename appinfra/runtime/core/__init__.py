# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime and the kinds of task it runs: on its event loop, on a thread,
in a child process. What appinfra.runtime builds on spawn(), Chan and
StopToken (Group, Pool) sits beside this package, and its public API is
exported from appinfra.runtime, not from here."""
