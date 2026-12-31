# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "k8s/helm"
VAP_API_VERSION = "admissionregistration.k8s.io/v1/ValidatingAdmissionPolicy"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required")

WORKLOAD_AUTH_ARGS = [
    "--set",
    "platformConfig.auth.enabled=true",
    "--set",
    "platformConfig.auth.oidc.workload.client_id=helix-workload",
    "--set",
    "platformConfig.platform.base_url=https://helix.example.com",
]


def render(*args: str, namespace: str = "helix") -> list[dict]:
    result = subprocess.run(
        [
            "helm",
            "template",
            "customer",
            str(CHART),
            "-n",
            namespace,
            "--no-hooks",
            "--api-versions",
            VAP_API_VERSION,
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def network_policies(docs: list[dict]) -> dict[tuple[str | None, str], dict]:
    return {
        (doc["metadata"].get("namespace"), doc["metadata"]["name"]): doc
        for doc in docs
        if doc.get("kind") == "NetworkPolicy"
    }


def ingress_peers(policy: dict) -> list[dict]:
    return [peer for rule in policy["spec"].get("ingress", []) for peer in rule.get("from", [])]


def egress_peers(policy: dict) -> list[dict]:
    return [peer for rule in policy["spec"].get("egress", []) for peer in rule.get("to", [])]


def test_opt_in_network_policies_are_disabled_by_default() -> None:
    policies = network_policies(render())
    assert policies == {}


def test_single_namespace_defaults_render_core_and_workload_policies() -> None:
    policies = network_policies(render("--set", "networkPolicies.enabled=true"))

    assert set(policies) == {
        (None, "customer-nemo-helix-api-ingress"),
        (None, "customer-nemo-helix-postgres-ingress"),
        (None, "customer-nemo-helix-clickhouse-ingress"),
        (None, "customer-nemo-helix-core-controller-ingress"),
        (None, "customer-nemo-helix-jobs-egress"),
        (None, "customer-nemo-helix-deployments-ingress"),
        (None, "customer-nemo-helix-deployments-fabric-agents-ingress"),
        (None, "customer-nemo-helix-deployments-egress"),
    }

    api_selector = {
        "app.kubernetes.io/component": "nhx-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }

    # ClickHouse allows only API pods on HTTP (8123) and native (9000) ports.
    clickhouse = policies[(None, "customer-nemo-helix-clickhouse-ingress")]
    assert clickhouse["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "clickhouse"
    assert clickhouse["spec"]["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": api_selector}}],
            "ports": [{"protocol": "TCP", "port": 8123}, {"protocol": "TCP", "port": 9000}],
        }
    ]

    # Deployments ingress admits only API pods in the same namespace.
    dep_ingress = policies[(None, "customer-nemo-helix-deployments-ingress")]
    assert dep_ingress["spec"]["podSelector"] == {"matchLabels": {"managed-by": "nemo-deployments"}}
    assert dep_ingress["spec"]["ingress"] == [{"from": [{"podSelector": {"matchLabels": api_selector}}]}]

    # Without workload identity auth, jobs and deployments keep direct API connectivity.
    api_ingress = policies[(None, "customer-nemo-helix-api-ingress")]
    api_from = ingress_peers(api_ingress)
    assert {
        "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}}
    } in api_from
    assert {
        "podSelector": {
            "matchLabels": {
                "nhx.nvidia.com/managed-by": "models-controller",
                "nhx.nvidia.com/models-role": "puller",
            }
        }
    } in api_from
    assert {
        "podSelector": {
            "matchLabels": {
                "nhx.nvidia.com/managed-by": "models-controller",
                "nhx.nvidia.com/models-role": "server",
                "nhx.nvidia.com/lora-adapters": "true",
            }
        }
    } in api_from
    assert not any("namespaceSelector" in peer for peer in api_from)

    for name in ("customer-nemo-helix-jobs-egress", "customer-nemo-helix-deployments-egress"):
        assert {"podSelector": {"matchLabels": api_selector}} in egress_peers(policies[(None, name)])


def test_auth_without_workload_identity_renders_envoy_policy_and_keeps_direct_api() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "networkPolicies.api.sameReleasePods.enabled=false",
        )
    )

    assert (None, "customer-nemo-helix-envoy-ingress") in policies
    envoy = policies[(None, "customer-nemo-helix-envoy-ingress")]
    assert envoy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "nhx-envoy"
    assert envoy["spec"]["ingress"] == [
        {
            "from": [
                {
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/name": "nemo-helix",
                            "app.kubernetes.io/instance": "customer",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8080}],
        }
    ]

    # Even with sameReleasePods disabled, Envoy is still explicitly admitted to API.
    api_from = ingress_peers(policies[(None, "customer-nemo-helix-api-ingress")])
    assert {
        "podSelector": {
            "matchLabels": {
                "app.kubernetes.io/component": "nhx-envoy",
                "app.kubernetes.io/name": "nemo-helix",
                "app.kubernetes.io/instance": "customer",
            }
        }
    } in api_from
    # Legacy auth without workload identity still keeps direct workload access.
    assert {
        "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}}
    } in api_from


