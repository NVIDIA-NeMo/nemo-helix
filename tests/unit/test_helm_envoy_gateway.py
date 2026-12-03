# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's default Envoy gateway must not expose the ext-authz callout to clients."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
EXT_AUTHZ_PREFIX = "/apis/auth/ext-authz"


def _http_connection_manager(*extra_args: str) -> dict:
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
            *extra_args,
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


def _envoy_routes(*extra_args: str) -> list[dict]:
    return _http_connection_manager(*extra_args)["route_config"]["virtual_hosts"][0]["routes"]


def _filter_names(*extra_args: str) -> list[str]:
    return [http_filter["name"] for http_filter in _http_connection_manager(*extra_args)["http_filters"]]


CONFIDENTIAL_CLIENT = ("--set", "platformConfig.auth.oidc.confidential_client.client_id=studio")
PUBLIC_CLIENT_SESSIONS = (
    "--set",
    "platformConfig.auth.oidc.public_client.client_id=studio",
    "--set",
    "platformConfig.auth.oidc.public_client.server_side_sessions=true",
)


def _is_callout_disabled(route: dict) -> bool:
    per_route = route.get("typed_per_filter_config", {}).get("envoy.filters.http.ext_authz", {})
    return per_route.get("disabled") is True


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


def test_default_envoy_still_forwards_other_paths_to_the_api() -> None:
    routes = _envoy_routes()

    catch_all = next(route for route in routes if route["match"].get("prefix") == "/")
    assert catch_all["route"]["cluster"] == "backend_cluster"


def test_default_envoy_has_no_callout_without_web_sessions() -> None:
    assert _filter_names() == ["envoy.filters.http.router"]
    assert _filter_names("--set", "platformConfig.auth.oidc.public_client.client_id=studio") == [
        "envoy.filters.http.router"
    ]


@pytest.mark.parametrize("session_args", [CONFIDENTIAL_CLIENT, PUBLIC_CLIENT_SESSIONS])
def test_default_envoy_calls_out_to_auth_when_web_sessions_are_enabled(session_args: tuple[str, ...]) -> None:
    manager = _http_connection_manager(*session_args)

    assert [f["name"] for f in manager["http_filters"]] == [
        "envoy.filters.http.ext_authz",
        "envoy.filters.http.router",
    ]
    ext_authz = manager["http_filters"][0]["typed_config"]
    assert ext_authz["failure_mode_allow"] is False
    assert ext_authz["http_service"]["server_uri"]["cluster"] == "backend_cluster"
    assert ext_authz["http_service"]["path_prefix"] == EXT_AUTHZ_PREFIX
    sent = {pattern["exact"] for pattern in ext_authz["allowed_headers"]["patterns"]}
    assert {"cookie", "x-source"} <= sent
    # The callout rejects cookie requests carrying browser fetch metadata.
    assert not any(name.startswith("sec-fetch") for name in sent)
    returned = {
        pattern["exact"]
        for pattern in ext_authz["http_service"]["authorization_response"]["allowed_upstream_headers"]["patterns"]
    }
    assert "authorization" in returned


def test_callout_can_be_forced_on_or_off() -> None:
    assert "envoy.filters.http.ext_authz" in _filter_names("--set", "envoyProxy.authCallout.enabled=true")
    assert "envoy.filters.http.ext_authz" not in _filter_names(
        *CONFIDENTIAL_CLIENT, "--set", "envoyProxy.authCallout.enabled=false"
    )


def test_callout_covers_apis_and_skips_the_session_bootstrap_routes() -> None:
    routes = _envoy_routes(*CONFIDENTIAL_CLIENT)

    # The fence must stay first and never be authenticated: it is a 404, not an API route.
    assert routes[0]["match"] == {"prefix": EXT_AUTHZ_PREFIX}
    assert routes[0]["direct_response"] == {"status": 404}
    assert _is_callout_disabled(routes[0])

    apis = next(route for route in routes if route["match"].get("prefix") == "/apis/")
    assert not _is_callout_disabled(apis)
    assert apis["route"]["cluster"] == "backend_cluster"

    # Login has to work before there is a session, and Studio assets/health are not API calls.
    catch_all = next(route for route in routes if route["match"].get("prefix") == "/")
    assert _is_callout_disabled(catch_all)
    assert routes.index(apis) < routes.index(catch_all)

    discovery = next(route for route in routes if route["match"].get("path") == "/apis/auth/discovery")
    assert _is_callout_disabled(discovery)
    assert routes.index(discovery) < routes.index(apis)

    broker = next(route for route in routes if "safe_regex" in route["match"])
    assert _is_callout_disabled(broker)
    assert routes.index(broker) < routes.index(apis)
    regex = re.compile(broker["match"]["safe_regex"]["regex"])
    for path in (
        "/apis/auth/v2/login",
        "/apis/auth/v2/login/callback",
        "/apis/auth/v2/session",
        "/apis/auth/v2/logout",
    ):
        assert regex.fullmatch(path), path
    assert not regex.fullmatch("/apis/auth/v2/ext-authz")
    assert not regex.fullmatch("/apis/entities/v2/workspaces")
