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


def _http_connection_manager() -> dict:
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


def _render_chart(*args: str) -> list[dict]:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the chart")
    rendered = subprocess.run(
        ["helm", "template", "nemo-helix", str(HELM_DIR), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return [obj for obj in yaml.safe_load_all(rendered.stdout) if obj]


def test_envoy_metrics_listener_is_omitted_by_default() -> None:
    objects = _render_chart("--set", "platformConfig.auth.enabled=true")
    config_map = next(obj for obj in objects if obj["kind"] == "ConfigMap" and "envoy.yaml" in obj.get("data", {}))
    envoy = yaml.safe_load(config_map["data"]["envoy.yaml"])

    assert [listener["name"] for listener in envoy["static_resources"]["listeners"]] == ["listener_0"]
    assert [cluster["name"] for cluster in envoy["static_resources"]["clusters"]] == ["backend_cluster"]
    assert envoy["admin"]["address"]["socket_address"]["address"] == "127.0.0.1"

    service = next(obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy"))
    assert [port["name"] for port in service["spec"]["ports"]] == ["proxy"]
    assert not any(obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy-metrics") for obj in objects)

    deployment = next(
        obj for obj in objects if obj["kind"] == "Deployment" and obj["metadata"]["name"].endswith("-envoy")
    )
    container_ports = [port["name"] for port in deployment["spec"]["template"]["spec"]["containers"][0]["ports"]]
    assert "metrics" not in container_ports


@pytest.mark.parametrize(
    "enable_args, expect_servicemonitor",
    [
        (["--set", "envoyProxy.serviceMonitor.enabled=true"], True),
        (["--set", "envoyProxy.metrics.enabled=true"], False),
    ],
    ids=["service-monitor", "metrics-only"],
)
def test_envoy_dedicated_readonly_metrics_listener_preserves_loopback_admin(
    enable_args: list[str], expect_servicemonitor: bool
) -> None:
    objects = _render_chart("--set", "platformConfig.auth.enabled=true", *enable_args)
    config_map = next(obj for obj in objects if obj["kind"] == "ConfigMap" and "envoy.yaml" in obj.get("data", {}))
    envoy = yaml.safe_load(config_map["data"]["envoy.yaml"])

    # Admin interface stays loopback-only; metrics scraping never requires exposeAdminPort.
    assert envoy["admin"]["address"]["socket_address"] == {"address": "127.0.0.1", "port_value": 9901}

    listeners = {listener["name"]: listener for listener in envoy["static_resources"]["listeners"]}
    assert set(listeners) == {"listener_0", "metrics"}
    metrics_listener = listeners["metrics"]
    assert metrics_listener["address"]["socket_address"] == {"address": "0.0.0.0", "port_value": 9902}

    hcm = metrics_listener["filter_chains"][0]["filters"][0]["typed_config"]
    assert hcm["normalize_path"] is True
    assert hcm["merge_slashes"] is True
    assert hcm["path_with_escaped_slashes_action"] == "UNESCAPE_AND_REDIRECT"
    routes = hcm["route_config"]["virtual_hosts"][0]["routes"]
    assert routes == [
        {
            "match": {
                "path": "/stats/prometheus",
                "headers": [{"name": ":method", "string_match": {"exact": "GET"}}],
            },
            "route": {"cluster": "admin_metrics_cluster"},
        },
        {
            "match": {"prefix": "/"},
            "direct_response": {"status": 404},
        },
    ]

    clusters = {cluster["name"]: cluster for cluster in envoy["static_resources"]["clusters"]}
    assert "admin_metrics_cluster" in clusters
    admin_cluster = clusters["admin_metrics_cluster"]
    assert admin_cluster["type"] == "STATIC"
    endpoint = admin_cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0]["endpoint"]["address"][
        "socket_address"
    ]
    assert endpoint == {"address": "127.0.0.1", "port_value": 9901}

    # Main Envoy Service stays proxy-only so LoadBalancer/NodePort never publishes metrics.
    service = next(obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy"))
    assert {port["name"]: port["port"] for port in service["spec"]["ports"]} == {"proxy": 8080}

    # Metrics is published on a dedicated ClusterIP Service targeting the Envoy pods.
    metrics_service = next(
        obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy-metrics")
    )
    assert metrics_service["spec"]["type"] == "ClusterIP"
    assert metrics_service["metadata"]["labels"]["app.kubernetes.io/component"] == "nhx-envoy-metrics"
    assert metrics_service["spec"]["selector"]["app.kubernetes.io/component"] == "nhx-envoy"
    assert {port["name"]: port["port"] for port in metrics_service["spec"]["ports"]} == {"metrics": 9902}

    deployment = next(
        obj for obj in objects if obj["kind"] == "Deployment" and obj["metadata"]["name"].endswith("-envoy")
    )
    container_ports = {
        port["name"]: port["containerPort"] for port in deployment["spec"]["template"]["spec"]["containers"][0]["ports"]
    }
    assert container_ports["metrics"] == 9902

    service_monitors = [obj for obj in objects if obj["kind"] == "ServiceMonitor"]
    if expect_servicemonitor:
        assert len(service_monitors) == 1
        assert service_monitors[0]["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"] == (
            "nhx-envoy-metrics"
        )
        assert service_monitors[0]["spec"]["endpoints"] == [
            {"port": "metrics", "path": "/stats/prometheus", "interval": "30s", "scheme": "http"}
        ]
    else:
        assert service_monitors == []


def test_envoy_loadbalancer_service_never_publishes_metrics_port() -> None:
    objects = _render_chart(
        "--set",
        "platformConfig.auth.enabled=true",
        "--set",
        "envoyProxy.service.type=LoadBalancer",
        "--set",
        "envoyProxy.serviceMonitor.enabled=true",
    )
    main_svc = next(obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy"))
    metrics_svc = next(
        obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy-metrics")
    )
    assert main_svc["spec"]["type"] == "LoadBalancer"
    assert [port["name"] for port in main_svc["spec"]["ports"]] == ["proxy"]
    assert metrics_svc["spec"]["type"] == "ClusterIP"
    assert {port["name"]: port["port"] for port in metrics_svc["spec"]["ports"]} == {"metrics": 9902}


def test_envoy_metrics_listener_handles_ipv6_and_dual_stack_fallback() -> None:
    objects = _render_chart(
        "--set",
        "platformConfig.auth.enabled=true",
        "--set",
        "envoyProxy.serviceMonitor.enabled=true",
        "--set",
        "networking.ipFamilyPolicy=PreferDualStack",
    )
    config_map = next(obj for obj in objects if obj["kind"] == "ConfigMap" and "envoy.yaml" in obj.get("data", {}))
    v6_envoy = yaml.safe_load(config_map["data"]["envoy.yaml"])
    v4_envoy = yaml.safe_load(config_map["data"]["envoy-ipv4.yaml"])

    v6_metrics = next(
        listener for listener in v6_envoy["static_resources"]["listeners"] if listener["name"] == "metrics"
    )
    assert v6_metrics["address"]["socket_address"] == {"address": "::", "ipv4_compat": True, "port_value": 9902}
    v6_admin_cluster = next(
        cluster for cluster in v6_envoy["static_resources"]["clusters"] if cluster["name"] == "admin_metrics_cluster"
    )
    assert v6_admin_cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0]["endpoint"]["address"][
        "socket_address"
    ] == {"address": "::1", "port_value": 9901}

    v4_metrics = next(
        listener for listener in v4_envoy["static_resources"]["listeners"] if listener["name"] == "metrics"
    )
    assert v4_metrics["address"]["socket_address"] == {"address": "0.0.0.0", "port_value": 9902}
    v4_admin_cluster = next(
        cluster for cluster in v4_envoy["static_resources"]["clusters"] if cluster["name"] == "admin_metrics_cluster"
    )
    assert v4_admin_cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0]["endpoint"]["address"][
        "socket_address"
    ] == {"address": "127.0.0.1", "port_value": 9901}


@pytest.mark.parametrize(
    "bad_args, expected_error",
    [
        (
            ["--set", "envoyProxy.serviceMonitor.enabled=true", "--set", "envoyProxy.metrics.enabled=false"],
            "envoyProxy.serviceMonitor.enabled requires envoyProxy.metrics.enabled not to be false",
        ),
        (
            ["--set", "envoyProxy.metrics.enabled=true", "--set", "envoyProxy.metrics.port=8080"],
            "envoyProxy.metrics.port (8080) must differ from envoyProxy.service.port (8080)",
        ),
        (
            ["--set", "envoyProxy.metrics.enabled=true", "--set", "envoyProxy.metrics.port=9901"],
            "envoyProxy.metrics.port (9901) must differ from envoyProxy.adminPort (9901)",
        ),
    ],
    ids=["servicemonitor-with-metrics-disabled", "port-matches-proxy", "port-matches-admin"],
)
def test_envoy_metrics_validation_rejects_misconfiguration(bad_args: list[str], expected_error: str) -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the chart")
    result = subprocess.run(
        ["helm", "template", "nemo-helix", str(HELM_DIR), "--set", "platformConfig.auth.enabled=true", *bad_args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    assert expected_error in result.stderr


def test_envoy_servicemonitor_with_config_override_handles_admin_and_custom_metrics_ports() -> None:
    override_args = ["-f", str(HELM_DIR / "ci/22-envoy-config-override.yaml")]

    # With configOverride + exposeAdminPort=true, ServiceMonitor keeps scraping the admin port
    # and does not expose an unused metrics port on the Service or Deployment.
    admin_objects = _render_chart(
        *override_args,
        "--set",
        "envoyProxy.serviceMonitor.enabled=true",
        "--set",
        "envoyProxy.service.exposeAdminPort=true",
    )
    admin_sm = next(obj for obj in admin_objects if obj["kind"] == "ServiceMonitor")
    assert admin_sm["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"] == "nhx-envoy"
    assert admin_sm["spec"]["endpoints"] == [
        {"port": "admin", "path": "/stats/prometheus", "interval": "30s", "scheme": "http"}
    ]
    admin_svc = next(
        obj for obj in admin_objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy")
    )
    assert {port["name"] for port in admin_svc["spec"]["ports"]} == {"proxy", "admin"}
    assert not any(
        obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy-metrics") for obj in admin_objects
    )

    # With configOverride + explicit envoyProxy.metrics.enabled=true, ServiceMonitor targets the metrics Service.
    metrics_objects = _render_chart(
        *override_args,
        "--set",
        "envoyProxy.serviceMonitor.enabled=true",
        "--set",
        "envoyProxy.metrics.enabled=true",
    )
    metrics_sm = next(obj for obj in metrics_objects if obj["kind"] == "ServiceMonitor")
    assert metrics_sm["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"] == "nhx-envoy-metrics"
    assert metrics_sm["spec"]["endpoints"] == [
        {"port": "metrics", "path": "/stats/prometheus", "interval": "30s", "scheme": "http"}
    ]
    main_svc = next(
        obj for obj in metrics_objects if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy")
    )
    assert {port["name"] for port in main_svc["spec"]["ports"]} == {"proxy"}
    metrics_svc = next(
        obj
        for obj in metrics_objects
        if obj["kind"] == "Service" and obj["metadata"]["name"].endswith("-envoy-metrics")
    )
    assert metrics_svc["spec"]["type"] == "ClusterIP"
    assert {port["name"]: port["port"] for port in metrics_svc["spec"]["ports"]} == {"metrics": 9902}

    # With configOverride + serviceMonitor=true and neither metrics.enabled=true nor exposeAdminPort=true, fail fast.
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the chart")
    result = subprocess.run(
        [
            "helm",
            "template",
            "nemo-helix",
            str(HELM_DIR),
            *override_args,
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    assert "envoyProxy.serviceMonitor.enabled with envoyProxy.configOverride requires" in result.stderr