def test_workload_identity_auth_blocks_direct_workload_to_api_traffic() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            *WORKLOAD_AUTH_ARGS,
        )
    )

    api_selector = {
        "app.kubernetes.io/component": "nhx-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }

    # API ingress denies managed jobs, model pullers, model adapters, and builder steps.
    api_from = ingress_peers(policies[(None, "customer-nemo-helix-api-ingress")])
    for peer in api_from:
        labels = peer.get("podSelector", {}).get("matchLabels", {})
        assert labels.get("app") != "nemo-job"
        assert labels.get("nhx.nvidia.com/managed-by") != "models-controller"
        assert "namespaceSelector" not in peer

    # Envoy and same-release control plane pods remain admitted.
    assert {
        "podSelector": {
            "matchLabels": {
                "app.kubernetes.io/component": "nhx-envoy",
                "app.kubernetes.io/name": "nemo-helix",
                "app.kubernetes.io/instance": "customer",
            }
        }
    } in api_from

    # Workload egress policies omit direct platformApi egress.
    for key in (
        (None, "customer-nemo-helix-jobs-egress"),
        (None, "customer-nemo-helix-deployments-egress"),
        ("helix-builds", "customer-nemo-helix-builder-steps-egress"),
    ):
        for peer in egress_peers(policies[key]):
            assert peer.get("podSelector", {}).get("matchLabels") != api_selector

    # API can still reach managed deployments for inbound invoke/inference proxying.
    dep_ingress = policies[(None, "customer-nemo-helix-deployments-ingress")]
    assert {"podSelector": {"matchLabels": api_selector}} in ingress_peers(dep_ingress)


def test_workload_identity_direct_api_can_be_explicitly_overridden() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "networkPolicies.api.managedJobs.enabled=true",
            "--set",
            "networkPolicies.jobs.platformApi.enabled=true",
            *WORKLOAD_AUTH_ARGS,
        )
    )

    api_selector = {
        "app.kubernetes.io/component": "nhx-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }
    assert {
        "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}}
    } in ingress_peers(policies[(None, "customer-nemo-helix-api-ingress")])
    assert {"podSelector": {"matchLabels": api_selector}} in egress_peers(
        policies[(None, "customer-nemo-helix-jobs-egress")]
    )


def test_shared_tls_endpoint_applies_to_all_workload_egress_policies() -> None:
    tls_endpoint = {
        "enabled": True,
        "peers": [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}},
                "podSelector": {"matchLabels": {"app.kubernetes.io/component": "controller"}},
            }
        ],
        "ipBlocks": [{"cidr": "10.20.30.40/32"}],
        "ports": [{"protocol": "TCP", "port": 443}],
    }
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set-json",
            "networkPolicies.tlsEndpoint=" + json.dumps(tls_endpoint),
            "--set-json",
            'networkPolicies.builder.controlStep.kubernetesApi.ipBlocks=[{"cidr":"10.96.0.1/32"}]',
            *WORKLOAD_AUTH_ARGS,
        )
    )

    expected_rule = {
        "to": [
            tls_endpoint["peers"][0],
            {"ipBlock": {"cidr": "10.20.30.40/32"}},
        ],
        "ports": [{"protocol": "TCP", "port": 443}],
    }
    for key in (
        (None, "customer-nemo-helix-jobs-egress"),
        (None, "customer-nemo-helix-deployments-egress"),
        ("helix-builds", "customer-nemo-helix-builder-steps-egress"),
        ("helix-builds", "customer-nemo-helix-builder-control-egress"),
    ):
        assert expected_rule in policies[key]["spec"]["egress"]

    # Untrusted Kaniko sandboxes must NOT receive the platform TLS endpoint rule.
    assert expected_rule not in policies[("helix-builds", "customer-nemo-helix-builder-sandbox")]["spec"]["egress"]


def test_multi_namespace_jobs_and_deployments_render_cross_namespace_rules() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set-json",
            'networkPolicies.jobs.extraNamespaces=["jobs-a","helix","jobs-a","jobs-b"]',
            "--set-json",
            'networkPolicies.deployments.extraNamespaces=["agents-ns"]',
            namespace="helix",
        )
    )

    api_selector = {
        "app.kubernetes.io/component": "nhx-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }
    release_ns_selector = {"matchLabels": {"kubernetes.io/metadata.name": "helix"}}

    # Jobs egress rendered once per unique namespace.
    for ns in (None, "jobs-a", "jobs-b"):
        policy = policies[(ns, "customer-nemo-helix-jobs-egress")]
        peers = egress_peers(policy)
        if ns is None:
            assert {"podSelector": {"matchLabels": api_selector}} in peers
        else:
            assert {"namespaceSelector": release_ns_selector, "podSelector": {"matchLabels": api_selector}} in peers

    # Deployments ingress & egress rendered in both release namespace and extra namespace.
    dep_in_extra = policies[("agents-ns", "customer-nemo-helix-deployments-ingress")]
    assert dep_in_extra["spec"]["ingress"] == [
        {"from": [{"namespaceSelector": release_ns_selector, "podSelector": {"matchLabels": api_selector}}]}
    ]
    dep_eg_extra = policies[("agents-ns", "customer-nemo-helix-deployments-egress")]
    assert {"namespaceSelector": release_ns_selector, "podSelector": {"matchLabels": api_selector}} in egress_peers(
        dep_eg_extra
    )

    # API ingress admits jobs and model pullers/adapters from the extra namespaces (when workload auth is off).
    api_from = ingress_peers(policies[(None, "customer-nemo-helix-api-ingress")])
    for extra_job_ns in ("jobs-a", "jobs-b"):
        assert {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": extra_job_ns}},
            "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}},
        } in api_from
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "agents-ns"}},
        "podSelector": {
            "matchLabels": {
                "nhx.nvidia.com/managed-by": "models-controller",
                "nhx.nvidia.com/models-role": "puller",
            }
        },
    } in api_from
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "agents-ns"}},
        "podSelector": {
            "matchLabels": {
                "nhx.nvidia.com/managed-by": "models-controller",
                "nhx.nvidia.com/models-role": "server",
                "nhx.nvidia.com/lora-adapters": "true",
            }
        },
    } in api_from


