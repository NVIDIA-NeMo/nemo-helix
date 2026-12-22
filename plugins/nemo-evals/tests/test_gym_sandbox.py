# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for service-side sandboxed Gym execution.

Three things are covered: that a submitted target maps onto Gym's own configuration mechanism, that
a deployment which cannot sandbox refuses rather than falls back, and that a plaintext credential
cannot ride into user-supplied environment code.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from ipaddress import ip_address, ip_network
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sandboxed_gym.host.opensandbox as gym_host_opensandbox
from nemo_evals.api.schemas import AgentRef
from nemo_evals.config import EvaluatorConfig
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_compiler import _staged_fileset
from nemo_evals.jobs.agent_spec import (
    AgentEvalSpec,
    GymAgentSource,
    GymRunnerTarget,
    RegisteredAgentSource,
)
from nemo_evals.jobs.gym_sandbox import (
    ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY,
    SANDBOX_BACKEND_PROVIDER,
    CollectionTimeoutError,
    SandboxPlan,
    SandboxUnavailableError,
    SessionBackedGymRunner,
    collect_within,
    credential_shaped_env_vars,
    gym_global_config,
    has_staged_environment,
    require_fileset_environment_sandboxed,
    require_fileset_sandbox_storage_identity,
    resolve_sandbox_plan,
    rollout_parallelism,
    serve_config,
)
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesJobExecutionProfile,
    KubernetesJobExecutionProfileConfig,
    KubernetesJobStorageConfig,
)
from nhx_sandbox import harbor_opensandbox_services as opensandbox_services
from sandboxed_gym.host.models import PINNED_GYM_REVISION
from sandboxed_gym.runtime.gym_host_runtime import ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY


def target(**overrides: Any) -> GymRunnerTarget:
    fields: dict[str, Any] = {
        "agent": "simple_agent",
        "agent_config": "responses_api_agents/simple_agent/configs/simple_agent.yaml",
        "resources_server": "mcqa",
    }
    fields.update(overrides)
    source = GymAgentSource(
        component=fields.pop("agent"), config=fields.pop("agent_config"), instance=fields.pop("agent_ref_name", None)
    )
    return GymRunnerTarget(source=source, **fields)


@pytest.mark.parametrize(
    ("key", "value"), [("count_failure_classes_as_zero", ["agent_error"]), ("count_missing_rollouts_as_zero", True)]
)
def test_gym_target_rejects_aggregate_only_scoring_options(key, value) -> None:
    with pytest.raises(ValueError, match=key):
        target(hydra_params={key: value})


def capable_config(**overrides: Any) -> EvaluatorConfig:
    fields: dict[str, Any] = {
        "sandboxed_gym_default": True,
        "sandbox_cluster_capable": True,
        "sandbox_runtime_image": "registry.example.com/nhx-gym-runtime:1.0",
        "sandbox_job_storage_pvc_claim": "job-storage",
        "sandbox_policy_base_urls": ("https://integrate.api.nvidia.com/v1",),
    }
    fields.update(overrides)
    return EvaluatorConfig(**fields)


def capable_plan(**overrides) -> SandboxPlan:
    """The plan the compiler would resolve from a sandbox-capable deployment."""
    plan = resolve_sandbox_plan(capable_config(**overrides), target())
    assert plan is not None
    return plan


# --------------------------------------------------------------------------------------------
# Selection -> Gym config
# --------------------------------------------------------------------------------------------


def test_the_selection_becomes_config_paths_gym_resolves_itself() -> None:
    """The CLI's `--config`/`--model-type`/`--resources-server` are sugar over `config_paths`.

    Emitting the same paths means the sandboxed run loads the same configs, and means we never have
    to understand Gym's YAML schema -- Gym merges what it is handed and then loads these itself.
    """
    config = gym_global_config(target(model_type="openai_model"))

    assert config["config_paths"] == [
        "responses_api_agents/simple_agent/configs/simple_agent.yaml",
        "responses_api_models/openai_model/configs/openai_model.yaml",
        "resources_servers/mcqa/configs/mcqa.yaml",
    ]


def test_asset_paths_stay_relative_so_the_sandbox_resolves_them() -> None:
    # Gym searches NEMO_GYM_EXTRA_ROOTS, then cwd, then its install root. Resolving here would bake
    # in this process's filesystem, which is not the one the environment is mounted on.
    for path in gym_global_config(target())["config_paths"]:
        assert not path.startswith("/")


def test_a_name_slash_flavor_selector_picks_that_flavor() -> None:
    config = gym_global_config(target(resources_server="mcqa/variant"))

    assert "resources_servers/mcqa/configs/variant.yaml" in config["config_paths"]


def test_the_resources_server_binding_travels_as_data_not_a_hydra_string() -> None:
    # The CLI has to serialize this as `+a.b.c=value`; a config dict does not, so there is no
    # quoting grammar to get wrong.
    config = gym_global_config(target())

    assert config["simple_agent"]["responses_api_agents"]["simple_agent"]["resources_server"]["name"] == "mcqa"


def test_binding_is_omitted_for_self_contained_agents() -> None:
    assert "simple_agent" not in gym_global_config(target(bind_resources_server=False))


@pytest.mark.parametrize("agent_instance", ["simple_agent", "renamed_agent"])
def test_nested_agent_options_preserve_the_derived_resources_binding(agent_instance: str) -> None:
    config = gym_global_config(
        target(
            agent_ref_name=agent_instance,
            hydra_params={agent_instance: {"responses_api_agents": {"simple_agent": {"timeout": 120}}}},
        )
    )

    agent = config[agent_instance]["responses_api_agents"]["simple_agent"]
    assert agent["resources_server"]["name"] == "mcqa"
    assert agent["timeout"] == 120


def test_an_explicit_override_wins_over_the_derived_binding() -> None:
    # Match the CLI's leaf override precedence without replacing unrelated agent options.
    config = gym_global_config(
        target(
            hydra_params={
                "simple_agent": {
                    "responses_api_agents": {"simple_agent": {"resources_server": {"name": "custom"}, "timeout": 120}}
                }
            }
        )
    )

    agent = config["simple_agent"]["responses_api_agents"]["simple_agent"]
    assert agent["resources_server"]["name"] == "custom"
    assert agent["timeout"] == 120


@pytest.mark.parametrize("staged", [True, False])
def test_self_scoring_target_selects_only_agent_and_model(staged: bool) -> None:
    config = gym_global_config(
        GymRunnerTarget(
            source=GymAgentSource(component="self_scoring", config="agent.yaml"),
            environment=FilesetRef(root="default/self-scoring") if staged else None,
        )
    )
    model = "responses_api_models/inference_provider/configs/inference_provider.yaml"
    expected = {"config_paths": ["agent.yaml", model]}
    if staged:
        expected[ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY] = {
            "agent_instance": "self_scoring",
            "agent_config": "agent.yaml",
            "model_config": model,
        }
    assert config == expected


def test_custom_environment_carries_component_selection_for_host_composition() -> None:
    config = gym_global_config(
        target(
            environment=FilesetRef(root="default/custom-gym"),
            agent_ref_name="custom_agent",
        )
    )

    assert config["config_paths"][0] == "responses_api_agents/simple_agent/configs/simple_agent.yaml"
    assert config["_nhx_environment_component_selection"] == {
        "agent_instance": "custom_agent",
        "agent_config": "responses_api_agents/simple_agent/configs/simple_agent.yaml",
        "resources_server_instance": "mcqa",
        "resources_server_config": "resources_servers/mcqa/configs/mcqa.yaml",
        "model_config": "responses_api_models/inference_provider/configs/inference_provider.yaml",
    }
    assert config["custom_agent"]["responses_api_agents"]["simple_agent"]["resources_server"]["name"] == "mcqa"


def test_the_binding_is_keyed_on_the_agent_instance_without_an_environment_too() -> None:
    """Stock Gym renames instances, so this is not a FileSet-only concern.

    35 of Gym's 79 shipped agent configs key an instance differently from the component they
    configure -- ``rewoo_agent`` on ``langgraph_agent``, the ``anyswe_*`` family on ``anyswe_agent``.
    ``SessionBackedGymRunner`` stamps every row with ``agent_ref_name or agent`` whether or not a
    FileSet is staged, so keying the binding on the component would bind a resources server onto an
    instance nothing routes to and leave the one the rows ask for with no ``resources_server.name``.
    """
    config = gym_global_config(target(agent="langgraph_agent", agent_ref_name="rewoo_agent"))

    assert "langgraph_agent" not in config, "the component name must not key the binding on its own"
    assert config["rewoo_agent"]["responses_api_agents"]["langgraph_agent"]["resources_server"] == {
        "type": "resources_servers",
        "name": "mcqa",
    }


def test_custom_environment_omits_agent_config_when_the_package_supplies_the_agent() -> None:
    config = gym_global_config(
        target(
            environment=FilesetRef(root="default/custom-gym"),
            agent_config=None,
            agent_ref_name="custom_agent",
        )
    )

    assert "responses_api_agents/simple_agent/configs/simple_agent.yaml" not in config["config_paths"]
    assert config["_nhx_environment_component_selection"]["agent_config"] is None


def test_agent_config_is_required_without_an_environment_package() -> None:
    with pytest.raises(ValueError, match="source.config` is required"):
        target(agent_config=None)


def test_environment_fileset_rejects_file_fragments() -> None:
    with pytest.raises(ValueError, match="file fragment"):
        target(environment=FilesetRef(root="default/custom-gym#resources_servers/custom/app.py"))


def test_serve_config_takes_cluster_facts_from_the_deployment_not_the_job() -> None:
    payload = serve_config(target(), capable_plan(), job_id="job-7", sandbox_id="job-7")

    assert payload["sandbox"]["image"] == "registry.example.com/nhx-gym-runtime:1.0"
    assert payload["sandbox"]["environment_pvc_claim"] == "job-storage"
    assert payload["episode_broker"]["job_id"] == "job-7"
    # ...and the job's half is the environment selection, nothing else.
    assert payload["gym_global_config"]["config_paths"]


def test_serve_config_runs_wheels_v1_servers_on_the_image_gym_install() -> None:
    """Evaluator's wheels-v1 contract: the image provides Gym, the wheelhouse only the servers' extras.

    The host honours this only when the caller says so, because GRPO shares it and still
    documents vendoring the full closure.
    """
    assert serve_config(target(), capable_plan(), job_id="job-7", sandbox_id="job-7")["reuse_image_gym_install"] is True


def test_unset_runtime_image_uses_the_qualified_gym_host(monkeypatch: pytest.MonkeyPatch) -> None:
    qualified = "registry.example.com/nemo/nhx-gym-host:same-platform-tag"
    monkeypatch.setattr(
        "nemo_evals.jobs.gym_sandbox.get_qualified_image",
        lambda name: qualified if name == "nhx-gym-host" else "",
    )

    plan = resolve_sandbox_plan(capable_config(sandbox_runtime_image=None), target())

    assert plan is not None
    assert plan.runtime_image == qualified


