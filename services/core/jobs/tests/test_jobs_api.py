# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import tarfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.entities import ListResponse, PaginationInfo
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.file_manager import TmpDirPath
from nemo_helix_plugin.jobs.schemas import FileStorageType, HelixJobResultCreateRequest
from nemo_helix_plugin.jobs.types import HelixJobStatusUpdateRequest, HelixJobTaskUpdate, UpdateHelixJobRequest
from nhx.common.api.parsed_filter import make_filter_dep
from nhx.common.auth.models import Principal
from nhx.common.entities import ALL_WORKSPACES, DEFAULT_WORKSPACE, SYSTEM_WORKSPACE, EntityClient
from nhx.common.entities.client import EntityConflictError, EntityValidationError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.dependencies import dep_dispatcher
from nhx.core.jobs.api.v2.jobs import endpoints
from nhx.core.jobs.api.v2.jobs.endpoints import (
    _format_create_job_conflict,
    _format_entity_validation_error,
    get_platform_jobs_steps_list_filter,
)
from nhx.core.jobs.api.v2.jobs.schemas import (
    CreateHelixJobRequest,
    HelixJobAttemptResponse,
    HelixJobResponse,
    HelixJobsListFilter,
    HelixJobSortField,
    HelixJobStepsListFilter,
)
from nhx.core.jobs.app.dispatcher import (
    InlineJobSecretError,
    JobAlreadyExistsError,
    JobDispatcher,
    JobEnvironmentValidationError,
    JobHasNoAttemptError,
    JobOutputLocationError,
    JobSecretValidationError,
    JobSetupFailedError,
    JobStatusUpdateSkippedError,
    StateTransitionConflictError,
)
from nhx.core.jobs.app.providers import ContainerSpec, GPUExecutionProvider, SubprocessExecutionProvider
from nhx.core.jobs.app.schemas import (
    HelixJobEnvironmentVariable,
    HelixJobSecret,
    HelixJobSecretEnvironmentVariableRef,
    HelixJobSpec,
    HelixJobStepSpec,
)
from nhx.core.jobs.app.test_helpers import TestConstants
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobResult
from pydantic import ValidationError
from starlette.datastructures import QueryParams


def expected_translated_executor_dump() -> Dict[str, Any]:
    """Return the expected persisted executor for ``TestConstants.TEST_EXECUTOR``.

    The Jobs API rewrites ``cpu/<profile>`` steps into ``subprocess/<profile>``
    steps before persistence (see
    ``translate_cpu_container_steps_to_subprocess`` in
    ``services/core/jobs/src/nhx/core/jobs/api/v2/jobs/endpoints.py``), so the
    round-trip representation of a step submitted with ``TestConstants.TEST_EXECUTOR``
    is the translated subprocess executor — with ``command`` set to
    ``container.entrypoint + container.command``.
    """
    container = TestConstants.TEST_EXECUTOR.container
    return SubprocessExecutionProvider(
        provider="subprocess",
        profile=TestConstants.TEST_EXECUTOR.profile,
        command=[*container.entrypoint, *container.command],
    ).model_dump()


@pytest.mark.asyncio
async def test_create_job_using_typed_client(async_client: AsyncNemoClient):
    jobs = AsyncJobsClient.from_client(async_client)
    job = (
        await jobs.create_job(
            workspace=DEFAULT_WORKSPACE,
            body=CreateHelixJobRequest(
                name="test-job",
                source="testing",
                spec={},
                platform_spec=HelixJobSpec.model_validate(
                    {
                        "steps": [
                            {
                                "name": "basic",
                                "executor": {
                                    "provider": "cpu",
                                    "profile": "default",
                                    # entrypoint+command are required so the cpu->subprocess
                                    # translation hop in the Jobs API (see
                                    # `translate_cpu_container_steps_to_subprocess`) can
                                    # produce a non-empty subprocess command. Real plugin
                                    # compilers always set both; mirroring that here keeps
                                    # the client round-trip path realistic.
                                    "container": {
                                        "image": "test-image",
                                        "entrypoint": ["python", "-m"],
                                        "command": ["nhx.testing.fake_task"],
                                    },
                                },
                            }
                        ]
                    },
                ),
            ),
        )
    ).data()
    assert job.id
    response = (await jobs.list_jobs(workspace=DEFAULT_WORKSPACE)).page()
    assert len(response.items) == 1
    job_item = response.items[0]
    assert job_item.name == "test-job"
    assert len(job_item.platform_spec.steps) == 1


