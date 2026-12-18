# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sweeping a task's sandboxes on a sandbox backend by their labels."""

import asyncio
import logging
import threading
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from nemo_evals.harbor import backend_sweep
from nemo_evals.harbor.backend_sweep import delete_labelled_sandboxes

TASK = {"nemo-run": "run-1", "nemo-task-index": "0"}


class _Backend:
    """Sandboxes with labels; ``fail`` names those whose delete fails, ``slow`` makes every call hang."""

    def __init__(self) -> None:
        """Two sandboxes of the task's first attempt, one of a rerun, and one each of another task and another run."""
        self.sandboxes: dict[str, dict[str, str]] = {
            "a": {**TASK, "nemo-attempt": "1"},
            "b": {**TASK, "nemo-attempt": "1"},
            "rerun": {**TASK, "nemo-attempt": "2"},
            "other-task": {"nemo-run": "run-1", "nemo-task-index": "1"},
            "other-run": {"nemo-run": "run-2", "nemo-task-index": "0"},
        }
        self.fail: set[str] = set()
        self.slow = False
        self.loose = False
        self.listing = threading.Event()
        self.listing.set()
        self.closed = False

    async def list_sandboxes(self, labels: Mapping[str, str]) -> list[Any]:
        """The sandboxes carrying every one of ``labels``, as the backend contract asks.

        A ``loose`` backend matches on the run alone, as one that encodes labels in a name may. Until ``listing``
        is set, the list waits, and then answers with the sandboxes there are by then.
        """
        if self.slow:
            await asyncio.sleep(60)
        while not self.listing.is_set():
            await asyncio.sleep(0.01)
        wanted = {"nemo-run": labels["nemo-run"]} if self.loose else labels
        return [
            SimpleNamespace(ref=SimpleNamespace(name=name), labels=own)
            for name, own in self.sandboxes.items()
            if wanted.items() <= own.items()
        ]

    async def delete(self, ref: Any) -> None:
        """Delete the sandbox, unless the test made its delete fail."""
        if ref.name in self.fail:
            raise RuntimeError(f"delete of {ref.name} failed")
        del self.sandboxes[ref.name]

    async def aclose(self) -> None:
        """Record that the sweep closed the backend it created."""
        self.closed = True


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    """The backend the sweep creates by name, whatever name it asks for."""
    fake = _Backend()

    async def create(name: str, options: Mapping[str, Any]) -> _Backend:
        """Hand the sweep the fake, whatever backend it names."""
        return fake

    monkeypatch.setattr(backend_sweep, "create_backend", create)
    return fake


def test_deletes_only_the_task_s_sandboxes(backend):
    """Every attempt's sandboxes of the task go; other tasks and runs stay, and the backend is closed."""
    assert sorted(delete_labelled_sandboxes("test-backend", {}, TASK)) == ["a", "b", "rerun"]
    assert sorted(backend.sandboxes) == ["other-run", "other-task"]
    assert backend.closed


def test_an_attempt_s_sweep_leaves_a_rerun_s_sandboxes(backend):
    """With the attempt label, only that attempt's sandboxes are deleted."""
    assert sorted(delete_labelled_sandboxes("test-backend", {}, {**TASK, "nemo-attempt": "1"})) == ["a", "b"]
    assert "rerun" in backend.sandboxes


def test_a_failed_delete_is_logged_and_the_rest_are_still_deleted(backend, caplog):
    """One stuck sandbox doesn't keep the others alive."""
    backend.fail = {"a"}
    with caplog.at_level(logging.WARNING):
        assert sorted(delete_labelled_sandboxes("test-backend", {}, TASK)) == ["b", "rerun"]
    assert "Could not delete sandbox a" in caplog.text


def test_a_sweep_that_cannot_finish_gives_up_without_raising(backend, caplog):
    """A hung backend is abandoned at the timeout, so it can't hold up the Job's exit."""
    backend.slow = True
    with caplog.at_level(logging.WARNING):
        assert delete_labelled_sandboxes("test-backend", {}, TASK, timeout_s=0.1) == []
    assert "Could not sweep the test-backend sandboxes" in caplog.text


def test_a_loose_match_deletes_only_the_sandboxes_whose_labels_show_it(backend, caplog):
    """A backend may return near matches; another task's or attempt's sandbox stays, and is logged."""
    backend.loose = True
    with caplog.at_level(logging.WARNING):
        assert sorted(delete_labelled_sandboxes("test-backend", {}, {**TASK, "nemo-attempt": "1"})) == ["a", "b"]
    assert sorted(backend.sandboxes) == ["other-run", "other-task", "rerun"]
    assert "Not deleting sandbox rerun" in caplog.text


def test_a_list_that_answers_after_the_timeout_deletes_nothing(backend):
    """The caller has moved on by then, so the list may hold the next attempt's sandbox, which must survive."""
    backend.listing.clear()
    assert delete_labelled_sandboxes("test-backend", {}, TASK, timeout_s=0.1) == []

    backend.sandboxes["next-attempt"] = {**TASK, "nemo-attempt": "2"}
    backend.listing.set()
    deadline = time.monotonic() + 5
    while not backend.closed and time.monotonic() < deadline:
        time.sleep(0.01)

    assert backend.closed
    assert "next-attempt" in backend.sandboxes


def test_an_unknown_backend_is_logged_not_raised(caplog):
    """A backend that can't be created is a logged failure, not an error that hides the Job's own."""
    with caplog.at_level(logging.WARNING):
        assert delete_labelled_sandboxes("no-such-backend", {}, TASK) == []
    assert "no-such-backend" in caplog.text


def test_a_sweep_needs_labels():
    """No labels would match every sandbox the backend can see, so the sweep refuses."""
    with pytest.raises(ValueError, match="needs labels"):
        delete_labelled_sandboxes("test-backend", {}, {})