def test_explicit_runtime_image_bypasses_qualification(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_qualification(name: str) -> str:
        raise AssertionError(f"explicit runtime override unexpectedly qualified {name}")

    monkeypatch.setattr("nemo_evals.jobs.gym_sandbox.get_qualified_image", unexpected_qualification)

    plan = resolve_sandbox_plan(capable_config(sandbox_runtime_image="registry.example.com/custom/host:1"), target())

    assert plan is not None
    assert plan.runtime_image == "registry.example.com/custom/host:1"


def test_sandbox_server_protocol_reaches_the_opensandbox_host_provider() -> None:
    plan = resolve_sandbox_plan(
        capable_config(),
        target(),
        sandbox_server_protocol="http",
    )

    assert plan is not None
    assert plan.host_provider_options == {"connection": {"protocol": "http"}}


@pytest.mark.parametrize("options", [{}, {"required_gym_revision": None}, {"required_gym_revision": "stale"}])
def test_worker_pins_opensandbox_revision_after_plan_round_trip(options, monkeypatch: pytest.MonkeyPatch) -> None:
    # A published service wheel can lack the pin or serialize a different one from the task image.
    with monkeypatch.context() as service:
        service.setattr("nemo_evals.jobs.gym_sandbox.gym_host_models", SimpleNamespace())
        serialized = capable_plan(sandbox_host_provider_options=options).serialized()

    plan = SandboxPlan.model_validate_json(serialized)
    payload = serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")
    assert payload["sandbox"]["host_provider_options"]["required_gym_revision"] == PINNED_GYM_REVISION
    assert plan.host_provider_options == options


def test_only_opensandbox_workers_require_revision_support(monkeypatch: pytest.MonkeyPatch) -> None:
    # The published nemo-sandboxed-gym 0.2.0 has no PINNED_GYM_REVISION.
    monkeypatch.setattr("nemo_evals.jobs.gym_sandbox.gym_host_models", SimpleNamespace(DEFAULT_HOST_TTL_S=14400))

    assert resolve_sandbox_plan(capable_config(sandboxed_gym_default=False), target()) is None
    docker = capable_plan(sandbox_host_provider="docker")
    payload = serve_config(target(), docker, job_id="job-1", sandbox_id="job-1")
    assert "required_gym_revision" not in payload["sandbox"]["host_provider_options"]

    plan = capable_plan(sandbox_host_provider_options={"required_gym_revision": "unverified"})
    with pytest.raises(SandboxUnavailableError, match="Upgrade the Gym task image"):
        serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")


def test_sandbox_server_protocol_does_not_change_the_docker_host_provider() -> None:
    plan = resolve_sandbox_plan(
        capable_config(
            sandbox_host_provider="docker",
            sandbox_host_provider_options={"root_dir": "/tmp/gym"},
        ),
        target(),
        sandbox_server_protocol="http",
    )

    assert plan is not None
    assert plan.host_provider_options == {"root_dir": "/tmp/gym"}


def test_agent_bundle_is_validated_and_only_opensandbox_hosts_accept_it() -> None:
    bundle = {"image": "nvcr.io/x/codex:1", "installer": "/install", "entrypoint": "bin/codex"}
    plan = capable_plan(sandbox_host_provider_options={"agent_bundle": bundle})
    assert plan.host_provider_options["agent_bundle"] == bundle
    # The host provider sends the bundle under the key the OpenSandbox extension reads.
    assert gym_host_opensandbox.AGENT_BUNDLE_EXTENSION_KEY == opensandbox_services.AGENT_BUNDLE_EXTENSION_KEY
    assert gym_host_opensandbox.INSTALLED_AGENT_DIR == opensandbox_services.INSTALLED_AGENT_DIR

    with pytest.raises(ValueError, match="entrypoint"):
        capable_plan(sandbox_host_provider_options={"agent_bundle": {**bundle, "entrypoint": "../codex"}})
    with pytest.raises(SandboxUnavailableError, match="opensandbox"):
        capable_plan(sandbox_host_provider="docker", sandbox_host_provider_options={"agent_bundle": bundle})


# --------------------------------------------------------------------------------------------
# Gates
# --------------------------------------------------------------------------------------------


def test_sandboxing_is_off_by_default() -> None:
    # An existing deployment has no OpenSandbox to provision against, so the default must not
    # change what it does today.
    assert resolve_sandbox_plan(EvaluatorConfig(), target()) is None


def test_fileset_environment_is_rejected_when_sandboxing_is_off() -> None:
    with pytest.raises(SandboxUnavailableError, match="require sandboxed execution"):
        require_fileset_environment_sandboxed(
            target(environment=FilesetRef(root="default/custom-gym")),
            EvaluatorConfig(),
        )


def test_fileset_environment_is_rejected_when_opensandbox_pvc_differs_from_job_storage() -> None:
    profile = KubernetesJobExecutionProfile(
        config=KubernetesJobExecutionProfileConfig(storage=KubernetesJobStorageConfig(pvc_name="jobs-pvc"))
    )

    with pytest.raises(SandboxUnavailableError, match="sandbox_job_storage_pvc_claim"):
        require_fileset_sandbox_storage_identity(
            target(environment=FilesetRef(root="default/custom-gym")),
            capable_config(),
            execution_profile=profile,
        )


def test_fileset_environment_skips_pvc_identity_for_docker_hosts() -> None:
    profile = KubernetesJobExecutionProfile(
        config=KubernetesJobExecutionProfileConfig(storage=KubernetesJobStorageConfig(pvc_name="jobs-pvc"))
    )
    require_fileset_sandbox_storage_identity(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_config(sandbox_host_provider="docker"),
        execution_profile=profile,
    )


def test_an_incapable_cluster_refuses_rather_than_running_colocated() -> None:
    """Falling back would run user environment code beside the job's credentials, unannounced."""
    config = capable_config(sandbox_cluster_capable=False)

    with pytest.raises(SandboxUnavailableError, match="sandbox_cluster_capable"):
        resolve_sandbox_plan(config, target())


def test_a_host_without_storage_cannot_be_provisioned() -> None:
    config = capable_config(sandbox_job_storage_pvc_claim=None)

    with pytest.raises(SandboxUnavailableError, match="sandbox_job_storage_pvc_claim"):
        resolve_sandbox_plan(config, target())


# --------------------------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["OPENAI_API_KEY", "NVIDIA_APIKEY", "HF_TOKEN", "DB_PASSWORD", "MY_SECRET", "SSH_PRIVATE_KEY"],
)
def test_credential_shaped_env_vars_are_recognised(name: str) -> None:
    assert credential_shaped_env_vars(target(env_vars={name: "x"})) == [name]


def test_ordinary_env_vars_are_left_alone() -> None:
    # `wmt_translation` needs WMT_TRANSLATION_COMET_PY_CACHE; refusing that would break a real
    # environment for no security gain.
    assert credential_shaped_env_vars(target(env_vars={"WMT_TRANSLATION_COMET_PY_CACHE": "/shared"})) == []


def test_a_plaintext_credential_blocks_a_sandboxed_run_and_names_the_route_out() -> None:
    """In sandboxed mode `env_vars` reaches a host running user-supplied environment code."""
    with pytest.raises(SandboxUnavailableError) as excinfo:
        resolve_sandbox_plan(capable_config(), target(env_vars={"OPENAI_API_KEY": "sk-real"}))

    message = str(excinfo.value)
    assert "OPENAI_API_KEY" in message
    assert "env_secrets" in message, "the message must name the supported alternative"
    assert "sk-real" not in message, "the refusal must not echo the credential it is protecting"


def test_the_same_credential_as_a_secret_ref_is_allowed() -> None:
    # The whole point of the gate: it blocks the plaintext route, not the capability.
    assert resolve_sandbox_plan(capable_config(), target(env_secrets={"OPENAI_API_KEY": "ws/openai"})) is not None


# --------------------------------------------------------------------------------------------
# Egress
#
# A sandboxed host denies everything but the broker, so what reaches the serve config is the whole
# of what the environment can talk to. The original wiring passed an empty allowlist and every test
# still passed, because a stubbed host needs no egress -- these exist so that cannot recur.
# --------------------------------------------------------------------------------------------


def test_the_model_endpoint_reaches_the_host_as_an_egress_allowance() -> None:
    payload = serve_config(target(), capable_plan(), job_id="job-1", sandbox_id="job-1")

    assert payload["policy_base_urls"] == ("https://integrate.api.nvidia.com/v1",)


def test_extra_destinations_are_parsed_into_host_and_port() -> None:
    plan = capable_plan(sandbox_egress_allow=("cache.internal:6379", "metrics.svc.cluster.local:9090"))

    rules = serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")["sandbox"]["network_policy"][
        "egress_allow"
    ]

    assert rules == [
        {"host": "cache.internal", "port": 6379},
        {"host": "metrics.svc.cluster.local", "port": 9090},
    ]


@pytest.mark.parametrize("entry", ["no-port", "host:", ":8080", "host:not-a-number"])
def test_a_malformed_egress_entry_is_refused_rather_than_skipped(entry: str) -> None:
    # Skipping it would grant less than the operator asked for, and the run would fail at a network
    # call with nothing pointing back at the typo.
    plan = capable_plan(sandbox_egress_allow=(entry,))

    with pytest.raises(SandboxUnavailableError, match="host:port"):
        serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")


def test_a_deployment_with_no_egress_at_all_is_refused() -> None:
    """The bug this pair of settings was added for.

    Without either, the host comes up healthy and then fails at the first rollout, because it has
    no route to a model -- a failure as far as possible from the setting that caused it.
    """
    config = capable_config(sandbox_policy_base_urls=(), sandbox_egress_allow=())

    with pytest.raises(SandboxUnavailableError, match="no route to a model"):
        resolve_sandbox_plan(config, target())


def test_egress_is_not_something_a_job_can_widen() -> None:
    # A submitted target must not be able to grant its own sandbox a destination; egress is
    # trusted-side policy, which is why it is read only from deployment config.
    hostile = target(hydra_params={"policy_base_urls": ["https://exfiltrate.example"]})

    payload = serve_config(hostile, capable_plan(), job_id="job-1", sandbox_id="job-1")

    assert payload["policy_base_urls"] == ("https://integrate.api.nvidia.com/v1",)


# --------------------------------------------------------------------------------------------
# The assembled host spec
#
# `serve_config` returns a dict; what matters is the `GymHostSpec` the orchestrator builds from it,
# because that is what a provider acts on. Asserting the dict alone is how the empty egress
# allowlist survived. These build the real spec.
# --------------------------------------------------------------------------------------------


def built_host_spec(
    plan: SandboxPlan,
    gym_target: GymRunnerTarget | None = None,
    *,
    persistent_storage_path: Path | None = None,
    sandbox_id: str = "job-9",
):
    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.config import BrokerEndpoint
    from sandboxed_gym.orchestrator import build_gym_host_spec

    payload = serve_config(
        gym_target or target(),
        plan,
        job_id="job-9",
        sandbox_id=sandbox_id,
        persistent_storage_path=persistent_storage_path,
    )
    broker = BrokerEndpoint(url="http://10.0.0.5:51234", host="10.0.0.5", port=51234, token="tok")
    return build_gym_host_spec(SandboxedGymServeConfig.model_validate(payload), broker)


def test_the_model_endpoint_and_broker_both_reach_the_built_spec() -> None:
    spec = built_host_spec(capable_plan(sandbox_egress_allow=("cache.internal:6379",)))

    assert {(rule.host, rule.port) for rule in spec.egress_allow} == {
        ("integrate.api.nvidia.com", 443),
        ("10.0.0.5", 51234),
        ("cache.internal", 6379),
    }


def test_the_environment_and_workspace_mounts_are_not_the_same_directory() -> None:
    """They share a PVC claim, so only the sub-path separates them.

    Equal sub-paths would mount one directory twice -- once read-only as the environment, once
    writable as the workspace -- letting a run modify the environment it is evaluating.
    """
    spec = built_host_spec(capable_plan())

    assert spec.environment_mount.read_only is True
    assert spec.workspace_mount.read_only is False
    assert spec.environment_mount.sub_path == "environment"
    assert spec.workspace_mount.sub_path == "workspace/job-9"


def test_custom_environment_uses_the_read_only_host_mount() -> None:
    spec = built_host_spec(
        capable_plan(),
        target(environment=FilesetRef(root="default/custom-gym")),
    )

    assert spec.bootstrap_env["NHX_ENVIRONMENT_PATH"] == "/job/environment"


def test_fileset_backed_docker_mounts_the_subprocess_persistent_storage(tmp_path: Path) -> None:
    persistent = tmp_path / "default" / "job-9" / "1" / "job-storage"
    persistent.mkdir(parents=True)
    plan = capable_plan(
        sandbox_host_provider="docker",
        sandbox_host_provider_options={"root_dir": "/ignored", "network": "nhx-test"},
    )

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        plan,
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    sandbox = payload["sandbox"]
    assert sandbox["host_provider_options"] == {
        "root_dir": str(persistent.parent),
        "network": "nhx-test",
    }
    assert (
        Path(sandbox["host_provider_options"]["root_dir"])
        / sandbox["environment_pvc_claim"]
        / sandbox["environment_sub_path"]
        == persistent / "environment"
    )
    assert (
        Path(sandbox["host_provider_options"]["root_dir"])
        / sandbox["workspace_pvc_claim"]
        / sandbox["workspace_sub_path"]
        == persistent / "workspace"
    )


def test_fileset_backed_docker_requires_the_trusted_persistent_storage_path() -> None:
    plan = capable_plan(sandbox_host_provider="docker")

    with pytest.raises(SandboxUnavailableError, match="persistent storage path"):
        serve_config(
            target(environment=FilesetRef(root="default/custom-gym")),
            plan,
            job_id="job-9",
            sandbox_id="job-9",
        )


# --------------------------------------------------------------------------------------------
# sandbox-backend host provider
# --------------------------------------------------------------------------------------------


def backend_plan(**overrides: Any) -> SandboxPlan:
    """The plan a deployment running Gym hosts on a registered sandbox backend resolves to."""
    fields: dict[str, Any] = {
        "sandbox_host_provider": "sandbox-backend",
        "sandbox_host_provider_options": {"backend": "managed", "platform_egress": True},
        "sandbox_job_storage_pvc_claim": None,
        "sandbox_job_mount_root": "/workspace/job",
    }
    fields.update(overrides)
    return capable_plan(**fields)


def test_a_sandbox_backend_host_needs_no_job_storage_pvc() -> None:
    """It copies the job's files in from the job's own storage, so there is no claim to configure."""
    plan = backend_plan()

    assert plan.host_provider == "sandbox-backend"
    assert plan.job_storage_pvc_claim is None


def test_a_sandbox_backend_host_skips_the_pvc_identity_check() -> None:
    profile = KubernetesJobExecutionProfile(
        config=KubernetesJobExecutionProfileConfig(storage=KubernetesJobStorageConfig(pvc_name="jobs-pvc"))
    )
    require_fileset_sandbox_storage_identity(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_config(sandbox_host_provider="sandbox-backend", sandbox_job_storage_pvc_claim="other-pvc"),
        execution_profile=profile,
    )


