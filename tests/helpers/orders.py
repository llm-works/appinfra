# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Every order of a state machine's events, for tests that play each one."""

import itertools
from collections.abc import Callable, Iterable


def orders(
    groups: Iterable[Iterable[str]], possible: Callable[[str], bool]
) -> list[str]:
    """Each order of the events of one alternative from every group, one letter
    an event, that *possible* keeps; sorted, each once."""
    found: set[str] = set()
    for choice in itertools.product(*groups):
        for order in itertools.permutations("".join(choice)):
            if possible(joined := "".join(order)):
                found.add(joined)
    return sorted(found)
