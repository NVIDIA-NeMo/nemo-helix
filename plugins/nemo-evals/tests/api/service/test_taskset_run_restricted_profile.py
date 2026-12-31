# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit refuses a restricted sandbox profile unless the caller holds the restricted-profile permission.

The platform's policy decision point is replaced by ``FakeAuthClient``, which resolves workspace role
bindings against the roles the evals plugin really contributes, so a grant here is a grant the merged
authorization bundle gives.
"""

from dataclasses import dataclass, field
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from nemo_evals.api.dependencies import get_taskset_run_service
from nemo_evals.api.sandbox_profile_access import (
    RESTRICTED_SANDBOX_ROLE,
    RestrictedProfileAccess,
    RestrictedSandboxPerms,
    RestrictedSandboxProfileError,
)
from nemo_evals.api.taskset_run_schemas import TasksetRunInput
from nemo_evals.api.v2.taskset_runs import router
from nemo_evals.service import EvaluatorPluginService
from nemo_evals.taskset_runs.entities import TasksetRunEntity
from nemo_helix_plugin.auth import RuntimeAuthClient
from nemo_helix_plugin.authz_discovery import _derive_service_contribution
from nemo_helix_plugin.authz_merge import merge_authz_contributions
from nemo_helix_plugin.dependencies import get_effective_principal_id

pytestmark = pytest.mark.usefixtures("published")

PERMISSION = "evaluator.sandbox-profiles.restricted.admin"
GROUP = "evals-open-network"
# The bundled workspace roles' inheritance, without their own permissions.
BUNDLED_ROLES = {
    "Viewer": {"permissions": []},
    "Editor": {"includes": ["Viewer"], "permissions": []},
    "Admin": {"includes": ["Editor"], "permissions": []},
}


def merged_roles() -> dict[str, dict[str, list[str]]]:
    """The workspace roles after the evals plugin's contribution is merged into the bundled ones."""
    contribution, problems, _ = _derive_service_contribution(EvaluatorPluginService())
    assert problems == []
    return merge_authz_contributions({"authz": {"roles": BUNDLED_ROLES}}, [contribution.to_dict()])["authz"]["roles"]


def role_permissions(roles: dict[str, dict[str, list[str]]], name: str) -> set[str]:
    """A role's permissions with the roles it includes."""
    role = roles[name]
    inherited = [role_permissions(roles, included) for included in role.get("includes", [])]
    return set(role["permissions"]).union(*inherited)


@dataclass
class FakeAuthClient:
    """Answer ``has_permissions`` from workspace role bindings, as the policy decision point would.

    Attributes:
        bindings: Workspace to principal (a user ID or a group name) to the roles bound to it there.
        groups: The caller's identity-provider groups.
        auth_enabled: With False, ``has_permissions`` allows everything, as the platform's does.
        asked: Every permission check made.
    """

    bindings: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    groups: tuple[str, ...] = ()
    auth_enabled: bool = True
    asked: list[tuple[str, list[str]]] = field(default_factory=list)

    async def has_permissions(self, workspace_id: str, permissions: list[str]) -> bool:
        self.asked.append((workspace_id, permissions))
        if not self.auth_enabled:
            return True
        roles = merged_roles()
        members = self.bindings.get(workspace_id, {})
        held: set[str] = set()
        for principal in ("user:alice", *self.groups):
            for role in members.get(principal, []):
                held |= role_permissions(roles, role)
        return set(permissions) <= held


def restrict(service, profile: str = "harbor-open") -> None:
    service._config.runs.harbor.sandbox_profiles[profile].restricted = True


def use(service, auth: FakeAuthClient) -> FakeAuthClient:
    service._restricted_profiles = RestrictedProfileAccess(cast(RuntimeAuthClient, auth))
    return auth


async def submit(service, request_body, workspace: str = "default"):
    return await service.submit(TasksetRunInput.model_validate(request_body), workspace=workspace, caller="user:alice")


async def runs(entity_store):
    return (await entity_store.list(TasksetRunEntity, workspace="default")).data


@pytest.fixture
def open_request(request_body):
    request_body["execution"]["sandbox"] = {"profile": "harbor-open"}
    return request_body