def test_a_sandbox_backend_host_is_refused_where_the_provider_isnt_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Helix wheel can install a nemo-sandboxed-gym release from before the provider; refuse at submission."""
    from nemo_evals.jobs import gym_sandbox

    config = capable_config(
        sandbox_host_provider="sandbox-backend",
        sandbox_host_provider_options={"backend": "managed", "platform_egress": True},
        sandbox_job_storage_pvc_claim=None,
    )
    gym_sandbox.require_sandbox_available(config)

    monkeypatch.setattr(gym_sandbox, "_sandbox_backend_provider_installed", lambda: False)
    with pytest.raises(SandboxUnavailableError, match="upgrade nemo-sandboxed-gym"):
        gym_sandbox.require_sandbox_available(config)


def sandbox_backend_host(
    plan: SandboxPlan, gym_target: GymRunnerTarget, persistent_storage_path: Path | None
) -> tuple[Any, Any]:
    """The real provider and host spec a job's serve config produces, as the orchestrator builds them."""
    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.config import BrokerEndpoint
    from sandboxed_gym.host.provider import get_host_provider
    from sandboxed_gym.orchestrator import build_gym_host_spec

    payload = serve_config(
        gym_target, plan, job_id="job-9", sandbox_id="uid-9", persistent_storage_path=persistent_storage_path
    )
    serve = SandboxedGymServeConfig.model_validate(payload)
    broker = BrokerEndpoint(url="http://10.0.0.5:51234", host="10.0.0.5", port=51234, token="tok")
    provider = get_host_provider(serve.host_provider, serve.sandbox.host_provider_options)
    return provider, build_gym_host_spec(serve, broker)


async def test_a_sandbox_backend_host_copies_the_staged_environment_from_the_jobs_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end into the provider: it reads the tree the stage step wrote, and may write where it copies it."""
    import sandboxed_gym.host.sandbox_backend as sandbox_backend
    from nhx_sandbox.core.backend import PlatformEgress

    persistent = stage_manifest(tmp_path / "default" / "job-9" / "1" / "job-storage", NATIVE_V1_MANIFEST)
    copied: list[tuple[Path, str]] = []

    async def upload_dir(backend: Any, ref: Any, source: Path, destination: str) -> None:
        copied.append((source, destination))

    monkeypatch.setattr(sandbox_backend, "upload_dir", upload_dir)
    provider, spec = sandbox_backend_host(
        backend_plan(), target(environment=FilesetRef(root="default/custom-gym")), persistent
    )

    await provider._copy_in(None, None, spec.environment_mount)

    assert copied == [(persistent.resolve() / "environment", "/workspace/job/environment")]
    sandbox_spec = provider._sandbox_spec(spec)
    assert {"/workspace/job/environment", "/workspace/job/work"} <= set(sandbox_spec.writable_paths)
    assert isinstance(sandbox_spec.egress, PlatformEgress)


async def test_a_sandbox_backend_host_with_nothing_staged_copies_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No FileSet means no job storage to read: the host runs the environment its image bundles."""
    import sandboxed_gym.host.sandbox_backend as sandbox_backend

    async def upload_dir(*args: Any) -> None:
        raise AssertionError("nothing should be copied")

    monkeypatch.setattr(sandbox_backend, "upload_dir", upload_dir)
    provider, spec = sandbox_backend_host(backend_plan(), target(), persistent_storage_path=None)
    written: list[str] = []

    class Backend:
        async def write_file(self, ref: Any, path: str, data: bytes, **kwargs: Any) -> None:
            written.append(path)

    await provider._upload_inputs(Backend(), None, spec)

    # Only the mailbox's helper program goes in.
    assert [Path(path).name for path in written] == ["mailbox_guest.py"]
    assert ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY not in spec.bootstrap_env


def test_a_sandbox_backend_host_with_a_fileset_requires_the_jobs_persistent_storage_path() -> None:
    with pytest.raises(SandboxUnavailableError, match="sandbox-backend.*persistent storage path"):
        serve_config(
            target(environment=FilesetRef(root="default/custom-gym")),
            backend_plan(),
            job_id="job-9",
            sandbox_id="uid-9",
        )


def test_a_sandbox_backend_host_reads_the_directory_the_stage_step_wrote(tmp_path: Path) -> None:
    """Not the deployment's PVC sub-path, which the stage step never uses."""
    persistent = tmp_path / "job-storage"
    persistent.mkdir()

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        backend_plan(sandbox_environment_sub_path="shared-envs", sandbox_workspace_sub_path="scratch"),
        job_id="job-9",
        sandbox_id="uid-9",
        persistent_storage_path=persistent,
    )

    assert (payload["sandbox"]["environment_sub_path"], payload["sandbox"]["workspace_sub_path"]) == (
        "environment",
        "workspace",
    )


def test_platform_egress_lifts_the_egress_allowlist_requirement() -> None:
    """The service's own network rules apply, so an allowlist would have no effect."""
    plan = backend_plan(sandbox_policy_base_urls=(), sandbox_egress_allow=())

    assert plan.egress_allow == ()
    with pytest.raises(SandboxUnavailableError, match="sandbox_policy_base_urls"):
        backend_plan(
            sandbox_host_provider_options={"backend": "managed"}, sandbox_policy_base_urls=(), sandbox_egress_allow=()
        )


def test_a_sandbox_backend_wheels_v1_host_runs_offline_until_an_egress_entry_is_added(tmp_path: Path) -> None:
    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    def offline(plan: SandboxPlan) -> bool:
        return serve_config(
            target(environment=FilesetRef(root="default/custom-gym")),
            plan,
            job_id="job-9",
            sandbox_id="uid-9",
            persistent_storage_path=persistent,
        )["environment_offline"]

    assert offline(backend_plan(sandbox_egress_allow=())) is True
    assert offline(backend_plan(sandbox_egress_allow=("pypi.org:443",))) is False


@pytest.mark.parametrize("plan", [backend_plan, capable_plan], ids=["sandbox-backend", "opensandbox"])
def test_the_job_mount_root_places_every_job_directory_in_the_sandbox(
    tmp_path: Path, plan: Callable[..., SandboxPlan]
) -> None:
    spec = built_host_spec(
        plan(sandbox_job_mount_root="/workspace/job"),
        target(environment=FilesetRef(root="default/custom-gym")),
        persistent_storage_path=tmp_path / "job-storage",
    )

    assert spec.environment_mount.mount_path == "/workspace/job/environment"
    assert spec.workspace_mount.mount_path == "/workspace/job/work"
    assert spec.bootstrap_env["NHX_ENVIRONMENT_PATH"] == "/workspace/job/environment"
    assert spec.bootstrap_env["NHX_WORK_PATH"] == "/workspace/job/work"


def test_the_default_job_mount_root_keeps_the_existing_paths() -> None:
    payload = serve_config(target(), capable_plan(), job_id="job-9", sandbox_id="job-9")

    sandbox = payload["sandbox"]
    assert (sandbox["env_mount_path"], sandbox["dataset_mount_path"], sandbox["work_mount_path"]) == (
        "/job/environment",
        "/job/dataset",
        "/job/work",
    )


@pytest.mark.parametrize("root", ["workspace/job", "/", "/job/../.."])
def test_a_job_mount_root_that_is_relative_or_the_filesystem_root_is_a_config_error(root: str) -> None:
    with pytest.raises(ValueError, match="sandbox_job_mount_root"):
        EvaluatorConfig(sandbox_job_mount_root=root)


@pytest.mark.parametrize("root", ["/workspace/job/", "/workspace//job", "/workspace/x/../job"])
def test_a_job_mount_root_is_stored_in_one_spelling(root: str) -> None:
    assert EvaluatorConfig(sandbox_job_mount_root=root).sandbox_job_mount_root == "/workspace/job"
    assert EvaluatorConfig(sandbox_job_mount_root="/job/").sandbox_job_mount_root == "/job"


def test_the_provider_names_are_the_ones_sandboxed_gym_registers() -> None:
    from sandboxed_gym.host.sandbox_backend import PROVIDER_NAME

    assert SANDBOX_BACKEND_PROVIDER == PROVIDER_NAME


def test_a_registered_agents_package_names_the_moved_environment() -> None:
    """The package writes the host path of the agent's files into its own config, so it must follow the root."""
    gym_target = _registered_target(resolved_config={"harness": {"adapter_id": "nvidia.fabric.langchain.deepagents"}})
    spec = AgentEvalSpec.model_validate(
        {
            "tasks": [{"id": "t", "spec": {"kind": "evaluator", "intent": "x", "inputs": {}, "metrics": []}}],
            "target": gym_target.model_dump(mode="json"),
        }
    )

    def stage_config(plan: SandboxPlan) -> dict[str, Any]:
        staged = _staged_fileset(spec, sandbox_plan=plan)
        assert staged is not None
        return staged.model_dump(mode="json", exclude_none=True)["gym_registered_agent"]

    assert stage_config(backend_plan())["environment_mount_path"] == "/workspace/job/environment"
    # Left out at the default, so a stage worker from before the setting still accepts the spec.
    assert "environment_mount_path" not in stage_config(capable_plan())


def test_a_plan_with_a_job_mount_root_round_trips() -> None:
    plan = backend_plan()

    assert SandboxPlan.model_validate_json(plan.serialized()) == plan


def test_a_sandbox_backend_host_refuses_an_agent_bundle() -> None:
    """Only the OpenSandbox server can deliver a bundle so far."""
    bundle = {"image": "nvcr.io/x/codex:1", "installer": "/install", "entrypoint": "bin/codex"}

    with pytest.raises(SandboxUnavailableError, match="agent_bundle"):
        backend_plan(sandbox_host_provider_options={"backend": "managed", "agent_bundle": bundle})


def stage_manifest(persistent: Path, manifest: str) -> Path:
    """Write what the stage step leaves behind: the package tree under ``persistent/environment``."""
    environment = persistent / "environment"
    environment.mkdir(parents=True, exist_ok=True)
    (environment / "nemo-environment.yaml").write_text(manifest)
    return persistent


WHEELS_V1_MANIFEST = """
format: wheels-v1
metadata:
  name: greeting
config_paths: []
"""

NATIVE_V1_MANIFEST = """
format: native-v1
metadata:
  name: greeting
config_paths:
  - resources_servers/greeting/configs/greeting.yaml
"""


def test_a_wheels_v1_package_under_strict_egress_runs_the_host_offline(tmp_path: Path) -> None:
    """Nothing in that combination may legitimately reach the network, so a fetch should fail
    by name rather than hang on a blocked socket."""
    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(sandbox_egress_allow=()),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is True


def test_an_allowed_egress_destination_keeps_a_wheels_v1_host_online(tmp_path: Path) -> None:
    """The operator allowed it for a reason; offline mode would block the fetch they expect."""
    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(sandbox_egress_allow=("huggingface.co:443",)),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is False


def test_a_native_v1_package_is_never_offline(tmp_path: Path) -> None:
    """Gym installs its servers from an index at start; offline would fail every one of them."""
    persistent = stage_manifest(tmp_path, NATIVE_V1_MANIFEST)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(sandbox_egress_allow=()),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is False


def test_a_docker_host_is_never_offline(tmp_path: Path) -> None:
    """Docker records the allowlist without enforcing it, so an empty one promises nothing about
    the network; forcing offline there would make a laptop run stricter than the cluster run."""
    persistent = tmp_path / "default" / "job-9" / "1" / "job-storage"
    stage_manifest(persistent, WHEELS_V1_MANIFEST)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(sandbox_host_provider="docker", sandbox_egress_allow=()),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is False


def test_a_built_in_environment_is_never_offline() -> None:
    assert (
        serve_config(target(), capable_plan(sandbox_egress_allow=()), job_id="job-9", sandbox_id="job-9")[
            "environment_offline"
        ]
        is False
    )


@pytest.mark.parametrize("manifest", [None, "format: [", "format: wheels-v2\nmetadata: {name: x}"])
def test_an_unreadable_staged_manifest_leaves_the_host_online(tmp_path: Path, manifest: str | None) -> None:
    """The host revalidates the package and names what is wrong with it; this must not pre-empt
    that with an offline failure that points elsewhere."""
    persistent = tmp_path if manifest is None else stage_manifest(tmp_path, manifest)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(sandbox_egress_allow=()),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is False


def test_a_job_cannot_switch_uv_back_online_under_a_derived_offline_run(tmp_path: Path) -> None:
    """The host keeps a pre-set UV_OFFLINE, so a job-authored value would quietly undo the
    deployment's decision; refusing it keeps hardening out of submitter hands."""
    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    with pytest.raises(SandboxUnavailableError, match="UV_OFFLINE"):
        serve_config(
            target(environment=FilesetRef(root="default/custom-gym"), env_vars={"UV_OFFLINE": "0"}),
            capable_plan(sandbox_egress_allow=()),
            job_id="job-9",
            sandbox_id="job-9",
            persistent_storage_path=persistent,
        )


def test_the_failure_routing_variable_is_the_one_the_host_reads() -> None:
    """Evals spells the name out, since the wheel's published nemo-sandboxed-gym predates the host's constant."""
    from nemo_evals.jobs.gym_sandbox import ROUTE_FAILURES_TO_SIDECAR_ENV_KEY
    from sandboxed_gym.runtime import gym_host_runtime

    assert ROUTE_FAILURES_TO_SIDECAR_ENV_KEY == gym_host_runtime.ROUTE_FAILURES_TO_SIDECAR_ENV_KEY


