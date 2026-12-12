# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime config for tests that states the target they depend on."""

from typing import Any

from appinfra.runtime import Config, Target


def local_config(**fields: Any) -> Config:
    """A runtime Config whose default_target is LOCAL, whatever Config's own is."""
    return Config(default_target=Target.LOCAL, **fields)