@pytest.mark.asyncio
async def test_attempt_and_update_api_roundtrip(
    async_client: AsyncNemoClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    jobs = AsyncJobsClient.from_client(async_client)
    created = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()

    attempts = (await jobs.list_job_attempts(workspace=DEFAULT_WORKSPACE, job=created.name)).page()
    current = (
        await jobs.get_job_attempt(
            workspace=DEFAULT_WORKSPACE,
            job=created.name,
            attempt="current",
        )
    ).data()
    updated = (
        await jobs.update_job(
            workspace=DEFAULT_WORKSPACE,
            name=created.name,
            body=UpdateHelixJobRequest(description="updated"),
        )
    ).data()

    assert [attempt.id for attempt in attempts.items] == [created.attempt_id]
    assert current.id == created.attempt_id
    assert current.is_current is True
    assert updated.description == "updated"


@pytest.mark.asyncio
async def test_update_job_without_current_attempt_returns_conflict(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    with patch.object(
        mock_dispatcher,
        "update_job",
        new=AsyncMock(side_effect=JobHasNoAttemptError("Job 'not-run' has not run yet.")),
    ):
        response = await test_client.patch(
            f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/not-run",
            json={"description": "updated"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Job 'not-run' has not run yet."


@pytest.mark.asyncio
async def test_attempt_step_status_update_ignores_deleted_job_race(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
):
    created = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)
    with patch.object(
        mock_dispatcher,
        "update_job_status_from_step",
        new=AsyncMock(side_effect=JobStatusUpdateSkippedError("job deleted")),
    ):
        response = await test_client.patch(
            f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{created.name}"
            f"/attempts/{created.attempt_id}/steps/basic/status",
            json={"status": "active"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["attempt_id"] == created.attempt_id


def test_jobs_api_models_hide_entity_store_versions() -> None:
    assert "db_version" not in HelixJobResponse.model_fields
    assert "db_version" not in HelixJobAttemptResponse.model_fields
    assert "expected_db_version" not in UpdateHelixJobRequest.model_fields


@pytest.mark.asyncio
async def test_job_update_validation_statuses(
    test_client: AsyncClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    create_response = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
        json=sample_platform_job_request.model_dump(mode="json", exclude_none=True),
    )
    assert create_response.status_code == 201
    created = create_response.json()
    path = f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{created['name']}"

    updated = await test_client.patch(
        path,
        json={"description": "updated"},
    )
    assert updated.status_code == 200

    one_sided_spec = await test_client.patch(path, json={"spec": {"changed": True}})
    assert one_sided_spec.status_code == 422

    for removed_field, value in (
        ("project", "project-a"),
        ("ownership", {"user": "owner"}),
        ("custom_fields", {"key": "value"}),
        ("profile", "default"),
        ("options", {"backend": {}}),
    ):
        response = await test_client.patch(path, json={"description": "ignored", removed_field: value})
        assert response.status_code == 422

    empty = await test_client.patch(path, json={})
    assert empty.status_code == 422


@pytest.mark.asyncio
async def test_job_update_normalizes_and_validates_platform_spec(
    test_client: AsyncClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    create_response = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
        json=sample_platform_job_request.model_dump(mode="json", exclude_none=True),
    )
    assert create_response.status_code == 201
    path = f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{create_response.json()['name']}"

    invalid_platform_spec = sample_platform_job_request.platform_spec.model_dump(mode="json")
    invalid_platform_spec["steps"][0]["executor"]["profile"] = "missing-profile"
    invalid = await test_client.patch(
        path,
        json={"spec": {"revision": 2}, "platform_spec": invalid_platform_spec},
    )
    assert invalid.status_code == 422

    valid = await test_client.patch(
        path,
        json={
            "spec": {"revision": 2},
            "platform_spec": sample_platform_job_request.platform_spec.model_dump(mode="json"),
        },
    )
    assert valid.status_code == 200
    assert valid.json()["platform_spec"]["steps"][0]["executor"] == expected_translated_executor_dump()


@pytest.mark.asyncio
async def test_attempt_routes_reject_cross_job_selectors(
    test_client: AsyncClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    first_response = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
        json=sample_platform_job_request.model_dump(mode="json", exclude_none=True),
    )
    assert first_response.status_code == 201
    first = first_response.json()
    second_response = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
        json=sample_platform_job_request.model_copy(update={"name": "second-job"}).model_dump(
            mode="json", exclude_none=True
        ),
    )
    assert second_response.status_code == 201
    second = second_response.json()

    attempt_response = await test_client.get(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{first['name']}/attempts/{second['attempt_id']}"
    )
    assert attempt_response.status_code == 404

    logs_response = await test_client.get(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{first['name']}/logs",
        params={"attempt_id": second["attempt_id"]},
    )
    assert logs_response.status_code == 404


@pytest.mark.asyncio
async def test_attempt_scoped_execution_tree_and_result_filter_roundtrip(
    async_client: AsyncNemoClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    jobs = AsyncJobsClient.from_client(async_client)
    created = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()
    attempt = created.attempt_id

    step = (
        await jobs.get_attempt_step(
            workspace=DEFAULT_WORKSPACE,
            job=created.name,
            attempt=attempt,
            name="basic",
        )
    ).data()
    updated_step = (
        await jobs.update_attempt_step_status(
            workspace=DEFAULT_WORKSPACE,
            job=created.name,
            attempt=attempt,
            name="basic",
            body=HelixJobStatusUpdateRequest(status=HelixJobStatus.ACTIVE),
        )
    ).data()
    task = (
        await jobs.update_attempt_step_task(
            workspace=DEFAULT_WORKSPACE,
            job=created.id,
            attempt=attempt,
            step="basic",
            name="task-1",
            body=HelixJobTaskUpdate(status=HelixJobStatus.ACTIVE),
        )
    ).data()
    result = (
        await jobs.create_job_result(
            workspace=DEFAULT_WORKSPACE,
            job=created.name,
            name="metrics",
            body=HelixJobResultCreateRequest(
                attempt_id=attempt,
                artifact_url="default/test-fileset#metrics",
                artifact_storage_type=FileStorageType.FILESET,
            ),
        )
    ).data()
    results = (
        await jobs.list_job_results(
            workspace=DEFAULT_WORKSPACE,
            name=created.name,
            query_params={"attempt_id": attempt},
        )
    ).data()

    assert step.attempt_id == attempt
    assert updated_step.status == HelixJobStatus.ACTIVE
    assert task.step_id == step.id
    assert result.attempt_id == attempt
    assert [item.name for item in results.data] == ["metrics"]


@pytest.mark.asyncio
async def test_create_job_with_invalid_step_name(test_client: AsyncClient):
    """Test that jobs with invalid step names are rejected with 422 status."""
    response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/jobs",
        json={
            "name": "test-job",
            "source": "test-source",
            "spec": {"param1": "value1"},
            "platform_spec": {
                "steps": [
                    {
                        "name": "invalidCamelCase",
                        "executor": TestConstants.TEST_EXECUTOR.model_dump(),
                        "config": {},
                    }
                ]
            },
        },
    )
    assert response.status_code == 422
    error_detail = response.json()["detail"]
    assert any("invalidCamelCase" in str(err) for err in error_detail)


@pytest.mark.parametrize(
    "step_name,should_pass",
    [
        ("valid-step-name", True),
        ("step1", True),
        ("my-training-step", True),
        ("invalidCamelCase", False),
        ("UPPERCASE", False),
        # TODO(#3530): This should fail once we standardize names
        ("has_underscore", True),
        ("has spaces", False),
        ("-starts-with-dash", False),
        ("ends-with-dash-", False),
        ("a", False),
        ("123", False),
    ],
)
def test_step_name_validation(step_name: str, should_pass: bool):
    """Test HelixJobStepSpec validates step names via Pydantic."""
    if should_pass:
        step = HelixJobStepSpec(
            name=step_name,
            executor=TestConstants.TEST_EXECUTOR,
            config={},
        )
        assert step.name == step_name
    else:
        with pytest.raises(ValidationError) as exc_info:
            HelixJobStepSpec(
                name=step_name,
                executor=TestConstants.TEST_EXECUTOR,
                config={},
            )
        errors = exc_info.value.errors()
        assert any(error["loc"] == ("name",) for error in errors)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["synthetic-secret", ""])
async def test_create_job_rejects_inline_secrets(
    test_client: AsyncClient,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    value: str,
):
    request = sample_platform_job_request.model_copy(deep=True)
    request.platform_spec.secrets = [HelixJobSecret(name="api-token", value=value)]
    response = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
        json=request.model_dump(mode="json"),
    )

    assert response.status_code == 422, response.text
    assert "from_secret" in response.json()["detail"]
    assert "synthetic-secret" not in response.text
    assert not (await mock_store.list(HelixJob, workspace=DEFAULT_WORKSPACE)).data
    assert not (await mock_store.list(HelixJobAttempt, workspace=DEFAULT_WORKSPACE)).data


@pytest.mark.asyncio
async def test_job_named_secret_persists_as_reference_and_inline_update_is_rejected(
    test_client: AsyncClient,
    mock_store: EntityClient,
    mock_secrets_client: AsyncMock,
    sample_platform_job_request: CreateHelixJobRequest,
):
    request = sample_platform_job_request.model_copy(deep=True)
    platform_spec = request.platform_spec
    platform_spec.steps[0].environment = [
        HelixJobEnvironmentVariable(
            name="API_TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="api-token")
        )
    ]
    url = f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs"
    response = await test_client.post(url, json=request.model_dump(mode="json"))
    assert response.status_code == 201, response.text
    created = HelixJobResponse.model_validate(response.json())
    assert created.attempt_id is not None
    mock_secrets_client.get_secret.assert_awaited_once_with(name="api-token", workspace=DEFAULT_WORKSPACE)

    platform_spec.secrets = [HelixJobSecret(name="api-token", value="synthetic-secret")]
    response = await test_client.patch(
        f"{url}/{created.name}",
        json={"spec": {}, "platform_spec": platform_spec.model_dump(mode="json")},
    )
    assert response.status_code == 422, response.text
    assert "synthetic-secret" not in response.text

    job = await mock_store.get_by_id(HelixJob, created.id)
    attempt = await mock_store.get_by_id(HelixJobAttempt, created.attempt_id)
    for entity in (job, attempt):
        assert entity.platform_spec.secrets is None
        assert entity.platform_spec.steps[0].environment == platform_spec.steps[0].environment


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["synthetic-secret", ""])
async def test_rerun_drops_legacy_inline_secret(
    test_client: AsyncClient,
    mock_store: EntityClient,
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    value: str,
):
    request = sample_platform_job_request.model_copy(deep=True)
    environment = [
        HelixJobEnvironmentVariable(
            name="API_TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="api-token")
        )
    ]
    request.platform_spec.steps[0].environment = environment
    created = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    assert created.attempt_id is not None
    legacy_secrets = [
        HelixJobSecret(name="api-token", value=value),
        HelixJobSecret(name="other-secret", ref_id="stored-ref"),
    ]
    attempt = await mock_store.get_by_id(HelixJobAttempt, created.attempt_id)
    attempt.status = HelixJobStatus.ERROR
    attempt.platform_spec.secrets = legacy_secrets
    await mock_store.update(attempt)
    owner = await mock_store.get_by_id(HelixJob, created.id)
    owner.platform_spec.secrets = legacy_secrets
    await mock_store.update(owner)

    response = await test_client.post(f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{created.name}/rerun")

    assert response.status_code == 200, response.text
    assert "synthetic-secret" not in response.text
    rerun = HelixJobResponse.model_validate(response.json())
    assert rerun.attempt_id is not None and rerun.attempt_id != created.attempt_id
    owner = await mock_store.get_by_id(HelixJob, created.id)
    next_attempt = await mock_store.get_by_id(HelixJobAttempt, rerun.attempt_id)
    old_attempt = await mock_store.get_by_id(HelixJobAttempt, created.attempt_id)
    assert owner.current_attempt_id == next_attempt.id
    for entity in (owner, next_attempt):
        assert entity.platform_spec.secrets == [
            HelixJobSecret(name="api-token"),
            HelixJobSecret(name="other-secret", ref_id="stored-ref"),
        ]
        assert entity.platform_spec.steps[0].environment == environment
    assert old_attempt.platform_spec.secrets == legacy_secrets


@pytest.mark.asyncio
async def test_create_job_maps_dispatcher_inline_secret_error_to_422(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
):
    detail = "Inline secrets in secrets[].value are not accepted."
    with patch.object(mock_dispatcher, "create_job", new=AsyncMock(side_effect=InlineJobSecretError(detail))):
        response = await test_client.post(
            f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs",
            json=sample_platform_job_request.model_dump(mode="json"),
        )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail


@pytest.mark.asyncio
async def test_create_job_with_invalid_project_name(test_client: AsyncClient):
    """Test that creating a job with an invalid project name (containing space) returns 422, not 500."""
    req = CreateHelixJobRequest(
        name="test-job-invalid-project",
        project="A Project",  # Invalid: contains space
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())

    # Should return 422 Unprocessable Entity for validation error, not 500 Internal Server Error
    assert response.status_code == 422, (
        f"Expected 422 or 400 validation error, but got {response.status_code}. Response: {response.json()}"
    )


@pytest.mark.asyncio
async def test_create_job_validation_error_returns_actionable_message(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    raw_error = "EntityValidationError: field 'name' is required; internal=db_version"
    with patch.object(mock_dispatcher, "create_job", new=AsyncMock(side_effect=EntityValidationError(raw_error))):
        response = await test_client.post(
            "/apis/jobs/v2/workspaces/default/jobs",
            json={
                "name": "bad-job",
                "source": "test-source",
                "spec": {},
                "platform_spec": {
                    "steps": [
                        {
                            "name": "valid-step",
                            "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                            "config": {},
                        }
                    ]
                },
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "Field 'name' is required" in detail
    assert "EntityValidationError" not in detail
    assert "db_version" not in detail


def test_format_entity_validation_error_unknown_type_message():
    raw_error = "field 'required_string_count' has an invalid value"
    detail = _format_entity_validation_error(EntityValidationError(raw_error), resource="job")

    assert detail == (
        "Invalid job request. Field 'required_string_count' has an invalid value. Update the request and try again."
    )


@pytest.mark.asyncio
async def test_create_job_conflict_hides_raw_exception_message(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    raw_error = "ValueError: Job with name 'dup-job' already exists in workspace 'default'. internal=db_version"
    with patch.object(mock_dispatcher, "create_job", new=AsyncMock(side_effect=JobAlreadyExistsError(raw_error))):
        response = await test_client.post(
            "/apis/jobs/v2/workspaces/default/jobs",
            json={
                "name": "dup-job",
                "source": "test-source",
                "spec": {},
                "platform_spec": {
                    "steps": [
                        {
                            "name": "valid-step",
                            "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                            "config": {},
                        }
                    ]
                },
            },
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "Job 'dup-job' already exists in workspace 'default'" in detail
    assert "ValueError" not in detail
    assert "db_version" not in detail


@pytest.mark.asyncio
async def test_create_job_missing_output_location_returns_422(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    """A JobOutputLocationError maps to 422, not the 409 that other ValueErrors get.

    Locks the except-clause ordering: JobOutputLocationError subclasses ValueError, so if its
    handler stopped preceding ``except ValueError`` the status would silently regress to 409.
    """
    err = JobOutputLocationError("fileset 'ghost' not found in workspace 'default'")
    with patch.object(mock_dispatcher, "create_job", new=AsyncMock(side_effect=err)):
        response = await test_client.post(
            "/apis/jobs/v2/workspaces/default/jobs",
            json={
                "name": "eval-job",
                "source": "test-source",
                "spec": {},
                "output_location": "ghost",
                "platform_spec": {
                    "steps": [
                        {
                            "name": "valid-step",
                            "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                            "config": {},
                        }
                    ]
                },
            },
        )

    assert response.status_code == 422
    assert "ghost" in response.json()["detail"]


def _raise_setup_failed(cause: Exception) -> JobSetupFailedError:
    try:
        raise JobSetupFailedError("eval-job", "default") from cause
    except JobSetupFailedError as exc:
        return exc


@pytest.mark.asyncio
async def test_create_job_setup_failure_returns_500_that_must_not_be_retried(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    """A failure after the Job was stored tells clients not to resend, and hides the raw exception."""
    err = _raise_setup_failed(RuntimeError("Local storage path /vol/files is not writable."))
    with patch.object(mock_dispatcher, "create_job", new=AsyncMock(side_effect=err)):
        response = await test_client.post(
            "/apis/jobs/v2/workspaces/default/jobs",
            json={
                "source": "test-source",
                "spec": {},
                "platform_spec": {
                    "steps": [
                        {
                            "name": "valid-step",
                            "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                            "config": {},
                        }
                    ]
                },
            },
        )

    assert response.status_code == 500
    assert response.headers["x-should-retry"] == "false"
    detail = response.json()["detail"]
    assert "Job 'eval-job'" in detail
    assert "an unexpected error occurred" in detail
    assert "/vol/files" not in detail


def test_create_job_conflict_does_not_classify_generic_message():
    raw_error = "unrelated secret already exists; internal=db_version"
    detail = _format_create_job_conflict(ValueError(raw_error), job_name="test-job", workspace="default")

    assert "conflicts with existing platform state" in detail
    assert "already exists" not in detail
    assert "referenced secrets" not in detail
    assert "db_version" not in detail


def test_create_job_secret_validation_error_returns_safe_guidance():
    raw_error = "Secret 'default/api-key' not found; internal=db_version"
    detail = _format_create_job_conflict(JobSecretValidationError(raw_error), job_name="test-job", workspace="default")

    assert "referenced secrets were not found or are not accessible" in detail
    assert "api-key" not in detail
    assert "db_version" not in detail


@pytest.mark.asyncio
async def test_create_job_environment_validation_error_returns_422_naming_rejected_key(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    """Same status as update; ordered before ``except ValueError``, which would turn it into a 409."""
    raw_error = "Job step environment keys must not use platform-reserved managed environment keys: ['NHX_PRINCIPAL']"
    with patch.object(
        mock_dispatcher, "create_job", new=AsyncMock(side_effect=JobEnvironmentValidationError(raw_error))
    ):
        response = await test_client.post(
            "/apis/jobs/v2/workspaces/default/jobs",
            json={
                "name": "env-job",
                "source": "test-source",
                "spec": {},
                "platform_spec": {
                    "steps": [
                        {
                            "name": "valid-step",
                            "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                            "config": {},
                        }
                    ]
                },
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"] == raw_error


@pytest.mark.asyncio
async def test_create_job_conflict_sanitizes_log_fields(monkeypatch, caplog):
    """Keep defense-in-depth logging safe even when a direct caller bypasses HTTP validation."""
    dispatcher = AsyncMock()
    dispatcher.create_job.side_effect = ValueError("conflict")
    auth_client = MagicMock()
    auth_client.principal = Principal(id="user:example")
    request = CreateHelixJobRequest(
        name="dup-job",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(
                    name="valid-step",
                    executor=SubprocessExecutionProvider(provider="subprocess", profile="default", command=["true"]),
                )
            ]
        ),
    )
    # Logging safety must not depend on the host's configured execution profiles.
    monkeypatch.setattr(endpoints, "validate_job_spec", lambda *args: None)
    with (
        caplog.at_level(logging.INFO, logger="nhx.core.jobs.api.v2.jobs.endpoints"),
        pytest.raises(HTTPException) as error,
    ):
        await endpoints.create_job(
            workspace="default\nforged", request=request, auth_client=auth_client, dispatcher=dispatcher
        )

    assert error.value.status_code == 409
    dispatcher.create_job.assert_awaited_once()
    message = next(record.getMessage() for record in caplog.records if "Failed to create job" in record.msg)
    assert "defaultforged" in message
    assert "default\nforged" not in message
    assert "\r" not in message
    assert "\n" not in message


@pytest.mark.asyncio
async def test_create_job_gpu_fail_fast_when_docker_no_gpus(test_client: AsyncClient):
    """Direct Jobs API create with GPU step fails fast with 422 when platform is Docker with no GPUs."""
    from nhx.common.config import Runtime

    gpu_executor = GPUExecutionProvider(
        provider="gpu",
        profile="default",
        container=ContainerSpec(image="gpu-image"),
    )
    req = CreateHelixJobRequest(
        name="gpu-job",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="gpu_step", executor=gpu_executor, config={}),
            ]
        ),
    )
    mock_platform_config = MagicMock()
    mock_platform_config.runtime = Runtime.DOCKER
    mock_platform_config.docker.get_reserved_gpu_ids.return_value = []

    with patch("nemo_helix_plugin.jobs.docker.get_platform_config", return_value=mock_platform_config):
        response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())

    assert response.status_code == 422
    detail = response.json().get("detail", "")
    assert "GPU" in detail and "Docker" in detail


@pytest.mark.asyncio
async def test_hello_world_jobs_list(test_client: AsyncClient):
    fake_name = "my-fake-job"
    fake_description = "this is a fake job"
    fake_project = "proj-1234"
    # Use "default" workspace since jobs list endpoint defaults to filtering by "default"
    fake_workspace_id = "default"

    response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/hello-world/jobs",
        json={
            "name": fake_name,
            "description": fake_description,
            "project": fake_project,
            "workspace_id": fake_workspace_id,
            "spec": {"config": {"key": "Value"}, "target": "str"},
            "ownership": {"user": "fake-user", "service": "fake-ms"},
        },
    )
    assert response.status_code == 201, f"POST failed: {response.status_code} {response.text}"

    response = await test_client.get("/apis/jobs/v2/workspaces/default/hello-world/jobs")
    assert response.status_code == 200, f"GET failed: {response.status_code} {response.text}"

    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs")
    data = response.json()
    assert "data" in data, f"No 'data' key in response: {data}"
    assert len(data["data"]) > 0, f"No jobs returned: {data}"
    value = HelixJobResponse.model_validate(data["data"][0])
    assert value.name == fake_name
    assert value.description == fake_description
    assert value.project == fake_project
    assert value.workspace == fake_workspace_id
    assert value.source == "hello-world"
    assert value.spec["target"] == "str"
    assert value.platform_spec.steps[0].name == "hello-world-step-1"

    # Post another job with a different name, don't provide a namespace - should default to "default"
    # Sleep to ensure different created_at timestamp for sort ordering
    await asyncio.sleep(1.1)
    fake_name_2 = "my-fake-job-2"
    response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/hello-world/jobs",
        json={
            "name": fake_name_2,
            "description": fake_description,
            "project": fake_project,
            "workspace_id": fake_workspace_id,
            "spec": {"config": {"key": "Value"}, "target": "str"},
            "ownership": {"user": "fake-user", "service": "fake-ms"},
        },
    )
    assert response.status_code == 201, f"POST failed: {response.status_code} {response.text}"
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs")
    data = response.json()
    assert len(data["data"]) == 2
    # Default listing is in descending order, so the second job we just created should be first now
    value = HelixJobResponse.model_validate(data["data"][0])
    assert value.workspace == "default"
    assert value.project == fake_project
    assert value.source == "hello-world"
    assert value.spec["target"] == "str"
    assert value.platform_spec.steps[0].name == "hello-world-step-1"

    # Post another job, but this time don't provide a name. It should be "<source>-<job-id>"
    # Sleep to ensure different created_at timestamp for sort ordering
    await asyncio.sleep(1.1)
    response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/hello-world/jobs",
        json={
            "description": fake_description,
            "project": fake_project,
            "workspace_id": fake_workspace_id,
            "spec": {"config": {"key": "Value"}, "target": "str"},
            "ownership": {"user": "fake-user", "service": "fake-ms"},
        },
    )
    assert response.status_code == 201, f"POST failed: {response.status_code} {response.text}"
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs")
    data = response.json()
    assert len(data["data"]) == 3
    # Default listing is in descending order, so the second job we just created should be first now
    value = HelixJobResponse.model_validate(data["data"][0])
    assert value.name.startswith("hello-world-")
    assert value.workspace == fake_workspace_id
    assert value.project == fake_project
    assert value.source == "hello-world"
    assert value.spec["target"] == "str"


@pytest.mark.asyncio
async def test_job_lifecycle_single_step(test_client: AsyncClient):
    req = CreateHelixJobRequest(
        name="test-job",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_id = job_data["id"]
    job_name = job_data["name"]  # API URLs use job name, not ID
    assert job_data["name"] == "test-job"
    assert job_data["source"] == "test-source"
    assert job_data["status"] == "created"

    # List jobs
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs")
    assert response.status_code == 200
    list_data = response.json()
    assert len(list_data["data"]) == 1
    assert list_data["data"][0]["id"] == job_id
    assert list_data["data"][0]["status"] == "created"

    # Get specific job
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    get_data = response.json()
    assert get_data["id"] == job_id
    assert get_data["status"] == "created"

    attempt_id = get_data["attempt_id"]

    # Assert that the platform_spec is created correctly
    assert len(get_data["platform_spec"]["steps"]) == 1
    assert get_data["platform_spec"]["steps"][0]["name"] == "step1"
    assert get_data["platform_spec"]["steps"][0]["executor"] == expected_translated_executor_dump()
    assert get_data["platform_spec"]["steps"][0]["config"] == {}

    # list all steps (scoped to this job name — list_steps injects filter.job = name)
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps")
    assert response.status_code == 200
    list_steps_body = response.json()
    steps_data = list_steps_body["data"]
    assert len(steps_data) == 1
    assert steps_data[0]["name"].startswith("step1")
    # The filter is echoed back as a dict (not a Pydantic instance or an empty {}).
    assert list_steps_body["filter"] == {"job": job_name}

    # Cross-job listing with no user filter should serialize as null (and
    # therefore be omitted under response_model_exclude_none=True), matching
    # list_jobs rather than leaking an empty dict.
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs/-/steps")
    assert response.status_code == 200
    assert "filter" not in response.json()

    # Assert from the api that the first step is created correctly
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["attempt_id"] == attempt_id
    assert step_data["name"].startswith("step1")
    assert step_data["status"] == "created"

    # Assert from the job status api that the status of the job is now created overall
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert response.status_code == 200
    status_data = response.json()
    # No tasks exist yet, but the job and first step status should be "created"
    assert status_data["status"] == "created"
    assert status_data["steps"][0]["name"].startswith("step1")
    assert status_data["steps"][0]["status"] == "created"

    # Update status of the first step to pending
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "pending"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "pending"

    # Ensure status update sticks on the step
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "pending"

    # Now also assert that the job status is now pending, so that job state is consistent
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "pending"

    # Assert from the job status api that the status of the job is now pending overall
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert response.status_code == 200
    status_data = response.json()
    # No tasks exist yet, but the job and first step status should be "pending"
    assert status_data["status"] == "pending"
    assert status_data["steps"][0]["name"].startswith("step1")
    assert status_data["steps"][0]["status"] == "pending"

    # Update the step status to active, and recheck the step and job status
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "active"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "active"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    # Assert from the job status api that the status of the job is now active overall
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert response.status_code == 200
    status_data = response.json()
    # No tasks exist yet, but the job and first step status should be "active"
    assert status_data["status"] == "active"
    assert status_data["steps"][0]["name"].startswith("step1")
    assert status_data["steps"][0]["status"] == "active"

    # Now update the step status to completed, and recheck the step and job status are all completed.
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "completed"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "completed"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "completed"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "completed"

    # Assert from the job status api that the status of the job is now completed overall
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert response.status_code == 200
    status_data = response.json()
    # No tasks exist yet, but the job and first step status should be "completed"
    assert status_data["status"] == "completed"
    assert status_data["steps"][0]["name"].startswith("step1")
    assert status_data["steps"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_get_job_accepts_both_id_and_name(test_client: AsyncClient):
    """GET /jobs/{name} resolves by the job's ID as well as its name.

    ``jobs list`` leads with the ``id`` field, so passing that ``id`` to GET
    must not 404 just because the endpoint is keyed by name.
    """
    req = CreateHelixJobRequest(
        name="id-or-name-job",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    created = response.json()
    job_id = created["id"]
    job_name = created["name"]
    assert job_id != job_name

    # By name (the documented path).
    by_name = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert by_name.status_code == 200
    assert by_name.json()["id"] == job_id

    # By ID (the value `jobs list` surfaces first) — previously a 404.
    by_id = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_id}")
    assert by_id.status_code == 200
    assert by_id.json()["id"] == job_id
    assert by_id.json()["name"] == job_name

    # The /status subresource resolves by ID too, since it shares get_job.
    status_by_id = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_id}/status")
    assert status_by_id.status_code == 200

    # A mutation endpoint (cancel) resolves by ID as well — not just name.
    cancel_by_id = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_id}/cancel")
    assert cancel_by_id.status_code == 200
    assert cancel_by_id.json()["id"] == job_id

    # A genuinely-unknown identifier still 404s.
    missing = await test_client.get("/apis/jobs/v2/workspaces/default/jobs/platform-job-nope")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_job_lifecycle_multi_step(test_client: AsyncClient):
    req = CreateHelixJobRequest(
        name="test-job",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
                HelixJobStepSpec(name="step2", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_id = job_data["id"]
    job_name = job_data["name"]  # API URLs use job name, not ID
    assert job_data["name"] == "test-job"
    assert job_data["source"] == "test-source"
    assert job_data["status"] == "created"

    # List jobs
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs")
    assert response.status_code == 200
    list_data = response.json()
    assert len(list_data["data"]) == 1
    assert list_data["data"][0]["id"] == job_id
    assert list_data["data"][0]["status"] == "created"

    # Get specific job
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    get_data = response.json()
    assert get_data["id"] == job_id
    attempt_id = get_data["attempt_id"]

    # Assert that the platform_spec is created correctly
    assert len(get_data["platform_spec"]["steps"]) == 2
    assert get_data["platform_spec"]["steps"][0]["name"] == "step1"
    assert get_data["platform_spec"]["steps"][0]["executor"] == expected_translated_executor_dump()
    assert get_data["platform_spec"]["steps"][0]["config"] == {}
    assert get_data["platform_spec"]["steps"][1]["name"] == "step2"
    assert get_data["platform_spec"]["steps"][1]["executor"] == expected_translated_executor_dump()
    assert get_data["platform_spec"]["steps"][1]["config"] == {}

    # Assert from the api that the first step is created correctly
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["attempt_id"] == attempt_id
    assert step_data["name"].startswith("step1")
    assert step_data["status"] == "created"

    # Update status of the first step to pending
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "pending"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "pending"

    # Ensure status update sticks on the step
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "pending"

    # Now also assert that the job status is now pending, so that job state is consistent
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "pending"

    # Update the step status to active, and recheck the step and job status
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "active"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "active"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    # Now update the first step status to completed, recheck the step, and see that the job is still active.
    # Also check that the second step is now created.
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "completed"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "completed"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "completed"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "created"

    # Now move the second step to pending, and recheck the job status.
    # The job should still be active and the second step should be pending.
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2/status", json={"status": "pending"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "pending"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "pending"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    # Now update the second step status to active, and recheck the step and job status
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2/status", json={"status": "active"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "active"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "active"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    # Now update the second step status to completed, and recheck the step and job status are all completed.
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2/status", json={"status": "completed"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "completed"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step2")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "completed"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "completed"


@pytest.mark.asyncio
async def test_job_lifecycle_errored_job(test_client: AsyncClient):
    """Test the lifecycle of a job that encounters an error."""
    # Create a job
    req = CreateHelixJobRequest(
        name="test-job-errored",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
                HelixJobStepSpec(name="step2", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]  # API URLs use job name, not ID

    # Move the first step to active, verify the job is now active
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "active"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "active"

    # Simulate an error in the first step, and see that the job status is updated to errored
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "error"}
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "error"
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    final_data = response.json()
    assert final_data["status"] == "error"


@pytest.mark.asyncio
async def test_job_paging(test_client: AsyncClient):
    """Test that paging works correctly with multiple jobs."""
    # Create multiple jobs for paging test
    job_ids = []
    for i in range(15):  # Create 15 jobs to test pagination
        req = CreateHelixJobRequest(
            name=f"test-job-{i}",
            source="test-source",
            spec={"param1": f"value{i}"},
            platform_spec=HelixJobSpec(
                steps=[HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={})]
            ),
        )
        response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
        assert response.status_code == 201
        job_ids.append(response.json()["id"])

    # Test first page with default page size (10)
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=1&page_size=10")
    assert response.status_code == 200
    data = response.json()

    # Verify pagination metadata
    assert data["pagination"]["page"] == 1
    assert data["pagination"]["page_size"] == 10
    assert data["pagination"]["current_page_size"] == 10
    assert data["pagination"]["total_results"] == 15
    assert data["pagination"]["total_pages"] == 2
    assert len(data["data"]) == 10

    # Test second page
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=2&page_size=10")
    assert response.status_code == 200
    data = response.json()

    # Verify pagination metadata for second page
    assert data["pagination"]["page"] == 2
    assert data["pagination"]["page_size"] == 10
    assert data["pagination"]["current_page_size"] == 5  # Only 5 jobs left
    assert data["pagination"]["total_results"] == 15
    assert data["pagination"]["total_pages"] == 2
    assert len(data["data"]) == 5

    # Test with different page size
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=1&page_size=5")
    assert response.status_code == 200
    data = response.json()

    # Verify pagination metadata with smaller page size
    assert data["pagination"]["page"] == 1
    assert data["pagination"]["page_size"] == 5
    assert data["pagination"]["current_page_size"] == 5
    assert data["pagination"]["total_results"] == 15
    assert data["pagination"]["total_pages"] == 3
    assert len(data["data"]) == 5

    # Test last page with smaller page size
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=3&page_size=5")
    assert response.status_code == 200
    data = response.json()

    # Verify pagination metadata for last page
    assert data["pagination"]["page"] == 3
    assert data["pagination"]["page_size"] == 5
    assert data["pagination"]["current_page_size"] == 5
    assert data["pagination"]["total_results"] == 15
    assert data["pagination"]["total_pages"] == 3
    assert len(data["data"]) == 5

    # Test page beyond available data
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=10&page_size=10")
    assert response.status_code == 200
    data = response.json()

    # Verify pagination metadata for empty page
    # Note: When requesting a page beyond available data, the store may return 0 total_results
    # since it doesn't find any matching records within the offset range
    assert data["pagination"]["page"] == 10
    assert data["pagination"]["page_size"] == 10
    assert data["pagination"]["current_page_size"] == 0
    # The total_results may be 0 for out-of-range pages depending on store implementation
    assert data["pagination"]["total_results"] >= 0
    assert len(data["data"]) == 0

    # Test that all job IDs are returned across pages (no duplicates/missing)
    all_returned_ids = set()
    for page in range(1, 3):  # Pages 1 and 2 with page_size=10
        response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs?page={page}&page_size=10")
        data = response.json()
        for job in data["data"]:
            all_returned_ids.add(job["id"])

    # Verify all created jobs are returned
    assert len(all_returned_ids) == 15
    assert all_returned_ids == set(job_ids)

    # Invalid filter value passes through (entity store returns no results)
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=1&page_size=5&filter[status]=FOOBAR")
    assert response.status_code == 200
    assert len(response.json()["data"]) == 0

    # Invalid filter field name is rejected
    response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs?page=1&page_size=5&filter[bogus]=test")
    assert response.status_code == 400


def _job_result_page(registrations: list[HelixJobResult], page: int, page_size: int) -> ListResponse[HelixJobResult]:
    data = registrations[(page - 1) * page_size : page * page_size]
    return ListResponse(
        data=data,
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            current_page_size=len(data),
            total_pages=(len(registrations) + page_size - 1) // page_size,
            total_results=len(registrations),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1000, 1001])
async def test_job_results_return_all_pages_in_global_order(
    async_client, mock_dispatcher, mock_store, sample_platform_job_request, size
):
    jobs = AsyncJobsClient.from_client(async_client)
    job = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)
    first = await mock_store.add(
        HelixJobResult(
            name="result-0",
            workspace=DEFAULT_WORKSPACE,
            job=job.id,
            attempt_id=job.attempt_id,
            artifact_url="default/results#first",
            artifact_storage_type=FileStorageType.FILESET,
        )
    )
    results = []
    for i in range(size):
        result = first.model_copy(update={"name": f"result-{i}"})
        result._created_at = first.created_at + timedelta(seconds=i)
        results.append(result)

    async def list_page(entity_type, *, filter_obj, workspace, page, page_size):
        assert entity_type is HelixJobResult
        assert workspace == DEFAULT_WORKSPACE
        assert filter_obj == {"job": job.id, "attempt_id": job.attempt_id}
        assert page_size == 1000
        return _job_result_page(results, page, page_size)

    with patch.object(mock_store, "list", side_effect=list_page) as pages:
        response = (
            await jobs.list_job_results(
                name=job.id, workspace=DEFAULT_WORKSPACE, query_params={"attempt_id": job.attempt_id}
            )
        ).data()
    assert [call.kwargs["page"] for call in pages.await_args_list] == ([1] if size == 1000 else [1, 2])
    assert [item.name for item in response.data] == [result.name for result in reversed(results)]


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["page-error", "insert-marker", "count-mismatch"])
async def test_job_results_never_return_an_incomplete_listing(
    test_client, mock_dispatcher, mock_store, sample_platform_job_request, problem
):
    job = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)
    summary = HelixJobResult(
        name="summary",
        workspace=DEFAULT_WORKSPACE,
        job=job.id,
        attempt_id=job.attempt_id,
        artifact_url="default/results#summary",
        artifact_storage_type=FileStorageType.FILESET,
    )
    registrations = [summary.model_copy(update={"name": f"result-{i}"}) for i in range(999)] + [
        summary,
        summary.model_copy(update={"name": "last"}),
    ]

    async def list_page(entity_type, *, page, page_size, **kwargs):
        if page == 2:
            if problem == "page-error":
                raise RuntimeError("page two unavailable")
            if problem == "insert-marker":
                # An insertion ahead of the offset repeats the boundary row and hides the marker.
                registrations.insert(0, summary.model_copy(update={"name": "validation-failed-pod"}))
        response = _job_result_page(registrations, page, page_size)
        if page == 2 and problem == "count-mismatch":
            response.data.clear()
            response.pagination.current_page_size = 0
        return response

    url = f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job.id}/results"
    with patch.object(mock_store, "list", side_effect=list_page):
        if problem == "page-error":
            with pytest.raises(RuntimeError, match="page two unavailable"):
                await test_client.get(url)
        else:
            response = await test_client.get(url)
            assert response.status_code == 409


