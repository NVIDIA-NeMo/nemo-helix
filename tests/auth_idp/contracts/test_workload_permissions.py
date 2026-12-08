# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import uuid
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from nemo_helix_plugin.auth.client import AuthenticationClient
from nemo_helix_plugin.auth.workload_identity import docker_job_workload_group
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.testing import grant_workspace_role
from nhx.testing.e2e import wait_for_job_logs, wait_for_platform_job
from pydantic import SecretStr

from tests.auth_idp.common import interactive_user_access_token, nhx_api_image, require_capability, runtime_tls_config
from tests.auth_idp.runtime_contract import AuthIdpCase, AuthIdpRuntime

pytestmark = [pytest.mark.auth_idp, pytest.mark.auth_idp_runtime, pytest.mark.e2e]


@pytest.mark.parametrize("can_upload_logs", [False, True], ids=["without-job-runner", "with-job-runner"])
def test_managed_job_workload_permissions(
    auth_idp_case: AuthIdpCase,
    auth_idp_runtime: AuthIdpRuntime,
    auth_idp_workspace: str,
    auth_idp_other_workspace: str,
    can_upload_logs: bool,
    request: pytest.FixtureRequest,
) -> None:
    require_capability(auth_idp_case, "workspace_rbac")
    require_capability(auth_idp_case, "workload_token_exchange")
    require_capability(auth_idp_case, "workload_job")
    require_capability(auth_idp_case, "managed_workload_job_obo")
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
    if can_upload_logs:
        actor_principals = (
            [docker_job_workload_group(auth_idp_workspace)]
            if auth_idp_case.backend == "compose"
            else auth_idp_runtime.workload_role_principals()
        )
        for principal in actor_principals:
            grant_workspace_role(setup_client, workspace=auth_idp_workspace, principal=principal, roles=["JobRunner"])

    secret_name = "job-probe-secret"
    secret_value = uuid.uuid4().hex
    SecretsClient.from_client(setup_client).create_secret(
        workspace=auth_idp_other_workspace,
        body=HelixSecretCreateRequest(name=secret_name, value=SecretStr(secret_value)),
    ).data()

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
                            "name": "check-workload-permissions",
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
                                        str(can_upload_logs).lower(),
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
    if can_upload_logs:
        logs = wait_for_job_logs(setup_client, job.name, auth_idp_workspace, min_log_count=1, timeout=90)
        assert any(log.job_step == "check-workload-permissions" for log in logs.data)
