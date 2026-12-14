# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``GET …/agent-evaluate/sandbox-profiles``: the public view of the operator's sandbox profiles."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import httpx
import pytest
import yaml
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from nemo_evals.api.sandbox_profile_access import RestrictedProfileAccess, get_restricted_profile_access
from nemo_evals.api.sandbox_profile_schemas import HarborSandboxProfile, list_public_profiles
from nemo_evals.api.v2.sandbox_profiles import router
from nemo_evals.config import EvaluatorConfig, HarborSandboxProfileConfig, HarborTaskJobsConfig, get_config
from nemo_evals.harbor.remote.profile import SandboxSelection
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy
from nemo_helix_plugin.auth import RuntimeAuthClient
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/sandbox-profiles"
API_HOST = "api.nemo.svc.cluster.local"
PUBLIC_FIELDS = {
    "name",
    "is_default",
    "restricted",
    "can_use",
    "backend",
    "platform_egress",
    "egress_allow",
    "agent_channel",
    "agent_setup_egress",
    "egress_verification",
    "max_cpus",
    "max_memory_mb",
    "max_storage_mb",
    "max_gpus",
    "gpu_types",
    "max_sandbox_lifetime_s",
}
LIFETIME_S = HarborSandboxProfileConfig.model_fields["max_sandbox_lifetime_s"].default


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
                "max_sandbox_lifetime_s": 3600,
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


@dataclass
class GrantedIn:
    """An auth client whose caller holds the restricted-profile permission in ``workspaces``.

    Attributes:
        workspaces: Where the permission is held.
        auth_enabled: Whether authentication is on.
        asked: Each workspace a permission check named.
    """

    workspaces: tuple[str, ...] = ()
    auth_enabled: bool = True
    asked: list[str] = field(default_factory=list)

    async def has_permissions(self, workspace_id: str, permissions: list[str]) -> bool:
        assert permissions == ["evaluator.sandbox-profiles.restricted.admin"]
        self.asked.append(workspace_id)
        return workspace_id in self.workspaces

    @property
    def access(self) -> RestrictedProfileAccess:
        return RestrictedProfileAccess(cast(RuntimeAuthClient, self))


async def get_profiles(
    harbor_config: HarborTaskJobsConfig | None, path: str = PATH, access: RestrictedProfileAccess | None = None
) -> httpx.Response:
    """GET the listing; without ``access`` the caller holds no restricted-profile permission."""
    app = FastAPI()
    app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_config] = lambda: evals_config(harbor_config)
    app.dependency_overrides[get_restricted_profile_access] = lambda: access or RestrictedProfileAccess()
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
                "restricted": False,
                "can_use": True,
                "backend": None,
                "platform_egress": False,
                "egress_allow": [API_HOST],
                "agent_channel": [API_HOST],
                "agent_setup_egress": ["pypi.org"],
                "egress_verification": "strict",
                "max_cpus": 8,
                "max_memory_mb": 32768,
                "max_storage_mb": 102400,
                "max_gpus": 2,
                "gpu_types": ["A100"],
                "max_sandbox_lifetime_s": 3600,
            },
            {
                "name": "harbor-unverified",
                "is_default": False,
                "restricted": False,
                "can_use": True,
                "backend": None,
                "platform_egress": False,
                "egress_allow": [API_HOST],
                "agent_channel": [],
                "agent_setup_egress": [],
                "egress_verification": "off",
                "max_cpus": None,
                "max_memory_mb": None,
                "max_storage_mb": None,
                "max_gpus": 0,
                "gpu_types": [],
                "max_sandbox_lifetime_s": LIFETIME_S,
            },
            {
                "name": "harbor-web",
                "is_default": False,
                "restricted": False,
                "can_use": True,
                "backend": None,
                "platform_egress": False,
                "egress_allow": [API_HOST, "*.wikipedia.org"],
                "agent_channel": [API_HOST],
                "agent_setup_egress": ["registry.npmjs.org"],
                "egress_verification": "default_action",
                "max_cpus": None,
                "max_memory_mb": None,
                # No max_storage_mb, so the enforced disk cap (max_disk_mb's default) is the ceiling.
                "max_storage_mb": 131072,
                "max_gpus": 0,
                "gpu_types": [],
                "max_sandbox_lifetime_s": LIFETIME_S,
            },
        ]
    }


