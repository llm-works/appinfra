# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Cancel and kill: the tree of a runtime's tasks, how a stop goes down it,
and the time each task gets. The public names are exported from
appinfra.runtime."""

# No imports here: the runtime's config needs timeout.py, and the modules
# that need the config import this package
