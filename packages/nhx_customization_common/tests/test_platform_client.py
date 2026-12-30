# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_helix_plugin.client.errors import NemoTransportError, NotFoundError
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nhx.customization_common.service.platform_client import (
    CUSTOMIZATION_JOB_SOURCE,
    AsyncCustomizationHelixClients,
    check_dataset_access,
    check_environment_access,
    check_gym_dataset_layout,
    fetch_model_entity,
    validate_adapter_base_model,
    validate_output_name_not_in_flight,
)


def _not_found() -> NotFoundError:
    return NotFoundError(httpx.Response(404, request=httpx.Request("GET", "http://platform/resource")))


def _clients(
    model: SimpleNamespace,
    *,
    fileset_error: Exception | None = None,
) -> tuple[MagicMock, MagicMock, AsyncCustomizationHelixClients]:
    models = MagicMock()
    models.get_model = AsyncMock(return_value=SimpleNamespace(data=lambda: model))
    files = MagicMock()
    files.get_fileset = AsyncMock()
    if fileset_error is not None:
        files.get_fileset.side_effect = fileset_error

    return models, files, AsyncCustomizationHelixClients(files=files, models=models, jobs=MagicMock())


async def test_fetch_model_entity_verifies_weights_fileset() -> None:
    model = SimpleNamespace(name="base", workspace="default", fileset="weights/default-base")
    models, files, platform = _clients(model)

    result = await fetch_model_entity("default/base", "default", platform)

    assert result is model
    models.get_model.assert_awaited_once_with(
        name="base",
        workspace="default",
        query_params={"verbose": True},
    )
    files.get_fileset.assert_awaited_once_with(workspace="weights", name="default-base")


async def test_fetch_model_entity_rejects_missing_weights_fileset() -> None:
    model = SimpleNamespace(name="base", workspace="default", fileset="default/missing")
    _, _, platform = _clients(model, fileset_error=_not_found())

    with pytest.raises(ValueError, match="Weights for model 'default/base' fileset 'missing' not found"):
        await fetch_model_entity("default/base", "default", platform)


async def test_fetch_model_entity_without_weights_fileset_skips_files_service() -> None:
    model = SimpleNamespace(name="api-model", workspace="default", fileset=None)
    _, files, platform = _clients(model)

    result = await fetch_model_entity("api-model", "default", platform)

    assert result is model
    files.get_fileset.assert_not_awaited()


async def test_dataset_access_resolves_fileset_name_and_checks_directory_path() -> None:
    _, files, platform = _clients(SimpleNamespace())
    files.list_files = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: SimpleNamespace(data=[SimpleNamespace(path="results/attempt/artifacts/training.jsonl")])
        )
    )

    await check_dataset_access(
        platform,
        "default/job-fileset#results/attempt/artifacts",
        "default",
    )

    files.get_fileset.assert_awaited_once_with(workspace="default", name="job-fileset")
    files.list_files.assert_awaited_once_with(workspace="default", name="job-fileset")


async def test_dataset_access_rejects_missing_directory_path() -> None:
    _, files, platform = _clients(SimpleNamespace())
    files.list_files = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(data=[SimpleNamespace(path="other/training.jsonl")]))
    )

    with pytest.raises(ValueError, match="Dataset path 'results/attempt/artifacts/' not found"):
        await check_dataset_access(
            platform,
            "default/job-fileset#results/attempt/artifacts",
            "default",
        )


async def test_gym_layout_checks_training_file_below_directory_path() -> None:
    _, files, platform = _clients(SimpleNamespace())
    files.list_files = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: SimpleNamespace(data=[SimpleNamespace(path="results/attempt/artifacts/training.jsonl")])
        )
    )

    await check_gym_dataset_layout(
        platform,
        "default/job-fileset#results/attempt/artifacts",
        "default",
    )


@pytest.mark.parametrize(
    ("ref", "listed"),
    [
        ("default/data", "train.jsonl"),
        ("default/job-fileset#results/artifacts", "results/artifacts/my_train_rows.jsonl"),
        ("default/job-fileset#results/artifacts/", "results/artifacts/training.jsonl"),
        ("default/data", "training.json"),
    ],
)
async def test_gym_layout_accepts_any_training_file_name(ref: str, listed: str) -> None:
    _, files, platform = _clients(SimpleNamespace())
    files.list_files = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(data=[SimpleNamespace(path=listed)]))
    )

    await check_gym_dataset_layout(platform, ref, "default")


async def test_gym_layout_rejects_a_fileset_without_a_training_file() -> None:
    _, files, platform = _clients(SimpleNamespace())
    listed = [SimpleNamespace(path="validation.jsonl"), SimpleNamespace(path="other/train.jsonl")]
    files.list_files = AsyncMock(return_value=SimpleNamespace(data=lambda: SimpleNamespace(data=listed)))

    with pytest.raises(ValueError, match="must contain a training JSONL or JSON array file"):
        await check_gym_dataset_layout(platform, "default/data", "default")