def test_builder_namespace_isolates_kaniko_sandboxes_and_steps() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set",
            "builder.namespace=custom-builds",
            "--set",
            "builder.devRegistry.enabled=true",
            "--set",
            "builder.devRegistry.password=secret",
            namespace="helix",
        )
    )

    # Kaniko sandbox policy: default-deny ingress, public egress + devRegistry only (no cluster DNS, no API).
    sandbox = policies[("custom-builds", "customer-nemo-helix-builder-sandbox")]
    assert sandbox["spec"]["podSelector"] == {"matchLabels": {"nhx.nvidia.com/sandbox": "true"}}
    assert sandbox["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert "ingress" not in sandbox["spec"]
    sandbox_egress = sandbox["spec"]["egress"]
    assert not any(
        peer.get("podSelector", {}).get("matchLabels", {}).get("k8s-app") == "kube-dns"
        for rule in sandbox_egress
        for peer in rule.get("to", [])
    )
    dev_registry_rule = {
        "to": [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "helix"}},
                "podSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/component": "nhx-builder-registry",
                        "app.kubernetes.io/name": "nemo-helix",
                        "app.kubernetes.io/instance": "customer",
                    }
                },
            }
        ],
        "ports": [{"protocol": "TCP", "port": 5000}],
    }
    assert dev_registry_rule in sandbox_egress

    # Steps ingress: default-deny for all builder job steps.
    steps_in = policies[("custom-builds", "customer-nemo-helix-builder-steps-ingress")]
    assert steps_in["spec"]["podSelector"] == {
        "matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}
    }
    assert "ingress" not in steps_in["spec"]

    # Steps egress: targets fetch and push only (leaves `build` supervisor step unblocked for K8s API by default).
    steps_eg = policies[("custom-builds", "customer-nemo-helix-builder-steps-egress")]
    assert steps_eg["spec"]["podSelector"]["matchExpressions"] == [
        {"key": "nhx.nvidia.com/job_step_name", "operator": "In", "values": ["fetch", "push"]}
    ]
    assert dev_registry_rule in steps_eg["spec"]["egress"]
    assert ("custom-builds", "customer-nemo-helix-builder-control-egress") not in policies


def test_clickhouse_policy_omitted_when_external_or_disabled() -> None:
    disabled = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "networkPolicies.clickhouse.enabled=false",
        )
    )
    assert (None, "customer-nemo-helix-clickhouse-ingress") not in disabled

    external = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "-f",
            str(CHART / "ci/24-external-clickhouse.yaml"),
        )
    )
    assert (None, "customer-nemo-helix-clickhouse-ingress") not in external


def test_tls_endpoint_disabled_suppresses_rule_even_when_configured() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "networkPolicies.tlsEndpoint.enabled=false",
            "--set-json",
            'networkPolicies.tlsEndpoint.ipBlocks=[{"cidr":"10.20.30.40/32"}]',
        )
    )
    for name in ("customer-nemo-helix-jobs-egress", "customer-nemo-helix-deployments-egress"):
        assert not any(
            peer.get("ipBlock") == {"cidr": "10.20.30.40/32"} for peer in egress_peers(policies[(None, name)])
        )


def test_multi_namespace_with_workload_identity_blocks_direct_api_in_every_namespace() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set-json",
            'networkPolicies.jobs.extraNamespaces=["jobs-ns"]',
            "--set-json",
            'networkPolicies.deployments.extraNamespaces=["agents-ns"]',
            "--set-json",
            'networkPolicies.tlsEndpoint.ipBlocks=[{"cidr":"10.20.30.40/32"}]',
            *WORKLOAD_AUTH_ARGS,
            namespace="helix",
        )
    )

    api_selector = {
        "app.kubernetes.io/component": "nhx-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }

    # API ingress denies cross-namespace jobs, model pullers, and model adapters under workload identity auth.
    assert not any(
        "namespaceSelector" in peer for peer in ingress_peers(policies[(None, "customer-nemo-helix-api-ingress")])
    )

    # Every workload egress policy in every namespace omits direct API egress and includes tlsEndpoint.
    for key in (
        (None, "customer-nemo-helix-jobs-egress"),
        ("jobs-ns", "customer-nemo-helix-jobs-egress"),
        (None, "customer-nemo-helix-deployments-egress"),
        ("agents-ns", "customer-nemo-helix-deployments-egress"),
    ):
        peers = egress_peers(policies[key])
        assert not any(peer.get("podSelector", {}).get("matchLabels") == api_selector for peer in peers)
        assert {"ipBlock": {"cidr": "10.20.30.40/32"}} in peers

    # API still has cross-namespace ingress to deployments in extra namespaces.
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "helix"}},
        "podSelector": {"matchLabels": api_selector},
    } in ingress_peers(policies[("agents-ns", "customer-nemo-helix-deployments-ingress")])


def test_custom_api_component_label_propagates_to_all_new_policies() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set-string",
            "api.componentLabel=legacy-api",
            namespace="helix",
        )
    )

    expected_api = {
        "app.kubernetes.io/component": "legacy-api",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }
    assert {"podSelector": {"matchLabels": expected_api}} in ingress_peers(
        policies[(None, "customer-nemo-helix-clickhouse-ingress")]
    )
    assert {"podSelector": {"matchLabels": expected_api}} in ingress_peers(
        policies[(None, "customer-nemo-helix-deployments-ingress")]
    )
    assert {"podSelector": {"matchLabels": expected_api}} in egress_peers(
        policies[(None, "customer-nemo-helix-deployments-egress")]
    )
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "helix"}},
        "podSelector": {"matchLabels": expected_api},
    } in egress_peers(policies[("helix-builds", "customer-nemo-helix-builder-steps-egress")])


def test_ipv6_opt_in_applies_to_deployments_and_builder_policies() -> None:
    v6_blocks = [{"cidr": "::/0", "except": ["fc00::/7"]}]
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set",
            "networking.ipFamilies[0]=IPv6",
            "--set-json",
            "networkPolicies.deployments.egress.externalEgress.ipv6IPBlocks=" + json.dumps(v6_blocks),
            "--set-json",
            "networkPolicies.builder.sandbox.externalEgress.ipv6IPBlocks=" + json.dumps(v6_blocks),
            "--set-json",
            "networkPolicies.builder.steps.externalEgress.ipv6IPBlocks=" + json.dumps(v6_blocks),
            namespace="helix",
        )
    )

    for key in (
        (None, "customer-nemo-helix-deployments-egress"),
        ("helix-builds", "customer-nemo-helix-builder-sandbox"),
        ("helix-builds", "customer-nemo-helix-builder-steps-egress"),
    ):
        assert {"ipBlock": v6_blocks[0]} in egress_peers(policies[key])