def test_an_evaluation_host_returns_failed_rollouts_instead_of_failing_the_batch() -> None:
    """Without it, Gym raises on the first failed agent `/run`, and one bad row costs the job every rollout."""
    from nemo_evals.jobs.gym_sandbox import ROUTE_FAILURES_TO_SIDECAR_ENV_KEY

    payload = serve_config(target(), capable_plan(), job_id="job-1", sandbox_id="job-1")

    assert payload["host_env"][ROUTE_FAILURES_TO_SIDECAR_ENV_KEY] == "1"


def test_a_job_cannot_set_failure_routing_itself() -> None:
    from nemo_evals.jobs.gym_sandbox import ROUTE_FAILURES_TO_SIDECAR_ENV_KEY

    with pytest.raises(SandboxUnavailableError, match=ROUTE_FAILURES_TO_SIDECAR_ENV_KEY):
        serve_config(
            target(env_vars={ROUTE_FAILURES_TO_SIDECAR_ENV_KEY: "0"}),
            capable_plan(),
            job_id="job-1",
            sandbox_id="job-1",
        )


def test_a_job_may_set_uv_offline_when_the_deployment_does_not_derive_it(tmp_path: Path) -> None:
    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym"), env_vars={"UV_OFFLINE": "1"}),
        capable_plan(sandbox_egress_allow=("huggingface.co:443",)),
        job_id="job-9",
        sandbox_id="job-9",
        persistent_storage_path=persistent,
    )

    assert payload["environment_offline"] is False
    assert payload["host_env"]["UV_OFFLINE"] == "1"


def test_the_derived_offline_flag_reaches_the_built_spec(tmp_path: Path) -> None:
    from sandboxed_gym.runtime.gym_host_runtime import ENVIRONMENT_OFFLINE_ENV_KEY

    persistent = stage_manifest(tmp_path, WHEELS_V1_MANIFEST)

    spec = built_host_spec(
        capable_plan(sandbox_egress_allow=()),
        target(environment=FilesetRef(root="default/custom-gym")),
        persistent_storage_path=persistent,
    )

    assert spec.bootstrap_env[ENVIRONMENT_OFFLINE_ENV_KEY] == "true"


def test_opensandbox_keeps_pvc_subpaths_when_the_local_storage_path_is_available(tmp_path: Path) -> None:
    persistent = tmp_path / "job-storage"

    payload = serve_config(
        target(environment=FilesetRef(root="default/custom-gym")),
        capable_plan(),
        job_id="job-9",
        sandbox_id="job-9",
        workspace="dev",
        persistent_storage_path=persistent,
    )

    sandbox = payload["sandbox"]
    assert sandbox["environment_pvc_claim"] == "job-storage"
    assert sandbox["environment_sub_path"] == "jobs/dev/job-9/environment"
    assert sandbox["workspace_sub_path"] == "jobs/dev/job-9/workspace"


def test_resource_requests_reach_the_host_when_configured() -> None:
    spec = built_host_spec(capable_plan(sandbox_resources={"cpu": "2", "memory": "8Gi"}))

    assert spec.resources == {"cpu": "2", "memory": "8Gi"}


@pytest.mark.parametrize(
    ("concurrency", "expected"),
    [(1, (1, 1)), (4, (1, 4)), (8, (1, 8)), (9, (2, 4)), (10, (2, 5)), (64, (8, 8)), (100, (13, 7))],
)
def test_concurrency_becomes_chunks_whose_product_never_exceeds_it(concurrency: int, expected: tuple[int, int]) -> None:
    chunk_size, max_in_flight = rollout_parallelism(concurrency)

    assert (chunk_size, max_in_flight) == expected
    assert max_in_flight <= 8, "every in-flight chunk holds a worker thread"
    assert concurrency - chunk_size < chunk_size * max_in_flight <= concurrency


def test_the_targets_concurrency_sets_the_sessions_chunking() -> None:
    sandbox = serve_config(target(concurrency=10), capable_plan(), job_id="job-1", sandbox_id="job-1")["sandbox"]

    assert (sandbox["rollout_chunk_size"], sandbox["rollout_max_in_flight"]) == (2, 5)


def test_the_default_concurrency_survives_the_job_spec_round_trip() -> None:
    """The job reads a target dumped with every default, so the default must map like any value."""
    round_tripped = GymRunnerTarget.model_validate(target().model_dump(mode="json"))

    sandbox = serve_config(round_tripped, capable_plan(), job_id="job-1", sandbox_id="job-1")["sandbox"]

    assert (sandbox["rollout_chunk_size"], sandbox["rollout_max_in_flight"]) == (1, 4)


def test_startup_timeout_bounds_the_hosts_bootstrap() -> None:
    from sandboxed_gym import SandboxedGymServeConfig

    payload = serve_config(target(startup_timeout_s=45), capable_plan(), job_id="job-1", sandbox_id="job-1")

    assert SandboxedGymServeConfig.model_validate(payload).sandbox.bootstrap_timeout_s == 45


def test_the_default_startup_timeout_survives_the_job_spec_round_trip() -> None:
    round_tripped = GymRunnerTarget.model_validate(target().model_dump(mode="json"))

    assert (
        serve_config(round_tripped, capable_plan(), job_id="job-1", sandbox_id="job-1")["sandbox"][
            "bootstrap_timeout_s"
        ]
        == 600
    )


def test_a_finite_collection_timeout_caps_the_hosts_per_chunk_deadline() -> None:
    """The host gives up on a chunk just after the job does, so the run fails as a collection timeout."""
    spec = built_host_spec(capable_plan(), target(collection_timeout_s=2))

    deadline_s = float(spec.bootstrap_env["NHX_ROLLOUT_DEADLINE_S"])
    assert 2 < deadline_s <= 60, "past the job's own deadline, so that one fires first, but no further"


def test_an_unbounded_collection_is_bounded_only_by_the_hosts_lifetime() -> None:
    """None must not quietly become the host's 30-minute per-request default."""
    spec = built_host_spec(capable_plan(), target(collection_timeout_s=None))

    assert spec.ttl_s is not None
    assert float(spec.bootstrap_env["NHX_ROLLOUT_DEADLINE_S"]) == spec.ttl_s


async def test_collection_that_outruns_its_timeout_fails_as_a_timeout_naming_the_budget() -> None:
    async def never_finishes(examples: list[dict[str, Any]]) -> list[Any]:
        await asyncio.sleep(60)
        return examples

    with pytest.raises(CollectionTimeoutError, match=r"collection_timeout_s=0\.05s"):
        await collect_within(never_finishes, [{"id": 0}], timeout_s=0.05)


async def test_collection_within_its_timeout_returns_the_results() -> None:
    async def quick(examples: list[dict[str, Any]]) -> list[Any]:
        return examples

    assert await collect_within(quick, [{"id": 0}], timeout_s=5) == [{"id": 0}]
    assert await collect_within(quick, [{"id": 0}], timeout_s=None) == [{"id": 0}]


async def test_a_timeout_raised_by_the_collector_itself_is_not_reported_as_the_budget() -> None:
    """Only the job's own deadline may claim `collection_timeout_s`; anything else keeps its identity."""

    async def times_out_on_its_own(examples: list[dict[str, Any]]) -> list[Any]:
        raise TimeoutError("host socket timed out")

    with pytest.raises(TimeoutError, match="host socket timed out") as caught:
        await collect_within(times_out_on_its_own, [{"id": 0}], timeout_s=60)
    assert not isinstance(caught.value, CollectionTimeoutError)


def test_the_runtime_image_and_job_id_reach_the_host() -> None:
    spec = built_host_spec(capable_plan())

    assert spec.runtime_image == "registry.example.com/nhx-gym-runtime:1.0"
    assert spec.job_id == "job-9"


def test_the_selection_reaches_the_host_as_gym_config_paths() -> None:
    # The end of the mapping chain: what the submitter chose is what the host will load.
    import json as _json

    from sandboxed_gym.runtime.gym_host_runtime import GYM_GLOBAL_CONFIG_ENV_KEY

    spec = built_host_spec(capable_plan())

    global_config = _json.loads(spec.bootstrap_env[GYM_GLOBAL_CONFIG_ENV_KEY])
    assert "resources_servers/mcqa/configs/mcqa.yaml" in global_config["config_paths"]


# --------------------------------------------------------------------------------------------
# The job's own environment, and the writable workspace
# --------------------------------------------------------------------------------------------


def test_concurrent_runs_do_not_share_one_writable_workspace() -> None:
    # The configured sub-path is deployment-wide and the workspace mount is read-write, so an
    # unscoped path would let two evaluations running at once overwrite each other's state.
    plan = capable_plan()
    first = serve_config(target(), plan, job_id="job-a", sandbox_id="job-a")["sandbox"]["workspace_sub_path"]
    second = serve_config(target(), plan, job_id="job-b", sandbox_id="job-b")["sandbox"]["workspace_sub_path"]

    assert first != second
    assert first.endswith("/job-a")
    assert second.endswith("/job-b")


def test_the_environment_mount_stays_shared_across_runs() -> None:
    # Read-only and identical for every run: scoping it per job would defeat the shared cache.
    plan = capable_plan()
    first = serve_config(target(), plan, job_id="job-a", sandbox_id="job-a")["sandbox"]["environment_sub_path"]
    second = serve_config(target(), plan, job_id="job-b", sandbox_id="job-b")["sandbox"]["environment_sub_path"]

    assert first == second


def test_env_vars_reach_the_host_rather_than_being_dropped() -> None:
    # `wmt_translation` and friends are configurable only this way, and the host is where the
    # environment actually runs.
    payload = serve_config(
        target(env_vars={"WMT_TRANSLATION_COMET_PY_CACHE": "/shared"}),
        capable_plan(),
        job_id="job-1",
        sandbox_id="job-1",
    )

    assert payload["host_env"]["WMT_TRANSLATION_COMET_PY_CACHE"] == "/shared"


def test_a_resolved_env_secret_reaches_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # The service resolves the reference into this container; its value exists nowhere else, so if
    # it is not forwarded the environment runs inside the sandbox without its credential.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-resolved")
    payload = serve_config(
        target(env_secrets={"OPENAI_API_KEY": "ws/openai"}), capable_plan(), job_id="job-1", sandbox_id="job-1"
    )

    assert payload["host_env"]["OPENAI_API_KEY"] == "sk-resolved"


@pytest.mark.parametrize(("ref", "workspace"), [("ws/openai", "ws"), ("openai", "team")])
def test_an_unresolved_env_secret_is_named_rather_than_silently_missing(
    monkeypatch: pytest.MonkeyPatch, ref: str, workspace: str
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(SandboxUnavailableError, match=f"nemo secrets get openai --workspace {workspace}"):
        serve_config(
            target(env_secrets={"OPENAI_API_KEY": ref}),
            capable_plan(),
            job_id="job-1",
            sandbox_id="job-1",
            workspace="team",
        )


def test_an_empty_injected_secret_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.raises(SandboxUnavailableError, match="nemo secrets get openai --workspace ws"):
        serve_config(
            target(env_secrets={"OPENAI_API_KEY": "ws/openai"}), capable_plan(), job_id="job-1", sandbox_id="job-1"
        )


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object], str]]:
    """Records the runner arming the job's sandbox reaper, and on which thread.

    The real call installs a SIGTERM handler and an atexit hook in the test process.
    """
    import sandboxed_gym.orchestrator as gym_orchestrator

    calls: list[tuple[str, dict[str, object], str]] = []

    def arm(job_id: str, **kwargs: object) -> None:
        calls.append((job_id, kwargs, threading.current_thread().name))

    monkeypatch.setattr(gym_orchestrator, "install_job_sandbox_reaper", arm)
    return calls


@pytest.fixture
def reaps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """Records the runner's pre-start sweeps instead of reaching a sandbox server."""
    from sandboxed_gym import job_reaper

    calls: list[tuple[str, dict[str, object]]] = []

    def reap(job_id: str, **kwargs: object) -> tuple[str, ...]:
        calls.append((job_id, kwargs))
        return ()

    monkeypatch.setattr(job_reaper, "reap_job_sandboxes", reap)
    return calls


@pytest.mark.asyncio
async def test_session_runner_records_target_provenance_before_and_after_run(
    monkeypatch: pytest.MonkeyPatch,
    armed: list[tuple[str, dict[str, object], str]],
    reaps: list[tuple[str, dict[str, object]]],
) -> None:
    import sandboxed_gym
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner

    monkeypatch.setenv("OPENAI_API_KEY", "injected")
    runner = SessionBackedGymRunner(
        target=target(env_secrets={"OPENAI_API_KEY": "ws/openai"}, concurrency=10, num_repeats=3),
        plan=capable_plan(),
        job_id="job-1",
        job_uid="00000000-0000-4000-8000-000000000001",
    )
    expected = {"env_secrets": {"OPENAI_API_KEY": "ws/openai"}, "resources_server": "mcqa", "agent": "simple_agent"}
    for key, value in expected.items():
        assert runner.runner_info().config[key] == value

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples):
            return []

    class Orchestrator:
        def start(self, config):
            return Session()

    async def collect(self, tasks, config):
        return []

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    monkeypatch.setattr(SandboxedGymAgentTaskRunner, "run_tasks", collect)
    assert await runner.run_tasks([]) == []
    for key, value in expected.items():
        assert runner.runner_info().config[key] == value
    assert runner.runner_info().config["rollout_url"] == "http://host"
    assert runner.runner_info().config["num_repeats"] == 3
    assert runner.runner_info().config["rollout_chunk_size"] == 2
    assert runner.runner_info().config["rollout_max_in_flight"] == 5
    assert runner.runner_info().config["rollout_timeout_s"] > 0


