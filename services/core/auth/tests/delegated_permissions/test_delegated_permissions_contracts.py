# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Endpoint contracts select the direct or delegated branch, and malformed contracts are rejected."""

from typing import Any

import pytest
from nemo_helix_plugin.authz import AuthzContribution, AuthzEndpointMethod
from nemo_helix_plugin.authz_merge import merge_authz_contributions
from nhx.core.auth.app.embedded_pdp import OPAPolicy


def test_runtime_log_upload_uses_actor_grant_without_user_log_permission(
    policy: OPAPolicy, policy_data: dict[str, Any]
) -> None:
    policy_data["authz"]["principals"]["runner"] = {"workspaces": {"private": ["JobRunner"]}}
    policy.set_data(policy_data)
    for path, methods in policy_data["authz"]["endpoints"].items():
        for method, declaration in methods.items():
            if declaration.get("direct", {}).get("actor_perms") == ["jobs.logs.create"]:
                request_path = path.replace("{workspace}", "private").replace("{name}", "logs")
                result = policy.evaluate(
                    {
                        "principal_id": "runner",
                        "on_behalf_of_principal_id": "viewer",
                        "method": method.upper(),
                        "path": request_path,
                    },
                    entrypoint=0,
                )
                assert result[0]["result"]["allowed"] is True
                return
    pytest.fail("The shipped policy must declare the runtime log-upload operation")


@pytest.mark.parametrize("grant", ["actor", "subject", "other-workspace", "none"])
def test_docker_job_logs_require_explicit_actor_workspace_grant(
    policy: OPAPolicy, policy_data: dict[str, Any], grant: str
) -> None:
    group = "nhx:docker:jobs:private"
    if grant == "actor":
        policy_data["authz"]["principals"][group] = {"workspaces": {"private": ["JobRunner"]}}
    elif grant == "subject":
        policy_data["authz"]["principals"]["submitter"] = {"workspaces": {"private": ["JobRunner"]}}
    elif grant == "other-workspace":
        policy_data["authz"]["principals"][group] = {"workspaces": {"elsewhere": ["JobRunner"]}}
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "principal_id": "job-unique-delegation",
            "actor_groups": [group],
            "on_behalf_of_principal_id": "submitter",
            "method": "POST",
            "path": "/apis/files/v2/workspaces/private/filesets/job-fileset-test/otlp/v1/logs",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is (grant == "actor")


def test_missing_actor_requirement_is_rejected_before_evaluation(
    policy: OPAPolicy, policy_data: dict[str, Any]
) -> None:
    path = "/apis/secrets/v2/workspaces/{workspace}/secrets/{name}/access"
    del policy_data["authz"]["endpoints"][path]["get"]["delegated"]["actor_perms"]
    with pytest.raises(ValueError, match="actor_perms"):
        policy.set_data(policy_data)


@pytest.mark.parametrize("missing", ["direct", "delegated"])
def test_missing_call_type_branch_denies_without_fallback(
    policy: OPAPolicy, policy_data: dict[str, Any], missing: str
) -> None:
    path = "/apis/secrets/v2/workspaces/{workspace}/secrets/{name}/access"
    del policy_data["authz"]["endpoints"][path]["get"][missing]
    policy.set_data(policy_data)
    body = {
        "principal_id": "service:platform-admin",
        "method": "GET",
        "path": "/apis/secrets/v2/workspaces/private/secrets/example/access",
    }
    if missing == "delegated":
        body["on_behalf_of_principal_id"] = "platform-admin"
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is False


def test_declared_actor_only_delegated_branch_needs_no_subject_grant(
    policy: OPAPolicy, policy_data: dict[str, Any]
) -> None:
    path = "/apis/entities/v2/workspaces/{workspace}/entities/{entity_type}"
    del policy_data["authz"]["endpoints"][path]["get"]["delegated"]["subject_perms"]
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "principal_id": "service:storage",
            "on_behalf_of_principal_id": "non-member",
            "method": "GET",
            "path": "/apis/entities/v2/workspaces/private/entities/operational_record",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is True


@pytest.mark.parametrize("delegated", [False, True])
def test_malformed_selected_branch_is_rejected_before_evaluation(
    policy: OPAPolicy, policy_data: dict[str, Any], delegated: bool
) -> None:
    path = "/apis/secrets/v2/workspaces/{workspace}/secrets/{name}/access"
    branch = "delegated" if delegated else "direct"
    policy_data["authz"]["endpoints"][path]["get"][branch]["actor_perms"] = None
    with pytest.raises(ValueError, match="actor_perms"):
        policy.set_data(policy_data)


@pytest.mark.parametrize("actor", ["service:platform-admin", "service:admin", "platform-admin", "administrator"])
@pytest.mark.parametrize("method", ["OPTIONS", "PATCH", "DELETE"])
@pytest.mark.parametrize("query", ["", "?download=true"])
def test_undeclared_method_has_no_branch_even_for_admin(policy: OPAPolicy, actor: str, method: str, query: str) -> None:
    result = policy.evaluate(
        {
            "principal_id": actor,
            "method": method,
            "path": f"/apis/secrets/v2/workspaces/private/secrets/example/access{query}",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("delegated", [False, True])
def test_workspace_comes_from_the_selected_most_specific_contract(
    policy: OPAPolicy, policy_data: dict[str, Any], delegated: bool
) -> None:
    for path in (
        "/apis/example/v2/workspaces/{workspace}/items",
        "/apis/example/v2/{workspace}/{name}/items",
    ):
        policy_data["authz"]["endpoints"][path] = {
            "get": {
                "direct": {"actor_perms": ["models.read"]},
                "delegated": {"actor_perms": [], "subject_perms": ["models.read"]},
            },
        }
    body = {
        "principal_id": "service:intake" if delegated else "viewer",
        "method": "GET",
        "path": "/apis/example/v2/workspaces/private/items",
    }
    if delegated:
        body["on_behalf_of_principal_id"] = "viewer"
    policy.set_data(policy_data)
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is True
    policy_data["authz"]["principals"]["viewer"] = {"workspaces": {"workspaces": ["Viewer"]}}
    policy.set_data(policy_data)
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is False


def test_embedded_loader_rejects_shorthand_without_mutating_it(policy: OPAPolicy) -> None:
    declaration = {"permissions": ["models.read"]}
    with pytest.raises(ValueError, match="shorthand"):
        policy.set_data({"authz": {"endpoints": {"/api/x": {"get": declaration}}}})
    assert declaration == {"permissions": ["models.read"]}


@pytest.mark.parametrize("service_only", [True, False])
@pytest.mark.parametrize("delegated", [True, False])
def test_contributed_contract_reaches_wasm_without_loader_conversion(
    policy: OPAPolicy, policy_data: dict[str, Any], service_only: bool, delegated: bool
) -> None:
    path = "/apis/example/v2/workspaces/{workspace}/items"
    contribution = AuthzContribution(
        endpoints={
            path: {
                "get": AuthzEndpointMethod(
                    permissions=["models.read"],
                    callers=["service_principal"] if service_only else ["principal", "service_principal"],
                )
            }
        }
    )
    policy.set_data(merge_authz_contributions(policy_data, [contribution.to_dict()]))
    body = {"principal_id": "service:intake", "method": "GET", "path": path.replace("{workspace}", "private")}
    if delegated:
        body["on_behalf_of_principal_id"] = "viewer"
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is (not service_only or not delegated)