def test_jobs_extra_namespaces_rejects_builder_namespace_when_builder_enabled() -> None:
    for extra_args, build_ns in (
        ([], "helix-builds"),
        (["--set", "builder.namespace=custom-builds"], "custom-builds"),
    ):
        result = subprocess.run(
            [
                "helm",
                "template",
                "customer",
                str(CHART),
                "-n",
                "helix",
                "--no-hooks",
                "--api-versions",
                VAP_API_VERSION,
                "--set",
                "networkPolicies.enabled=true",
                "--set",
                "builder.enabled=true",
                "--set-json",
                f'networkPolicies.jobs.extraNamespaces=["jobs-ns","{build_ns}"]',
                *extra_args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert f"networkPolicies.jobs.extraNamespaces must not include builder.namespace ({build_ns})" in result.stderr

    # Other extra namespaces continue to work alongside builder.enabled=true.
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set-json",
            'networkPolicies.jobs.extraNamespaces=["jobs-ns"]',
            namespace="helix",
        )
    )
    assert ("jobs-ns", "customer-nemo-helix-jobs-egress") in policies
    assert ("helix-builds", "customer-nemo-helix-jobs-egress") not in policies
    assert ("helix-builds", "customer-nemo-helix-builder-steps-egress") in policies

    # When builder is disabled, the same namespace name is not reserved.
    no_builder = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "builder.enabled=false",
            "--set-json",
            'networkPolicies.jobs.extraNamespaces=["helix-builds"]',
            namespace="helix",
        )
    )
    assert ("helix-builds", "customer-nemo-helix-jobs-egress") in no_builder


def test_missing_new_policy_sections_in_reused_values_skip_cleanly() -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "builder.enabled=true",
            "--set",
            "networkPolicies.envoyProxy=null",
            "--set",
            "networkPolicies.deployments=null",
            "--set",
            "networkPolicies.clickhouse=null",
            "--set",
            "networkPolicies.builder=null",
            "--set",
            "networkPolicies.tlsEndpoint=null",
            namespace="helix",
        )
    )

    # Pre-existing policies still render, while missing sections are skipped without nil-deref errors.
    assert (None, "customer-nemo-helix-api-ingress") in policies
    assert (None, "customer-nemo-helix-jobs-egress") in policies
    for omitted in (
        (None, "customer-nemo-helix-envoy-ingress"),
        (None, "customer-nemo-helix-clickhouse-ingress"),
        (None, "customer-nemo-helix-deployments-ingress"),
        (None, "customer-nemo-helix-deployments-fabric-agents-ingress"),
        (None, "customer-nemo-helix-deployments-egress"),
        ("helix-builds", "customer-nemo-helix-builder-sandbox"),
        ("helix-builds", "customer-nemo-helix-builder-steps-ingress"),
        ("helix-builds", "customer-nemo-helix-builder-steps-egress"),
    ):
        assert omitted not in policies


def test_api_deployed_agents_ingress_is_scoped_and_workload_auth_aware() -> None:
    expected_selector = {
        "matchLabels": {"managed-by": "nemo-deployments"},
        "matchExpressions": [{"key": "nemo.agents/deployment", "operator": "Exists"}],
    }

    # Allowed by default (without workload identity auth), covering release and extra deployment namespaces.
    default_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set-json",
            'networkPolicies.deployments.extraNamespaces=["agents-ns"]',
            namespace="helix",
        )
    )
    api_from = ingress_peers(default_policies[(None, "customer-nemo-helix-api-ingress")])
    assert {"podSelector": expected_selector} in api_from
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "agents-ns"}},
        "podSelector": expected_selector,
    } in api_from
    # Never opens API ingress to arbitrary managed-by=nemo-deployments pods (plain model servers/sandboxes).
    assert {"podSelector": {"matchLabels": {"managed-by": "nemo-deployments"}}} not in api_from

    # Auto-disabled when workload identity auth is enabled.
    workload_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set-json",
            'networkPolicies.deployments.extraNamespaces=["agents-ns"]',
            *WORKLOAD_AUTH_ARGS,
            namespace="helix",
        )
    )
    workload_from = ingress_peers(workload_policies[(None, "customer-nemo-helix-api-ingress")])
    assert {"podSelector": expected_selector} not in workload_from
    assert not any("namespaceSelector" in peer for peer in workload_from)

    # Explicit override re-enables direct ingress under workload identity auth.
    override_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "networkPolicies.api.deployedAgents.enabled=true",
            *WORKLOAD_AUTH_ARGS,
            namespace="helix",
        )
    )
    assert {"podSelector": expected_selector} in ingress_peers(
        override_policies[(None, "customer-nemo-helix-api-ingress")]
    )


def test_long_fullname_preserves_distinct_network_policy_suffixes() -> None:
    long_fullname = "a" * 58
    docs = render(
        "--set",
        f"fullnameOverride={long_fullname}",
        "--set",
        "networkPolicies.enabled=true",
        "--set",
        "platformConfig.auth.enabled=true",
        "--set",
        "builder.enabled=true",
        "--set",
        "networkPolicies.builder.controlStep.enabled=true",
        namespace="helix",
    )

    np_keys = [
        (doc["metadata"].get("namespace"), doc["metadata"]["name"])
        for doc in docs
        if doc.get("kind") == "NetworkPolicy"
    ]
    # No two NetworkPolicies in the same namespace may collide after 63-char truncation.
    assert len(np_keys) == len(set(np_keys))
    for _, name in np_keys:
        assert len(name) <= 63
        assert not name.endswith("-")

    release_names = {name for ns, name in np_keys if ns is None}
    build_names = {name for ns, name in np_keys if ns == "helix-builds"}

    for suffix in (
        "-deployments-ingress",
        "-deployments-fabric-agents-ingress",
        "-deployments-egress",
        "-envoy-ingress",
        "-clickhouse-ingress",
    ):
        matches = [name for name in release_names if name.endswith(suffix)]
        assert len(matches) == 1, f"Expected exactly one release policy ending with {suffix}, got {release_names}"

    for suffix in ("-builder-sandbox", "-builder-steps-ingress", "-builder-steps-egress", "-builder-control-egress"):
        matches = [name for name in build_names if name.endswith(suffix)]
        assert len(matches) == 1, f"Expected exactly one build policy ending with {suffix}, got {build_names}"