@pytest.mark.asyncio
async def test_a_platform_run_scores_each_reward_component_per_trial(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    armed: list[tuple[str, dict[str, object], str]],
    reaps: list[tuple[str, dict[str, object]]],
) -> None:
    # The platform hands AgentEvaluator this wrapper, not SandboxedGymAgentTaskRunner, so the wrapper has to
    # carry the scoring hook too; without it the components stay in trial metadata, unscored.
    import json

    import sandboxed_gym
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX, NG_TASK_INDEX
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

    rows = tmp_path / "rows.jsonl"
    rows.write_text(
        "".join(
            json.dumps({"responses_create_params": {"input": [{"role": "user", "content": f"q{i}"}]}, "id": i}) + "\n"
            for i in range(2)
        ),
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(rows, metrics=[GymRewardMetric()])
    components = {0: {"exact": 1.0, "answer_f1": 1.0}, 1: {"exact": 0.0, "answer_f1": 0.5}}

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples):
            return [
                {
                    NG_TASK_INDEX: example[NG_TASK_INDEX],
                    NG_ROLLOUT_INDEX: example[NG_ROLLOUT_INDEX],
                    "reward": components[example[NG_TASK_INDEX]]["exact"],
                    "reward_components": components[example[NG_TASK_INDEX]],
                    "response": "answer",
                }
                for example in examples
            ]

    class Orchestrator:
        def start(self, config):
            return Session()

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    runner = SessionBackedGymRunner(
        target=target(), plan=capable_plan(), job_id="job-1", job_uid="00000000-0000-4000-8000-000000000001"
    )

    result = await AgentEvaluator().run(
        tasks=tasks, target=runner, config=AgentEvalRunConfig(work_dir=tmp_path / "run")
    )

    means = {score.name: getattr(score, "mean", None) for score in result.summary.scores.scores}
    assert means["gym_reward.reward"] == 0.5
    assert means["gym_reward.exact"] == 0.5
    assert means["gym_reward.answer_f1"] == 0.75
    per_trial = {(score.task_id, output.name): output.value for score in result.scores for output in score.outputs}
    assert per_trial[(tasks[0].id, "answer_f1")] == 1.0
    assert per_trial[(tasks[1].id, "answer_f1")] == 0.5


def test_the_host_env_reaches_the_built_spec() -> None:
    from sandboxed_gym.host.models import BROKER_URL_ENV
    from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY, decode_job_env

    spec = built_host_spec(capable_plan(), target(env_vars={"WMT_TRANSLATION_COMET_PY_CACHE": "/shared"}))

    assert decode_job_env(spec.bootstrap_env[JOB_ENV_ENV_KEY])["WMT_TRANSLATION_COMET_PY_CACHE"] == "/shared"
    assert spec.bootstrap_env[BROKER_URL_ENV] == "http://10.0.0.5:51234"


def test_the_jobs_variables_are_not_the_hosts_container_environment() -> None:
    """Everything that starts as root in the sandbox runs with the container's environment.

    A job's PATH or LD_PRELOAD there would choose what root executes before the host drops privileges,
    so the job's variables reach the host only inside one JSON variable it applies afterwards.
    """
    from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY, decode_job_env

    job_env = {"PATH": "/job/environment/bin", "LD_PRELOAD": "/job/environment/hook.so", "PYTHONPATH": "/x"}
    spec = built_host_spec(capable_plan(), target(env_vars=job_env))

    assert not set(job_env) & set(spec.bootstrap_env)
    carried = decode_job_env(spec.bootstrap_env[JOB_ENV_ENV_KEY])
    assert {name: carried[name] for name in job_env} == job_env


def test_a_job_environment_too_large_for_one_variable_is_refused_before_the_host_starts() -> None:
    """Past Linux's 128 KiB limit on one environment string, the container could not start at all."""
    with pytest.raises(ValueError, match="the Gym host accepts at most"):
        built_host_spec(capable_plan(), target(env_vars={"A": "x" * 70_000, "B": "y" * 70_000}))


def test_the_jobs_variables_pass_kubernetes_variable_expansion_unchanged() -> None:
    """Kubernetes expands $(NAME) in a container's variables; inside one JSON string that could corrupt it."""
    from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY, decode_job_env

    spec = built_host_spec(capable_plan(), target(env_vars={"PROMPT": 'say "$(NHX_GYM_GLOBAL_CONFIG)"'}))

    assert "$(" not in spec.bootstrap_env[JOB_ENV_ENV_KEY]
    assert decode_job_env(spec.bootstrap_env[JOB_ENV_ENV_KEY])["PROMPT"] == 'say "$(NHX_GYM_GLOBAL_CONFIG)"'


def test_a_job_cannot_name_the_variable_that_carries_its_environment() -> None:
    from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY

    with pytest.raises(ValueError, match=JOB_ENV_ENV_KEY):
        built_host_spec(capable_plan(), target(env_vars={JOB_ENV_ENV_KEY: "{}"}))


def test_a_job_cannot_move_the_broker_by_naming_its_variable() -> None:
    # `env_vars` is job-authored. Redefining NHX_BROKER_URL would point the host's rollouts at the
    # job's own listener, outside the broker's mediation.
    with pytest.raises(ValueError, match="NHX_BROKER_URL"):
        built_host_spec(capable_plan(), target(env_vars={"NHX_BROKER_URL": "http://evil"}))


# --------------------------------------------------------------------------------------------
# The plan travels from the service to the job
# --------------------------------------------------------------------------------------------


def test_the_job_reads_the_plan_the_service_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    # The job container has none of the operator's `NEMO_EVALS_SANDBOX_*` variables, so
    # re-deriving the plan there would silently yield model defaults.
    from nemo_evals.jobs.gym_sandbox import GYM_SANDBOX_PLAN_ENVVAR, sandbox_plan_from_environment

    monkeypatch.setenv(GYM_SANDBOX_PLAN_ENVVAR, capable_plan().model_dump_json())

    assert sandbox_plan_from_environment() == capable_plan()


def test_no_plan_in_the_environment_means_gym_runs_colocated(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_evals.jobs.gym_sandbox import GYM_SANDBOX_PLAN_ENVVAR, sandbox_plan_from_environment

    monkeypatch.delenv(GYM_SANDBOX_PLAN_ENVVAR, raising=False)

    assert sandbox_plan_from_environment() is None


def _registered_target(**overrides: Any) -> GymRunnerTarget:
    fields: dict[str, Any] = {
        "source": RegisteredAgentSource(agent=AgentRef(root="dev/calc")),
        "resources_server": "mcqa",
        "resolved_config": {"harness": {"adapter_id": "x"}},
    }
    fields.update(overrides)
    return GymRunnerTarget(**fields)


def test_a_registered_agent_is_a_staged_environment_even_without_a_fileset() -> None:
    """The staging step writes its package into the environment tree, so the host must mount that tree."""
    assert has_staged_environment(_registered_target())
    assert not has_staged_environment(target())
    payload = serve_config(_registered_target(), capable_plan(), job_id="job-9", sandbox_id="job-9")
    assert payload["environment_path"] == "/job/environment"
    assert payload["sandbox"]["environment_sub_path"].startswith("jobs/default/job-9/")
    with pytest.raises(SandboxUnavailableError, match="sandboxed execution"):
        resolve_sandbox_plan(capable_config(sandboxed_gym_default=False), _registered_target())


def test_the_generated_instance_and_config_drive_the_host_composition() -> None:
    config = gym_global_config(_registered_target())
    generated = "responses_api_agents/nemo_registered_agent/configs/registered_calc.yaml"
    assert config["config_paths"][0] == generated
    assert config["registered_calc"]["responses_api_agents"]["nemo_registered_agent"] == {
        "resources_server": {"type": "resources_servers", "name": "mcqa"}
    }
    selection = config[ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY]
    assert (selection["agent_instance"], selection["agent_config"]) == ("registered_calc", generated)


# --- Docker profile: `docker: true` jobs --------------------------------------------------------------------

PODMAN_IMAGE = "registry.example.com/nhx-gym-host-podman:1.0"


def docker_profile(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "runtime_image": PODMAN_IMAGE,
        "host_provider_options": {"create": {"extensions": {"bootstrap.execd.isolation": "enable"}}},
        "egress_allow": ("registry-1.docker.io:443",),
    }
    fields.update(overrides)
    return fields


def docker_plan(profile: dict[str, Any] | None = None, **config: Any) -> SandboxPlan:
    """The plan a `docker: true` job resolves to on a deployment with a Docker profile."""
    plan = resolve_sandbox_plan(
        capable_config(sandbox_docker_profile=docker_profile(**(profile or {})), **config), target(docker=True)
    )
    assert plan is not None
    return plan


def test_a_docker_profile_can_be_the_only_route_to_a_model() -> None:
    """A deployment that allows egress only in its Docker profile serves `docker: true` jobs, and only those."""
    config = capable_config(
        sandbox_policy_base_urls=(),
        sandbox_egress_allow=(),
        sandbox_docker_profile=docker_profile(egress_allow=("models.internal:443", "registry-1.docker.io:443")),
    )

    plan = resolve_sandbox_plan(config, target(docker=True))

    assert plan is not None
    assert plan.egress_allow == ("models.internal:443", "registry-1.docker.io:443")
    with pytest.raises(SandboxUnavailableError, match="no route to a model"):
        resolve_sandbox_plan(config, target())


def test_a_docker_job_gets_the_profile_over_the_deployment_defaults() -> None:
    plan = docker_plan(
        {"resources": {"ephemeral-storage": "45Gi"}},
        sandbox_host_provider_options={"connection": {"request_timeout_s": 1200}, "create": {"resource": {"cpu": "8"}}},
        sandbox_egress_allow=("pypi.org:443", "registry-1.docker.io:443"),
        sandbox_resources={"cpu": "2", "memory": "8Gi"},
    )

    assert plan.runtime_image == PODMAN_IMAGE
    # Nested settings merge, so the profile adds the isolation extension without restating the rest.
    assert plan.host_provider_options == {
        "connection": {"request_timeout_s": 1200},
        "create": {"resource": {"cpu": "8"}, "extensions": {"bootstrap.execd.isolation": "enable"}},
    }
    assert plan.egress_allow == ("pypi.org:443", "registry-1.docker.io:443")
    assert plan.resources == {"cpu": "2", "memory": "8Gi", "ephemeral-storage": "45Gi"}


def test_a_job_that_does_not_ask_for_docker_keeps_the_plain_gym_host() -> None:
    """The profile's image, privileged setup, storage and registry egress reach only `docker: true` jobs."""
    config = capable_config(
        sandbox_docker_profile=docker_profile(resources={"ephemeral-storage": "45Gi"}, container_storage_size="40Gi")
    )

    assert resolve_sandbox_plan(config, target()) == resolve_sandbox_plan(capable_config(), target())


def test_a_docker_job_is_refused_on_a_deployment_without_a_docker_profile() -> None:
    # The Jobs API turns HelixJobCompilationError into a 422; anything else surfaces as a 500.
    with pytest.raises(HelixJobCompilationError, match="sandbox_docker_profile"):
        resolve_sandbox_plan(capable_config(), target(docker=True))


def test_a_docker_job_is_refused_where_gym_runs_in_the_job_container() -> None:
    config = capable_config(sandboxed_gym_default=False, sandbox_docker_profile=docker_profile())

    with pytest.raises(SandboxUnavailableError, match="sandboxed_gym_default"):
        resolve_sandbox_plan(config, target(docker=True))


def test_a_docker_job_is_refused_with_the_local_docker_provider() -> None:
    with pytest.raises(SandboxUnavailableError, match="opensandbox"):
        docker_plan(sandbox_host_provider="docker")


def test_container_storage_settings_reach_the_hosts_setup_environment() -> None:
    """The setup reads them from the container's environment, as bytes and a "1"."""
    from sandboxed_gym.runtime.container_engine import STORAGE_DISCARD_ENV, STORAGE_SIZE_ENV

    plan = docker_plan({"container_storage_size": "100Gi", "container_storage_discard": True})
    spec = built_host_spec(plan, target(docker=True))

    assert (plan.container_storage_bytes, plan.container_storage_discard) == (100 * 2**30, True)
    assert spec.bootstrap_env[STORAGE_SIZE_ENV] == str(100 * 2**30)
    assert spec.bootstrap_env[STORAGE_DISCARD_ENV] == "1"


def test_unset_container_storage_settings_leave_the_image_defaults() -> None:
    from sandboxed_gym.runtime.container_engine import STORAGE_DISCARD_ENV, STORAGE_SIZE_ENV

    spec = built_host_spec(docker_plan(), target(docker=True))

    assert STORAGE_SIZE_ENV not in spec.bootstrap_env
    assert STORAGE_DISCARD_ENV not in spec.bootstrap_env


@pytest.mark.parametrize("name", ["NHX_CONTAINER_STORAGE_SIZE", "NHX_CONTAINER_STORAGE_DISCARD"])
@pytest.mark.parametrize("operator_sets_it", [True, False])
def test_a_job_cannot_name_the_container_storage_settings(name: str, operator_sets_it: bool) -> None:
    profile = {"container_storage_size": "40Gi"} if operator_sets_it else {}

    with pytest.raises(ValueError, match=name):
        built_host_spec(docker_plan(profile), target(docker=True, env_vars={name: "1"}))


def test_a_job_cannot_name_the_agent_bundles_executable() -> None:
    """The host provider names it; from a job it would choose what the host checks, or skip the check."""
    with pytest.raises(ValueError, match="NHX_GYM_AGENT_EXECUTABLE"):
        built_host_spec(capable_plan(), target(env_vars={"NHX_GYM_AGENT_EXECUTABLE": ""}))


def test_a_plan_without_container_storage_settings_serializes_as_before() -> None:
    """A worker from before these settings forbids unknown plan keys, so an unused setting must not appear."""
    serialized = capable_plan().serialized()

    assert "container_storage" not in serialized
    assert "job_mount_root" not in serialized
    assert SandboxPlan.model_validate_json(serialized) == capable_plan()


def test_a_plan_with_container_storage_settings_round_trips() -> None:
    plan = docker_plan({"container_storage_size": "64Gi", "container_storage_discard": True})

    assert SandboxPlan.model_validate_json(plan.serialized()) == plan


def test_the_rollout_protocol_defaults_to_sync_and_stays_out_of_the_plan() -> None:
    """A worker from before the setting forbids unknown plan keys, so the default must not appear."""
    plan = capable_plan()

    assert plan.rollout_protocol == "sync"
    assert "rollout_protocol" not in plan.serialized()
    assert serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")["sandbox"]["rollout_protocol"] == "sync"


def test_an_async_rollout_protocol_reaches_the_jobs_gym_session() -> None:
    from sandboxed_gym import SandboxedGymServeConfig

    plan = capable_plan(sandbox_rollout_protocol="async")

    assert SandboxPlan.model_validate_json(plan.serialized()) == plan
    payload = serve_config(target(), plan, job_id="job-1", sandbox_id="job-1")
    assert SandboxedGymServeConfig.model_validate(payload).sandbox.rollout_protocol == "async"


def test_an_unknown_rollout_protocol_is_a_config_error() -> None:
    with pytest.raises(ValueError, match="sandbox_rollout_protocol"):
        EvaluatorConfig.model_validate({"sandbox_rollout_protocol": "fast"})


@pytest.mark.parametrize("size", ["30", "512Mi", "40 Gi", "40gb"])
def test_a_container_storage_size_that_is_not_a_quantity_of_at_least_1gi_is_a_config_error(size: str) -> None:
    with pytest.raises(ValueError, match="container_storage_size|Kubernetes quantity"):
        EvaluatorConfig(sandbox_docker_profile=docker_profile(container_storage_size=size))


def test_a_docker_profile_disk_request_above_the_operators_own_limit_names_the_profile() -> None:
    with pytest.raises(SandboxUnavailableError, match="sandbox_docker_profile.resources.*ephemeral-storage"):
        docker_plan(
            {"resources": {"ephemeral-storage": "40Gi"}},
            sandbox_host_provider_options={"create": {"resource": {"ephemeral-storage": "30Gi"}}},
        )


def test_a_disk_request_above_the_operators_own_limit_is_refused_at_submit() -> None:
    with pytest.raises(SandboxUnavailableError, match="ephemeral-storage"):
        capable_plan(
            sandbox_resources={"ephemeral-storage": "40Gi"},
            sandbox_host_provider_options={"create": {"resource": {"ephemeral-storage": "30Gi"}}},
        )


def test_a_disk_request_reaches_the_built_host_spec() -> None:
    spec = built_host_spec(capable_plan(sandbox_resources={"cpu": "2", "ephemeral-storage": "40Gi"}))

    assert spec.resources == {"cpu": "2", "ephemeral-storage": "40Gi"}


@pytest.mark.asyncio
async def test_the_runner_arms_the_job_reaper_on_its_own_thread_before_starting_a_host(
    monkeypatch: pytest.MonkeyPatch,
    armed: list[tuple[str, dict[str, object], str]],
    reaps: list[tuple[str, dict[str, object]]],
) -> None:
    """Only the main thread can install the reaper's SIGTERM handler, and `start` runs in a worker thread.

    Armed only from `start`, a cancel during the host's startup leaves the process blocked until the
    kubelet's SIGKILL, and the host outlives the job until its TTL.
    """
    import sandboxed_gym
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner

    started_on: list[tuple[int, str]] = []

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples):
            return []

    class Orchestrator:
        def start(self, config):
            started_on.append((len(armed), threading.current_thread().name))
            return Session()

    async def collect(self, tasks, config):
        return []

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    monkeypatch.setattr(SandboxedGymAgentTaskRunner, "run_tasks", collect)
    plan = capable_plan()
    runner = SessionBackedGymRunner(target=target(), plan=plan, job_id="job-1", job_uid="job-1-uid")
    caller = threading.current_thread().name

    await runner.run_tasks([])

    assert armed == [
        (
            "job-1-uid",
            {
                "host_provider": plan.host_provider,
                "host_provider_options": {"required_gym_revision": PINNED_GYM_REVISION},
            },
            caller,
        )
    ]
    # Armed before the host existed, and `start` itself ran on another thread.
    ((armed_before_start, start_thread),) = started_on
    assert armed_before_start == 1
    assert start_thread != caller