@pytest.mark.asyncio
async def test_job_result_crud(
    async_client: AsyncNemoClient,
    test_client: AsyncClient,
    mock_store,
    sample_platform_job_request: CreateHelixJobRequest,
):
    jobs = AsyncJobsClient.from_client(async_client)
    job_resp = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()
    resp = (
        await jobs.create_job_result(
            name="result-name1",
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.name,
            body=HelixJobResultCreateRequest(
                attempt_id=job_resp.attempt_id,
                artifact_url="default/test-fileset#myartifact",
                artifact_storage_type=FileStorageType.FILESET,
            ),
        )
    ).data()
    assert resp.name == "result-name1"
    assert resp.job == job_resp.id
    assert resp.attempt_id == job_resp.attempt_id
    resp2 = (
        await jobs.create_job_result(
            name="result-name2",
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.name,
            body=HelixJobResultCreateRequest(
                attempt_id=job_resp.attempt_id,
                artifact_url="default/test-fileset#myartifact",
                artifact_storage_type=FileStorageType.FILESET,
            ),
        )
    ).data()
    assert resp2.name == "result-name2"
    assert resp2.job == job_resp.id

    await mock_store.add(
        HelixJobResult(
            name="existing-result",
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.id,
            artifact_url="default/test-fileset#existing",
            artifact_storage_type=FileStorageType.FILESET,
        )
    )

    results = (await jobs.list_job_results(name=job_resp.name, workspace=DEFAULT_WORKSPACE)).data()
    assert len(results.data) == 3
    result2 = next(r for r in results.data if "result-name2" == r.name)

    for attempt_selector in (job_resp.attempt_id, "current"):
        filtered = (
            await jobs.list_job_results(
                name=job_resp.name,
                workspace=DEFAULT_WORKSPACE,
                query_params={"attempt_id": attempt_selector},
            )
        ).data()
        assert {result.name for result in filtered.data} == {"result-name1", "result-name2"}

    another_result_2 = (
        await jobs.get_job_result(
            name=result2.name,
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.name,
        )
    ).data()
    assert result2 == another_result_2
    result_by_job_id = (
        await jobs.get_job_result(
            name=result2.name,
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.id,
        )
    ).data()
    assert result_by_job_id == result2
    created_by_job_id = (
        await jobs.create_job_result(
            name="result-by-job-id",
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.id,
            body=HelixJobResultCreateRequest(
                attempt_id=job_resp.attempt_id,
                artifact_url="default/test-fileset#myartifact-by-id",
                artifact_storage_type=FileStorageType.FILESET,
            ),
        )
    ).data()
    assert created_by_job_id.job == job_resp.id
    job_get = await test_client.get(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job_resp.name}/results/{result2.name}"
    )
    assert job_get.status_code == 200
    existing_get = await test_client.get(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job_resp.name}/results/existing-result"
    )
    assert existing_get.status_code == 200
    assert "attempt_id" not in existing_get.json()
    unfiltered = await test_client.get(f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job_resp.name}/results")
    existing_list_item = next(item for item in unfiltered.json()["data"] if item["name"] == "existing-result")
    assert "attempt_id" not in existing_list_item

    missing_attempt = await test_client.get(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job_resp.name}/results",
        params={"attempt_id": "missing-attempt"},
    )
    assert missing_attempt.status_code == 404
    current_write = await test_client.post(
        f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{job_resp.name}/results/current-write",
        json={
            "attempt_id": "current",
            "artifact_url": "default/test-fileset#current-write",
            "artifact_storage_type": "fileset",
        },
    )
    assert current_write.status_code == 422
    # The result's namespace is inherited from the parent job, not from the create request
    # Since the job uses the default namespace, the result should too
    assert result2.workspace == "default"


