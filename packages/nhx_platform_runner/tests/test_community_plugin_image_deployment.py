# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting
from nhx.common.config import AuthConfig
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
        lambda: SimpleNamespace(effective_advertised_base_url="http://localhost:9010"),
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
        (
            {"components": {"api": API, "controller": {"source": {"build": {"fileset": "system/context"}}}}},
            "digest-pinned",
        ),
        (
            {"components": {"api": API, "tasks": [{"name": "rebuild", "source": IMAGE, "command": ["rebuild"]}]}},
            "Task installation",
        ),
        ({"components": {"api": API}, "permissions": ["intake.read"]}, "permissions"),
    ],
)
def test_unsupported_install_is_rejected(fields: dict, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        plan_image_api(manifest(**fields))
