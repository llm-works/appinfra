# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Coverage settings for the processes the tests start."""

import glob
from pathlib import Path

PACKAGE = str(Path(__file__).resolve().parents[2] / "appinfra")


def for_children(settings: str) -> str:
    """Name the package by ``include`` in place of ``source`` in coverage's *settings*.

    A process measures the same files either way, but with ``source`` it also lists all of
    the package's files as it ends, to have those never run reported. The test process does
    that for the whole run. Settings with another source, or that cannot be read, are
    returned as they are.
    """
    from coverage.config import CoverageConfig  # only a run with coverage needs it

    try:
        config = CoverageConfig.deserialize(settings)
        if config.get_option("run:source") != [PACKAGE]:
            return settings
        config.set_option("run:source", None)
        config.set_option("run:include", [f"{glob.escape(PACKAGE)}/*"])
        return config.serialize()
    except Exception:  # the format is coverage's own: unchanged, they are only slower
        return settings
