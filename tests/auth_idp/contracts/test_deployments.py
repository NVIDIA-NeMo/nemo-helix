# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import time
import uuid
from pathlib import Path

import httpx
import pytest
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.testing import grant_workspace_role
from pydantic import SecretStr

from tests.auth_idp.common import (
    DeploymentDiagnosticsProvider,
    interactive_user_access_token,
    nhx_api_image,
    require_capability,
    runtime_tls_config,
)
from tests.auth_idp.runtime_contract import AuthIdpCase, AuthIdpRuntime, JsonObject

pytestmark = [
    pytest.mark.auth_idp,
    pytest.mark.auth_idp_runtime,
    pytest.mark.e2e,
]

DEPLOYMENTS_REQUEST_TIMEOUT_SECONDS = 10.0
DEPLOYMENTS_WAIT_TIMEOUT_SECONDS = 240.0
DEPLOYMENTS_DELETE_TIMEOUT_SECONDS = 30.0
DEPLOYMENTS_WAIT_SLEEP_SECONDS = 2.0
DEPLOYMENT_FAILURE_STATUSES = {"FAILED", "LOST"}


def _deployment_api_base(auth_idp_runtime: AuthIdpRuntime, workspace: str) -> str:
    return f"{auth_idp_runtime.gateway_base_url}/apis/deployments/v2/workspaces/{workspace}"


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _request_json(
    method: str,
    url: str,
    *,
    token: str,
    auth_idp_runtime: AuthIdpRuntime,
    json_body: JsonObject | None = None,
) -> httpx.Response:
    tls_config = runtime_tls_config(auth_idp_runtime)
    response = httpx.request(
        method,
        url,
        json=json_body,
        headers=_headers(token),
        timeout=DEPLOYMENTS_REQUEST_TIMEOUT_SECONDS,
        **tls_config,
    )
    if not 200 <= response.status_code < 300:
        raise AssertionError(f"{method} {url} returned {response.status_code}: {response.text}")
    return response


def _delete_best_effort(auth_idp_runtime: AuthIdpRuntime, url: str, *, token: str) -> None:
    tls_config = runtime_tls_config(auth_idp_runtime)
    with contextlib.suppress(Exception):
        httpx.delete(
            url,
            headers=_headers(token),
            timeout=DEPLOYMENTS_REQUEST_TIMEOUT_SECONDS,
            **tls_config,
        )


def _wait_for_deployment_status(
    auth_idp_runtime: AuthIdpRuntime,
    *,
    workspace: str,
    deployment_name: str,
    token: str,
    timeout: float = DEPLOYMENTS_WAIT_TIMEOUT_SECONDS,
) -> JsonObject:
    url = f"{_deployment_api_base(auth_idp_runtime, workspace)}/deployments/{deployment_name}"
    deadline = time.monotonic() + timeout
    tls_config = runtime_tls_config(auth_idp_runtime)
    last_payload: JsonObject | None = None
    last_text = ""

    while time.monotonic() < deadline:
        response = httpx.get(
            url,
            headers=_headers(token),
            timeout=DEPLOYMENTS_REQUEST_TIMEOUT_SECONDS,
            **tls_config,
        )
        if response.status_code == 404:
            last_text = response.text
            time.sleep(DEPLOYMENTS_WAIT_SLEEP_SECONDS)
            continue
        if not 200 <= response.status_code < 300:
            raise AssertionError(f"GET {url} returned {response.status_code}: {response.text}")

        payload = response.json()
        last_payload = payload
        status = payload.get("status")
        if status == "SUCCEEDED":
            return payload
        if status in DEPLOYMENT_FAILURE_STATUSES:
            raise AssertionError(
                "Deployment failed while verifying workload token exchange: "
                f"status={status!r} exit_code={payload.get('exit_code')!r} "
                f"message={payload.get('status_message')!r} details={payload.get('error_details')!r}"
            )
        time.sleep(DEPLOYMENTS_WAIT_SLEEP_SECONDS)

    raise AssertionError(
        "Timed out waiting for deployment workload token exchange verification to succeed: "
        f"last_payload={last_payload!r} last_text={last_text!r}"
    )


def _wait_for_deployment_deleted(
    auth_idp_runtime: AuthIdpRuntime, *, workspace: str, deployment_name: str, token: str
) -> None:
    url = f"{_deployment_api_base(auth_idp_runtime, workspace)}/deployments/{deployment_name}"
    _wait_for_resource_deleted(
        auth_idp_runtime,
        url,
        token=token,
        resource_description=f"Deployment {deployment_name}",
    )


def _wait_for_resource_deleted(
    auth_idp_runtime: AuthIdpRuntime,
    url: str,
    *,
    token: str,
    resource_description: str,
) -> None:
    deadline = time.monotonic() + DEPLOYMENTS_DELETE_TIMEOUT_SECONDS
    tls_config = runtime_tls_config(auth_idp_runtime)
    while time.monotonic() < deadline:
        response = httpx.get(
            url,
            headers=_headers(token),
            timeout=DEPLOYMENTS_REQUEST_TIMEOUT_SECONDS,
            **tls_config,
        )
        if response.status_code == 404:
            return
        time.sleep(DEPLOYMENTS_WAIT_SLEEP_SECONDS)

    raise AssertionError(
        f"{resource_description} was not deleted within {DEPLOYMENTS_DELETE_TIMEOUT_SECONDS} seconds: {url}"
    )