def test_ci_workload_identity_example_wires_ingress_controller_to_envoy_and_tls_endpoint() -> None:
    policies = network_policies(
        render(
            "-f",
            str(CHART / "ci/39-network-policies-workload-identity-multins.yaml"),
            namespace="helix",
        )
    )

    ingress_controller_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/component": "controller"}},
    }

    # Workloads can reach the ingress controller on TLS :443.
    assert ingress_controller_peer in egress_peers(policies[(None, "customer-nemo-helix-jobs-egress")])
    assert ingress_controller_peer in egress_peers(policies[("helix-jobs", "customer-nemo-helix-jobs-egress")])

    # Envoy accepts forwarded traffic from the same ingress controller on TCP 8080.
    envoy_policy = policies[(None, "customer-nemo-helix-envoy-ingress")]
    assert any(
        ingress_controller_peer in rule.get("from", []) and {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        for rule in envoy_policy["spec"].get("ingress", [])
    )


def test_fabric_agents_ingress_allows_core_controller_in_release_and_extra_namespaces() -> None:
    controller_selector = {
        "app.kubernetes.io/component": "nhx-core-controller",
        "app.kubernetes.io/name": "nemo-helix",
        "app.kubernetes.io/instance": "customer",
    }
    expected_pod_selector = {
        "matchLabels": {
            "managed-by": "nemo-deployments",
            "nemo.agents/runtime": "fabric",
        }
    }

    # Single-namespace layout: release namespace admits core controller on TCP 8000 for Fabric pods only.
    single_ns = network_policies(render("--set", "networkPolicies.enabled=true", namespace="helix"))
    release_fabric = single_ns[(None, "customer-nemo-helix-deployments-fabric-agents-ingress")]
    assert release_fabric["spec"]["podSelector"] == expected_pod_selector
    assert release_fabric["spec"]["policyTypes"] == ["Ingress"]
    assert release_fabric["spec"]["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": controller_selector}}],
            "ports": [{"protocol": "TCP", "port": 8000}],
        }
    ]
    # Generic deployments-ingress still excludes the core controller (only API pods admitted).
    assert {"podSelector": {"matchLabels": controller_selector}} not in ingress_peers(
        single_ns[(None, "customer-nemo-helix-deployments-ingress")]
    )

    # Multi-namespace layout: both release namespace and extraNamespaces admit the core controller.
    multi_ns = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "networkPolicies.deployments.extraNamespaces={agents-ns}",
            namespace="helix",
        )
    )
    assert (None, "customer-nemo-helix-deployments-fabric-agents-ingress") in multi_ns
    extra_fabric = multi_ns[("agents-ns", "customer-nemo-helix-deployments-fabric-agents-ingress")]
    assert extra_fabric["spec"]["podSelector"] == expected_pod_selector
    assert extra_fabric["spec"]["ingress"] == [
        {
            "from": [
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "helix"}},
                    "podSelector": {"matchLabels": controller_selector},
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8000}],
        }
    ]

    # Port follows platformConfig.agents.deployments.container_port and can be overridden explicitly.
    from_platform_cfg = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.agents.deployments.container_port=8123",
            "--set",
            "core.controller.componentLabel=custom-controller",
            namespace="helix",
        )
    )
    custom_fabric = from_platform_cfg[(None, "customer-nemo-helix-deployments-fabric-agents-ingress")]
    assert custom_fabric["spec"]["ingress"] == [
        {
            "from": [
                {
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/component": "custom-controller",
                            "app.kubernetes.io/name": "nemo-helix",
                            "app.kubernetes.io/instance": "customer",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8123}],
        }
    ]

    explicit_port = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.agents.deployments.container_port=8123",
            "--set",
            "networkPolicies.deployments.ingress.coreController.port=9001",
            namespace="helix",
        )
    )
    assert explicit_port[(None, "customer-nemo-helix-deployments-fabric-agents-ingress")]["spec"]["ingress"][0][
        "ports"
    ] == [{"protocol": "TCP", "port": 9001}]

    # Omitted when explicitly disabled, when deployment ingress is disabled, or when core is disabled.
    for flag in (
        "networkPolicies.deployments.ingress.coreController.enabled=false",
        "networkPolicies.deployments.ingress.enabled=false",
        "core.enabled=false",
    ):
        disabled = network_policies(render("--set", "networkPolicies.enabled=true", "--set", flag, namespace="helix"))
        assert (None, "customer-nemo-helix-deployments-fabric-agents-ingress") not in disabled