@pytest.mark.asyncio
async def test_job_result_download(
    async_client: AsyncNemoClient,
    test_client: AsyncClient,
    sample_platform_job_request: CreateHelixJobRequest,
    tmp_path: Path,
):
    # set up some mock files that the result manager will return
    tmp_dir = tmp_path / "testdir"
    tmp_dir.mkdir()
    tmp_file = tmp_dir / "testfile.txt"
    testdata = "test data"
    tmp_file.write_text(testdata)
    jobs = AsyncJobsClient.from_client(async_client)
    job_resp = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()
    result = (
        await jobs.create_job_result(
            name="result-name1",
            workspace=DEFAULT_WORKSPACE,
            job=job_resp.name,
            body=HelixJobResultCreateRequest(
                attempt_id=job_resp.attempt_id,
                artifact_url="default/test-fileset#result_name1",
                artifact_storage_type=FileStorageType.FILESET,
            ),
        )
    ).data()

    with patch(
        "nemo_helix_plugin.jobs.result_manager.download_artifact_from_url",
        new=AsyncMock(return_value=TmpDirPath(path=tmp_file, tmp_dir=tmp_dir)),
    ) as downloader:
        download = await jobs.download_job_result(name=result.name, workspace=DEFAULT_WORKSPACE, job=job_resp.name)
        download_bytes = await download.read()

    call_kwargs = downloader.call_args.kwargs
    assert call_kwargs["workspace"] == DEFAULT_WORKSPACE
    assert isinstance(call_kwargs["files_client"], AsyncFilesClient)
    assert call_kwargs["files_client"]._http is test_client

    # make sure we deleted the temp files on the server
    assert not tmp_dir.exists()
    assert not tmp_file.exists()
    assert download_bytes.decode() == testdata

    # make the artifact a folder this time
    tmp_dir.mkdir()
    tmp_file.write_text(testdata)
    with patch(
        "nemo_helix_plugin.jobs.result_manager.download_artifact_from_url",
        new=AsyncMock(return_value=TmpDirPath(path=tmp_dir, tmp_dir=tmp_dir)),
    ):
        download = await jobs.download_job_result(name=result.name, workspace=DEFAULT_WORKSPACE, job=job_resp.name)
        tar_content = await download.read()

    # ensure we're returning the appropriate tar file
    assert "result-name1.tar.gz" in download.http_response.headers["content-disposition"]
    assert not tmp_dir.exists()
    assert not tmp_file.exists()

    # ensure the content of the tar includes the tmp_file
    tar_bytes = BytesIO(tar_content)
    with tarfile.open(fileobj=tar_bytes, mode="r:gz") as tar:
        extracted_file = tar.extractfile(tar.getmember("testdir/testfile.txt"))
        assert extracted_file
        file_content = extracted_file.read()
        assert file_content.decode() == testdata


