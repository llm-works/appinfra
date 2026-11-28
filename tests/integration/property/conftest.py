# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Hypothesis settings for the property tests, the only tests that use it."""

from hypothesis import settings

# Property tests check behaviour, not speed: Hypothesis's default deadline per
# example is a wall-clock bound, which a stalled worker on a shared runner breaks
settings.register_profile("appinfra", deadline=None)
settings.load_profile("appinfra")
