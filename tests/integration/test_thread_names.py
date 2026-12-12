# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Every thread appinfra starts is named appinfra-<pkg>-<role>, so a thread
dump shows which package each one belongs to: rt (runtime), lg (log), cfg
(config), cas, scripts. A task's thread is appinfra-rt-<id>, its spawn()
name after it."""

from __future__ import annotations

import multiprocessing as mp
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from appinfra.cas import conformance
from appinfra.config.watcher import ConfigWatcher
from appinfra.log.mp.queue_listener import LogQueueListener
from appinfra.runtime import Runtime, Target
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.shutdown()


def current_name() -> str:
    return threading.current_thread().name


async def loop_thread_name() -> str:
    return threading.current_thread().name


def process_name() -> str:
    return mp.current_process().name


class TestRuntime:
    def test_the_loop_thread(self, rt: Runtime) -> None:
        assert rt.spawn(loop_thread_name).wait(timeout=DUE) == "appinfra-rt-loop"

    def test_a_process_tasks_child(self, rt: Runtime) -> None:
        """The child process carries the task's label, as its thread would."""
        t = rt.spawn(process_name, name="db", target=Target.ISOLATED)
        assert t.wait(timeout=DUE) == f"appinfra-rt-{t.id}-db"


class TestLog:
    def test_the_queue_listener(self) -> None:
        listener = LogQueueListener(mp.get_context("spawn").Queue(), quiet_lg())
        listener.start()
        try:
            assert listener._thread is not None  # Private: the listener's thread
            assert listener._thread.name == "appinfra-lg-listen"
        finally:
            listener.stop()


class TestConfig:
    def test_the_watchers_stop_thread(self, tmp_path: Path) -> None:
        """The observer's stop runs on a thread of its own, bounded."""
        names: list[str] = []
        observer = MagicMock()
        observer.stop.side_effect = lambda: names.append(current_name())
        watcher = ConfigWatcher(quiet_lg(), tmp_path)
        assert watcher._stop_bounded(observer)  # Private: the bounded stop
        assert names == ["appinfra-cfg-stop"]


class TestCas:
    def test_the_conformance_threads(self) -> None:
        """A call made while the suite holds a lock, and the pruner."""
        names: list[str] = []
        store = MagicMock()  # its lock() a context manager doing nothing
        conformance._blocked_while(store, True, lambda: names.append(current_name()))
        conformance._finishes_while_shared_held(
            store, lambda: names.append(current_name())
        )
        pruned = threading.Event()
        repo = MagicMock()

        def prune(expire: int) -> None:
            if not pruned.is_set():
                names.append(current_name())
                pruned.set()

        repo.prune.side_effect = prune
        with conformance._pruning(repo):
            assert pruned.wait(DUE)
        assert names == [
            "appinfra-cas-call",
            "appinfra-cas-call",
            "appinfra-cas-prune",
        ]
