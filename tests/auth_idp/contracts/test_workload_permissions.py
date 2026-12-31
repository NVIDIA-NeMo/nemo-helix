# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
import uuid
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from nemo_helix_plugin.auth.client import AuthenticationClient
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.testing import grant_workspace_role
from nhx.testing.e2e import wait_for_platform_job
from pydantic import SecretStr

from tests.auth_idp.common import interactive_user_access_token, nhx_api_image, require_capability, runtime_tls_config
from tests.auth_idp.job_permissions_probe import SUCCESS_MESSAGE
from tests.auth_idp.runtime_contract import AuthIdpCase, AuthIdpRuntime

pytestmark = [pytest.mark.auth_idp, pytest.mark.auth_idp_runtime, pytest.mark.e2e]


def test_managed_job_workload_permissions(
    auth_idp_case: AuthIdpCase,
    auth_idp_runtime: AuthIdpRuntime,
    auth_idp_workspace: str,
    auth_idp_other_workspace: str,
    request: pytest.FixtureRequest,
) -> None:
    require_capability(auth_idp_case, ["workspace_rbac", "workload_job", "managed_workload_job_obo"])
    setup_client = auth_idp_runtime.e2e_setup_client()
    creator_token = interactive_user_access_token(auth_idp_case, auth_idp_runtime)
    creator_client = NemoClient(
        base_url=auth_idp_runtime.gateway_base_url,
        auth=creator_token,
        http_client=httpx.Client(**runtime_tls_config(auth_idp_runtime)),
        owns_http_client=True,
    )
    request.addfinalizer(creator_client.close)
    creator = AuthenticationClient.from_client(creator_client).authenticate_bearer_token_get().data().principal
    assert creator

    grant_workspace_role(setup_client, workspace=auth_idp_workspace, principal=creator, roles=["Editor"])
    grant_workspace_role(setup_client, workspace=auth_idp_other_workspace, principal=creator, roles=["Viewer"])

    secret_name = "job-probe-secret"
    secret_value = uuid.uuid4().hex
    SecretsClient.from_client(setup_client).create_secret(
        workspace=auth_idp_other_workspace,
        body=HelixSecretCreateRequest(name=secret_name, value=SecretStr(secret_value)),
    ).data()

    step_name = "check-workload-permissions"
    probe = Path(__file__).resolve().parents[1].joinpath("job_permissions_probe.py").read_text(encoding="utf-8")
    job = (
        JobsClient.from_client(creator_client)
        .create_job(
            workspace=auth_idp_workspace,
            body=CreateHelixJobRequest(
                source="auth-idp-workload-permissions",
                spec={},
                platform_spec={
                    "steps": [
                        {
                            "name": step_name,
                            "executor": {
                                "provider": "cpu",
                                "profile": "workload",
                                "container": {
                                    "image": nhx_api_image(),
                                    "entrypoint": ["python", "-c"],
                                    "command": [
                                        probe,
                                        auth_idp_workspace,
                                        creator,
                                        sha256(secret_value.encode()).hexdigest(),
                                    ],
                                },
                            },
                            "environment": [
                                {
                                    "name": "NHX_E2E_PROBE_SECRET",
                                    "from_secret": {"name": f"{auth_idp_other_workspace}/{secret_name}"},
                                }
                            ],
                        }
                    ]
                },
            ),
        )
        .data()
    )
    completed = wait_for_platform_job(setup_client, job.name, auth_idp_workspace, timeout=240)
    assert completed.status == "completed", completed.error_details
    logs_client = JobsClient.from_client(setup_client)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        logs = logs_client.list_job_logs(
            workspace=auth_idp_workspace, name=job.name, query_params={"step_id": step_name}
        )
        if any(log.job_step == step_name and log.message.strip() == SUCCESS_MESSAGE for log in logs.items()):
            break
        time.sleep(0.5)
    else:
        pytest.fail(f"Job {job.name} did not emit {SUCCESS_MESSAGE!r} in step {step_name}")
