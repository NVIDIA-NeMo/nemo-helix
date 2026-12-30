# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The model_entity task reports its own phase, so the job does not keep showing the upload's."""

import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from nemo_helix_plugin.files.storage_config import HuggingfaceStorageConfig, LocalStorageConfig
from nemo_helix_plugin.schema import SecretRef
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.customization_common.schemas.file_io import FileSetRef
from nhx.customization_common.schemas.model_entity import ModelEntityTaskConfig
from nhx.customization_common.service.context import NHXJobContext

# The package re-exports the ``run`` function under the module's own name.
model_entity_run = importlib.import_module("nhx.customization_common.tasks.model_entity.run")


class _RecordingReporter:
    def __init__(self) -> None:
        self.reports: list[tuple[HelixJobStatus, Any]] = []

    def update_progress(self, status: HelixJobStatus, status_details: dict[str, Any] | None = None, **_: Any) -> None:
        self.reports.append((status, (status_details or {}).get("phase")))


@pytest.fixture
def reporter(monkeypatch: pytest.MonkeyPatch) -> _RecordingReporter:
    recording = _RecordingReporter()
    monkeypatch.setattr(
        model_entity_run.JobsServiceProgressReporter,
        "create_progress_reporter",
        staticmethod(lambda jobs, job_ctx: recording),
    )
    monkeypatch.setattr(
        model_entity_run,
        "get_config",
        lambda path: SimpleNamespace(
            name="m", workspace="default", fileset=SimpleNamespace(workspace=None, name="f"), deployment_config=None
        ),
    )
    return recording


def _run(runner: MagicMock, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(model_entity_run, "ModelEntityRunner", lambda **kwargs: runner)
    job_ctx = NHXJobContext(
        workspace="default",
        job_id="job-1",
        attempt_id="attempt-1",
        step="step",
        task="task",
        jobs_url=None,
        files_url=None,
        storage_path=Path("/storage"),
        config_path=Path("/config.json"),
    )
    return model_entity_run.run(MagicMock(), job_ctx, service_name="customizer")


def test_reports_registering_then_completed(reporter: _RecordingReporter, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = MagicMock()
    runner.create_model_entity.return_value = ({}, MagicMock())

    assert _run(runner, monkeypatch) == 0
    assert reporter.reports == [
        (HelixJobStatus.ACTIVE, "registering_model"),
        (HelixJobStatus.COMPLETED, "completed"),
    ]


def test_a_failed_registration_never_reports_completed(
    reporter: _RecordingReporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = MagicMock()
    runner.create_model_entity.side_effect = RuntimeError("models service unreachable")

    assert _run(runner, monkeypatch) == 1
    assert reporter.reports == [(HelixJobStatus.ACTIVE, "registering_model")]


@pytest.mark.parametrize(
    ("storage", "expected"),
    [
        (
            HuggingfaceStorageConfig(repo_id="meta-llama/Llama-3.1-8B-Instruct", private=False),
            "meta-llama/Llama-3.1-8B-Instruct",
        ),
        # A gated repo needs a token but is still public on the Hub.
        (
            HuggingfaceStorageConfig(
                repo_id="meta-llama/Llama-3.1-8B-Instruct", private=False, token_secret=SecretRef("hf-token")
            ),
            "meta-llama/Llama-3.1-8B-Instruct",
        ),
        # A private repo under a listed publisher is never named.
        (HuggingfaceStorageConfig(repo_id="nvidia/internal-model", private=True), "other"),
        # Visibility was never confirmed, for example a fileset created before the Hub was asked.
        (HuggingfaceStorageConfig(repo_id="nvidia/unconfirmed-model"), "other"),
        (HuggingfaceStorageConfig(repo_id="acme/private-model", private=False), "other"),
        (HuggingfaceStorageConfig(repo_id="acme/mirror", private=False, endpoint="https://hf.acme.test"), "other"),
        (LocalStorageConfig(path="/data/models/llama"), "local"),
    ],
)
def test_telemetry_model_names_only_a_hub_repo(storage: Any, expected: str) -> None:
    models, files = MagicMock(), MagicMock()
    models.get_model.return_value.data.return_value = SimpleNamespace(workspace="team-a", fileset="team-a/weights")
    files.get_fileset.return_value.data.return_value = SimpleNamespace(storage=storage)
    runner = model_entity_run.ModelEntityRunner(models=models, files=files, job_ctx=MagicMock(workspace="w"))
    config = ModelEntityTaskConfig(
        name="tuned", workspace="w", fileset=FileSetRef(name="out"), model_entity="team-a/my-base"
    )

    assert runner.telemetry_model(config) == expected
    files.get_fileset.assert_called_once_with(workspace="team-a", name="weights")