def test_the_permission_goes_to_admin_and_the_plugin_role_only():
    """The ``.admin`` suffix keeps the permission from Editor and Viewer; the service grants it explicitly."""
    assert RestrictedSandboxPerms.RESTRICTED.id == PERMISSION
    roles = merged_roles()
    assert roles[RESTRICTED_SANDBOX_ROLE]["permissions"] == [PERMISSION]
    assert PERMISSION in role_permissions(roles, "Admin")
    assert PERMISSION not in role_permissions(roles, "Editor")
    assert PERMISSION not in role_permissions(roles, "Viewer")
    # The role grants nothing else, so it adds to a member's Viewer or Editor role instead of replacing it.
    assert role_permissions(roles, RESTRICTED_SANDBOX_ROLE) == {PERMISSION}


@pytest.mark.parametrize(
    "bindings,groups",
    [
        pytest.param({"user:alice": ["Editor", RESTRICTED_SANDBOX_ROLE]}, (), id="role granted to the user"),
        pytest.param({"user:alice": ["Editor"], GROUP: [RESTRICTED_SANDBOX_ROLE]}, (GROUP,), id="through a group"),
        pytest.param({"user:alice": ["Admin"]}, (), id="workspace Admin"),
    ],
)
async def test_a_granted_caller_submits_and_the_plan_records_it(service, open_request, run_store, bindings, groups):
    restrict(service)
    auth = use(service, FakeAuthClient(bindings={"default": bindings}, groups=groups))

    outcome = await submit(service, open_request)

    assert outcome.created
    assert auth.asked == [("default", [PERMISSION])]
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.profile == "harbor-open"
    assert plan.sandbox_policy.restricted is True
    assert plan.submitted_by == "user:alice"


@pytest.mark.parametrize(
    "bindings,groups",
    [
        pytest.param({"user:alice": ["Editor"]}, (), id="Editor without the role"),
        pytest.param({"user:alice": ["Editor"], GROUP: [RESTRICTED_SANDBOX_ROLE]}, (), id="not in the group"),
        pytest.param({}, (), id="no role"),
    ],
)
async def test_a_caller_without_the_permission_is_refused(service, open_request, entity_store, bindings, groups):
    restrict(service)
    use(service, FakeAuthClient(bindings={"default": bindings}, groups=groups))

    with pytest.raises(RestrictedSandboxProfileError) as refused:
        await submit(service, open_request)

    detail = str(refused.value)
    assert detail.startswith("restricted_sandbox_profile: 'harbor-open' needs ")
    assert PERMISSION in detail and "workspace 'default'" in detail
    assert f"grant role {RESTRICTED_SANDBOX_ROLE}" in detail and '"Restricted sandbox profiles"' in detail
    assert not await runs(entity_store)


async def test_a_grant_in_another_workspace_does_not_count(service, open_request, entity_store):
    restrict(service)
    use(service, FakeAuthClient(bindings={"other": {"user:alice": ["Admin"]}, "default": {"user:alice": ["Editor"]}}))
    with pytest.raises(RestrictedSandboxProfileError, match="workspace 'default'"):
        await submit(service, open_request)
    assert not await runs(entity_store)


async def test_auth_off_refuses_a_restricted_profile_without_asking(service, open_request, entity_store):
    """With auth off the platform's check allows everything, so it is never asked: the profile fails closed."""
    restrict(service)
    auth = use(service, FakeAuthClient(auth_enabled=False))

    with pytest.raises(RestrictedSandboxProfileError, match="authentication is off") as refused:
        await submit(service, open_request)

    assert str(refused.value).startswith("restricted_sandbox_profile: 'harbor-open' ")
    assert auth.asked == []
    assert not await runs(entity_store)


async def test_a_service_given_no_access_check_refuses_a_restricted_profile(service, open_request):
    restrict(service)
    with pytest.raises(RestrictedSandboxProfileError):
        await submit(service, open_request)


async def test_a_restricted_default_profile_is_checked_when_the_request_names_none(service, request_body):
    restrict(service, "harbor-standard")
    use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}))
    assert "sandbox" not in request_body["execution"]
    with pytest.raises(RestrictedSandboxProfileError, match="'harbor-standard'"):
        await submit(service, request_body)


