# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The store conformance suite itself: what it says of a store that fails it."""

import contextlib

import pytest

from appinfra.cas import MemoryStore
from appinfra.cas.conformance import StoreConcurrencyConformance
from appinfra.log import Logger


def test_a_lock_that_excludes_nothing_fails_naming_every_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryStore(Logger("test-cas"))
    monkeypatch.setattr(store, "lock", lambda *_, **__: contextlib.nullcontext())
    with pytest.raises(AssertionError, match="put, set_ref, delete_ref"):
        StoreConcurrencyConformance().test_writes_wait_for_the_exclusive_lock(store)