def test_direct_bearer_ingress_admits_tls_endpoint_peers_to_api_without_envoy() -> None:
    fixture = CHART / "ci" / "40-network-policies-direct-bearer-ingress.yaml"
    policies = network_policies(render("-f", str(fixture), namespace="helix"))

    assert (None, "customer-nemo-helix-envoy-ingress") not in policies

    ingress_controller_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/component": "controller"}},
    }
    api_policy = policies[(None, "customer-nemo-helix-api-ingress")]
    assert any(
        ingress_controller_peer in rule.get("from", []) and {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        for rule in api_policy["spec"].get("ingress", [])
    )

    # Direct workload-to-API access stays closed because direct_bearer_ingress does not terminate TLS.
    api_from = ingress_peers(api_policy)
    assert {
        "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}}
    } not in api_from
    assert ingress_controller_peer in egress_peers(policies[(None, "customer-nemo-helix-jobs-egress")])
    assert ingress_controller_peer in egress_peers(policies[(None, "customer-nemo-helix-deployments-egress")])


def test_api_tls_endpoint_ingress_stays_closed_in_envoy_mode_and_honors_overrides() -> None:
    fixture = CHART / "ci" / "40-network-policies-direct-bearer-ingress.yaml"
    ingress_controller_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/component": "controller"}},
    }

    # In standard Envoy mode (direct_bearer_ingress=false), tlsEndpoint.peers must not bypass Envoy to API.
    envoy_mode = network_policies(
        render(
            "-f",
            str(fixture),
            "--set",
            "platformConfig.auth.direct_bearer_ingress=false",
            "--set",
            "envoyProxy.enabled=true",
            namespace="helix",
        )
    )
    assert (None, "customer-nemo-helix-envoy-ingress") in envoy_mode
    assert ingress_controller_peer not in ingress_peers(envoy_mode[(None, "customer-nemo-helix-api-ingress")])

    # Explicit opt-out suppresses the automatic tlsEndpoint rule even with direct_bearer_ingress=true.
    opted_out = network_policies(
        render("-f", str(fixture), "--set", "networkPolicies.api.tlsEndpoint.enabled=false", namespace="helix")
    )
    assert ingress_controller_peer not in ingress_peers(opted_out[(None, "customer-nemo-helix-api-ingress")])

    # Disabling top-level tlsEndpoint also suppresses API ingress admission.
    tls_disabled = network_policies(
        render("-f", str(fixture), "--set", "networkPolicies.tlsEndpoint.enabled=false", namespace="helix")
    )
    assert ingress_controller_peer not in ingress_peers(tls_disabled[(None, "customer-nemo-helix-api-ingress")])

    # External LB ipBlocks in tlsEndpoint are for workload egress only and must not be added to API ingress.
    ipblock_only = network_policies(
        render(
            "-f",
            str(fixture),
            "--set",
            "networkPolicies.tlsEndpoint.peers=null",
            "--set",
            "networkPolicies.tlsEndpoint.ipBlocks[0].cidr=10.20.30.40/32",
            namespace="helix",
        )
    )
    assert not any("ipBlock" in peer for peer in ingress_peers(ipblock_only[(None, "customer-nemo-helix-api-ingress")]))

    # Explicit opt-in admits tlsEndpoint.peers even when direct_bearer_ingress is false.
    explicit_opt_in = network_policies(
        render(
            "-f",
            str(fixture),
            "--set",
            "platformConfig.auth.direct_bearer_ingress=false",
            "--set",
            "networkPolicies.api.tlsEndpoint.enabled=true",
            namespace="helix",
        )
    )
    assert ingress_controller_peer in ingress_peers(explicit_opt_in[(None, "customer-nemo-helix-api-ingress")])

    # Cutover profile (direct_bearer_ingress=true with envoyProxy still enabled) admits both Envoy and tlsEndpoint.
    cutover = network_policies(render("-f", str(fixture), "--set", "envoyProxy.enabled=true", namespace="helix"))
    cutover_api_from = ingress_peers(cutover[(None, "customer-nemo-helix-api-ingress")])
    assert ingress_controller_peer in cutover_api_from
    assert ingress_controller_peer in ingress_peers(cutover[(None, "customer-nemo-helix-envoy-ingress")])
    assert {
        "podSelector": {
            "matchLabels": {
                "app.kubernetes.io/component": "nhx-envoy",
                "app.kubernetes.io/name": "nemo-helix",
                "app.kubernetes.io/instance": "customer",
            }
        }
    } in cutover_api_from


def test_envoy_tls_endpoint_ingress_auto_admits_peers_and_honors_overrides() -> None:
    fixture = CHART / "ci" / "39-network-policies-workload-identity-multins.yaml"
    ingress_controller_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/component": "controller"}},
    }

    # Standard Envoy mode auto-admits networkPolicies.tlsEndpoint.peers without envoyProxy.extraIngress.
    rendered = network_policies(render("-f", str(fixture), namespace="helix"))
    envoy_policy = rendered[(None, "customer-nemo-helix-envoy-ingress")]
    assert any(
        ingress_controller_peer in rule.get("from", []) and {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        for rule in envoy_policy["spec"].get("ingress", [])
    )
    # External LB ipBlocks in tlsEndpoint are for workload egress only and must not be added to Envoy ingress.
    assert not any("ipBlock" in peer for peer in ingress_peers(envoy_policy))

    # Explicit opt-out suppresses automatic tlsEndpoint ingress (for example when Envoy itself terminates TLS).
    opted_out = network_policies(
        render("-f", str(fixture), "--set", "networkPolicies.envoyProxy.tlsEndpoint.enabled=false", namespace="helix")
    )
    assert ingress_controller_peer not in ingress_peers(opted_out[(None, "customer-nemo-helix-envoy-ingress")])

    # Disabling top-level tlsEndpoint also suppresses Envoy ingress admission.
    tls_disabled = network_policies(
        render("-f", str(fixture), "--set", "networkPolicies.tlsEndpoint.enabled=false", namespace="helix")
    )
    assert ingress_controller_peer not in ingress_peers(tls_disabled[(None, "customer-nemo-helix-envoy-ingress")])


def test_jobs_opensandbox_egress_auto_enables_with_sandbox_cluster_capable() -> None:
    opensandbox_peer = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "opensandbox-system"}}}

    # Disabled by default when sandboxClusterCapable is false.
    default_policies = network_policies(render("--set", "networkPolicies.enabled=true", namespace="helix"))
    assert opensandbox_peer not in egress_peers(default_policies[(None, "customer-nemo-helix-jobs-egress")])

    # Auto-enabled when sandboxClusterCapable is true, targeting opensandbox.namespace on ports 80 and 8080.
    sandbox_policies = network_policies(
        render("--set", "networkPolicies.enabled=true", "--set", "sandboxClusterCapable=true", namespace="helix")
    )
    jobs_policy = sandbox_policies[(None, "customer-nemo-helix-jobs-egress")]
    assert any(
        opensandbox_peer in rule.get("to", [])
        and {"protocol": "TCP", "port": 80} in rule.get("ports", [])
        and {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        for rule in jobs_policy["spec"].get("egress", [])
    )

    # Also auto-enables via platformConfig.platform.sandbox_cluster_capable and honors custom namespace, selector, and ports.
    custom_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.platform.sandbox_cluster_capable=true",
            "--set",
            "opensandbox.namespace=custom-sandbox-ns",
            "--set",
            "opensandbox.domain=opensandbox-server.custom-sandbox-ns.svc.cluster.local",
            "--set",
            "opensandbox.sandboxNetworkPolicy.serverPodSelector.matchLabels.app=opensandbox-server",
            "--set-json",
            'networkPolicies.jobs.opensandbox.ports=[{"protocol":"TCP","port":9090}]',
            namespace="helix",
        )
    )
    custom_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "custom-sandbox-ns"}},
        "podSelector": {"matchLabels": {"app": "opensandbox-server"}},
    }
    assert any(
        custom_peer in rule.get("to", []) and rule.get("ports") == [{"protocol": "TCP", "port": 9090}]
        for rule in custom_policies[(None, "customer-nemo-helix-jobs-egress")]["spec"].get("egress", [])
    )

    # Explicit opt-out suppresses the automatic OpenSandbox egress rule.
    opted_out = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "sandboxClusterCapable=true",
            "--set",
            "networkPolicies.jobs.opensandbox.enabled=false",
            namespace="helix",
        )
    )
    assert opensandbox_peer not in egress_peers(opted_out[(None, "customer-nemo-helix-jobs-egress")])