async def test_a_dry_run_is_refused_as_submit_is(service, open_request):
    restrict(service)
    use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}))
    with pytest.raises(RestrictedSandboxProfileError):
        await service.check(TasksetRunInput.model_validate(open_request), workspace="default", caller="user:alice")


@pytest.mark.parametrize(
    "auth",
    [
        pytest.param(FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}), id="Editor"),
        pytest.param(FakeAuthClient(auth_enabled=False), id="auth off"),
        pytest.param(None, id="no access check"),
    ],
)
async def test_a_profile_that_is_not_restricted_needs_no_permission(service, open_request, run_store, auth):
    """Only ``harbor-standard`` is restricted here; ``harbor-open`` behaves as it did before the flag."""
    restrict(service, "harbor-standard")
    if auth is not None:
        use(service, auth)

    outcome = await submit(service, open_request)

    assert outcome.created
    assert auth is None or auth.asked == []
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.restricted is False
    assert plan.submitted_by == "user:alice"


async def test_revoking_the_role_stops_new_submits_and_keeps_the_accepted_run(service, open_request, run_store):
    restrict(service)
    auth = use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor", RESTRICTED_SANDBOX_ROLE]}}))
    accepted = await submit(service, open_request)

    auth.bindings["default"]["user:alice"] = ["Editor"]

    # The same request again, and a new one: both are refused, since the check runs before the replay lookup.
    with pytest.raises(RestrictedSandboxProfileError):
        await submit(service, open_request)
    with pytest.raises(RestrictedSandboxProfileError):
        await submit(service, open_request | {"idempotency_key": "after-revoke"})

    # The accepted run is still readable, and its plan keeps the profile it was frozen with.
    assert await service.get("default", accepted.status.run_id) is not None
    plan = await run_store.load_plan(await run_store.find("default", accepted.status.run_id))
    assert plan.sandbox_policy.profile == "harbor-open" and plan.sandbox_policy.restricted is True


async def test_leaving_the_group_stops_new_submits(service, open_request):
    restrict(service)
    auth = use(service, FakeAuthClient(bindings={"default": {GROUP: [RESTRICTED_SANDBOX_ROLE]}}, groups=(GROUP,)))
    assert (await submit(service, open_request)).created

    auth.groups = ()

    with pytest.raises(RestrictedSandboxProfileError):
        await submit(service, open_request | {"idempotency_key": "after-leaving"})


async def test_the_route_answers_403_with_the_code_and_tells_the_sdk_not_to_retry(service, open_request, entity_store):
    restrict(service)
    use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}))
    app = FastAPI()
    app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_taskset_run_service] = lambda: service
    app.dependency_overrides[get_effective_principal_id] = lambda: "user:alice"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/apis/evals/v2/workspaces/default/agent-evaluate/runs", json=open_request)

    assert response.status_code == 403
    assert response.json()["detail"].startswith("restricted_sandbox_profile: 'harbor-open' needs ")
    assert response.headers["x-should-retry"] == "false"
    assert not await runs(entity_store)


@pytest.fixture
def egress_request(request_body):
    request_body["execution"]["sandbox"] = {"egress_allow": ["api.openai.com"]}
    return request_body


async def test_request_egress_needs_the_permission_even_on_an_unrestricted_profile(
    service, egress_request, entity_store
):
    use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}))

    with pytest.raises(RestrictedSandboxProfileError, match="execution.sandbox.egress_allow needs"):
        await submit(service, egress_request)

    assert await runs(entity_store) == []


async def test_request_egress_is_refused_for_every_caller_with_authentication_off(service, egress_request):
    use(service, FakeAuthClient(auth_enabled=False))

    with pytest.raises(RestrictedSandboxProfileError, match="authentication is off"):
        await submit(service, egress_request)


async def test_a_granted_caller_adds_egress_and_the_plan_keeps_it_apart(service, egress_request, run_store):
    use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Admin"]}}))

    outcome = await submit(service, egress_request)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.request_egress_allow == ("api.openai.com",)
    assert "api.openai.com" not in plan.sandbox_policy.egress_allow


async def test_a_request_without_egress_asks_for_no_permission(service, request_body):
    auth = use(service, FakeAuthClient(bindings={"default": {"user:alice": ["Editor"]}}))

    outcome = await submit(service, request_body)

    assert outcome.created and auth.asked == []