@pytest.mark.parametrize("provider_creator", [False, True], ids=["interactive-user", "provider-group"])
def test_provider_workload_deployment_runs_with_managed_obo(
    auth_idp_case: AuthIdpCase,
    auth_idp_runtime: AuthIdpRuntime,
    auth_idp_workspace: str,
    auth_idp_other_workspace: str,
    provider_creator: bool,
) -> None:
    require_capability(auth_idp_case, ["workspace_rbac", "workload_deployment", "managed_workload_deployment_obo"])

    suffix = uuid.uuid4().hex[:8]
    config_name = f"workload-dep-cfg-{suffix}"
    deployment_name = f"workload-dep-{suffix}"
    base = _deployment_api_base(auth_idp_runtime, auth_idp_workspace)
    if provider_creator:
        require_capability(auth_idp_case, "workload_provider_token")
        creator_token = auth_idp_runtime.workload_platform_token().access_token
    else:
        creator_token = interactive_user_access_token(auth_idp_case, auth_idp_runtime)
    setup_token = auth_idp_runtime.e2e_setup_token().access_token
    caller = _request_json(
        "GET",
        f"{auth_idp_runtime.gateway_base_url}/apis/auth/authenticate",
        token=creator_token,
        auth_idp_runtime=auth_idp_runtime,
    ).json()
    creator = caller.get("on_behalf_of") or caller["principal"]
    assert isinstance(creator, str)
    setup_client = auth_idp_runtime.e2e_setup_client()
    principals = auth_idp_runtime.workload_role_principals() if provider_creator else [creator]
    assert principals
    for principal in principals:
        grant_workspace_role(setup_client, workspace=auth_idp_workspace, principal=principal, roles=["Editor"])
    secret_name = "deployment-probe-secret"
    secret_value = uuid.uuid4().hex
    secrets = SecretsClient.from_client(setup_client)
    for workspace in (auth_idp_workspace, auth_idp_other_workspace):
        secrets.create_secret(
            workspace=workspace, body=HelixSecretCreateRequest(name=secret_name, value=SecretStr(secret_value))
        ).data()
    probe = (Path(__file__).resolve().parents[1] / "deployment_probe.py").read_text(encoding="utf-8")
    runtime_config = auth_idp_runtime.deployment_workload_runtime_config()
    deployment_config_body: JsonObject = {
        "name": config_name,
        "restartPolicy": "Never",
        "containers": [
            {
                "name": "workload-workspace-get",
                "image": nhx_api_image(),
                "command": ["python", "-c"],
                "args": [
                    probe,
                    "http://127.0.0.1:8090",
                    auth_idp_workspace,
                    auth_idp_other_workspace,
                    creator,
                    secret_name,
                ],
                "env": [dict(item) for item in runtime_config.env],
            }
        ],
        "workloadIdentity": {
            "enabled": True,
            "workloadKind": "auth_idp_deployment_e2e",
            "workloadId": deployment_name,
            "tokenExpirationSeconds": 900,
        },
    }
    if runtime_config.config_files:
        deployment_config_body["configFiles"] = [dict(item) for item in runtime_config.config_files]

    try:
        _request_json(
            "POST",
            f"{base}/deployment-configs",
            token=creator_token,
            auth_idp_runtime=auth_idp_runtime,
            json_body=deployment_config_body,
        )
        _request_json(
            "POST",
            f"{base}/deployments",
            token=creator_token,
            auth_idp_runtime=auth_idp_runtime,
            json_body={
                "name": deployment_name,
                "deployment_config": config_name,
                "desired_state": "READY",
            },
        )

        completed = _wait_for_deployment_status(
            auth_idp_runtime,
            workspace=auth_idp_workspace,
            deployment_name=deployment_name,
            token=setup_token,
        )

        assert completed["status"] == "SUCCEEDED"
        assert completed["exit_code"] == 0
    except Exception:
        if isinstance(auth_idp_runtime, DeploymentDiagnosticsProvider):
            with contextlib.suppress(Exception):
                auth_idp_runtime.collect_deployment_diagnostics(workspace=auth_idp_workspace, name=deployment_name)
        raise
    finally:
        _delete_best_effort(auth_idp_runtime, f"{base}/deployments/{deployment_name}", token=setup_token)
        _wait_for_deployment_deleted(
            auth_idp_runtime,
            workspace=auth_idp_workspace,
            deployment_name=deployment_name,
            token=setup_token,
        )
        config_url = f"{base}/deployment-configs/{config_name}"
        _delete_best_effort(auth_idp_runtime, config_url, token=setup_token)
        _wait_for_resource_deleted(
            auth_idp_runtime,
            config_url,
            token=setup_token,
            resource_description=f"DeploymentConfig {config_name}",
        )
