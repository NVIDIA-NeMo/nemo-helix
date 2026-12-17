# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting
from nemo_helix_plugin.community_plugins.manifest import parse_manifest, review_manifest
from pydantic import ValidationError

SHA = "ab" * 32
IMAGE = {"image": f"registry.example:5000/example/app@sha256:{SHA}"}
ASSET = {"url": "https://publisher.example/app.whl", "sha256": SHA}
ROUTE = {"method": "GET", "access": "read", "path": "/v2/workspaces/{workspace}/date"}
TARGET = {"component": "api", "path": "/date/{workspace}"}
SIDECAR = {"contractVersion": "1", "specifiers": [], "builtAgainst": {}}
API = {"port": 6010, "health": "/health", "source": IMAGE}
TASK = {"name": "rebuild", "source": IMAGE, "command": ["rebuild-index"]}


def document(**overrides: object) -> dict:
    return {
        "schema_version": 2,
        "plugin": {"name": "calendar", "title": "Calendar", "components": {"api": API}, **overrides},
    }


@pytest.mark.parametrize(
    "source",
    [
        IMAGE,
        {"build": {"fileset": "system/source"}},
        {"build": ASSET | {"dockerfile": "api/Dockerfile"}},
        {"boot": {"wheel": ASSET}},
    ],
)
def test_review_sources_and_consent(source: dict) -> None:
    raw = document(
        components={"api": API | {"source": source}, "controller": {"source": IMAGE}, "tasks": [TASK]},
        endpoints=[ROUTE | {"upstream": TARGET}],
        bundle=TARGET | {"path": "/index.js", "sidecar": SIDECAR, "sha256": SHA},
    )
    manifest = DeploymentManifest[EnvSetting].model_validate(raw)
    public, digest = review_manifest(manifest)
    assert public.plugin.components.api is not None
    assert public.plugin.components.api.replicas == 1
    assert public.plugin.components.controller is not None
    assert public.plugin.components.controller.replicas == 1
    assert public.plugin.components.tasks[0].command == ("rebuild-index",)
    assert len(digest) == 64
    reordered = parse_manifest(json.dumps(raw, sort_keys=True).encode())
    assert review_manifest(reordered) == (public, digest)


@pytest.mark.parametrize(
    "source",
    [
        {},
        {"image": "repo/example:latest"},
        {"image": "@sha256:" + SHA},
        {"image": "a@sha256:bad"},
        IMAGE | {"boot": {"wheel": ASSET}},
        {"boot": {"wheel": {"url": ASSET["url"]}}},
        {"boot": {"wheel": ASSET | {"url": "http://example.com/x"}}},
        {"build": {"url": ASSET["url"]}},
        {"build": {"fileset": "../files"}},
        {"build": {"fileset": "system/files", "dockerfile": "../Dockerfile"}},
        {"build": ASSET | {"fileset": "system/source"}},
    ],
)
def test_invalid_source(source: dict) -> None:
    with pytest.raises(ValidationError):
        DeploymentManifest[EnvSetting].model_validate(document(components={"api": API | {"source": source}}))


def test_v2_consent_digest_is_compatible_with_the_spike() -> None:
    _, digest = review_manifest(parse_manifest(json.dumps(document()).encode()))
    assert digest == "d5a1e626a808a5c7856270d51c899ddc5bf579874d533e0dc2e5579966ed4198"


def test_redaction_does_not_remove_values_from_consent() -> None:
    def review(value: str):
        settings = {
            "env": [{"name": "MODE", "value": value}],
            "secrets": [{"name": "KEY", "secret_name": "workspace-key"}],
        }
        raw = document(components={"api": API | settings, "controller": {"source": IMAGE, **settings}})
        return review_manifest(parse_manifest(json.dumps(raw).encode()))

    preview, digest = review("private-literal")
    serialized = preview.model_dump_json()
    assert "private-literal" not in serialized and '"value"' not in serialized
    assert "MODE" in serialized and "KEY" in serialized and "workspace-key" in serialized
    changed_preview, changed_digest = review("different-literal")
    assert changed_preview == preview and changed_digest != digest