@pytest.mark.parametrize(
    "route_args",
    [
        ["--set", "ingress.enabled=true"],
        ["--set", "httpRoute.enabled=true", "--set", "httpRoute.parentRefs[0].name=edge-gateway"],
        ["--set", "openshiftRoute.enabled=true"],
    ],
    ids=["ingress", "http-route", "openshift-route"],
)
def test_envoy_network_policy_fails_fast_when_route_enabled_without_gateway_peers(route_args: list[str]) -> None:
    base_args = [
        "helm",
        "template",
        "customer",
        str(CHART),
        "-n",
        "helix",
        "--no-hooks",
        "--api-versions",
        VAP_API_VERSION,
        "--set",
        "networkPolicies.enabled=true",
        "--set",
        "platformConfig.auth.enabled=true",
        *route_args,
    ]
    # Upgrading with a chart-managed route pointing at Envoy and no gateway peers must fail fast
    # rather than silently isolating Envoy from the external Ingress/Gateway controller.
    result = subprocess.run(base_args, capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode != 0
    assert "no external gateway peers are configured" in result.stderr

    # Configuring only tlsEndpoint.ipBlocks (egress-only) still does not admit an ingress controller to Envoy.
    ipblock_only = subprocess.run(
        [*base_args, "--set-json", 'networkPolicies.tlsEndpoint.ipBlocks=[{"cidr":"10.20.30.40/32"}]'],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert ipblock_only.returncode != 0
    assert "no external gateway peers are configured" in ipblock_only.stderr

    # Disabling envoyProxy.tlsEndpoint when tlsEndpoint.peers is the only peer source also fails fast.
    disabled_envoy_tls = subprocess.run(
        [
            *base_args,
            "--set-json",
            'networkPolicies.tlsEndpoint.peers=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"ingress-nginx"}},"podSelector":{"matchLabels":{"app.kubernetes.io/component":"controller"}}}]',
            "--set",
            "networkPolicies.envoyProxy.tlsEndpoint.enabled=false",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert disabled_envoy_tls.returncode != 0
    assert "no external gateway peers are configured" in disabled_envoy_tls.stderr

    # Supplying a controller in another namespace via tlsEndpoint.peers satisfies the check and admits it on TCP 8080.
    cross_ns_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gateway-system"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "envoy-gateway"}},
    }
    via_tls_endpoint = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set-json",
            "networkPolicies.tlsEndpoint.peers=" + json.dumps([cross_ns_peer]),
            *route_args,
            namespace="helix",
        )
    )
    envoy_policy = via_tls_endpoint[(None, "customer-nemo-helix-envoy-ingress")]
    assert any(
        cross_ns_peer in rule.get("from", []) and {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        for rule in envoy_policy["spec"]["ingress"]
    )

    # Supplying an explicit extraIngress rule for a controller in another namespace also satisfies the check.
    extra_ingress_rule = {
        "from": [cross_ns_peer],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }
    via_extra_ingress = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set-json",
            "networkPolicies.envoyProxy.extraIngress=" + json.dumps([extra_ingress_rule]),
            *route_args,
            namespace="helix",
        )
    )
    assert extra_ingress_rule in via_extra_ingress[(None, "customer-nemo-helix-envoy-ingress")]["spec"]["ingress"]

    # Explicitly disabling Envoy ingress isolation also lets the upgrade proceed without an Envoy NetworkPolicy.
    opted_out = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "networkPolicies.envoyProxy.enabled=false",
            *route_args,
            namespace="helix",
        )
    )
    assert (None, "customer-nemo-helix-envoy-ingress") not in opted_out