@pytest.mark.asyncio
async def test_attempt_status_details_crud(
    test_client: AsyncClient,
    async_client: AsyncNemoClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    original_details = {"progress": 50, "metadata": {"key": "value"}}
    updated_details = {"progress": 75, "metadata": {"key": "value"}}
    patch = {"progress": 75}

    # Create a job
    jobs = AsyncJobsClient.from_client(async_client)
    job_resp = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()
    job_name = job_resp.name  # API URLs use job name, not ID
    attempt_id = job_resp.attempt_id
    assert attempt_id is not None
    status_details_path = f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/attempts/{attempt_id}/status-details"

    ### Test patching a job status details
    # Post a status update like we would from a job
    resp = await test_client.patch(status_details_path, json=original_details)
    assert resp.status_code == 200

    # Update the job step from created to active
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/basic/status",
        json={"status": "active", "status_details": {"message": "Step is now active"}},
    )
    assert response.status_code == 200
    updated_data = response.json()
    assert updated_data["status"] == "active"
    assert updated_data["status_details"] == {"message": "Step is now active"}

    # Get the job and inspect it's status details
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert resp.status_code == 200
    data = resp.json()
    job_status_details = data.get("status_details")
    assert original_details == job_status_details

    # Patch the status details, and ensure they match the updated details
    resp = await test_client.patch(status_details_path, json=patch)
    assert resp.status_code == 200
    legacy_resp = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status-details",
        json=patch,
    )
    assert legacy_resp.status_code == 404
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert resp.status_code == 200
    data = resp.json()
    job_status_details = data.get("status_details")
    assert updated_details == job_status_details

    # Get the job step and inspect it's status details
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/basic")
    assert resp.status_code == 200
    data = resp.json()
    step_status_details = data.get("status_details")
    assert step_status_details == {"message": "Step is now active"}

    # Now lets create a task associated with the step, and then update it's status
    legacy_task_resp = await test_client.put(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/basic/tasks/task-1",
        json={"status": "active"},
    )
    assert legacy_task_resp.status_code == 405
    task_resp = (
        await jobs.update_attempt_step_task(
            name="task-1",
            workspace=DEFAULT_WORKSPACE,
            job=job_name,
            attempt=attempt_id,
            step="basic",
            body=HelixJobTaskUpdate(
                status=HelixJobStatus.ACTIVE,
                status_details={"message": "Task is now active"},
            ),
        )
    ).data()
    assert task_resp is not None

    # Now get the task and inspect it's status details (URL uses task name, not ID)
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/basic/tasks/{task_resp.name}")
    assert resp.status_code == 200
    data = resp.json()
    task_status_details = data.get("status_details")
    assert task_status_details == {"message": "Task is now active"}

    # Finally, ensure that the job status endpoint returns the overall status details for the job, step, and task correctly
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert resp.status_code == 200
    status_data = resp.json()

    assert status_data["status"] == "active"
    # Task status_details are propagated to job level for progress tracking
    expected_merged_details = {**updated_details, "message": "Task is now active"}
    assert status_data["status_details"] == expected_merged_details
    # Verify step structure
    assert len(status_data["steps"]) == 1
    step_data = status_data["steps"][0]
    assert step_data["name"].startswith("basic")
    assert step_data["status"] == "active"
    assert step_data["error_details"] == {}
    assert step_data["status_details"] == {"message": "Step is now active"}
    # Verify task structure
    assert len(step_data["tasks"]) == 1
    task_data = step_data["tasks"][0]
    assert task_data["id"] == task_resp.id  # Use the actual generated task ID
    assert task_data["status"] == "active"
    assert task_data["error_details"] == {}
    assert task_data["error_stack"] is None
    assert task_data["status_details"] == {"message": "Task is now active"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filter_template,min_expected_results",
    [
        # Test filtering with created_at[gte] - should include both jobs
        ("filter[created_at][gte]={job1_created_at}", 2),
        # Test filtering with created_at[lte] - should include at least the first job
        ("filter[created_at][lte]={job1_created_at}", 1),
        # Test filtering with both gte and lte - exact match should get at least job1
        ("filter[created_at][gte]={job1_created_at}&filter[created_at][lte]={job1_created_at}", 1),
    ],
)
async def test_job_list_filter_with_datetime(test_client: AsyncClient, filter_template: str, min_expected_results: int):
    """Test that datetime filters with gte/lte work correctly."""
    # Create a few jobs at different times
    req1 = CreateHelixJobRequest(
        name="test-job-1",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req1.model_dump())
    assert response.status_code == 201
    job1 = response.json()
    job1_created_at = job1["created_at"]

    req2 = CreateHelixJobRequest(
        name="test-job-2",
        source="test-source",
        spec={"param1": "value2"},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req2.model_dump())
    assert response.status_code == 201

    # Build filter query from template
    filter_query = filter_template.format(job1_created_at=job1_created_at)

    # Test the filter
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs?{filter_query}")
    assert response.status_code == 200
    data = response.json()
    assert len(data["data"]) >= min_expected_results


