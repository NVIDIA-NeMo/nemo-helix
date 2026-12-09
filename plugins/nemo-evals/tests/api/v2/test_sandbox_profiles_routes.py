# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``GET …/agent-evaluate/sandbox-profiles``: the public view of the operator's sandbox profiles."""

import httpx
import pytest
from fastapi import FastAPI
from nemo_evals.api.sandbox_profile_schemas import SandboxProfile, list_public_profiles
from nemo_evals.api.v2.sandbox_profiles import router
from nemo_evals.config import EvaluatorConfig, HarborSandboxProfileConfig, HarborTaskJobsConfig, get_config

PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/sandbox-profiles"
API_HOST = "api.nemo.svc.cluster.local"
PUBLIC_FIELDS = {
    "name",
    "is_default",
    "egress_allow",
    "agent_channel",
    "max_cpus",
    "max_memory_mb",
    "max_storage_mb",
}


def harbor(**overrides: object) -> HarborTaskJobsConfig:
    """Two profiles: a default with every ceiling set, and one with none that opens Wikipedia."""
    data: dict[str, object] = {
        "sandbox_profiles": {
            # Out of name order, so the listing's order is the route's and not the config's.
            "harbor-web": {
                "egress_allow": [API_HOST, "*.wikipedia.org"],
                "agent_channel": [API_HOST],
                "agent_setup_egress": ["registry.npmjs.org"],
            },
            "harbor-standard": {
                "egress_allow": [API_HOST],
                "agent_channel": [API_HOST],
                "agent_setup_egress": ["pypi.org"],
                "connection": {"request_timeout_s": 30},
                "max_cpus": 8,
                "max_memory_mb": 32768,
                "max_storage_mb": 102400,
                "max_gpus": 2,
                "gpu_types": ["A100"],
            },
        },
    }
    data.update(overrides)
    return HarborTaskJobsConfig.model_validate(data)


def evals_config(harbor_config: HarborTaskJobsConfig | None) -> EvaluatorConfig:
    config = EvaluatorConfig()
    return config.model_copy(update={"runs": config.runs.model_copy(update={"harbor": harbor_config})})


async def get_profiles(harbor_config: HarborTaskJobsConfig | None, path: str = PATH) -> httpx.Response:
    app = FastAPI()
    app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_config] = lambda: evals_config(harbor_config)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


async def test_lists_every_profile_in_name_order_with_unset_ceilings_null():
    response = await get_profiles(harbor())
    assert response.status_code == 200
    assert response.json() == {
        "data": [
            {
                "name": "harbor-standard",
                "is_default": True,
                "egress_allow": [API_HOST],
                "agent_channel": [API_HOST],
                "max_cpus": 8,
                "max_memory_mb": 32768,
                "max_storage_mb": 102400,
            },
            {
                "name": "harbor-web",
                "is_default": False,
                "egress_allow": [API_HOST, "*.wikipedia.org"],
                "agent_channel": [API_HOST],
                "max_cpus": None,
                "max_memory_mb": None,
                "max_storage_mb": None,
            },
        ]
    }


@pytest.mark.parametrize("default", ["harbor-standard", "harbor-web"])
async def test_marks_exactly_the_configured_default(default):
    response = await get_profiles(harbor(default_sandbox_profile=default))
    assert [p["name"] for p in response.json()["data"] if p["is_default"]] == [default]


async def test_the_profiles_are_the_same_in_every_workspace():
    """Profiles belong to the deployment: the workspace segment only scopes authorization."""
    other = await get_profiles(harbor(), PATH.replace("/default/", "/team-a/"))
    assert other.status_code == 200
    assert other.json() == (await get_profiles(harbor())).json()


async def test_operator_internals_never_reach_the_response():
    """Only the public fields are returned, whatever else a profile configures."""
    response = await get_profiles(harbor())
    for profile in response.json()["data"]:
        assert profile.keys() == PUBLIC_FIELDS
    for internal in ("registry.npmjs.org", "pypi.org", "agent_setup_egress", "connection", "request_timeout_s", "A100"):
        assert internal not in response.text


def test_the_public_view_names_its_fields():
    """A key added to the operator's profile config doesn't become public by being added there."""
    assert set(SandboxProfile.model_fields) == PUBLIC_FIELDS
    assert PUBLIC_FIELDS - {"name", "is_default"} < set(HarborSandboxProfileConfig.model_fields)


async def test_taskset_runs_off_returns_an_empty_list():
    """``runs.harbor`` unset: 200 with no profiles, never an error."""
    response = await get_profiles(None)
    assert response.status_code == 200
    assert response.json() == {"data": []}
    assert list_public_profiles(None).data == []