@pytest.mark.parametrize(
    "route_args",
    [
        [
            "--set",
            "ingress.enabled=true",
            "--set-json",
            'ingress.hosts=[{"name":"helix.example.com","paths":[{"path":"/","pathType":"Prefix","service":"custom-gateway","port":"8080"}]}]',
        ],
        [
            "--set",
            "ingress.enabled=true",
            "--set",
            "ingress.defaultHost=helix.example.com",
            "--set-json",
            'ingress.hosts=[{"name":"","paths":[{"path":"/","pathType":"Prefix","service":"{{ include \\"nhx-api.api-servicename\\" . }}","port":"8080"}]},{"name":"unused","paths":[{"path":"/","pathType":"Prefix","service":"{{ include \\"nhx-envoy.servicename\\" . }}","port":"8080"}]}]',
        ],
        [
            "--set",
            "httpRoute.enabled=true",
            "--set",
            "httpRoute.parentRefs[0].name=edge-gateway",
            "--set-json",
            'httpRoute.pathRules=[{"matches":[{"path":"/","type":"PathPrefix"}],"backends":[{"service":"custom-gateway","port":"8080"}]}]',
        ],
        [
            "--set",
            "openshiftRoute.enabled=true",
            "--set",
            "openshiftRoute.service=custom-gateway",
        ],
    ],
    ids=[
        "ingress-custom-backend",
        "ingress-default-host-api-backend",
        "http-route-custom-backend",
        "openshift-route-custom-backend",
    ],
)
def test_envoy_network_policy_allows_routes_targeting_non_envoy_backends_without_gateway_peers(
    route_args: list[str],
) -> None:
    policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            *route_args,
            namespace="helix",
        )
    )
    assert (None, "customer-nemo-helix-envoy-ingress") in policies


def test_envoy_network_policy_covers_readonly_metrics_when_servicemonitor_enabled() -> None:
    # Default (serviceMonitor disabled): no metrics rule and no admin port rule.
    default_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            namespace="helix",
        )
    )
    default_envoy = default_policies[(None, "customer-nemo-helix-envoy-ingress")]
    default_ports = {p["port"] for rule in default_envoy["spec"]["ingress"] for p in rule.get("ports", [])}
    assert default_ports == {8080}

    # Enabling envoyProxy.serviceMonitor automatically opens the dedicated read-only metrics port (9902)
    # to in-cluster pods across namespaces (not external/non-pod sources), while keeping admin port 9901 closed.
    sm_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            namespace="helix",
        )
    )
    sm_envoy = sm_policies[(None, "customer-nemo-helix-envoy-ingress")]
    assert {"from": [{"namespaceSelector": {}}], "ports": [{"protocol": "TCP", "port": 9902}]} in sm_envoy["spec"][
        "ingress"
    ]
    assert {"ports": [{"protocol": "TCP", "port": 9902}]} not in sm_envoy["spec"]["ingress"]
    sm_ports = {p["port"] for rule in sm_envoy["spec"]["ingress"] for p in rule.get("ports", [])}
    assert 9901 not in sm_ports

    # Operators can restrict metrics scraping to specific Prometheus peers and customize the port.
    prom_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "prometheus"}},
    }
    scoped_policies = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            "--set",
            "envoyProxy.metrics.port=9910",
            "--set-json",
            "networkPolicies.envoyProxy.metrics.peers=" + json.dumps([prom_peer]),
            namespace="helix",
        )
    )
    scoped_envoy = scoped_policies[(None, "customer-nemo-helix-envoy-ingress")]
    assert {"from": [prom_peer], "ports": [{"protocol": "TCP", "port": 9910}]} in scoped_envoy["spec"]["ingress"]

    # Operators can disable the automatic metrics ingress rule explicitly.
    disabled_metrics = network_policies(
        render(
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "platformConfig.auth.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            "--set",
            "networkPolicies.envoyProxy.metrics.enabled=false",
            namespace="helix",
        )
    )
    disabled_ports = {
        p["port"]
        for rule in disabled_metrics[(None, "customer-nemo-helix-envoy-ingress")]["spec"]["ingress"]
        for p in rule.get("ports", [])
    }
    assert disabled_ports == {8080}

    # Custom configOverride + exposeAdminPort=true + serviceMonitor=true must not open admin port 9901
    # without explicit scraper peers; fail fast until peers are configured or metrics ingress is disabled.
    unrestricted_admin = subprocess.run(
        [
            "helm",
            "template",
            "customer",
            str(CHART),
            "-n",
            "helix",
            "--no-hooks",
            "--api-versions",
            VAP_API_VERSION,
            "-f",
            str(CHART / "ci/22-envoy-config-override.yaml"),
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            "--set",
            "envoyProxy.service.exposeAdminPort=true",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert unrestricted_admin.returncode != 0
    assert "will not open Envoy's admin port without explicit peers" in unrestricted_admin.stderr

    # With explicit metrics.peers configured, admin port 9901 is admitted only from those peers.
    override_policies = network_policies(
        render(
            "-f",
            str(CHART / "ci/22-envoy-config-override.yaml"),
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            "--set",
            "envoyProxy.service.exposeAdminPort=true",
            "--set-json",
            "networkPolicies.envoyProxy.metrics.peers=" + json.dumps([prom_peer]),
            namespace="helix",
        )
    )
    override_envoy = override_policies[(None, "customer-nemo-helix-envoy-ingress")]
    assert {"from": [prom_peer], "ports": [{"protocol": "TCP", "port": 9901}]} in override_envoy["spec"]["ingress"]
    assert {"ports": [{"protocol": "TCP", "port": 9901}]} not in override_envoy["spec"]["ingress"]

    # Explicitly disabling metrics ingress lets operators manage custom admin scrape rules via extraIngress.
    override_disabled = network_policies(
        render(
            "-f",
            str(CHART / "ci/22-envoy-config-override.yaml"),
            "--set",
            "networkPolicies.enabled=true",
            "--set",
            "envoyProxy.serviceMonitor.enabled=true",
            "--set",
            "envoyProxy.service.exposeAdminPort=true",
            "--set",
            "networkPolicies.envoyProxy.metrics.enabled=false",
            namespace="helix",
        )
    )
    override_disabled_ports = {
        p["port"]
        for rule in override_disabled[(None, "customer-nemo-helix-envoy-ingress")]["spec"]["ingress"]
        for p in rule.get("ports", [])
    }
    assert 9901 not in override_disabled_ports
