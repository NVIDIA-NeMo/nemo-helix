# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "k8s/helm"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required")


def render(*args: str) -> list[dict]:
    result = subprocess.run(
        ["helm", "template", "test", str(CHART), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def all_services_args() -> list[str]:
    return [
        "--set",
        "platformConfig.auth.enabled=true",
        "--set",
        "builder.enabled=true",
        "--set",
        "builder.devRegistry.enabled=true",
        "--set",
        "builder.devRegistry.password=test",
    ]


@pytest.mark.parametrize(
    ("profile", "families", "policy", "bind", "dns"),
    [
        ("28-ipv4", ["IPv4"], "SingleStack", "0.0.0.0", "V4_ONLY"),
        ("29-ipv6", ["IPv6"], "SingleStack", "::", "V6_ONLY"),
        ("30-dual-stack", ["IPv4", "IPv6"], "RequireDualStack", "::", "ALL"),
    ],
)
def test_every_service_and_listener(profile, families, policy, bind, dns):
    docs = render("-f", str(CHART / "ci" / f"{profile}.yaml"))
    services = [d for d in docs if d["kind"] == "Service"]
    assert len(services) == 6
    for service in services:
        assert service["spec"]["ipFamilyPolicy"] == policy
        assert service["spec"]["ipFamilies"] == families
    envoy_map = next(d for d in docs if d["kind"] == "ConfigMap" and "envoy.yaml" in d.get("data", {}))
    envoy = yaml.safe_load(envoy_map["data"]["envoy.yaml"])
    admin = envoy["admin"]["address"]["socket_address"]
    assert admin["address"] == ("::1" if "IPv6" in families else "127.0.0.1")
    assert not admin.get("ipv4_compat")
    sock = envoy["static_resources"]["listeners"][0]["address"]["socket_address"]
    assert sock["address"] == bind
    assert sock.get("ipv4_compat", False) == ("IPv6" in families)
    assert envoy["static_resources"]["clusters"][0]["dns_lookup_family"] == dns
    for doc in docs:
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in {
            "test-nemo-helix-api",
            "test-nemo-helix-core-controller",
        }:
            assert f"--host={bind}" in doc["spec"]["template"]["spec"]["containers"][0]["args"]


@pytest.mark.parametrize("legacy_args", [[], ["--set", "global=null"]])
def test_defaults_preserve_service_allocation_and_bind(legacy_args):
    docs = render(*all_services_args(), *legacy_args)
    for doc in docs:
        if doc["kind"] == "Service":
            assert "ipFamilyPolicy" not in doc["spec"]
            assert "ipFamilies" not in doc["spec"]
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "test-nemo-helix-api")
    assert "--host=0.0.0.0" in deployment["spec"]["template"]["spec"]["containers"][0]["args"]


@pytest.mark.parametrize(
    "settings",
    [
        '{"ipFamilyPolicy":"invalid"}',
        '{"ipFamilies":["IPv7"]}',
        '{"ipFamilies":["IPv6","IPv6"]}',
        '{"ipFamilies":"IPv6"}',
        '{"ipFamilyPolicy":"SingleStack","ipFamilies":["IPv4","IPv6"]}',
        '{"ipFamilies":["IPv4","IPv6","IPv4"]}',
        '{"ipFamilies":["IPv4","IPv6"]}',
    ],
)
def test_invalid_global_settings_rejected(settings):
    result = subprocess.run(
        ["helm", "template", "test", str(CHART), "--set-json", f"global={settings}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "global" in result.stderr or "SingleStack" in result.stderr or "RequireDualStack" in result.stderr


@pytest.mark.parametrize("host", ["2001:db8::1", "[2001:db8::1]"])
def test_external_clickhouse_ipv6_url(host):
    docs = render(
        "--set",
        "clickhouse.enabled=false",
        "--set-string",
        f"externalClickhouse.host={host}",
        "--set",
        "externalClickhouse.existingSecret=external",
        "--set",
        "externalClickhouse.existingSecretPasswordKey=password",
    )
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "test-nemo-helix-api")
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    assert any(e.get("value") == "http://[2001:db8::1]:8123" for e in env)


def test_ipv6_postgres_probes_use_local_socket():
    docs = render("--set", "global.ipFamilies[0]=IPv6")
    pg = next(d for d in docs if d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("-postgres"))
    for probe in ("livenessProbe", "readinessProbe"):
        assert "/var/run/postgresql" in pg["spec"]["template"]["spec"]["containers"][0][probe]["exec"]["command"]


def test_internal_gua_overlay_excludes_private_destinations():
    # This is a rendering contract only; the real-cluster lane tests enforcement
    # against reachable pod and Service destinations in these two ranges.
    root = CHART.parents[1]
    docs = render(
        "-f",
        str(root / "e2e/k8s/values/network-policies.yaml"),
        "-f",
        str(root / "e2e/k8s/values/ip-family-ipv6.yaml"),
        "-f",
        str(root / "e2e/k8s/values/ip-family-internal-gua.yaml"),
    )
    policy = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-jobs-egress"))
    blocks = [peer["ipBlock"] for rule in policy["spec"]["egress"] for peer in rule.get("to", []) if "ipBlock" in peer]
    ipv6 = next(block for block in blocks if block["cidr"] == "::/0")
    assert set(ipv6["except"]) == {
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
        "2001:db8:10:244::/56",
        "2001:db8:10:96::/112",
    }


@pytest.mark.parametrize("policy, families", [("PreferDualStack", []), ("RequireDualStack", ["IPv4"])])
def test_dual_policy_configures_both_families_but_only_prefer_enables_fallback(policy, families):
    docs = render(
        *all_services_args(), "--set-json", "global=" + json.dumps({"ipFamilyPolicy": policy, "ipFamilies": families})
    )
    configs = next(d["data"] for d in docs if "envoy.yaml" in d.get("data", {}))
    resources = yaml.safe_load(configs["envoy.yaml"])["static_resources"]
    assert resources["clusters"][0]["dns_lookup_family"] == "ALL"
    assert resources["listeners"][0]["address"]["socket_address"]["address"] == "::"
    prefer = policy == "PreferDualStack"
    assert ("envoy-ipv4.yaml" in configs) == prefer
    if prefer:
        v4 = yaml.safe_load(configs["envoy-ipv4.yaml"])
        assert v4["static_resources"]["listeners"][0]["address"]["socket_address"]["address"] == "0.0.0.0"
        assert v4["admin"]["address"]["socket_address"]["address"] == "127.0.0.1"
        assert v4["static_resources"]["clusters"][0]["dns_lookup_family"] == "V4_ONLY"
    for d in docs:
        if d["kind"] != "Deployment":
            continue
        container = d["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e for e in container.get("env") or []}
        if container["name"] in ("nhx-api", "nhx-core"):
            assert ("NHX_PREFER_DUAL_STACK" in env) == prefer
        if container["name"] == "envoy":
            assert ("POD_IPS" in env) == prefer
            if prefer:
                assert env["POD_IPS"]["valueFrom"]["fieldRef"]["fieldPath"] == "status.podIPs"
            for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
                assert "exec" in container[probe] and "httpGet" not in container[probe]


def test_local_admin_probe_rejects_unready_envoy(httpserver):
    httpserver.expect_request("/ready", method="GET").respond_with_data("not ready", status=503)
    docs = render(
        *all_services_args(),
        "--set",
        f"envoyProxy.adminPort={httpserver.port}",
        "--set",
        "envoyProxy.readinessProbe.httpGet.scheme=HTTP",
    )
    pod = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-envoy"))
    command = pod["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["exec"]["command"]
    result = subprocess.run(command, timeout=5, check=False)
    assert [request.path for request, _ in httpserver.log] == ["/ready"]
    assert result.returncode != 0


def test_custom_pod_ip_admin_http_probe_requires_migration():
    with pytest.raises(subprocess.CalledProcessError) as exc:
        render(*all_services_args(), "--set", "envoyProxy.startupProbe.httpGet.path=/custom-check")
    assert "container-local exec probe" in exc.value.stderr


def test_remote_admin_requires_explicit_opt_in():
    docs = render(*all_services_args(), "--set", "envoyProxy.service.exposeAdminPort=true")
    configs = next(d["data"] for d in docs if "envoy.yaml" in d.get("data", {}))
    assert yaml.safe_load(configs["envoy.yaml"])["admin"]["address"]["socket_address"]["address"] == "0.0.0.0"
    pod = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-envoy"))
    assert pod["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]["port"] == "admin"


@pytest.mark.parametrize(
    "family_args", [[], ["--set", "global.ipFamilies[0]=IPv6"], ["--set", "global.ipFamilyPolicy=PreferDualStack"]]
)
def test_service_family_does_not_expand_managed_job_allowlist(family_args):
    allowed = [{"cidr": "192.0.2.42/32"}]
    docs = render(
        "--set",
        "networkPolicies.enabled=true",
        "--set-json",
        "networkPolicies.jobs.externalEgress.ipBlocks=" + json.dumps(allowed),
        *family_args,
    )
    policy = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-jobs-egress"))
    blocks = [peer["ipBlock"] for rule in policy["spec"]["egress"] for peer in rule.get("to", []) if "ipBlock" in peer]
    assert blocks == allowed


def test_routable_private_ipv6_cidrs_can_be_excluded():
    blocks = [{"cidr": "::/0", "except": ["fc00::/7", "2001:db8:1234::/48"]}]
    docs = render(
        "--set",
        "networkPolicies.enabled=true",
        "--set",
        "global.ipFamilies[0]=IPv6",
        "--set-json",
        "networkPolicies.jobs.externalEgress.ipv6IPBlocks=" + json.dumps(blocks),
    )
    policy = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-jobs-egress"))
    assert any(peer.get("ipBlock") == blocks[0] for rule in policy["spec"]["egress"] for peer in rule.get("to", []))


def test_postgres_ingress_allows_dedicated_probe():
    values = CHART.parents[1] / "e2e/k8s/values"
    docs = render("-f", str(values / "network-policies.yaml"), "-f", str(values / "ip-family-probe.yaml"))
    policy = next(
        d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-postgres-ingress")
    )
    assert {
        "from": [{"podSelector": {"matchLabels": {"nhx.nvidia.com/ip-family-probe": "true"}}}],
        "ports": [{"protocol": "TCP", "port": 5432}],
    } in policy["spec"]["ingress"]


def test_explicit_bind_override_is_preserved():
    docs = render(
        "-f",
        str(CHART / "ci/29-ipv6.yaml"),
        "--set",
        "global.ipFamilyPolicy=PreferDualStack",
        "--set",
        "platformConfig.service.host=2001:db8::5",
    )
    for doc in docs:
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in {
            "test-nemo-helix-api",
            "test-nemo-helix-core-controller",
        }:
            container = doc["spec"]["template"]["spec"]["containers"][0]
            assert "--host=2001:db8::5" in container["args"]
            assert not any(e["name"] == "NHX_PREFER_DUAL_STACK" for e in container["env"])