class MockRequest:
    """Mock Request class for testing filter functions."""

    def __init__(self, query_string: str):
        self.query_params = QueryParams(query_string)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query_string,expected_checks",
    [
        # Multiple status values
        (
            "filter[status]=active&filter[status]=pending",
            lambda result: (
                result.status is not None
                and HelixJobStatus.ACTIVE in result.status
                and HelixJobStatus.PENDING in result.status
            ),
        ),
        # Empty filter
        (
            "",
            lambda result: result is not None,
        ),
        # Filter by job
        (
            "filter[job]=test-job-123",
            lambda result: result.job == "test-job-123",
        ),
        # Filter by source
        (
            "filter[source]=test-source",
            lambda result: result.source == "test-source",
        ),
        # Multiple filters together
        (
            "filter[job]=test-job-123&filter[source]=my-source",
            lambda result: result.job == "test-job-123" and result.source == "my-source",
        ),
        # Multiple statuses
        (
            "filter[status]=active&filter[status]=pending",
            lambda result: (
                result.status is not None
                and HelixJobStatus.ACTIVE in result.status
                and HelixJobStatus.PENDING in result.status
            ),
        ),
    ],
)
async def test_get_platform_jobs_steps_list_filter(query_string, expected_checks):
    """Test the get_platform_jobs_steps_list_filter function with various filter parameters."""
    request = MockRequest(query_string)
    result = get_platform_jobs_steps_list_filter(request)  # ty: ignore[invalid-argument-type]
    assert expected_checks(result)


@pytest.mark.asyncio
async def test_get_platform_jobs_steps_list_filter_invalid():
    """Test that invalid status raises an error."""
    request = MockRequest("filter[status]=INVALID_STATUS")
    with pytest.raises(HTTPException) as exc_info:
        get_platform_jobs_steps_list_filter(request)  # ty: ignore[invalid-argument-type]
    assert exc_info.value.detail is not None
    assert "filter.status" in str(exc_info.value.detail)
    assert "Expected one or more of" in str(exc_info.value.detail)
    assert "ValidationError" not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_cancel_job_conflict_hides_internal_transition(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
):
    raw_error = (
        "Invalid status transition from HelixJobStatus.RESUMING to HelixJobStatus.CANCELLING for step step-id-123"
    )
    with patch.object(
        mock_dispatcher, "cancel_job", new=AsyncMock(side_effect=StateTransitionConflictError(raw_error))
    ):
        response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs/conflicted-job/cancel")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "Cannot cancel job 'conflicted-job'" in detail
    assert "HelixJobStatus" not in detail
    assert "step-id-123" not in detail


