# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sweeping a task's sandboxes on a sandbox backend by their labels."""

import asyncio
import logging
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
        self.sandboxes: dict[str, dict[str, str]] = {
            "a": {**TASK, "nemo-attempt": "1"},
            "b": {**TASK, "nemo-attempt": "1"},
            "rerun": {**TASK, "nemo-attempt": "2"},
            "other-task": {"nemo-run": "run-1", "nemo-task-index": "1"},
            "other-run": {"nemo-run": "run-2", "nemo-task-index": "0"},
        }
        self.fail: set[str] = set()
        self.slow = False
        self.closed = False

    async def list_sandboxes(self, labels: Mapping[str, str]) -> list[Any]:
        if self.slow:
            await asyncio.sleep(60)
        return [
            SimpleNamespace(ref=SimpleNamespace(name=name))
            for name, own in self.sandboxes.items()
            if labels.items() <= own.items()
        ]

    async def delete(self, ref: Any) -> None:
        if ref.name in self.fail:
            raise RuntimeError(f"delete of {ref.name} failed")
        del self.sandboxes[ref.name]

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    """The backend the sweep creates by name, whatever name it asks for."""
    fake = _Backend()

    async def create(name: str, options: Mapping[str, Any]) -> _Backend:
        return fake

    monkeypatch.setattr(backend_sweep, "create_backend", create)
    return fake


def test_deletes_only_the_task_s_sandboxes(backend):
    assert sorted(delete_labelled_sandboxes("test-backend", {}, TASK)) == ["a", "b", "rerun"]
    assert sorted(backend.sandboxes) == ["other-run", "other-task"]
    assert backend.closed


def test_an_attempt_s_sweep_leaves_a_rerun_s_sandboxes(backend):
    assert sorted(delete_labelled_sandboxes("test-backend", {}, {**TASK, "nemo-attempt": "1"})) == ["a", "b"]
    assert "rerun" in backend.sandboxes


def test_a_failed_delete_is_logged_and_the_rest_are_still_deleted(backend, caplog):
    backend.fail = {"a"}
    with caplog.at_level(logging.WARNING):
        assert sorted(delete_labelled_sandboxes("test-backend", {}, TASK)) == ["b", "rerun"]
    assert "Could not delete sandbox a" in caplog.text


def test_a_sweep_that_cannot_finish_gives_up_without_raising(backend, caplog):
    backend.slow = True
    with caplog.at_level(logging.WARNING):
        assert delete_labelled_sandboxes("test-backend", {}, TASK, timeout_s=0.1) == []
    assert "Could not sweep the test-backend sandboxes" in caplog.text


def test_an_unknown_backend_is_logged_not_raised(caplog):
    with caplog.at_level(logging.WARNING):
        assert delete_labelled_sandboxes("no-such-backend", {}, TASK) == []
    assert "no-such-backend" in caplog.text


def test_a_sweep_needs_labels():
    with pytest.raises(ValueError, match="needs labels"):
        delete_labelled_sandboxes("test-backend", {}, {})
