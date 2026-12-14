# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployment coverage for a workspace role that can submit Jobs without reading Secrets."""

import asyncio
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from textwrap import indent
from typing import Any

import pytest
import yaml
from nemo_helix_plugin.authz import AuthzContribution, AuthzEndpointMethod
from nemo_helix_plugin.authz_discovery import PluginAuthzResult, clear_plugin_authz_cache
from nemo_helix_plugin.discovery import discover_entry_points
from nhx.common.config import Configuration
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.app.embedded_pdp import OPAPolicy
from nhx.core.auth.app.embedded_pdp.policy_wasm import ensure_embedded_policy_wasm
from nhx.core.auth.app.roles import apply_configured_workspace_roles
from nhx.core.auth.config import AuthServiceConfig, WorkspaceRoleConfig
from nhx.core.auth.entities import RoleBindingEntity

CHART = Path(__file__).resolve().parents[4] / "k8s/helm"
WORKSPACE = "private"
EDITOR_ROLE = {"description": "Submit Jobs without reading Secrets", "permissions": ["jobs.create"]}


@pytest.fixture(scope="module", params=[False, True], ids=["bundled", "configured"])
def editor_replaced(request: pytest.FixtureRequest) -> bool:
    return request.param is True


@pytest.fixture(scope="module")
def authorization_data(tmp_path_factory: pytest.TempPathFactory, editor_replaced: bool) -> dict[str, Any]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is required to render the NeMo Helix chart")

    auth = {"enabled": True, "roles": {"Editor": EDITOR_ROLE}} if editor_replaced else {"enabled": True}
    values: dict[str, Any] = {"platformConfig": {"auth": auth}}
    base_reader = {"permissions": ["jobs.read"]}
    if editor_replaced:
        base_roles = {
            "Editor": {"permissions": ["jobs.update"], "includes": ["Viewer"], "preserve_plugin_grants": False},
            "BaseReader": base_reader,
        }
        base_config = yaml.safe_load((CHART / "values.yaml").read_text())["baseHelixConfig"]
        assert base_config.count("\nauth:\n") == 1
        values["baseHelixConfig"] = base_config.replace(
            "\nauth:\n", "\nauth:\n" + indent(yaml.safe_dump({"roles": base_roles}), "  ")
        )
    rendered = subprocess.run(
        [helm, "template", "nemo-helix", str(CHART), "--show-only", "templates/platform-configmap.yaml", "-f", "-"],
        input=yaml.safe_dump(values),
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    config_path = tmp_path_factory.mktemp("deployment-roles") / "config.yaml"
    config_path.write_text(yaml.safe_load(rendered.stdout)["data"]["config.yaml"])
    settings = Configuration.get_global_settings_from_file(str(config_path))
    if editor_replaced:
        assert settings["auth"]["roles"]["Editor"] == EDITOR_ROLE
        assert settings["auth"]["roles"]["BaseReader"] == base_reader
    else:
        assert "roles" not in settings["auth"]

    bindings = [
        RoleBindingEntity(
            name=f"binding-{principal}",
            workspace=WORKSPACE,
            principal=principal,
            role=role,
            granted_by="test-admin",
            granted_at=datetime.now(timezone.utc),
        )
        for principal, role in [("viewer", "Viewer"), ("editor", "Editor")]
    ]
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("NHX_CONFIG_FILE_PATH", str(config_path))
        monkeypatch.setenv("NEMO_PLUGIN_SERVICES_ALLOWLIST", "")
        Configuration.clear_cache()
        discover_entry_points.cache_clear()
        clear_plugin_authz_cache()
        try:
            assert Configuration.get_service_config(AuthServiceConfig).enabled
            return asyncio.run(build_authorization_data(role_bindings=bindings))
        finally:
            Configuration.clear_cache()
            discover_entry_points.cache_clear()
            clear_plugin_authz_cache()


@pytest.fixture(scope="module")
def policy_wasm_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    wasm_path = tmp_path_factory.mktemp("deployment-role-policy") / "policy.wasm"
    return ensure_embedded_policy_wasm(wasm_path=wasm_path)


@pytest.fixture(scope="module")
def policy(authorization_data: dict[str, Any], policy_wasm_path: Path) -> OPAPolicy:
    policy = OPAPolicy(str(policy_wasm_path))
    policy.set_data(authorization_data)
    return policy


def test_editor_binding_uses_deployed_role(authorization_data: dict[str, Any], editor_replaced: bool) -> None:
    authz = authorization_data["authz"]
    assert authz["principals"]["editor"]["workspaces"][WORKSPACE] == ["Editor"]
    editor = authz["roles"]["Editor"]
    if editor_replaced:
        assert editor["permissions"] == ["jobs.create"]
        assert not editor.get("includes")
    else:
        assert "jobs.create" in editor["permissions"]
        assert "Viewer" in editor["includes"]


@pytest.mark.parametrize(("principal", "allowed"), [("viewer", False), ("editor", True)])
def test_job_submission_policy(policy: OPAPolicy, principal: str, allowed: bool) -> None:
    decision = policy.evaluate(
        {"principal_id": principal, "method": "POST", "path": f"/apis/jobs/v2/workspaces/{WORKSPACE}/jobs"},
        entrypoint=0,
    )
    assert decision[0]["result"]["allowed"] is allowed


@pytest.mark.parametrize("principal", ["viewer", "editor"])
@pytest.mark.parametrize("delegated", [False, True], ids=["direct", "delegated"])
def test_secret_read_policy(policy: OPAPolicy, principal: str, delegated: bool, editor_replaced: bool) -> None:
    allowed = principal == "viewer" or not editor_replaced
    secret_path = f"/apis/secrets/v2/workspaces/{WORKSPACE}/secrets/example"
    if delegated:
        request = {
            "principal_id": "workload:job",
            "on_behalf_of_principal_id": principal,
            "verified_workload_delegation": True,
            "nhx_workload_secrets": [f"{WORKSPACE}/example"],
            "scopes": ["secrets:read"],
            "method": "GET",
            "path": f"{secret_path}/access",
        }
    else:
        request = {"principal_id": principal, "method": "GET", "path": secret_path}
    decision = policy.evaluate(request, entrypoint=0)
    assert decision[0]["result"]["allowed"] is allowed


@pytest.fixture
def workspace_authz() -> dict[str, Any]:
    return {
        "permissions": {"jobs": {"create": {"description": "Submit Jobs"}}},
        "roles": {"Viewer": {"permissions": []}, "ServiceSystem": {"permissions": ["*"]}},
    }


def test_a_new_workspace_role_can_include_a_bundled_role(workspace_authz: dict[str, Any]) -> None:
    role = WorkspaceRoleConfig(permissions=["jobs.create"], includes=["Viewer"])
    apply_configured_workspace_roles(
        workspace_authz,
        {"JobSubmitter": role},
        bundled_role_names=workspace_authz["roles"].keys(),
        plugin_role_grants={},
    )
    assert workspace_authz["roles"]["JobSubmitter"] == role.model_dump()
    assert workspace_authz["roles"]["Viewer"] == {"permissions": []}


def test_configured_role_accepts_parent_and_nested_permissions(workspace_authz: dict[str, Any]) -> None:
    workspace_authz["permissions"]["contract-plugin"] = {
        "read": {
            "description": "Read records",
            "has_role": False,
            "details": {"description": "Read record details"},
        }
    }
    role = WorkspaceRoleConfig(permissions=["contract-plugin.read", "contract-plugin.read.details"])
    apply_configured_workspace_roles(
        workspace_authz,
        {"RecordReader": role},
        bundled_role_names=workspace_authz["roles"].keys(),
        plugin_role_grants={},
    )
    assert workspace_authz["roles"]["RecordReader"]["permissions"] == role.permissions


@pytest.mark.parametrize(
    ("name", "permissions", "includes", "error"),
    [
        ("ServiceSystem", [], [], "Cannot replace reserved role"),
        ("Editor", ["jobs.unknown"], [], "Unknown permissions"),
        ("Editor", ["*"], [], "Unknown permissions"),
        ("Editor", [], ["MissingRole"], "includes unavailable workspace roles"),
        ("Editor", [], ["ServiceSystem"], "includes unavailable workspace roles"),
        ("Editor", [], ["Editor"], "inheritance cycle"),
    ],
)
def test_invalid_workspace_roles_are_rejected(
    workspace_authz: dict[str, Any], name: str, permissions: list[str], includes: list[str], error: str
) -> None:
    original_roles = workspace_authz["roles"].copy()
    role = WorkspaceRoleConfig(permissions=permissions, includes=includes)
    with pytest.raises(ValueError, match=error):
        apply_configured_workspace_roles(
            workspace_authz, {name: role}, bundled_role_names=workspace_authz["roles"].keys(), plugin_role_grants={}
        )
    assert workspace_authz["roles"] == original_roles


def test_workspace_role_inheritance_must_fit_policy_depth(workspace_authz: dict[str, Any]) -> None:
    roles = {}
    parent = "Viewer"
    for index in range(5):
        name = f"Role{index}"
        roles[name] = WorkspaceRoleConfig(permissions=[], includes=[parent])
        parent = name
    with pytest.raises(ValueError, match="maximum inheritance chain"):
        apply_configured_workspace_roles(
            workspace_authz, roles, bundled_role_names=workspace_authz["roles"].keys(), plugin_role_grants={}
        )


@pytest.mark.asyncio
@pytest.mark.allow_shared_patch("nemo_helix_plugin.authz_discovery.discover_plugin_authz")
@pytest.mark.parametrize(("settings", "plugin_allowed"), [({}, True), ({"preserve_plugin_grants": False}, False)])
async def test_chart_editor_override_controls_plugin_grants(
    monkeypatch: pytest.MonkeyPatch,
    policy_wasm_path: Path,
    settings: dict[str, bool],
    plugin_allowed: bool,
) -> None:
    chart_values = (CHART / "values.yaml").read_text()
    start = chart_values.index("# BEGIN GENERATED WORKSPACE ROLES\n")
    end = chart_values.index("# END GENERATED WORKSPACE ROLES", start)
    block = chart_values[start:end].splitlines()[1:]
    editor = yaml.safe_load("\n".join(line.removeprefix("# ") for line in block))["platformConfig"]["auth"]["roles"][
        "Editor"
    ]
    editor["permissions"].remove("jobs.delete")
    role = WorkspaceRoleConfig.model_validate(editor | settings)

    plugin_permission = "contract-plugin.records.create"
    plugin_path = "/apis/contract-plugin/v2/workspaces/{workspace}/records"
    plugin = PluginAuthzResult(
        key="contract-plugin",
        contribution=AuthzContribution(
            permissions={plugin_permission: "Create records"},
            endpoints={
                plugin_path: {
                    "post": AuthzEndpointMethod(permissions=[plugin_permission], scopes=["contract-plugin:write"]),
                }
            },
        ),
        problems=[],
    )
    auth_config = AuthServiceConfig(roles={"Editor": role})
    monkeypatch.setattr("nemo_helix_plugin.authz_discovery.discover_plugin_authz", lambda: [plugin])
    monkeypatch.setattr("nhx.core.auth.app.bundle.get_service_config", lambda _config_class: auth_config)

    bindings = [
        RoleBindingEntity(
            name=f"binding-{name.lower()}",
            workspace=WORKSPACE,
            principal=name.lower(),
            role=name,
            granted_by="test-admin",
            granted_at=datetime.now(timezone.utc),
        )
        for name in ("Editor", "Admin")
    ]
    data = await build_authorization_data(role_bindings=bindings)
    assert "jobs.delete" not in data["authz"]["roles"]["Editor"]["permissions"]
    assert "jobs.create" in data["authz"]["roles"]["Editor"]["permissions"]
    assert (plugin_permission in data["authz"]["roles"]["Editor"]["permissions"]) is plugin_allowed

    policy = OPAPolicy(str(policy_wasm_path))
    policy.set_data(data)
    for binding in bindings:
        decision = policy.evaluate(
            {"principal_id": binding.principal, "method": "POST", "path": plugin_path.format(workspace=WORKSPACE)},
            entrypoint=0,
        )
        assert decision[0]["result"]["allowed"] is plugin_allowed


@pytest.mark.asyncio
@pytest.mark.allow_shared_patch("nemo_helix_plugin.authz_discovery.discover_plugin_authz")
async def test_configured_custom_role_keeps_plugin_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_permission = "contract-plugin.records.create"
    plugin = PluginAuthzResult(
        key="contract-plugin",
        contribution=AuthzContribution(
            permissions={plugin_permission: "Create records"},
            role_permissions={"JobSubmitter": [plugin_permission]},
        ),
        problems=[],
    )
    auth_config = AuthServiceConfig(roles={"JobSubmitter": WorkspaceRoleConfig(permissions=["jobs.create"])})
    monkeypatch.setattr("nemo_helix_plugin.authz_discovery.discover_plugin_authz", lambda: [plugin])
    monkeypatch.setattr("nhx.core.auth.app.bundle.get_service_config", lambda _config_class: auth_config)

    authz = (await build_authorization_data())["authz"]
    assert authz["roles"]["JobSubmitter"]["permissions"] == ["jobs.create", plugin_permission]


@pytest.mark.asyncio
@pytest.mark.allow_shared_patch("nemo_helix_plugin.authz_discovery.discover_plugin_authz")
async def test_configured_role_omits_only_discarded_quarantine_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_path = "/apis/contract-plugin/v2/records"
    plugin_permission = "contract-plugin.records.read"
    plugin = PluginAuthzResult(
        key="contract-plugin",
        contribution=AuthzContribution(
            permissions={plugin_permission: "Read records"},
            endpoints={
                plugin_path: {
                    "get": AuthzEndpointMethod(permissions=[plugin_permission], scopes=["contract-plugin:read"]),
                },
            },
        ),
        problems=["An unrelated route has no authorization rule"],
    )
    role = WorkspaceRoleConfig(permissions=["jobs.create", plugin_permission])
    auth_config = AuthServiceConfig(
        on_invalid_plugin="quarantine",
        roles={"JobSubmitter": role, "Editor": WorkspaceRoleConfig(permissions=["jobs.create"])},
    )
    monkeypatch.setattr("nemo_helix_plugin.authz_discovery.discover_plugin_authz", lambda: [plugin])
    monkeypatch.setattr("nhx.core.auth.app.bundle.get_service_config", lambda _config_class: auth_config)

    quarantined = (await build_authorization_data())["authz"]
    assert quarantined["roles"]["JobSubmitter"]["permissions"] == ["jobs.create"]
    assert quarantined["roles"]["Editor"]["permissions"] == ["jobs.create"]
    assert quarantined["endpoints"][plugin_path]["get"] == {"deny": True}
    assert "/apis/contract-plugin" in quarantined["config"]["denied_plugin_prefixes"]

    role.permissions.append("contract-plugin.records.unknown")
    with pytest.raises(ValueError, match="contract-plugin.records.unknown"):
        await build_authorization_data()
    role.permissions.pop()

    plugin.problems.clear()
    recovered = (await build_authorization_data())["authz"]
    assert recovered["roles"]["JobSubmitter"]["permissions"] == ["jobs.create", plugin_permission]
    assert recovered["roles"]["Editor"]["permissions"] == ["jobs.create", plugin_permission]
    assert recovered["endpoints"][plugin_path]["get"]["direct"]["actor_perms"] == [plugin_permission]
