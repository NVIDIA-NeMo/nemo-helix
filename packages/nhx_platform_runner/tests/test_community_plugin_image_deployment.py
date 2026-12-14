# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from uuid import uuid4

import pytest
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting
from nhx.common.config import AuthConfig, HelixConfig
from nhx.common.config.base import TokenSigningConfig
from nhx.platform_runner.community_plugins import image_deployment
from nhx.platform_runner.community_plugins.image_deployment import plan_image_api

IMAGE = {"image": f"example/calendar@sha256:{'a' * 64}"}
API = {"source": IMAGE, "port": 6010, "health": "/health"}


def manifest(**fields: object) -> DeploymentManifest[EnvSetting]:
    return DeploymentManifest[EnvSetting].model_validate(
        {"schema_version": 2, "plugin": {"name": "calendar", "title": "Calendar", **fields}}
    )


def test_compile_image_api_to_deployments_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        image_deployment,
        "get_platform_config",
        lambda: HelixConfig(base_url="http://localhost:9010"),
    )
    monkeypatch.setattr(
        image_deployment,
        "get_auth_config",
        lambda: AuthConfig(token_signing=TokenSigningConfig(issuer="https://issuer.example")),
    )
    plan = plan_image_api(
        manifest(
            components={
                "api": API
                | {
                    "env": [{"name": "MODE", "value": "auto"}],
                    "secrets": [{"name": "KEY", "secret_name": "calendar-key"}],
                }
            }
        )
    )
    assert plan.workspace == "system"
    assert plan.config.name == plan.deployment.deployment_config == plan.deployment.name == "plugin-calendar-api"
    assert plan.config.labels == {"nhx.nvidia.com/plugin": "calendar", "nhx.nvidia.com/plugin-component": "api"}
    assert plan.deployment.desired_state == "READY"
    assert plan.config.restart_policy == "Always"
    body = plan.config.containers[0].model_dump(mode="json", by_alias=True, exclude_none=True)
    assert body["image"] == IMAGE["image"]
    assert body["env"][:2] == [
        {"name": "MODE", "value": "auto"},
        {"name": "KEY", "secretRef": {"workspace": "system", "name": "calendar-key"}},
    ]
    verifier_env = {item["name"]: item["value"] for item in body["env"][2:]}
    assert verifier_env == {
        "NHX_PLUGIN_AUDIENCE": "nhx-plugin:calendar",
        "NHX_PLUGIN_ISSUER": "https://issuer.example",
        "NHX_PLUGIN_JWKS_URL": "http://host.docker.internal:9010/apis/auth/jwks",
    }
    assert body["ports"] == [{"name": "http", "containerPort": 6010, "protocol": "TCP"}]
    assert body["readinessProbe"]["httpGet"] == {"path": "/health", "port": 6010, "scheme": "HTTP"}
    assert body["command"] == body["args"] == []


def test_internal_plugin_transport_does_not_change_public_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    config = HelixConfig(base_url="https://public.example", plugin_gateway_origin="https://gateway.helix.svc:8443/")
    monkeypatch.setattr(image_deployment, "get_platform_config", lambda: config)
    monkeypatch.setattr(
        image_deployment,
        "get_auth_config",
        lambda: AuthConfig(token_signing=TokenSigningConfig(issuer="https://public.example/apis/auth")),
    )
    plan = plan_image_api(manifest(components={"api": API}), installation_id=uuid4())
    env = {item.name: item.value for item in plan.config.containers[0].env}
    assert config.effective_advertised_base_url == "https://public.example"
    assert env["NHX_PLUGIN_ISSUER"] == "https://public.example/apis/auth"
    assert env["NHX_PLUGIN_JWKS_URL"] == "https://gateway.helix.svc:8443/apis/auth/jwks"
    assert env["NHX_PLUGIN_CALLBACK_URL"].startswith("https://gateway.helix.svc:8443/")


@pytest.mark.parametrize(
    "origin",
    [
        "http://gateway",
        "https://user:pw@gateway",
        "https://gateway/api",
        "https://gateway?q=1",
        "https://gateway#fragment",
        "https://gateway:bad",
    ],
)
def test_internal_plugin_origin_requires_https_authority(origin: str) -> None:
    with pytest.raises(ValueError):
        HelixConfig(plugin_gateway_origin=origin)


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"components": {"api": API | {"replicas": 2}}}, "one API replica"),
        (
            {"components": {"api": API | {"env": [{"name": "NHX_PLUGIN_ISSUER", "value": "override"}]}}},
            "managed by Helix",
        ),
        (
            {"components": {"api": API | {"secrets": [{"name": "NHX_PLUGIN_JWKS_URL", "secret_name": "key"}]}}},
            "managed by Helix",
        ),
        ({"components": {"api": API | {"source": {"build": {"fileset": "system/context"}}}}}, "pinned image"),
        ({"components": {"api": API, "controller": {"source": IMAGE}}}, "Controller and task"),
        (
            {"components": {"api": API, "tasks": [{"name": "rebuild", "source": IMAGE, "command": ["rebuild"]}]}},
            "Controller and task",
        ),
        ({"components": {"api": API}, "permissions": ["intake.read"]}, "permissions"),
    ],
)
def test_unsupported_install_is_rejected(fields: dict, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        plan_image_api(manifest(**fields))
