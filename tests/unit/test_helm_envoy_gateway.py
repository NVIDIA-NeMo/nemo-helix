# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's default Envoy gateway must not expose the ext-authz callout to clients."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
EXT_AUTHZ_PREFIX = "/apis/auth/ext-authz"


def _http_connection_manager(*overrides: str) -> dict:
    if shutil.which("helm") is None:
        # A skip would hide a missing fence in CI, so fail there.
        message = "helm is required to render the NeMo Helix chart"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "nemo-helix",
            str(HELM_DIR),
            "--set",
            "platformConfig.auth.enabled=true",
            *overrides,
            "--show-only",
            "templates/proxy/envoy-configmap.yaml",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    config_map = yaml.safe_load(rendered.stdout)
    envoy = yaml.safe_load(config_map["data"]["envoy.yaml"])
    listener = envoy["static_resources"]["listeners"][0]
    return listener["filter_chains"][0]["filters"][0]["typed_config"]


def _envoy_routes() -> list[dict]:
    return _http_connection_manager()["route_config"]["virtual_hosts"][0]["routes"]


def test_default_envoy_normalizes_paths_before_route_matching() -> None:
    # Without this, /apis/auth/ext%2Dauthz bypasses the prefix fence but uvicorn decodes it.
    manager = _http_connection_manager()

    assert manager["normalize_path"] is True
    assert manager["merge_slashes"] is True
    assert manager["path_with_escaped_slashes_action"] == "UNESCAPE_AND_REDIRECT"


def test_default_envoy_answers_ext_authz_at_the_edge() -> None:
    routes = _envoy_routes()

    prefixes = [route["match"].get("prefix") for route in routes]
    assert EXT_AUTHZ_PREFIX in prefixes
    # Routes match in order, so the fence has to come before the catch-all.
    assert prefixes.index(EXT_AUTHZ_PREFIX) < prefixes.index("/")

    fence = routes[prefixes.index(EXT_AUTHZ_PREFIX)]
    assert fence["direct_response"] == {"status": 404}
    assert "route" not in fence


def test_default_envoy_protects_profile_header_with_existing_trusted_headers() -> None:
    manager = _http_connection_manager("--set", "envoyProxy.trustedHeaders={x-nhx-principal-id}")

    assert set(manager["route_config"]["internal_only_headers"]) == {
        "x-nhx-principal-id",
        "x-nhx-client-profile-id",
    }


def test_default_envoy_still_forwards_other_paths_to_the_api() -> None:
    routes = _envoy_routes()

    catch_all = next(route for route in routes if route["match"].get("prefix") == "/")
    assert catch_all["route"]["cluster"] == "backend_cluster"


@pytest.mark.parametrize("route", [False, True], ids=["ingress", "http-route"])
def test_direct_bearer_profile_routes_to_hardened_api_without_envoy(route: bool) -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the chart")
    overrides = (
        ["--set", "ingress.enabled=false,httpRoute.enabled=true,httpRoute.parentRefs[0].name=edge"] if route else []
    )
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "direct",
            str(HELM_DIR),
            "-f",
            str(HELM_DIR / "ci/39-direct-bearer-ingress.yaml"),
            *overrides,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    objects = [obj for obj in yaml.safe_load_all(rendered.stdout) if obj]
    assert not any(
        obj["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "nhx-envoy" for obj in objects
    )
    config = next(obj["data"]["config.yaml"] for obj in objects if "config.yaml" in obj.get("data", {}))
    auth = yaml.safe_load(config)["auth"]
    assert auth["enabled"] is True and auth["direct_bearer_ingress"] is True
    if route:
        rules = next(obj for obj in objects if obj["kind"] == "HTTPRoute")["spec"]["rules"]
        targets = {(ref["name"], ref["port"]) for rule in rules for ref in rule["backendRefs"]}
    else:
        rules = next(obj for obj in objects if obj["kind"] == "Ingress")["spec"]["rules"]
        backends = [p["backend"]["service"] for rule in rules for p in rule["http"]["paths"]]
        targets = {(backend["name"], backend["port"]["number"]) for backend in backends}
    assert targets == {("direct-nemo-helix-api", 8080)}
