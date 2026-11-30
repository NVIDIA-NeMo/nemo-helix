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
    sockets = [
        envoy["admin"]["address"]["socket_address"],
        envoy["static_resources"]["listeners"][0]["address"]["socket_address"],
    ]
    for sock in sockets:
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


def test_egress_and_postgres_probes():
    docs = render("--set", "networkPolicies.enabled=true", "--set", "global.ipFamilies[0]=IPv6")
    policy = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-jobs-egress"))
    blocks = [peer["ipBlock"] for rule in policy["spec"]["egress"] for peer in rule.get("to", []) if "ipBlock" in peer]
    ipv6 = next(block for block in blocks if block["cidr"] == "::/0")
    assert {"fc00::/7", "fe80::/10", "::1/128"} <= set(ipv6["except"])
    pg = next(d for d in docs if d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("-postgres"))
    for probe in ("livenessProbe", "readinessProbe"):
        assert "/var/run/postgresql" in pg["spec"]["template"]["spec"]["containers"][0][probe]["exec"]["command"]


@pytest.mark.parametrize("policy", ["PreferDualStack", "RequireDualStack"])
@pytest.mark.parametrize("families", [[], ["IPv4"], ["IPv6"], ["IPv6", "IPv4"]])
def test_dual_policy_allocates_unspecified_secondary_and_resolves_both(policy, families):
    docs = render(
        *all_services_args(), "--set-json", "global=" + json.dumps({"ipFamilyPolicy": policy, "ipFamilies": families})
    )
    config_map = next(d for d in docs if d["kind"] == "ConfigMap" and "envoy.yaml" in d.get("data", {}))
    config = yaml.safe_load(config_map["data"]["envoy.yaml"])
    assert config["static_resources"]["clusters"][0]["dns_lookup_family"] == "ALL"
    assert config["static_resources"]["listeners"][0]["address"]["socket_address"]["address"] == "::"


def test_legacy_defaults_do_not_add_ipv6_external_egress():
    docs = render("--set", "networkPolicies.enabled=true")
    policy = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-jobs-egress"))
    blocks = [peer["ipBlock"] for rule in policy["spec"]["egress"] for peer in rule.get("to", []) if "ipBlock" in peer]
    assert all(":" not in block["cidr"] for block in blocks)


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


def test_dependency_smoke_postgres_ingress_allows_dedicated_probe():
    docs = render("-f", str(CHART.parents[1] / "e2e/k8s/values/ip-family-smoke.yaml"))
    policy = next(
        d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"].endswith("-postgres-ingress")
    )
    assert {
        "from": [{"podSelector": {"matchLabels": {"nhx.nvidia.com/ip-family-probe": "true"}}}],
        "ports": [{"protocol": "TCP", "port": 5432}],
    } in policy["spec"]["ingress"]


def test_explicit_bind_override_is_preserved():
    docs = render("-f", str(CHART / "ci/29-ipv6.yaml"), "--set", "platformConfig.service.host=2001:db8::5")
    for doc in docs:
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in {
            "test-nemo-helix-api",
            "test-nemo-helix-core-controller",
        }:
            assert "--host=2001:db8::5" in doc["spec"]["template"]["spec"]["containers"][0]["args"]