async def test_a_backend_profile_names_its_backend_and_has_no_egress_check():
    """The listing names a backend profile's backend, shows no egress check, and hides its options."""
    config = harbor(
        sandbox_profiles={
            "harbor-standard": {"egress_allow": [API_HOST]},
            "on-backend": {
                "backend": "test-backend",
                "backend_options": {"token_file": "/etc/sandbox/token"},
                "platform_egress": True,
            },
        }
    )
    response = await get_profiles(config)
    assert response.status_code == 200
    standard, on_backend = response.json()["data"]
    assert (standard["backend"], standard["egress_verification"]) == (None, "strict")
    assert (on_backend["backend"], on_backend["egress_verification"]) == ("test-backend", None)
    assert (standard["platform_egress"], on_backend["platform_egress"]) == (False, True)
    # The backend's own options are operator internals: where its credential lives stays off the listing.
    assert "token_file" not in response.text and "backend_options" not in response.text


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


async def test_the_cross_workspace_path_is_refused():
    """Core Auth admits a GET on ``-`` without a workspace permission, so the handler doesn't serve it."""
    response = await get_profiles(harbor(), PATH.replace("/default/", "/-/"))
    assert response.status_code == 400
    assert "data" not in response.json()
    assert API_HOST not in response.text


async def test_operator_internals_never_reach_the_response():
    """Only the public fields are returned, whatever else a profile configures."""
    response = await get_profiles(harbor())
    for profile in response.json()["data"]:
        assert profile.keys() == PUBLIC_FIELDS
    internals = ("connection", "request_timeout_s", "max_disk_mb", "enforce_disk_limit", "scoring_reserve_s")
    for internal in internals:
        assert internal not in response.text


def test_the_public_view_names_its_fields():
    """A key added to the operator's profile config doesn't become public by being added there."""
    assert set(HarborSandboxProfile.model_fields) == PUBLIC_FIELDS
    assert PUBLIC_FIELDS - {"name", "is_default", "can_use"} < set(HarborSandboxProfileConfig.model_fields)


def restricted_harbor() -> HarborTaskJobsConfig:
    """The three profiles, with ``harbor-web`` marked restricted."""
    config = harbor()
    config.sandbox_profiles["harbor-web"].restricted = True
    return config


def access_by_name(response: httpx.Response) -> dict[str, tuple[bool, bool]]:
    return {p["name"]: (p["restricted"], p["can_use"]) for p in response.json()["data"]}


async def test_a_restricted_profile_is_listed_with_can_use_false_for_a_caller_without_the_permission():
    auth = GrantedIn()
    response = await get_profiles(restricted_harbor(), access=auth.access)
    assert response.status_code == 200
    assert access_by_name(response) == {
        "harbor-standard": (False, True),
        "harbor-unverified": (False, True),
        "harbor-web": (True, False),
    }
    assert auth.asked == ["default"]


async def test_a_granted_caller_can_use_the_restricted_profile_in_that_workspace_only():
    auth = GrantedIn(("team-a",))
    granted = await get_profiles(restricted_harbor(), PATH.replace("/default/", "/team-a/"), access=auth.access)
    elsewhere = await get_profiles(restricted_harbor(), access=auth.access)
    assert access_by_name(granted)["harbor-web"] == (True, True)
    assert access_by_name(elsewhere)["harbor-web"] == (True, False)
    assert auth.asked == ["team-a", "default"]


async def test_no_permission_is_checked_when_no_profile_is_restricted():
    auth = GrantedIn(("default",))
    response = await get_profiles(harbor(), access=auth.access)
    assert all(p["can_use"] and not p["restricted"] for p in response.json()["data"])
    assert auth.asked == []


async def test_auth_off_lists_a_restricted_profile_as_unusable():
    """With auth off the platform's check would allow everything, so it isn't asked: the profile fails closed."""
    auth = GrantedIn(("default",), auth_enabled=False)
    response = await get_profiles(restricted_harbor(), access=auth.access)
    assert access_by_name(response)["harbor-web"] == (True, False)
    assert auth.asked == []


@pytest.mark.parametrize("granted", [True, False])
async def test_can_use_agrees_with_what_submit_decides(granted, sandbox_platform):
    """The listing and submit ask the same access object, and read the same ``restricted`` flag."""
    config = restricted_harbor()
    access = GrantedIn(("default",) if granted else ()).access
    listed = access_by_name(await get_profiles(config, access=access))
    for name in config.sandbox_profiles:
        policy = resolve_sandbox_policy(config, sandbox_platform, SandboxSelection(profile=name))
        submit_allows = not policy.restricted or await access.granted("default")
        assert listed[name] == (policy.restricted, submit_allows)


async def test_taskset_runs_off_returns_an_empty_list():
    """``runs.harbor`` unset: 200 with no profiles, never an error."""
    response = await get_profiles(None)
    assert response.status_code == 200
    assert response.json() == {"data": []}
    assert list_public_profiles(None).data == []
