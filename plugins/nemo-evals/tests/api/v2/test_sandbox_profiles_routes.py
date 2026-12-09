# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``GET …/agent-evaluate/sandbox-profiles``: the public view of the operator's sandbox profiles."""

from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from nemo_evals.api.sandbox_profile_schemas import SandboxProfile, list_public_profiles
from nemo_evals.api.v2.sandbox_profiles import router
from nemo_evals.config import EvaluatorConfig, HarborSandboxProfileConfig, HarborTaskJobsConfig, get_config
from nemo_evals.harbor.remote.profile import SandboxSelection
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/sandbox-profiles"
API_HOST = "api.nemo.svc.cluster.local"
PUBLIC_FIELDS = {
    "name",
    "is_default",
    "egress_allow",
    "agent_channel",
    "egress_verification",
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
                "egress_verification": "default_action",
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
            # No egress sidecar: nothing checks the policy. No storage ceiling and no disk cap either.
            "harbor-unverified": {
                "egress_allow": [API_HOST],
                "egress_verification": "off",
                "enforce_disk_limit": False,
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
                "egress_verification": "strict",
                "max_cpus": 8,
                "max_memory_mb": 32768,
                "max_storage_mb": 102400,
            },
            {
                "name": "harbor-unverified",
                "is_default": False,
                "egress_allow": [API_HOST],
                "agent_channel": [],
                "egress_verification": "off",
                "max_cpus": None,
                "max_memory_mb": None,
                "max_storage_mb": None,
            },
            {
                "name": "harbor-web",
                "is_default": False,
                "egress_allow": [API_HOST, "*.wikipedia.org"],
                "agent_channel": [API_HOST],
                "egress_verification": "default_action",
                "max_cpus": None,
                "max_memory_mb": None,
                # No max_storage_mb, so the enforced disk cap (max_disk_mb's default) is the ceiling.
                "max_storage_mb": 131072,
            },
        ]
    }


async def test_the_response_matches_the_published_schema():
    """A client validating against the spec accepts the body the route sends, null ceilings included."""
    spec = yaml.safe_load((Path(__file__).resolve().parents[3] / "openapi/openapi.yaml").read_text())
    registry = Registry().with_resource(
        "urn:evals-openapi", Resource.from_contents(spec, default_specification=DRAFT202012)
    )
    route = "/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles"
    pointer = f"/paths/{route.replace('/', '~1')}/get/responses/200/content/application~1json/schema"
    validator = Draft202012Validator({"$ref": f"urn:evals-openapi#{pointer}"}, registry=registry)

    body = (await get_profiles(harbor())).json()
    validator.validate(body)
    assert {profile["max_cpus"] for profile in body["data"]} == {8, None}
    validator.validate((await get_profiles(None)).json())


@pytest.mark.parametrize(
    "profile,ceiling",
    [
        ({}, 131072),  # the default enforced disk cap
        ({"max_storage_mb": 4096}, 4096),
        ({"max_storage_mb": 200000}, 131072),  # the disk cap is lower
        ({"max_storage_mb": 200000, "max_disk_mb": None}, 200000),
        ({"max_storage_mb": 200000, "enforce_disk_limit": False}, 200000),
        ({"max_disk_mb": 1024}, 1024),
        ({"enforce_disk_limit": False}, None),
        ({"max_disk_mb": None}, None),
    ],
)
def test_the_storage_ceiling_is_the_one_submit_enforces(profile, ceiling, sandbox_platform):
    """Submit accepts a ``storage_mb`` override at the listed ceiling and refuses one MB more."""
    config = harbor(sandbox_profiles={"harbor-standard": profile})
    (listed,) = list_public_profiles(config).data
    assert listed.max_storage_mb == ceiling

    at_ceiling = ceiling or 10**9
    resolve_sandbox_policy(config, sandbox_platform, SandboxSelection(storage_mb=at_ceiling))
    if ceiling is not None:
        with pytest.raises(SandboxPolicyError, match="exceeds sandbox profile"):
            resolve_sandbox_policy(config, sandbox_platform, SandboxSelection(storage_mb=ceiling + 1))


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
    internals = ("registry.npmjs.org", "pypi.org", "agent_setup_egress", "connection", "request_timeout_s", "A100")
    for internal in internals + ("max_disk_mb", "enforce_disk_limit"):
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
