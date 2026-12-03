# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.core.jobs.api.v2.jobs.endpoints import creation_auth_context
from nhx.core.jobs.app.schemas import HelixJobSpec, HelixJobStepSpec
from nhx.core.jobs.app.test_helpers import TestConstants

GRANT = {"task_image_build": {"task": "quick", "attempt": 1, "record_id": "build-1"}}


def _request(service_attributes: dict | None) -> CreateHelixJobRequest:
    # Only service_attributes is read; the rest of the request is validated elsewhere.
    return CreateHelixJobRequest.model_construct(service_attributes=service_attributes)


def _auth_client(principal: Principal, *, auth_enabled: bool = True) -> AuthClient:
    return AuthClient(principal=principal, config=AuthConfig(enabled=auth_enabled))


def test_a_delegated_service_grant_is_stored_under_its_own_name() -> None:
    principal = Principal(id="service:evals", on_behalf_of="alice@example.com")

    context = creation_auth_context(_auth_client(principal), _request(GRANT))

    assert context.service_attributes == {"evals": GRANT}
    assert context.principal_id == "service:evals"
    assert context.principal_on_behalf_of == "alice@example.com"


@pytest.mark.parametrize(
    "principal",
    [
        pytest.param(Principal(id="alice@example.com"), id="user"),
        pytest.param(Principal(id="alice@example.com", on_behalf_of="bob@example.com"), id="user-delegating"),
        pytest.param(Principal(id="service-account:ci", on_behalf_of="alice@example.com"), id="service-account"),
        pytest.param(Principal(id="service:evals"), id="undelegated-service"),
        pytest.param(Principal(id="service:auth", on_behalf_of="alice@example.com"), id="auth-namespace"),
        # Every subprocess Job's own token acts as service:jobs for its submitter.
        pytest.param(Principal(id="service:jobs", on_behalf_of="alice@example.com"), id="subprocess-job-token"),
    ],
)
def test_only_a_delegated_service_other_than_auth_or_jobs_may_set_a_grant(principal: Principal) -> None:
    with pytest.raises(HTTPException) as exc_info:
        creation_auth_context(_auth_client(principal), _request(GRANT))

    assert exc_info.value.status_code == 403


def test_auth_off_ignores_a_grant() -> None:
    context = creation_auth_context(
        _auth_client(Principal(id="alice@example.com"), auth_enabled=False), _request(GRANT)
    )

    assert context.service_attributes == {}


def test_no_grant_keeps_the_callers_context() -> None:
    principal = Principal(id="service:evals", on_behalf_of="alice@example.com")

    context = creation_auth_context(_auth_client(principal), _request(None))

    assert context.service_attributes == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service_attributes", "status_code"),
    [pytest.param(GRANT, 201, id="valid-grant-ignored"), pytest.param({}, 422, id="empty-grant-rejected")],
)
async def test_auth_off_still_validates_a_grant(
    test_client: AsyncClient, service_attributes: dict, status_code: int
) -> None:
    request = CreateHelixJobRequest(
        name="test-job-grant-auth-off",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    payload = request.model_dump(mode="json") | {"service_attributes": service_attributes}

    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=payload)

    assert response.status_code == status_code