@pytest.mark.parametrize(
    "listed",
    [
        ["train/a.jsonl", "train/b.jsonl"],
        ["training.jsonl", "validation_a.jsonl", "validation_b.jsonl"],
    ],
)
async def test_gym_layout_rejects_several_files_for_one_split(listed: list[str]) -> None:
    _, files, platform = _clients(SimpleNamespace())
    items = [SimpleNamespace(path=path) for path in listed]
    files.list_files = AsyncMock(return_value=SimpleNamespace(data=lambda: SimpleNamespace(data=items)))

    with pytest.raises(ValueError, match="one training file and at most one validation file"):
        await check_gym_dataset_layout(platform, "default/data", "default")


async def test_environment_access_rejects_directory_path() -> None:
    _, _, platform = _clients(SimpleNamespace())

    with pytest.raises(ValueError, match="must not include a '#path/' directory"):
        await check_environment_access(platform, "default/environment#package", "default")


def _adapter_clients(existing_base: str | None, *, missing: bool = False) -> AsyncCustomizationHelixClients:
    models = MagicMock()
    if missing:
        models.get_adapter = AsyncMock(side_effect=_not_found())
    else:
        models.get_adapter = AsyncMock(return_value=SimpleNamespace(data=lambda: SimpleNamespace(model=existing_base)))
    return AsyncCustomizationHelixClients(files=MagicMock(), models=models, jobs=MagicMock())


@pytest.mark.parametrize(
    ("base_model_ref", "existing_base", "missing"),
    [
        ("default/base", None, True),
        ("default/base", "default/base", False),
        ("base", "default/base", False),
        ("default/base", None, False),
    ],
    ids=["no-adapter-yet", "retrain-same-base", "bare-name-same-base", "adapter-without-base"],
)
async def test_adapter_base_model_allows(base_model_ref: str, existing_base: str | None, missing: bool) -> None:
    platform = _adapter_clients(existing_base, missing=missing)

    await validate_adapter_base_model("my-lora", base_model_ref, "default", platform)

    cast(AsyncMock, platform.models.get_adapter).assert_awaited_once_with(name="my-lora", workspace="default")


async def test_adapter_base_model_rejects_a_different_base() -> None:
    """The adapter name is taken in this workspace, so training would only fail at the end."""
    platform = _adapter_clients("default/other-base")

    with pytest.raises(
        HelixJobCompilationError,
        match=r"Adapter 'default/my-lora' already exists on base model 'default/other-base', "
        r"but this job trains against 'default/base'",
    ):
        await validate_adapter_base_model("my-lora", "default/base", "default", platform)


class _Jobs:
    """Jobs client stand-in: returns *jobs* from ``list_jobs`` and records how it was called."""

    def __init__(self, jobs: list[SimpleNamespace] | None = None, error: Exception | None = None) -> None:
        self._jobs = jobs or []
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def list_jobs(self, **kwargs: Any) -> Self:
        self.calls.append(kwargs)
        return self

    async def items(self) -> AsyncIterator[SimpleNamespace]:
        if self._error is not None:
            raise self._error
        for job in self._jobs:
            yield job


def _in_flight_clients(jobs: _Jobs) -> AsyncCustomizationHelixClients:
    return AsyncCustomizationHelixClients(files=MagicMock(), models=MagicMock(), jobs=cast(Any, jobs))


def _job(name: str, output_name: str, status: HelixJobStatus = HelixJobStatus.ACTIVE) -> SimpleNamespace:
    return SimpleNamespace(name=name, status=status, spec={"output": {"name": output_name, "type": "adapter"}})


async def test_output_name_check_queries_in_flight_customization_jobs_for_that_name() -> None:
    jobs = _Jobs()

    await validate_output_name_not_in_flight("my-lora", "default", _in_flight_clients(jobs))

    (call,) = jobs.calls
    assert call["workspace"] == "default"
    assert call["query_params"]["page_size"] == 100
    assert call["query_params"]["filter"] == {
        "source": CUSTOMIZATION_JOB_SOURCE,
        "status": {"$in": [status.value for status in HelixJobStatus.non_terminals()]},
        "spec.output.name": "my-lora",
    }


async def test_output_name_check_rejects_a_running_job_with_the_same_output() -> None:
    """Job 2 would otherwise train for hours, then collide with job 1 at registration."""
    jobs = _Jobs([_job("automodel-job-1", "my-lora", HelixJobStatus.PENDING)])

    with pytest.raises(
        HelixJobCompilationError,
        match=r"Job 'automodel-job-1' \(pending\) is already producing output 'default/my-lora'",
    ):
        await validate_output_name_not_in_flight("my-lora", "default", _in_flight_clients(jobs))


async def test_output_name_check_ignores_a_job_with_a_different_output() -> None:
    """The spec filter runs server-side; a job it lets through with another name is not a conflict."""
    jobs = _Jobs([_job("automodel-job-1", "other-lora")])

    await validate_output_name_not_in_flight("my-lora", "default", _in_flight_clients(jobs))


async def test_output_name_check_fails_closed_when_jobs_cannot_be_listed() -> None:
    jobs = _Jobs(error=NemoTransportError(httpx.ConnectError("connection refused")))

    with pytest.raises(HelixJobCompilationError, match="Could not check for running jobs"):
        await validate_output_name_not_in_flight("my-lora", "default", _in_flight_clients(jobs))