@pytest.mark.asyncio
async def test_cancel_job_conflict_sanitizes_log_fields(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
    caplog,
):
    with patch.object(
        mock_dispatcher,
        "cancel_job",
        new=AsyncMock(side_effect=StateTransitionConflictError("invalid transition")),
    ):
        with caplog.at_level(logging.INFO, logger="nhx.core.jobs.api.v2.jobs.endpoints"):
            response = await test_client.post(
                "/apis/jobs/v2/workspaces/default%0Aforged/jobs/conflicted-job%0D%0Aforged/cancel"
            )

    assert response.status_code == 409
    message = next(record.getMessage() for record in caplog.records if "Cannot cancel job" in record.getMessage())
    assert "\r" not in message
    assert "\n" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["cancel", "pause", "resume", "rerun"])
@pytest.mark.parametrize(
    "error,expected_status",
    [
        (StateTransitionConflictError("invalid transition"), 409),
        (EntityConflictError("version conflict"), 409),
        (JobStatusUpdateSkippedError("job deleted"), 404),
    ],
)
async def test_job_operation_races_are_not_server_errors(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
    operation: str,
    error: Exception,
    expected_status: int,
):
    """A concurrent writer moving the job mid-request gives 409, and a deleted job gives 404, never 500."""
    with patch.object(mock_dispatcher, f"{operation}_job", new=AsyncMock(side_effect=error)):
        response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/raced-job/{operation}")

    assert response.status_code == expected_status, response.text


@pytest.mark.asyncio
async def test_delete_non_terminal_job_returns_409_and_keeps_job(
    test_client: AsyncClient,
    sample_platform_job_request: CreateHelixJobRequest,
    caplog: pytest.LogCaptureFixture,
):
    request = sample_platform_job_request.model_copy(update={"name": "non-terminal-delete"})
    create_response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=request.model_dump())
    assert create_response.status_code == 201, create_response.text

    with caplog.at_level(logging.INFO, logger="nhx.core.jobs.api.v2.jobs.endpoints"):
        delete_response = await test_client.delete("/apis/jobs/v2/workspaces/default/jobs/non-terminal-delete")

    assert delete_response.status_code == 409
    assert "Cancel the job and wait for it to reach a terminal state" in delete_response.json()["detail"]
    log_record = next(record for record in caplog.records if "Cannot delete job" in record.getMessage())
    assert log_record.exc_info is None

    get_response = await test_client.get("/apis/jobs/v2/workspaces/default/jobs/non-terminal-delete")
    assert get_response.status_code == 200
    assert get_response.json()["status"] == HelixJobStatus.CREATED.value


@pytest.mark.asyncio
async def test_factory_delete_non_terminal_job_propagates_409(test_client: AsyncClient):
    create_response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/hello-world/jobs",
        json={
            "name": "factory-non-terminal-delete",
            "description": "factory delete conflict",
            "spec": {"config": {"key": "value"}, "target": "str"},
            "ownership": {"user": "u", "service": "s"},
        },
    )
    assert create_response.status_code == 201, create_response.text

    delete_response = await test_client.delete(
        "/apis/jobs/v2/workspaces/default/hello-world/jobs/factory-non-terminal-delete"
    )

    assert delete_response.status_code == 409
    assert "Cancel the job and wait for it to reach a terminal state" in delete_response.json()["detail"]


@pytest.mark.asyncio
async def test_update_job_step_conflict_sanitizes_log_fields(
    test_client: AsyncClient,
    mock_dispatcher: JobDispatcher,
    caplog,
):
    with (
        patch.object(
            mock_dispatcher,
            "get_current_job_step_by_name",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch.object(
            mock_dispatcher,
            "update_job_status_from_step",
            new=AsyncMock(side_effect=StateTransitionConflictError("invalid transition")),
        ),
        caplog.at_level(logging.INFO, logger="nhx.core.jobs.api.v2.jobs.endpoints"),
    ):
        response = await test_client.patch(
            "/apis/jobs/v2/workspaces/default/jobs/job%0Aforged/steps/step%0D%0Aforged/status",
            json={"status": "pending"},
        )

    assert response.status_code == 409
    message = next(record.getMessage() for record in caplog.records if "Cannot update job step" in record.msg)
    assert "\r" not in message
    assert "\n" not in message


@pytest.mark.asyncio
async def test_job_steps_list_global_vs_workspaced(sample_platform_job_request: CreateHelixJobRequest):
    """Test that global step listing returns steps from all workspaces while workspaced calls are filtered."""
    from unittest.mock import AsyncMock, MagicMock

    from nhx.common.entities.client import EntityClient
    from nhx.testing import create_test_client

    # Create entity store with multiple workspaces and projects
    projects = ["default/test-project", "other-workspace/test-project"]
    with create_test_client(client_type=EntityClient, projects=projects) as mock_store:
        mock_files = AsyncMock()
        mock_files.with_retry = MagicMock(return_value=mock_files)
        mock_fileset_obj = MagicMock()
        mock_fileset_obj.name = "test-fileset-id"
        mock_fileset_obj.id = "fileset-owned-allocation"
        mock_resp = MagicMock()
        mock_resp.data.return_value = mock_fileset_obj
        mock_files.create_fileset.return_value = mock_resp

        # Create dispatcher with the multi-workspace store
        mock_dispatcher = JobDispatcher(store=mock_store, files=mock_files, secrets=AsyncMock())

        # Create jobs in "default" workspace
        job1 = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)

        job2_request = CreateHelixJobRequest(
            name="test-job-2",
            description="Second test job",
            project="test-project",
            source=TestConstants.SOURCE,
            spec=TestConstants.SPEC_BASIC,
            platform_spec=TestConstants.PLATFORM_SPEC,
            ownership=TestConstants.OWNERSHIP_BASIC,
            custom_fields=TestConstants.CUSTOM_FIELDS_BASIC,
        )
        job2 = await mock_dispatcher.create_job(job2_request, DEFAULT_WORKSPACE)

        # Create jobs in "other-workspace"
        job3_request = CreateHelixJobRequest(
            name="test-job-3",
            description="Third test job in other workspace",
            project="test-project",
            source=TestConstants.SOURCE,
            spec=TestConstants.SPEC_BASIC,
            platform_spec=TestConstants.PLATFORM_SPEC,
            ownership=TestConstants.OWNERSHIP_BASIC,
            custom_fields=TestConstants.CUSTOM_FIELDS_BASIC,
        )
        job3 = await mock_dispatcher.create_job(job3_request, "other-workspace")

        job4_request = CreateHelixJobRequest(
            name="test-job-4",
            description="Fourth test job in other workspace",
            project="test-project",
            source=TestConstants.SOURCE,
            spec=TestConstants.SPEC_BASIC,
            platform_spec=TestConstants.PLATFORM_SPEC,
            ownership=TestConstants.OWNERSHIP_BASIC,
            custom_fields=TestConstants.CUSTOM_FIELDS_BASIC,
        )
        job4 = await mock_dispatcher.create_job(job4_request, "other-workspace")

        # Test global listing with wildcard - should return steps from all workspaces
        step_filter = HelixJobStepsListFilter()
        steps_global, count_global = await mock_dispatcher.list_steps(
            filter=step_filter,
            sort=HelixJobSortField.CREATED_AT_ASC,
            limit=100,
            offset=0,
            workspace=ALL_WORKSPACES,
        )

        assert len(steps_global) == 4, f"Expected 4 steps globally, got {len(steps_global)}"
        assert count_global == 4, f"Expected count=4 globally, got {count_global}"

        # Verify steps from both workspaces are present
        global_job_names = {step.job for step in steps_global}
        assert job1.name in global_job_names, "job1 from default workspace should be in global results"
        assert job2.name in global_job_names, "job2 from default workspace should be in global results"
        assert job3.name in global_job_names, "job3 from other-workspace should be in global results"
        assert job4.name in global_job_names, "job4 from other-workspace should be in global results"

        # Test workspace-specific listing for "default" - should only return steps from default workspace
        steps_default, count_default = await mock_dispatcher.list_steps(
            filter=step_filter,
            sort=HelixJobSortField.CREATED_AT_ASC,
            limit=100,
            offset=0,
            workspace="default",
        )

        assert len(steps_default) == 2, f"Expected 2 steps in default workspace, got {len(steps_default)}"
        assert count_default == 2, f"Expected count=2 in default workspace, got {count_default}"

        default_job_names = {step.job for step in steps_default}
        assert job1.name in default_job_names, "job1 should be in default workspace results"
        assert job2.name in default_job_names, "job2 should be in default workspace results"
        assert job3.name not in default_job_names, "job3 from other-workspace should NOT be in default results"
        assert job4.name not in default_job_names, "job4 from other-workspace should NOT be in default results"

        # Test workspace-specific listing for "other-workspace" - should only return steps from other-workspace
        steps_other, count_other = await mock_dispatcher.list_steps(
            filter=step_filter,
            sort=HelixJobSortField.CREATED_AT_ASC,
            limit=100,
            offset=0,
            workspace="other-workspace",
        )

        assert len(steps_other) == 2, f"Expected 2 steps in other-workspace, got {len(steps_other)}"
        assert count_other == 2, f"Expected count=2 in other-workspace, got {count_other}"

        other_job_names = {step.job for step in steps_other}
        assert job3.name in other_job_names, "job3 should be in other-workspace results"
        assert job4.name in other_job_names, "job4 should be in other-workspace results"
        assert job1.name not in other_job_names, "job1 from default should NOT be in other-workspace results"
        assert job2.name not in other_job_names, "job2 from default should NOT be in other-workspace results"

        # Verify workspace field in returned steps
        for step in steps_default:
            assert step.workspace == "default", "All steps in default results should have workspace='default'"

        for step in steps_other:
            assert step.workspace == "other-workspace", (
                "All steps in other results should have workspace='other-workspace'"
            )


