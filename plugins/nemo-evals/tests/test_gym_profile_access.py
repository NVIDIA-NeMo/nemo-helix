# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Restricted execution profiles on the public agent-evaluation route."""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_evals.api import sandbox_profile_access as access
from nemo_evals.config import EvaluatorConfig
from nemo_evals.service import EvaluatorPluginService
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client


@pytest.mark.parametrize("dry_run", ["", "?dry_run=true"])
@pytest.mark.parametrize("profile", ["long", None])
def test_profile_admission_precedes_resolution(monkeypatch, dry_run, profile):
    limits = dict(
        host_ttl_s=10440, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000, restricted=True
    )
    config = EvaluatorConfig(sandboxed_gym_limits={profile or "default": limits})
    monkeypatch.setattr(access, "get_config", lambda: config)
    monkeypatch.setattr(access, "get_restricted_profile_access", lambda req: access.RestrictedProfileAccess())
    app = FastAPI()
    route = next(r for r in EvaluatorPluginService().get_routers() if r.tag == "Evals Plugin Agent Eval Jobs Routes")
    app.include_router(route.router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_nemo_client] = lambda: MagicMock()
    app.dependency_overrides[get_entity_client] = lambda: MagicMock()
    body = {
        "profile": profile,
        "spec": {
            "tasks": ["default/checkout"],
            "target": {"kind": "gym", "source": {"component": "simple_agent", "config": "agent.yaml"}},
        },
    }
    response = TestClient(app).post(f"/apis/evals/v2/workspaces/deepswe-e2e/agent-evaluate/jobs{dry_run}", json=body)
    assert response.status_code == 403, response.text
    assert access.RESTRICTED_SANDBOX_ERROR_CODE in response.text
    assert "deepswe-e2e" in response.text or "authentication is off" in response.text


@pytest.mark.parametrize("granted", [True, False])
async def test_profile_admission_uses_workspace_grant(monkeypatch, granted):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException, Request

    limits = dict(
        host_ttl_s=10440, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000, restricted=True
    )
    config = EvaluatorConfig(sandboxed_gym_limits={"long": limits})
    monkeypatch.setattr(access, "get_config", lambda: config)
    auth = MagicMock(auth_enabled=True, has_permissions=AsyncMock(return_value=granted))
    monkeypatch.setattr(access, "get_restricted_profile_access", lambda req: access.RestrictedProfileAccess(auth))
    request = Request({"type": "http"})
    await access.authorize_agent_job_profile(request, "ws", "ordinary")
    auth.has_permissions.assert_not_called()
    if granted:
        await access.authorize_agent_job_profile(request, "ws", "long")
    else:
        with pytest.raises(HTTPException) as error:
            await access.authorize_agent_job_profile(request, "ws", "long")
        assert error.value.status_code == 403
    auth.has_permissions.assert_awaited_once_with("ws", [access.RestrictedSandboxPerms.RESTRICTED.id])
