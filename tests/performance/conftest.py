# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every performance test shares: a heap the collector need not walk."""

from tests.helpers.frozen_heap import frozen_heap  # noqa: F401  (autouse here)