def test_sandboxes_are_labelled_by_the_jobs_unique_id_while_storage_keeps_its_name() -> None:
    """Job names are unique only within a workspace; the label every sandbox sweep matches must not be."""
    payload = serve_config(
        target(environment=FilesetRef("ws/env")),
        capable_plan(),
        job_id="nightly",
        sandbox_id="0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d",
        workspace="team-a",
    )

    assert payload["job_id"] == "0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"
    assert payload["episode_broker"]["job_id"] == "0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"
    # The stage step wrote the job's files under its name; the host must mount that tree.
    assert payload["sandbox"]["workspace_sub_path"].startswith("jobs/team-a/nightly/")
    assert payload["sandbox"]["environment_sub_path"].startswith("jobs/team-a/nightly/")


def test_a_platform_job_without_its_unique_id_is_refused() -> None:
    """Falling back to the name would let a same-named job in another workspace sweep this one's sandboxes."""
    with pytest.raises(SandboxUnavailableError, match="NEMO_JOB_UID"):
        SessionBackedGymRunner(target=target(), plan=capable_plan(), job_id="nightly", job_uid=None)


@pytest.mark.parametrize("job_id", [None, ""], ids=["no-job-id", "empty-job-id"])
def test_a_local_run_labels_its_sandboxes_with_the_local_id(job_id: str | None) -> None:
    runner = SessionBackedGymRunner(target=target(), plan=capable_plan(), job_id=job_id)

    assert runner._sandbox_id == SessionBackedGymRunner.LOCAL_JOB_ID


@pytest.mark.parametrize("job_uid", ["0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d", None], ids=["with-uid", "without-uid"])
def test_a_platform_job_reaches_the_runner_with_its_unique_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, job_uid: str | None
) -> None:
    from nemo_evals.jobs import gym_submission
    from nemo_helix_plugin.job_context import JobContext, StoragePaths

    monkeypatch.setattr(gym_submission, "sandbox_plan_from_environment", capable_plan)
    ctx = JobContext(
        workspace="team-a",
        storage=StoragePaths(ephemeral=tmp_path, persistent=tmp_path),
        results=SimpleNamespace(),  # ty: ignore[invalid-argument-type]
        job_id="nightly",
        job_uid=job_uid,
    )

    if job_uid is None:
        with pytest.raises(SandboxUnavailableError, match="NEMO_JOB_UID"):
            gym_submission.gym_runtime_target(target(), ctx)
        return
    runner = gym_submission.gym_runtime_target(target(), ctx)
    assert isinstance(runner, SessionBackedGymRunner)
    assert runner._sandbox_id == job_uid


@pytest.mark.asyncio
async def test_a_sandboxed_platform_run_counts_its_rollouts_as_each_chunk_returns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    armed: list[tuple[str, dict[str, object], str]],
    reaps: list[tuple[str, dict[str, object]]],
) -> None:
    import json

    import sandboxed_gym
    from nemo_evals.jobs.trial_counter import GymTrialCounter
    from nemo_evals.taskset_runs.trials import TRIAL_COUNTS_STATUS_KEY
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX, NG_TASK_INDEX
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

    rows = tmp_path / "rows.jsonl"
    rows.write_text(
        "".join(
            json.dumps({"responses_create_params": {"input": [{"role": "user", "content": f"q{i}"}]}, "id": i}) + "\n"
            for i in range(2)
        ),
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(rows, metrics=[GymRewardMetric()])
    reported: list[dict[str, Any]] = []

    async def publish(details: dict[str, Any]) -> None:
        reported.append(details[TRIAL_COUNTS_STATUS_KEY])

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples, *, on_results):
            results = [
                {NG_TASK_INDEX: example[NG_TASK_INDEX], NG_ROLLOUT_INDEX: example[NG_ROLLOUT_INDEX], "reward": 1.0}
                for example in examples
            ]
            for result in results:
                await on_results([result])
            return results

    class Orchestrator:
        def start(self, config):
            return Session()

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    runner = SessionBackedGymRunner(
        target=target(num_repeats=2),
        plan=capable_plan(),
        job_id="job-1",
        job_uid="0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d",
        progress=GymTrialCounter(publish, reward_key="reward"),
    )

    await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig(work_dir=tmp_path / "run"))

    assert [(counts["total"], counts["phases"]) for counts in reported] == [
        (4, {"pending": 4}),
        (4, {"succeeded": 1, "pending": 3}),
        (4, {"succeeded": 2, "pending": 2}),
        (4, {"succeeded": 3, "pending": 1}),
        (4, {"succeeded": 4}),
        (4, {"succeeded": 4}),
    ]


@pytest.mark.asyncio
async def test_a_recorded_run_reports_progress_as_it_is_scored(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reaps: list[tuple[str, dict[str, object]]],
    armed: list[tuple[str, dict[str, object], str]],
) -> None:
    import sandboxed_gym
    from nemo_evals.jobs import gym_sandbox
    from nemo_evals.jobs.gym_scoring import COLLECTOR_RECORD
    from nemo_evals.jobs.trial_counter import GymTrialCounter
    from nemo_evals.taskset_runs.trials import TRIAL_COUNTS_STATUS_KEY
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX, NG_TASK_INDEX
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

    rows = tmp_path / "rows.jsonl"
    rows.write_text(
        "".join(json.dumps({"responses_create_params": {"input": f"q{i}"}, "id": i}) + "\n" for i in range(2)),
        encoding="utf-8",
    )
    reported: list[dict[str, Any]] = []

    async def publish(details: dict[str, Any]) -> None:
        reported.append(details[TRIAL_COUNTS_STATUS_KEY])

    class Session:
        host = None

        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples, *, on_results):
            replies = [{key: example[key] for key in (NG_TASK_INDEX, NG_ROLLOUT_INDEX)} for example in examples]
            replies = [reply | {"reward": 1.0} for reply in replies]
            replies[0][COLLECTOR_RECORD] = dict(replies[0])
            for reply in replies:
                await on_results([reply])
            return replies

    class Orchestrator:
        def start(self, config):
            return Session()

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    monkeypatch.setattr(gym_sandbox, "_require_rollout_recording", lambda host: None)
    limits = dict(
        host_ttl_s=10440,
        episode_ttl_s=9000,
        max_exec_timeout_s=5490,
        max_request_bytes=42000000,
        min_dispatch_budget_s=8840,
    )
    job = target(collection_timeout_s=9000)
    plan = resolve_sandbox_plan(
        capable_config(sandboxed_gym_limits={"long": limits}), job, profile="long", sandbox_server_protocol="http"
    )
    assert plan is not None and plan.record_rollouts
    runner = SessionBackedGymRunner(
        target=job,
        plan=plan,
        job_id="job-1",
        job_uid="0d4f5a6e-1c2b-4f3a-9e8d-7c6b5a4f3e2d",
        progress=GymTrialCounter(publish, reward_key="reward"),
    )

    result = await AgentEvaluator().run(
        tasks=discover_gym_tasks(rows, metrics=[GymRewardMetric()]),
        target=runner,
        config=AgentEvalRunConfig(work_dir=tmp_path / "run"),
    )

    assert reported[-1]["phases"] == {"succeeded": 1, "errored": 1}
    assert reported[-1]["errors"] == {"unconfirmed_collection": 1}
    assert [trial.error.type if trial.error else None for trial in result.trials] == [None, "unconfirmed_collection"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id", ["job-1", SessionBackedGymRunner.LOCAL_JOB_ID], ids=["job", "job-named-like-the-local-label"]
)
async def test_a_run_reaps_its_jobs_leftover_sandboxes_before_starting_a_host(
    monkeypatch: pytest.MonkeyPatch,
    reaps: list[tuple[str, dict[str, object]]],
    job_id: str,
    armed: list[tuple[str, dict[str, object], str]],
) -> None:
    """A rerun reuses the job's storage; a host its killed earlier attempt left must not keep writing to it.

    The sweep matches the job's unique id, so a platform job sweeps whatever its name, even the local label's.
    """
    import sandboxed_gym
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner

    order: list[str] = []

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples):
            return []

    class Orchestrator:
        def start(self, config):
            order.append(f"start:{len(reaps)}")
            return Session()

    async def collect(self, tasks, config):
        return []

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    monkeypatch.setattr(SandboxedGymAgentTaskRunner, "run_tasks", collect)
    plan = capable_plan()
    runner = SessionBackedGymRunner(target=target(), plan=plan, job_id=job_id, job_uid="job-1-uid")

    await runner.run_tasks([])

    # The sweep uses the same provider settings as the host, including the worker's revision.
    assert reaps == [
        (
            "job-1-uid",
            {
                "host_provider": plan.host_provider,
                "host_provider_options": {"required_gym_revision": PINNED_GYM_REVISION},
            },
        )
    ]
    assert order == ["start:1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id", [None, ""], ids=["no-job-id", "empty-job-id"])