def test_optional_ui_declarations_are_reviewed_not_executed() -> None:
    def review(sha: str, label: str):
        raw = document(
            bundle={"component": "api", "path": "/index.js", "sha256": sha, "sidecar": SIDECAR},
            navigation=[{"label": label, "path": "/demo"}],
        )
        return review_manifest(parse_manifest(json.dumps(raw).encode()))

    preview, digest = review(SHA, "Demo")
    assert preview.plugin.bundle is not None and preview.plugin.bundle.sha256 == SHA
    assert preview.plugin.navigation[0].label == "Demo"
    assert digest != review("0" * 64, "Demo")[1]
    assert digest != review(SHA, "Other")[1]


def test_callback_workspace_scope_is_explicit_and_consented() -> None:
    def review(**fields: object):
        return review_manifest(
            DeploymentManifest[EnvSetting].model_validate(document(permissions=["intake.spans.list"], **fields))
        )

    legacy, digest = review()
    assert "callback_workspaces" not in legacy.plugin.model_dump()
    assert review(callback_workspaces=[]) == (legacy, digest)
    public, scoped_digest = review(callback_workspaces=["default"])
    assert public.plugin.callback_workspaces == ("default",)
    assert scoped_digest != digest
    assert review(callback_workspaces=["default", "research"])[1] != scoped_digest


@pytest.mark.parametrize(
    "workspaces", [["*"], ["-"], ["system"], ["{workspace}"], ["other/team"], ["default", "default"]]
)
def test_callback_workspaces_require_distinct_concrete_tenants(workspaces: list[str]) -> None:
    with pytest.raises(ValidationError):
        DeploymentManifest[EnvSetting].model_validate(
            document(permissions=["intake.spans.list"], callback_workspaces=workspaces)
        )


@pytest.mark.parametrize(
    "components",
    [
        {},
        {"api": API | {"command": ["other"]}},
        {"api": API | {"replicas": 0}},
        {"api": API | {"port": 65536}},
        {"api": API | {"health": "//example.com/"}},
        {"api": API | {"env": [{"name": "A"}]}},
        {"api": API | {"env": [{"name": "A", "value": "literal"}], "secrets": [{"name": "A", "secret_name": "key"}]}},
        {"controller": {"source": IMAGE, "replicas": 2}},
        {"controller": {"source": IMAGE, "port": 8080}},
        {"tasks": [TASK, TASK]},
        {"tasks": [TASK | {"source": {"boot": {"wheel": ASSET}}}]},
        {"tasks": [TASK | {"command": []}]},
    ],
)
def test_invalid_components(components: dict) -> None:
    with pytest.raises(ValidationError):
        DeploymentManifest[EnvSetting].model_validate(document(components=components))


@pytest.mark.parametrize(
    "plugin",
    [
        {"endpoints": [ROUTE]},
        {"endpoints": [ROUTE | {"upstream": TARGET, "upstream_url": "https://example.com/x"}]},
        {"endpoints": [ROUTE | {"upstream_url": "http://example.com/x"}]},
        {"endpoints": [ROUTE | {"upstream": TARGET | {"path": "/{other}"}}]},
        {"endpoints": [ROUTE | {"upstream": TARGET | {"component": "controller"}}]},
        {"components": {"tasks": [TASK]}, "endpoints": [ROUTE | {"upstream": TARGET}]},
        {
            "components": {"controller": {"source": IMAGE}},
            "bundle": {"component": "api", "path": "/index.js", "sidecar": SIDECAR, "sha256": SHA},
        },
        {"endpoints": [ROUTE | {"upstream": TARGET}, ROUTE | {"upstream_url": "https://example.com/x"}]},
        {"permissions": ["*"]},
        {"callback_workspaces": ["default"]},
        {"permissions": ["intake.read", "intake.read"]},
    ],
)
def test_invalid_declarations(plugin: dict) -> None:
    with pytest.raises(ValidationError):
        DeploymentManifest[EnvSetting].model_validate(document(**plugin))
