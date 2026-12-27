# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's docs against what it exports."""

import re

import appinfra.runtime
from appinfra.cli.tools.docs_tool import get_docs_dir


def test_the_api_reference_names_every_export() -> None:
    """A name added to the API gets a row, or a place in one."""
    page = (get_docs_dir() / "api" / "runtime.md").read_text()
    table = page.partition("\n## API Reference\n")[2].partition("\n## ")[0]
    named = set(re.findall(r"`(\w+)", table))

    assert set(appinfra.runtime.__all__) - named == set()
