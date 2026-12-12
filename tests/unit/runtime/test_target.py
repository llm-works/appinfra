# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn(target=...) refuses what is not a Target, before the runtime is asked
anything: the runtime here is not even running."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Runtime
from tests.helpers.runtime import local_config


@pytest.mark.parametrize("target", ["isolated", "nowhere", True])
def test_a_target_must_be_a_target(target: object) -> None:
    """A member's own value is refused too."""
    with pytest.raises(TypeError, match="target must be a Target"):
        Runtime(MagicMock(), local_config()).spawn(abs, 1, target=target)  # type: ignore[arg-type]