async def test_a_local_run_does_not_sweep_the_label_every_local_run_shares(
    monkeypatch: pytest.MonkeyPatch,
    reaps: list[tuple[str, dict[str, object]]],
    armed: list[tuple[str, dict[str, object], str]],
    job_id: str | None,
) -> None:
    """Without a platform job id, the run's sandboxes carry LOCAL_JOB_ID, as do those of any other local run."""
    import sandboxed_gym
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner

    class Session:
        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        def shutdown(self):
            pass

        async def arun_rollouts(self, examples):
            return []

    class Orchestrator:
        def start(self, config):
            assert config.job_id == SessionBackedGymRunner.LOCAL_JOB_ID
            return Session()

    async def collect(self, tasks, config):
        return []

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    monkeypatch.setattr(SandboxedGymAgentTaskRunner, "run_tasks", collect)

    await SessionBackedGymRunner(target=target(), plan=capable_plan(), job_id=job_id).run_tasks([])

    assert reaps == []


def test_docker_plan_does_not_require_a_cluster_pvc(tmp_path: Path) -> None:
    plan = resolve_sandbox_plan(
        capable_config(sandbox_host_provider="docker", sandbox_job_storage_pvc_claim=None),
        target(environment=FilesetRef(root="default/environment")),
    )
    assert plan is not None
    assert plan.host_provider == "docker"
    assert plan.job_storage_pvc_claim is None
    spec = built_host_spec(
        plan,
        target(environment=FilesetRef(root="default/environment")),
        persistent_storage_path=tmp_path / "job-storage",
    )
    assert spec.environment_mount.read_only is True
    assert spec.workspace_mount.read_only is False
    assert spec.environment_mount.pvc_claim == "job-storage"


@pytest.mark.parametrize("provider", ["opensandbox", "unknown"])
def test_non_docker_plans_keep_requiring_a_pvc(provider: str) -> None:
    from pydantic import ValidationError

    data = capable_plan().model_dump()
    data.update(host_provider=provider, job_storage_pvc_claim=None)
    with pytest.raises(ValidationError):
        SandboxPlan.model_validate(data)


def test_docker_without_a_fileset_uses_job_local_mounts_without_a_pvc() -> None:
    plan = capable_plan(sandbox_host_provider="docker", sandbox_job_storage_pvc_claim=None)
    spec = built_host_spec(plan, sandbox_id="unique-job-id")
    assert spec.environment_mount.pvc_claim == "unique-job-id"
    assert spec.workspace_mount.pvc_claim == "unique-job-id"


def test_gym_profile_limits_survive_serialization_and_reach_both_backends():
    from sandboxed_gym import SandboxedGymServeConfig

    limits = dict(host_ttl_s=10440, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000)
    config = capable_config(sandboxed_gym_limits={"long": limits})
    plan = resolve_sandbox_plan(config, target(), profile="long", sandbox_server_protocol="http")
    assert plan is not None
    restored = SandboxPlan.model_validate_json(plan.serialized())
    payload = serve_config(target(), restored, job_id="job-7", sandbox_id="job-7")
    serve = SandboxedGymServeConfig.model_validate(payload)
    assert serve.sandbox.ttl_s == 10440
    broker = serve.broker_config()
    assert broker.max_ttl_s == 9000
    assert broker.max_exec_timeout_s == 5490
    assert broker.max_request_bytes == 42000000
    assert broker.reject_excess_timeouts and broker.derive_resource_limits
    assert serve.sandbox.max_request_bytes == 42000000
    connection = {"protocol": "http", "use_server_proxy": True}
    assert serve.sandbox.host_provider_options["connection"] == connection
    assert broker.backend_options["connection"] == connection
    other = resolve_sandbox_plan(config, target(), profile="ordinary", sandbox_server_protocol="http")
    assert other is not None
    assert '"limits"' not in other.serialized()
    assert other.host_provider_options == {"connection": {"protocol": "http"}}
    assert "max_ttl_s" not in serve_config(target(), other, job_id="job-7", sandbox_id="job-7")["episode_broker"]


def test_bounded_profile_can_only_narrow_deployment_egress():
    limits = dict(host_ttl_s=10440, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000)
    config = capable_config(sandboxed_gym_limits={"long": dict(limits, egress_allow=["extra.test:443"])})
    with pytest.raises(SandboxUnavailableError, match="widen"):
        resolve_sandbox_plan(config, target(), profile="long", sandbox_server_protocol="https")
    config = capable_config(
        sandbox_egress_allow=["extra.test:443"], sandboxed_gym_limits={"long": dict(limits, egress_allow=[])}
    )
    plan = resolve_sandbox_plan(config, target(), profile="long", sandbox_server_protocol="https")
    assert plan and plan.egress_allow == ()


def test_bounded_profile_cannot_narrow_away_the_only_model_route():
    limits = dict(host_ttl_s=10440, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000)
    options: dict[str, Any] = dict(
        sandbox_policy_base_urls=(),
        sandbox_egress_allow=["model.test:443"],
        sandboxed_gym_limits={"long": dict(limits, egress_allow=[])},
    )
    with pytest.raises(SandboxUnavailableError, match="no route to a model"):
        resolve_sandbox_plan(capable_config(**options), target(), profile="long", sandbox_server_protocol="http")
    # A model-free run needs no model route.
    model_free = target(model_type="none")
    assert resolve_sandbox_plan(capable_config(**options), model_free, profile="long", sandbox_server_protocol="http")

    platform_egress = capable_config(
        **options,
        sandbox_host_provider="sandbox-backend",
        sandbox_host_provider_options={"backend": "managed", "platform_egress": True},
        sandbox_episode_backend="memory",
        sandbox_allow_insecure_memory_backend=True,
    )
    assert resolve_sandbox_plan(platform_egress, target(), profile="long") is not None


def test_long_profile_admission_uses_collection_deadline_and_one_attempt():
    from sandboxed_gym.orchestrator import _LOST_REPLY_GRACE_S, _RELEASE_TIMEOUT_S

    limits = dict(
        host_ttl_s=10440,
        episode_ttl_s=9000,
        max_exec_timeout_s=5490,
        max_request_bytes=42000000,
        min_dispatch_budget_s=8840,
    )
    config = capable_config(sandboxed_gym_limits={"long": limits})
    job = target(concurrency=3, collection_timeout_s=9000)
    plan = resolve_sandbox_plan(config, job, profile="long", sandbox_server_protocol="http")
    assert plan is not None
    payload = serve_config(job, plan, job_id="job-7", sandbox_id="job-7")
    assert plan.record_rollouts
    assert payload["host_env"]["NHX_GYM_RECORD_ROLLOUTS"] == "1"
    for options in ({"reward_key": "custom_score"}, {"scoring": "external"}):
        custom = target(concurrency=3, collection_timeout_s=9000, **options)
        with pytest.raises(SandboxUnavailableError, match="scalar Gym scoring"):
            resolve_sandbox_plan(config, custom, profile="long", sandbox_server_protocol="http")
        ordinary = resolve_sandbox_plan(capable_config(), custom, profile="long", sandbox_server_protocol="http")
        assert ordinary is not None and not ordinary.record_rollouts
    assert payload["sandbox"]["rollout_admission_window_s"] == 160
    assert payload["sandbox"]["rollout_max_attempts"] == 1
    # The last row starts 160s in and ends by 8880s, so its failure is reported before collection ends at 9000s.
    assert payload["sandbox"]["rollout_timeout_s"] == 8720
    # A host that stops answering is given up on a grace period later, then its batch is released. Both must fit.
    assert 160 + 8720 + _LOST_REPLY_GRACE_S + _RELEASE_TIMEOUT_S < 9000
    with pytest.raises(SandboxUnavailableError, match="8840.*8839"):
        resolve_sandbox_plan(config, target(collection_timeout_s=8839), profile="long", sandbox_server_protocol="http")
    with pytest.raises(ValueError, match="greater than 120"):
        capable_config(sandboxed_gym_limits={"long": limits | {"min_dispatch_budget_s": 120}})