@pytest.mark.asyncio
async def test_job_status_timestamps(
    test_client: AsyncClient,
    async_client: AsyncNemoClient,
    sample_platform_job_request: CreateHelixJobRequest,
):
    """Test that created_at and updated_at are present at job, step, and task levels in status response."""
    jobs = AsyncJobsClient.from_client(async_client)
    job_resp = (await jobs.create_job(workspace=DEFAULT_WORKSPACE, body=sample_platform_job_request)).data()
    job_name = job_resp.name
    assert job_resp.attempt_id is not None

    # Activate the step so the job is in a meaningful state
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/basic/status",
        json={"status": "active"},
    )
    assert response.status_code == 200

    # Create a task for the step
    task_resp = (
        await jobs.update_attempt_step_task(
            name="task-1",
            workspace=DEFAULT_WORKSPACE,
            job=job_name,
            attempt=job_resp.attempt_id,
            step="basic",
            body=HelixJobTaskUpdate(status=HelixJobStatus.ACTIVE),
        )
    ).data()
    assert task_resp is not None

    # Fetch the status and verify timestamps are present at all levels
    resp = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/status")
    assert resp.status_code == 200
    status_data = resp.json()

    # Job-level timestamps
    assert status_data["created_at"] is not None
    assert status_data["updated_at"] is not None
    datetime.fromisoformat(status_data["created_at"])
    datetime.fromisoformat(status_data["updated_at"])

    # Step-level timestamps
    assert len(status_data["steps"]) == 1
    step_data = status_data["steps"][0]
    assert step_data["created_at"] is not None
    assert step_data["updated_at"] is not None
    datetime.fromisoformat(step_data["created_at"])
    datetime.fromisoformat(step_data["updated_at"])

    # Task-level timestamps
    assert len(step_data["tasks"]) == 1
    task_data = step_data["tasks"][0]
    assert task_data["created_at"] is not None
    assert task_data["updated_at"] is not None
    datetime.fromisoformat(task_data["created_at"])
    datetime.fromisoformat(task_data["updated_at"])


def _create_job_body(**overrides: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "source": "test-source",
        "spec": {},
        "platform_spec": {
            "steps": [
                {
                    "name": "valid-step",
                    "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"),
                    "config": {},
                }
            ]
        },
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_create_job_without_name_for_source_ending_in_separator_is_admitted(test_client: AsyncClient):
    """NVBug 6912264: an auto-named ``nemo-evals.retrieve-eval`` job used to fail with a 409."""
    response = await test_client.post(
        "/apis/jobs/v2/workspaces/default/jobs", json=_create_job_body(source="nemo-evals.retrieve-eval")
    )

    assert response.status_code == 201, response.text
    assert response.json()["name"].startswith("nemo-evals.retrieve-")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bad--name"])
async def test_create_job_with_name_that_cannot_name_its_fileset_returns_422(test_client: AsyncClient, name: str):
    """An invalid caller-supplied name is rejected at request validation, not reported as a state conflict."""
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=_create_job_body(name=name))

    assert response.status_code == 422
    assert "conflicts with existing platform state" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [52, 63])
async def test_create_job_with_full_length_name_submits_without_output_location(test_client: AsyncClient, length: int):
    """A job name longer than the derived-fileset prefix budget now submits; the service derives a
    length-safe fileset name instead of rejecting the request."""
    name = "a" * length
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=_create_job_body(name=name))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name"] == name
    # The derived artifact fileset name stays within the entity-name limit.
    assert len(body["fileset"]) <= 63


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/status"])
@pytest.mark.parametrize("reference", ["absent", "missing", "job_mismatch", "workspace_mismatch"])
async def test_job_reads_report_invalid_attempt_references_without_repair(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    caplog: pytest.LogCaptureFixture,
    suffix: str,
    reference: str,
):
    created = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)
    owner = await mock_store.get_by_id(HelixJob, created.id)
    if reference == "absent":
        owner.current_attempt_id = None
    elif reference == "missing":
        owner.current_attempt_id = "platform-job-attempt-missing"
    else:
        other_workspace = SYSTEM_WORKSPACE if reference == "workspace_mismatch" else DEFAULT_WORKSPACE
        other_job = await mock_store.create(
            HelixJob(
                name="other-job",
                workspace=other_workspace,
                source="test",
                platform_spec=owner.platform_spec,
                fileset="other-artifacts",
            )
        )
        other_attempt = await mock_store.create(
            HelixJobAttempt(
                name="other-attempt", workspace=other_workspace, job=other_job.id, platform_spec=owner.platform_spec
            )
        )
        owner.current_attempt_id = other_attempt.id
    owner = await mock_store.update(owner)
    app = FastAPI()
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.include_router(endpoints.router, prefix="/apis/jobs")

    with (
        caplog.at_level(logging.ERROR, logger="nhx.core.jobs.app.dispatcher"),
        patch.object(mock_dispatcher, "get_attempt", wraps=mock_dispatcher.get_attempt) as lookup,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            response = await client.get(f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{owner.id}{suffix}")
    assert lookup.await_count == (0 if reference == "absent" else 1)
    diagnostics = [record for record in caplog.records if record.getMessage() == "Invalid current Attempt reference"]
    if reference == "absent":
        assert response.status_code == 200
        assert not diagnostics
        if suffix:
            assert response.json()["steps"] == []
        else:
            assert response.json().get("attempt_id") is None
    else:
        assert response.status_code == 500 and response.text == "Internal Server Error"
        assert len(diagnostics) == 1
        # Logging adds structured context to LogRecord's framework-managed dictionary.
        context = diagnostics[0].__dict__
        assert context["job"] == owner.id
        assert context["workspace"] == DEFAULT_WORKSPACE
        assert context["attempt"] == owner.current_attempt_id
        assert context["reason"] == reference
        with pytest.raises(JobHasNoAttemptError):
            await mock_dispatcher.update_job(owner.id, DEFAULT_WORKSPACE, UpdateHelixJobRequest(description="changed"))
    current = await mock_store.get_by_id(HelixJob, owner.id)
    assert current.current_attempt_id == owner.current_attempt_id
    assert current.db_version == owner.db_version
    assert current.description == owner.description


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/status"])
async def test_job_reads_preserve_attempt_lookup_failures(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    caplog: pytest.LogCaptureFixture,
    suffix: str,
):
    created = await mock_dispatcher.create_job(sample_platform_job_request, DEFAULT_WORKSPACE)
    owner = await mock_store.get_by_id(HelixJob, created.id)
    app = FastAPI()
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.include_router(endpoints.router, prefix="/apis/jobs")
    with (
        caplog.at_level(logging.ERROR, logger="nhx.core.jobs.app.dispatcher"),
        patch.object(mock_dispatcher, "get_attempt", side_effect=RuntimeError("Attempt store unavailable")) as lookup,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            response = await client.get(f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{owner.id}{suffix}")
    assert response.status_code == 500 and response.text == "Internal Server Error"
    lookup.assert_awaited_once_with(owner.current_attempt_id, reader=None)
    assert not any(record.getMessage() == "Invalid current Attempt reference" for record in caplog.records)
    current = await mock_store.get_by_id(HelixJob, owner.id)
    assert current.current_attempt_id == owner.current_attempt_id and current.db_version == owner.db_version


@pytest.mark.asyncio
async def test_rerun_refuses_a_secret_the_caller_can_no_longer_read(
    test_client: AsyncClient,
    mock_store: EntityClient,
    mock_dispatcher: JobDispatcher,
    mock_secrets_client: AsyncMock,
    sample_platform_job_request: CreateHelixJobRequest,
):
    request = sample_platform_job_request.model_copy(deep=True)
    request.platform_spec.steps[0].environment = [
        HelixJobEnvironmentVariable(
            name="API_TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="api-token")
        )
    ]
    created = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    assert created.attempt_id is not None
    attempt = await mock_store.get_by_id(HelixJobAttempt, created.attempt_id)
    attempt.status = HelixJobStatus.ERROR
    await mock_store.update(attempt)
    mock_secrets_client.get_secret.side_effect = ClientNotFoundError(
        httpx.Response(404, request=httpx.Request("GET", "http://x"))
    )

    response = await test_client.post(f"/apis/jobs/v2/workspaces/{DEFAULT_WORKSPACE}/jobs/{created.name}/rerun")

    assert response.status_code == 409, response.text
    assert f"{DEFAULT_WORKSPACE}/api-token" in response.json()["detail"]


@pytest.mark.parametrize(
    "query",
    [
        b"filter[created_by]=alice@example.com",
        b"filter[created_by][$eq]=alice@example.com",
    ],
)
async def test_creator_filter_targets_entity_metadata(query):
    request = Request({"type": "http", "query_string": query})

    parsed = await make_filter_dep(HelixJobsListFilter)(request)

    assert parsed.operation.field == "created_by"
    assert parsed.operation.value == "alice@example.com"