@pytest.mark.parametrize("protocol", ["sync", "async"])
async def test_one_hung_bounded_rollout_fails_alone(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    """Against the real host handler: the hung row reaches its own deadline and its finished siblings are kept."""
    from http.server import ThreadingHTTPServer

    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.config import BrokerEndpoint
    from sandboxed_gym.host.models import GymHostHandle
    from sandboxed_gym.orchestrator import SandboxedGymSession
    from sandboxed_gym.runtime import gym_host_runtime as runtime

    class Helper:
        def run_examples(self, examples, *args, **kwargs):
            async def run(row):
                if row["_ng_task_index"] == 0:
                    await asyncio.sleep(3600)
                result = {**row, "reward": 1.0}
                return row, {**result, "_nhx_collector_record": result}

            return (run(row) for row in examples)

    limits = dict(
        host_ttl_s=10440,
        episode_ttl_s=9000,
        max_exec_timeout_s=5490,
        max_request_bytes=42000000,
        min_dispatch_budget_s=121,
    )
    config = capable_config(sandboxed_gym_limits={"long": limits}, sandbox_rollout_protocol=protocol)
    job = target(concurrency=2, collection_timeout_s=126)
    plan = resolve_sandbox_plan(config, job, profile="long", sandbox_server_protocol="http")
    assert plan is not None
    serve = SandboxedGymServeConfig.model_validate(serve_config(job, plan, job_id="job-7", sandbox_id="job-7"))
    assert serve.sandbox.rollout_timeout_s == 1

    monkeypatch.setattr(runtime, "_READY", True)
    monkeypatch.setattr(runtime, "_HEAD_SERVER_CONFIG", object())
    monkeypatch.setattr(runtime, "_ROLLOUT_HELPER", Helper())
    monkeypatch.setattr(runtime, "_ASYNC_ROLLOUTS", runtime.AsyncRollouts())
    monkeypatch.setattr(runtime.Handler, "rollout_deadline_s", serve.sandbox.rollout_timeout_s)
    server = ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    session = SandboxedGymSession(
        cfg=serve,
        broker_server=MagicMock(),
        broker=BrokerEndpoint(url="http://broker:1", host="broker", port=1, token="t"),
        host_provider=MagicMock(),
        host=GymHostHandle(host_id="h", health_url=f"{url}/health", rollout_url=f"{url}/rollouts/run", headers={}),
    )
    examples = [{"_ng_task_index": i, "_ng_rollout_index": 0, "_ng_rollout_id": f"r{i}"} for i in range(4)]
    try:
        rows = await collect_within(session.arun_rollouts, examples, timeout_s=20)
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
    assert {row["_ng_task_index"]: row.get("reward", row.get("_ng_failure_class")) for row in rows} == {
        0: "unconfirmed_collection",
        1: 1.0,
        2: 1.0,
        3: 1.0,
    }


@pytest.mark.parametrize("bounded", [True, False])
def test_a_collection_that_can_outlast_its_host_is_refused(bounded: bool) -> None:
    limits = dict(host_ttl_s=9600, episode_ttl_s=9000, max_exec_timeout_s=5490, max_request_bytes=42000000)
    if bounded:
        limits["min_dispatch_budget_s"] = 8840

    def resolve(**options: Any) -> SandboxPlan | None:
        config = capable_config(sandboxed_gym_limits={"long": limits})
        return resolve_sandbox_plan(config, target(**options), profile="long", sandbox_server_protocol="http")

    # The host's lifetime starts before Gym does, so startup uses part of it.
    assert resolve(collection_timeout_s=9000, startup_timeout_s=600) is not None
    with pytest.raises(SandboxUnavailableError, match="host_ttl_s=9600"):
        resolve(collection_timeout_s=9000, startup_timeout_s=601)
    with pytest.raises(SandboxUnavailableError, match="host_ttl_s=9600"):
        resolve(collection_timeout_s=9601, startup_timeout_s=1)


@pytest.mark.parametrize(
    "selection", [{}, {"model_type": "none"}, {"model_type": "openai_model"}, {"model_type": "inference_provider"}]
)
def test_model_type_survives_storage_and_public_response(selection):
    job = target(**selection)
    saved = job.model_dump(mode="json", exclude_none=True)
    expected = selection.get("model_type", "inference_provider")
    assert saved["model_type"] == expected
    assert GymRunnerTarget.model_validate(saved).model_type == expected


@pytest.mark.parametrize(
    "fields",
    [
        {"model_type": None},
        {"model_type": ""},
        {"model_type": "   "},
        {"model_type": "none", "hydra_params": {"policy_base_url": "https://example.test"}},
        {"model_type": "none", "hydra_params": {"server": {"responses_api_models": {"openai_model": {}}}}},
        {"model_type": "none", "env_secrets": {"OPENAI_API_KEY": "ws/key"}},
    ],
)
def test_invalid_model_type_or_conflicting_model_settings(fields):
    with pytest.raises(ValueError):
        target(**fields)


def test_model_free_fileset_has_no_model_or_deployment_egress():
    job = target(model_type="none", environment=FilesetRef(root="ws/golden"), bind_resources_server=False)
    for config in (
        capable_config(sandbox_policy_base_urls=()),
        capable_config(sandbox_egress_allow=("registry.example.org:443",)),
    ):
        plan = resolve_sandbox_plan(config, job)
        assert plan is not None
        assert plan.policy_base_urls == plan.egress_allow == ()
        payload = serve_config(job, plan, job_id="golden", sandbox_id="golden")
        gym = payload["gym_global_config"]
        assert gym["_nhx_model_free"] is True
        assert payload["episode_broker"]["resolver_addresses"] == ()
        assert (
            "resolver_addresses"
            not in serve_config(target(), capable_plan(), job_id="live", sandbox_id="live")["episode_broker"]
        )
        assert all("responses_api_models" not in path for path in gym["config_paths"])
        assert "model_config" not in gym["_nhx_environment_component_selection"]
    with pytest.raises(SandboxUnavailableError, match="no route"):
        resolve_sandbox_plan(capable_config(sandbox_policy_base_urls=()), target())
    with pytest.raises(SandboxUnavailableError, match="sandbox-capable"):
        resolve_sandbox_plan(capable_config(sandbox_cluster_capable=False), job)


def test_model_free_host_reaches_its_broker_but_not_cluster_dns(monkeypatch):
    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.config import BrokerEndpoint
    from sandboxed_gym.egress import build_egress_policy
    from sandboxed_gym.orchestrator import build_gym_host_spec

    monkeypatch.setattr("sandboxed_gym.egress.local_resolver_addresses", lambda: ("10.96.0.10",))
    # Evals never sets an advertised name, so the broker publishes an address that needs no lookup.
    broker = BrokerEndpoint(url="http://10.244.1.7:20001", host="10.244.1.7", port=20001, token="t")

    def host_reaches(job, address):
        plan = resolve_sandbox_plan(capable_config(), job)
        assert plan is not None
        payload = serve_config(job, plan, job_id="job-7", sandbox_id="job-7")
        spec = build_gym_host_spec(SandboxedGymServeConfig.model_validate(payload), broker)
        rules = build_egress_policy(spec.egress_allowlist).rules
        denied = [ip_network(rule.target) for rule in rules if rule.action == "deny"]
        allowed = any(rule.target == address for rule in rules if rule.action == "allow")
        assert allowed is not any(ip_address(address) in network for network in denied)
        return allowed

    assert host_reaches(target(model_type="none"), "10.244.1.7")
    assert not host_reaches(target(model_type="none"), "10.96.0.10")
    # A run with a model still resolves the model's name.
    assert host_reaches(target(), "10.96.0.10")


@pytest.mark.parametrize("recording", [True, False])
async def test_bounded_gym_scores_real_host_reply_only_when_recording(monkeypatch, tmp_path, armed, reaps, recording):
    import io
    import json

    import sandboxed_gym
    from nemo_evals.jobs import gym_sandbox
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
    from sandboxed_gym.runtime.gym_host_runtime import _collect_rollout_results

    dataset = tmp_path / "tasks.jsonl"
    dataset.write_text(json.dumps({"image": "task-image", "responses_create_params": {"input": "prompt"}}) + "\n")
    tasks = discover_gym_tasks(dataset, metrics=[GymRewardMetric()])
    monkeypatch.setenv("NEMO_JOB_TASK", "00000000-0000-4000-8000-000000000002")
    monkeypatch.setenv("NHX_WORK_PATH", str(tmp_path))
    monkeypatch.setenv("NHX_GYM_RECORD_ROLLOUTS", "1")
    health = dict(status="ready", features=["rollout_recording_v1"] if recording else [])
    monkeypatch.setattr(
        gym_sandbox.gym_host_models, "open_host", lambda *a, **kw: io.BytesIO(json.dumps(health).encode())
    )
    calls = []

    class Helper:
        def run_examples(self, *, examples, record_sink, **kwargs):
            async def run(example):
                result = {
                    "response": {"output": []},
                    "reward": 1,
                    "verification_attempts": 1,
                    "evaluation_completed": True,
                }
                record_sink("rollout", example | result)
                return example, result

            return [run(examples[0])]

    class Session:
        def __init__(self, observer):
            self.observer = observer

        host = SimpleNamespace(health_url="http://host/health")
        shutdown_complete = True

        def descriptor(self):
            return SimpleNamespace(rollout_url="http://host", rollout_auth_token=None, headers={})

        async def arun_rollouts(self, examples, **kwargs):
            calls.append("run")
            observer = self.observer
            assert await observer.reserve("v", "task-image") == "verifier"
            command = "bash /tests/test.sh"
            await observer.exec_started("v", command)
            observer.exec_returned("v", command)
            observer.closed("v")
            return await _collect_rollout_results(examples, None, Helper())

        def shutdown(self):
            calls.append("closed")

    class Orchestrator:
        def start(self, config, broker):
            return Session(broker._observer)

    monkeypatch.setattr(sandboxed_gym, "SandboxedGymOrchestrator", Orchestrator)
    limits = dict(
        host_ttl_s=10440,
        episode_ttl_s=9000,
        max_exec_timeout_s=5490,
        max_request_bytes=42000000,
        min_dispatch_budget_s=8840,
    )
    job = target(
        concurrency=3, collection_timeout_s=9000, resources_server="deepswe_resources_server", model_type="none"
    )
    plan = resolve_sandbox_plan(
        capable_config(sandboxed_gym_limits={"long": limits}), job, profile="long", sandbox_server_protocol="http"
    )
    assert plan
    runner = SessionBackedGymRunner(target=job, plan=plan, job_id="job", job_uid="uid", attempt_id="attempt")
    work = tmp_path / "run"
    evaluation = AgentEvaluator().run(
        tasks=tasks, target=runner, config=AgentEvalRunConfig(run_id="original", work_dir=work)
    )
    if not recording:
        with pytest.raises(SandboxUnavailableError, match="active rollout recording"):
            await evaluation
        assert calls == ["closed"]
        return
    result = await evaluation
    result.persist(work, write_dashboard=False)
    assert result.scores[0].outputs[0].value == 1
    audit = json.loads((work / "gym-collection.json").read_bytes())
    assert audit["rows"][0]["_nhx_collector_record"]["reward"] == 1
    assert audit["rows"][0]["_nhx_launches"] == {"verifier": "confirmed"}
    assert audit["teardown"]["episode_counts"] == {"agent": 0, "verifier": 1}
    assert calls == ["run", "closed"]


def test_named_codex_keeps_policy_and_literal_metadata_keys():
    agent = {
        "model_server": {"type": "responses_api_models", "name": "policy_model"},
        "openai_api_key": "${oc.env:KEY}",
    }
    params = {
        "deepswe_codex_agent": {"responses_api_agents": {"codex_agent": agent}},
        "labels": {"istio.io/dataplane-mode": "ambient"},
        "openai_api_key": "${oc.env:KEY}",
    }
    config = gym_global_config(
        target(
            agent="codex_agent",
            agent_config="responses_api_agents/codex_agent/configs/codex_agent.yaml",
            agent_ref_name="deepswe_codex_agent",
            model_type="openai_model",
            hydra_params=params,
        )
    )
    assert config["_nhx_private_model"] is True
    assert config["labels"] == {"istio.io/dataplane-mode": "ambient"}
    assert config["deepswe_codex_agent"]["responses_api_agents"]["codex_agent"] == {
        **agent,
        "resources_server": {"type": "resources_servers", "name": "mcqa"},
    }
    assert "codex_agent" not in config and "resources_server" not in agent


@pytest.mark.parametrize("scoring", ["gym", "external"])
async def test_sandbox_attribution_and_omissions_from_dataset_to_trial(tmp_path, scoring):
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner, SandboxedGymRuntimeConfig
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
    from sandboxed_gym.runtime.gym_host_runtime import _collect_rollout_results

    dataset = tmp_path / "dataset.jsonl"
    rows = [
        {"responses_create_params": {"input": "first"}, "_ng_rollout_id": "1-0"},
        {"responses_create_params": {"input": "second"}, "_ng_rollout_id": "0-0"},
        {"responses_create_params": {"input": "skip"}, "_ng_omitted": True, "_ng_failure_counts_as_zero": True},
    ]
    dataset.write_text("".join(json.dumps(row) + "\n" for row in rows))
    tasks = discover_gym_tasks(dataset)

    class Dispatcher:
        def run_examples(self, examples, **options):
            async def dispatch(row):
                i = row["_ng_task_index"]
                assert "_ng_rollout_id" not in row
                if i == 2:
                    return row, {"_ng_no_persist": True}
                return row, {
                    "_ng_task_index": 1 - i,
                    "_ng_rollout_index": 2,
                    "_ng_attempt_index": 3,
                    "reward": (0.7, 0.9)[i],
                    "response": {"output": str(i)},
                }

            return [dispatch(row) for row in reversed(examples)]

    async def collect(examples):
        examples[1]["_ng_attempt_index"] = 1
        for i, name in enumerate(("0-0", "1-0-a1")):
            (tmp_path / f"{name}.capture.jsonl").write_text(json.dumps({"model_call_id": str(i)}))
        return await _collect_rollout_results(examples, None, Dispatcher(), str(tmp_path), 1024, True)

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url="http://host", scoring=scoring), collect=collect
    )
    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))
    by_id = {trial.id: trial for trial in trials}
    for i, suffix in enumerate(("", "-a1")):
        trial = by_id[f"{tasks[i].id}:0{suffix}"]
        assert trial.output and trial.output.response == {"output": str(i)}
        assert trial.metadata["reward"] == ((0.7, 0.9)[i] if scoring == "gym" else None)
        assert trial.evidence
        ref = trial.evidence.require("ng_trajectory").ref
        assert ref is not None
        capture = Path(ref)
        assert capture.name == f"{i}-0{suffix}.capture.jsonl"
        assert json.loads(capture.read_text()) == {"model_call_id": str(i)}
    omitted = by_id[f"{tasks[2].id}:0"]
    assert omitted.error and omitted.error.type == "skipped" and omitted.metadata["reward"] is None
    assert omitted.evidence and not omitted.evidence.get("ng_trajectory")
    if scoring == "gym":
        result = await AgentEvaluator().run(tasks=tasks, trials=trials)
        score = next(s for s in result.summary.scores.scores if s.name == "gym_reward.reward")
        assert score.count == 2 and score.mean == pytest.approx(0.8)


async def test_expired_gym_worker_does_not_sweep_or_arm_reaper(reaps, armed):
    job = target(start_not_after="2000-01-01T00:00:00Z")
    runner = SessionBackedGymRunner(target=job, plan=capable_plan(), job_id="job", job_uid="unique")
    with pytest.raises(TimeoutError, match="start_not_after"):
        await runner.run_tasks([])
    assert not reaps and not armed


def test_start_cutoff_requires_timezone_and_survives_serve_config():
    from sandboxed_gym import SandboxedGymServeConfig

    with pytest.raises(ValueError):
        target(start_not_after="2026-01-01T11:00:00")
    job = target(start_not_after="2000-01-01T01:00:00+01:00")
    cfg = SandboxedGymServeConfig.model_validate(serve_config(job, capable_plan(), job_id="job", sandbox_id="uid"))
    assert cfg.start_not_after == job.start_not_after
    with pytest.raises(TimeoutError, match="start_not_after"):
        cfg.require_start_window()


def test_gym_host_ingress_only_for_sandboxed_deepswe_codex():
    from nemo_evals.jobs.agent_compiler import _gym_network

    agent = target(
        agent="codex_agent",
        agent_config=None,
        agent_ref_name="deepswe_codex_agent",
        environment=FilesetRef(root="deepswe-e2e/pilot"),
        model_type="openai_model",
        resources_server="deepswe_codex_resources_server",
    )
    assert _gym_network(target(), capable_plan()) is None
    assert _gym_network(agent, None) is None
    net = _gym_network(agent, capable_plan())
    assert net is not None and net.gym_agent_to_host and not net.ingress
