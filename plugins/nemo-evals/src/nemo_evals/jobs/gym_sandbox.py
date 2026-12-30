# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Turn a submitted ``GymRunnerTarget`` into a sandboxed Gym host, service-side.

Whether a Gym evaluation is sandboxed is a property of the deployment, not of the job. The same
target runs colocated on a trusted dev box and sandboxed on a shared cluster, so nothing here is
authorable by a submitter: the rollout URL and token do not exist until a session is provisioned,
and the PVC claims, images and egress policy are cluster facts. Customizer settled this the same
way for GRPO, which keeps one submit contract across both.

What the job *does* supply is the environment selection, and that maps onto Gym's own configuration
mechanism without needing to understand its schema. Gym resolves ``config_paths`` itself, after
merging whatever initial config it is handed, so the selection travels as a list of YAML paths and
Gym loads them inside the sandbox where the environment is mounted.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import json
import math
import os
import posixpath
import re
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from nemo_evals.config import (
    DEFAULT_SANDBOX_JOB_MOUNT_ROOT,
    ROLLOUT_REPORT_MARGIN_S,
    EvaluatorConfig,
    GymSandboxLimits,
    SandboxDockerProfile,
)
from nemo_evals.jobs.agent_spec import GymRunnerTarget, RegisteredAgentSource
from nemo_evals.jobs.environment_stage import ENVIRONMENT_STORAGE_DIR, WORKSPACE_STORAGE_DIR
from nemo_evals.jobs.gym_environment_package import (
    ENVIRONMENT_MANIFEST_FILENAME,
    EnvironmentFormat,
    GymEnvironmentPackageError,
    parse_environment_manifest,
)
from nemo_evals.jobs.secret_env import GYM_SANDBOX_PLAN_ENVVAR, JobEnvSecretSource
from nemo_evals.sandbox_quantity import host_disk_request_gib, quantity_bytes
from nemo_helix_plugin.jobs.constants import NEMO_JOB_UID_ENVVAR
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesJobExecutionProfile,
    VolcanoJobExecutionProfile,
)
from nemo_helix_plugin.jobs.image import get_qualified_image
from nemo_helix_plugin.jobs.spec import BaseExecutionProfile
from nhx_evals_sdk.agent_eval.progress import tell
from nhx_evals_sdk.agent_eval.runtimes.gym.progress import RolloutProgress
from nhx_evals_sdk.agent_eval.runtimes.secrets import env_secret_values
from nhx_sandbox.harbor_opensandbox_services import SandboxAgentBundle
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sandboxed_gym.host import models as gym_host_models
from sandboxed_gym.runtime.gym_host_runtime import UV_OFFLINE_ENV_KEY

#: The host's ``ROUTE_FAILURES_TO_SIDECAR_ENV_KEY``, spelled out rather than imported: the nemo-helix wheel
#: depends on the published nemo-sandboxed-gym 0.2.0, which predates it. A test keeps the two equal.
ROUTE_FAILURES_TO_SIDECAR_ENV_KEY = "NHX_GYM_ROUTE_FAILURES_TO_SIDECAR"

#: Env-var names that look like a credential. Used to refuse a sandboxed run that would hand one to
#: user-supplied environment code through `env_vars`; `env_secrets` is the supported route.
_CREDENTIAL_PATTERN = re.compile(r"(API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_?KEY)", re.IGNORECASE)
#: Removed by the Gym host before handing the config to NeMo Gym.
ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY = "_nhx_environment_component_selection"
GYM_HOST_IMAGE = "nhx-gym-host"
#: The Gym host providers, by the names `sandboxed_gym` registers them under. Spelled out rather than imported
#: for the same reason as ROUTE_FAILURES_TO_SIDECAR_ENV_KEY; a test keeps sandbox-backend's equal.
OPENSANDBOX_PROVIDER = "opensandbox"
#: A local container, for development only.
DOCKER_PROVIDER = "docker"
#: Any registered `nhx_sandbox` backend. It has no volumes: the job's staged files are copied into the sandbox
#: from the job's own storage.
SANDBOX_BACKEND_PROVIDER = "sandbox-backend"
#: Providers that read the job's files from the job's own storage, so they need no job-storage PVC claim.
_PROVIDERS_WITHOUT_PVC = frozenset({DOCKER_PROVIDER, SANDBOX_BACKEND_PROVIDER})
#: The staged environment's directory under the sandbox's job mount root.
ENVIRONMENT_MOUNT_NAME = "environment"
_MAX_ROLLOUT_POSTS_IN_FLIGHT = 8
_HOST_DEADLINE_GRACE_S = 30.0


class CollectionTimeoutError(TimeoutError):
    """Rollout collection outran the target's ``collection_timeout_s``."""


class SandboxUnavailableError(HelixJobCompilationError, RuntimeError):
    """The deployment cannot run this evaluation sandboxed, and will not fall back silently."""


def _asset_config_path(parent: str, value: str) -> str:
    """Resolve a named Gym asset to its config path, as the ``gym`` CLI's selectors do.

    ``--resources-server mcqa`` and ``--model-type openai_model`` are sugar: each appends
    ``<parent>/<name>/configs/<flavor>.yaml`` to ``config_paths``, with the flavor defaulting to the
    name and a ``name/flavor`` value selecting a different one. Reproduced here so the sandboxed
    path selects the same configs the CLI path would.

    The path stays relative. Gym resolves it against ``NEMO_GYM_EXTRA_ROOTS``, then the working
    directory, then its install root -- which is how a mounted environment is found inside the
    sandbox, and why resolving it here would be wrong.
    """
    name, _, flavor = value.partition("/")
    return f"{parent}/{name}/configs/{flavor or name}.yaml"


def has_staged_environment(target: GymRunnerTarget) -> bool:
    """Whether the job stages an environment tree the host must mount: a FileSet, a registered agent's package, or both."""
    return target.environment is not None or isinstance(target.source, RegisteredAgentSource)


def gym_global_config(target: GymRunnerTarget) -> dict[str, Any]:
    """Build the Gym global config for a target, as nested data rather than Hydra strings.

    The CLI path flattens `hydra_params` into `+a.b.c=value` overrides because that is what a
    command line accepts. Here the config *is* a dict, so the nested form is passed through as-is --
    fewer conversions, and no quoting grammar to get wrong.
    """
    model_config = (
        None if target.model_type == "none" else _asset_config_path("responses_api_models", target.model_type)
    )
    config_paths = [model_config] if model_config else []
    resource_selection = {}
    if target.resources_server is not None:
        resources_server_config = _asset_config_path("resources_servers", target.resources_server)
        config_paths.append(resources_server_config)
        resource_selection = {
            "resources_server_instance": target.resources_server,
            "resources_server_config": resources_server_config,
        }
    if target.agent_config is not None:
        config_paths.insert(0, target.agent_config)
    config: dict[str, Any] = {"config_paths": config_paths}

    if target.resources_server is not None and target.bind_resources_server:
        # Some templates (Codex, ReWOO) start with a null reference, so supply both fields.
        # Keyed on the *instance*, with or without an environment FileSet: `SessionBackedGymRunner`
        # stamps rows with `agent_ref_name or agent` either way, so keying this on `agent` instead
        # would bind a resources server onto an instance no row routes to, and leave the one they do
        # route to unbound. Renaming is not FileSet-only: 35 of stock Gym's 79 agent configs key an
        # instance differently from the component (`rewoo_agent` on `langgraph_agent`).
        agent_instance = target.agent_ref_name or target.agent
        config[agent_instance] = {
            "responses_api_agents": {
                target.agent: {"resources_server": {"type": "resources_servers", "name": target.resources_server}},
            }
        }

    from nhx_evals_sdk.inference import deep_merge

    # Merged last so an explicit override wins over the derived binding, matching the CLI ordering.
    config = deep_merge(config, target.hydra_params)
    if model_config is None:
        config["_nhx_model_free"] = True

    if "_nhx_private_model" in config:
        raise SandboxUnavailableError("Private model selection is reserved")
    if target.agent_ref_name == "deepswe_codex_agent":
        if target.model_type != "openai_model" or target.agent != "codex_agent":
            raise SandboxUnavailableError("Private DeepSWE routes require the pinned Codex agent and OpenAI model")
        config["_nhx_private_model"] = True

    if has_staged_environment(target):
        # Gym does not read this key. The host uses it to rebuild config_paths.
        config[ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY] = {
            "agent_instance": target.agent_ref_name or target.agent,
            "agent_config": target.agent_config,
            **resource_selection,
            **({"model_config": model_config} if model_config is not None else {}),
        }
    return config


def credential_shaped_env_vars(target: GymRunnerTarget) -> list[str]:
    """Names in ``env_vars`` that look like credentials.

    ``env_vars`` reaches the Gym host's bootstrap environment, and in sandboxed mode that host runs
    user-supplied environment code. A key that arrives this way is readable by it.
    """
    return sorted(name for name in target.env_vars if _CREDENTIAL_PATTERN.search(name))


def require_sandbox_available(config: EvaluatorConfig, target: GymRunnerTarget | None = None) -> None:
    """Raise unless this deployment can actually provision a sandboxed Gym host.

    Checked before anything is provisioned, so a misconfigured deployment fails at compile time with
    a message naming the setting rather than after the cost of a partial run. With ``target``, the
    egress check counts what that job's host gets, including a Docker profile's ``egress_allow``.
    """
    if not config.sandbox_cluster_capable:
        raise SandboxUnavailableError(
            "sandboxed Gym execution is enabled but this cluster is not marked sandbox-capable for evaluations. "
            "Set `evals.sandbox_cluster_capable` (Helm: `platformConfig.evals.sandbox_cluster_capable`) once the "
            "selected host provider is available. The platform's own flag of that name (Helm: "
            "`sandboxClusterCapable`) doesn't satisfy this check. Or disable sandboxing for the selected "
            "execution profile to run Gym in the job container."
        )
    if config.sandbox_host_provider not in _PROVIDERS_WITHOUT_PVC and not config.sandbox_job_storage_pvc_claim:
        raise SandboxUnavailableError("sandboxed Gym execution needs sandbox_job_storage_pvc_claim configured")
    if config.sandbox_host_provider == SANDBOX_BACKEND_PROVIDER and not _sandbox_backend_provider_installed():
        raise SandboxUnavailableError(
            "`sandbox_host_provider: sandbox-backend` needs a nemo-sandboxed-gym release that includes that "
            "provider, and the installed one doesn't; upgrade nemo-sandboxed-gym"
        )
    _require_model_route(config, target, _job_egress_allow(config, target))


def _require_model_route(
    config: EvaluatorConfig, target: GymRunnerTarget | None, egress_allow: tuple[str, ...]
) -> None:
    """Raise if a host limited to ``egress_allow`` and the policy URLs could not reach any model."""
    if target is not None and target.model_type == "none":
        return
    if _uses_platform_egress(config):
        # The sandbox service's own network rules decide what the host reaches, and the allowlist isn't applied,
        # so requiring one would only demand a setting with no effect.
        return
    if not config.sandbox_policy_base_urls and not egress_allow:
        # A sandboxed host denies all egress except the broker. With no model endpoint allowed it
        # comes up healthy and fails at the first rollout, far from the setting that caused it --
        # so refuse here, where the message can name it.
        raise SandboxUnavailableError(
            "sandboxed Gym execution needs at least one of `sandbox_policy_base_urls` or "
            "`sandbox_egress_allow`, and a profile's `sandboxed_gym_limits` egress_allow must not remove the "
            "last one; a sandboxed host denies all egress except the episode broker, "
            "so an environment would have no route to a model."
        )


def _sandbox_backend_provider_installed() -> bool:
    """Whether the installed nemo-sandboxed-gym has the sandbox-backend host provider.

    The Helix wheel installs nemo-sandboxed-gym from PyPI on its own release line, and releases before the
    provider don't have it. A subprocess job on such an install would only fail once it started, naming an
    unknown provider; the job image installs the package from source, so it always has it.
    """
    return importlib.util.find_spec("sandboxed_gym.host.sandbox_backend") is not None


def _uses_platform_egress(config: EvaluatorConfig) -> bool:
    """Whether the Gym host gets the sandbox service's network rules instead of the deployment's allowlist."""
    return config.sandbox_host_provider == SANDBOX_BACKEND_PROVIDER and bool(
        config.sandbox_host_provider_options.get("platform_egress")
    )


def _job_egress_allow(config: EvaluatorConfig, target: GymRunnerTarget | None) -> tuple[str, ...]:
    """The deployment's egress allowances for this job, with the Docker profile's when it sets ``docker: true``."""
    profile = config.sandbox_docker_profile if target is not None and target.docker else None
    return tuple(dict.fromkeys((*config.sandbox_egress_allow, *(profile.egress_allow if profile else ()))))


def require_no_plaintext_credentials(target: GymRunnerTarget) -> None:
    """Raise if a sandboxed run would hand a plaintext credential to user environment code."""
    exposed = credential_shaped_env_vars(target)
    if not exposed:
        return
    raise SandboxUnavailableError(
        f"these `env_vars` look like credentials and would be readable by the sandboxed environment's "
        f"own code: {', '.join(exposed)}. Move them to `env_secrets` as secret references, which the "
        "service resolves into the job environment, or disable sandboxed execution for this deployment."
    )


class SandboxPlan(BaseModel):
    """The deployment's sandbox settings, resolved and validated once, service-side.

    Every field here comes from :class:`EvaluatorConfig` -- that is, from the environment of the
    *evals service*, which is where the operator configures a deployment. The job runs somewhere
    else entirely (the CPU tasks container for sandboxed Gym), with no reason to carry those
    variables, so reading them there would silently yield model defaults and quietly run an
    evaluation colocated that the operator asked to be sandboxed. Resolving at compile time also
    means a deployment that cannot sandbox is refused at submit, which is what
    :func:`require_sandbox_available` already claims.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    host_provider: str
    runtime_image: str
    job_storage_pvc_claim: str | None
    environment_sub_path: str
    workspace_sub_path: str
    resources: dict[str, str] | None = None
    host_provider_options: dict[str, Any] = Field(default_factory=dict)
    egress_allow: tuple[str, ...] = ()
    policy_base_urls: tuple[str, ...] = ()
    episode_backend: str
    allow_insecure_memory_backend: bool = False
    approved_images: tuple[str, ...] = ()
    # Left out of the serialized plan while at their defaults (see `serialized`), so a worker from before they
    # existed still accepts a plan that does not use them.
    limits: GymSandboxLimits | None = None
    container_storage_bytes: int | None = Field(default=None, gt=0)
    container_storage_discard: bool = False
    job_mount_root: str = Field(default=DEFAULT_SANDBOX_JOB_MOUNT_ROOT, pattern=r"^/")
    rollout_protocol: Literal["sync", "async"] = "sync"

    @property
    def record_rollouts(self) -> bool:
        return self.limits is not None and self.limits.min_dispatch_budget_s is not None

    def serialized(self) -> str:
        """The plan as JSON for the job step, without the newer settings that are at their defaults."""
        at_default = {
            name
            for name, is_default in (
                ("limits", self.limits is None),
                ("container_storage_bytes", self.container_storage_bytes is None),
                ("container_storage_discard", not self.container_storage_discard),
                ("job_mount_root", self.job_mount_root == DEFAULT_SANDBOX_JOB_MOUNT_ROOT),
                ("rollout_protocol", self.rollout_protocol == "sync"),
            )
            if is_default
        }
        return self.model_dump_json(exclude=at_default)

    @model_validator(mode="after")
    def require_provider_storage(self) -> SandboxPlan:
        if self.host_provider not in _PROVIDERS_WITHOUT_PVC and not self.job_storage_pvc_claim:
            raise ValueError(f"the {self.host_provider} Gym host provider requires job_storage_pvc_claim")
        return self


def resolve_sandbox_plan(
    config: EvaluatorConfig,
    target: GymRunnerTarget,
    *,
    sandbox_server_protocol: str | None = None,
    profile: str | None = None,
) -> SandboxPlan | None:
    """The sandbox settings for this target, or ``None`` when the deployment runs Gym colocated.

    Raises rather than falling back: a cluster that cannot sandbox refuses the run instead of
    quietly running user environment code beside this job's credentials. A FileSet environment
    cannot run colocated at all -- ``GymAgentTaskRunner`` would ignore the staged package.
    """
    if has_staged_environment(target):
        require_fileset_environment_sandboxed(target, config, profile=profile)
    if not config.sandboxed_gym_for_profile(profile):
        if target.docker:
            raise SandboxUnavailableError(
                "`docker: true` needs sandboxed Gym execution, but this deployment runs Gym in the job container "
                "(`sandboxed_gym_default` or its profile override is off)"
            )
        return None
    require_sandbox_available(config, target)
    require_no_plaintext_credentials(target)
    docker = _docker_profile(config) if target.docker else None
    if docker is None:
        runtime_image = config.sandbox_runtime_image or get_qualified_image(GYM_HOST_IMAGE)
        host_provider_options = dict(config.sandbox_host_provider_options)
        resources = config.sandbox_resources
        egress_allow = tuple(config.sandbox_egress_allow)
        container_storage_bytes = None
    else:
        runtime_image = docker.runtime_image
        host_provider_options = _merged(config.sandbox_host_provider_options, docker.host_provider_options)
        resources = {**(config.sandbox_resources or {}), **(docker.resources or {})} or None
        egress_allow = _job_egress_allow(config, target)
        container_storage_bytes = (
            quantity_bytes(docker.container_storage_size) if docker.container_storage_size is not None else None
        )
    limits = config.sandboxed_gym_limits.get(profile or "default")
    if limits is not None:
        # The host's lifetime starts when it is created, so Gym's startup uses part of it.
        if (
            target.collection_timeout_s is not None
            and target.startup_timeout_s + target.collection_timeout_s > limits.host_ttl_s
        ):
            raise SandboxUnavailableError(
                f"startup_timeout_s={target.startup_timeout_s:g} plus "
                f"collection_timeout_s={target.collection_timeout_s:g} exceeds the profile's "
                f"host_ttl_s={limits.host_ttl_s}, so the Gym host could expire during collection"
            )
        if limits.min_dispatch_budget_s is not None:
            if target.collection_timeout_s is None or target.collection_timeout_s <= limits.min_dispatch_budget_s:
                raise SandboxUnavailableError(
                    f"Dispatch requires more than {limits.min_dispatch_budget_s}s remaining, "
                    f"collection_timeout_s={target.collection_timeout_s}"
                )
            if target.reward_key != "reward" or target.scoring != "gym":
                raise SandboxUnavailableError("Recorded rollouts require scalar Gym scoring with reward_key=reward")
            if rollout_parallelism(target.concurrency)[0] != 1 or target.num_repeats != 1:
                raise SandboxUnavailableError(
                    "Bounded rollout admission requires single-row requests and num_repeats=1"
                )
        if limits.egress_allow is not None:
            if not set(limits.egress_allow).issubset(egress_allow):
                raise SandboxUnavailableError("Profile egress_allow cannot widen deployment egress")
            egress_allow = limits.egress_allow
            _require_model_route(config, target, egress_allow)
        if (
            config.sandbox_episode_backend == OPENSANDBOX_PROVIDER
            and config.sandbox_host_provider != OPENSANDBOX_PROVIDER
        ):
            raise SandboxUnavailableError("This profile requires an OpenSandbox host for OpenSandbox episodes")
        if config.sandbox_host_provider == OPENSANDBOX_PROVIDER and not sandbox_server_protocol:
            raise SandboxUnavailableError("A bounded OpenSandbox profile requires sandbox_server_protocol")
    # In-cluster OpenSandbox speaks http. If we leave this unset, the host probes the
    # sandbox over https and the readiness wait times out.
    if config.sandbox_host_provider == OPENSANDBOX_PROVIDER and sandbox_server_protocol:
        connection = dict(host_provider_options.get("connection") or {})
        connection["protocol"] = sandbox_server_protocol
        if limits is not None:
            connection["use_server_proxy"] = True
        host_provider_options["connection"] = connection
    if host_provider_options.get("agent_bundle") is not None:
        # Only the OpenSandbox server runs the agent-bundle init container.
        if config.sandbox_host_provider != OPENSANDBOX_PROVIDER:
            raise SandboxUnavailableError(
                "`sandbox_host_provider_options.agent_bundle` requires `sandbox_host_provider: opensandbox`."
            )
        bundle = SandboxAgentBundle.model_validate(host_provider_options["agent_bundle"])
        host_provider_options["agent_bundle"] = bundle.model_dump(mode="json")
    if config.sandbox_host_provider == OPENSANDBOX_PROVIDER:
        try:
            host_disk_request_gib(resources, host_provider_options.get("create") or {})
        except ValueError as exc:
            setting = "`sandbox_docker_profile.resources`" if docker else "`sandbox_resources`"
            raise SandboxUnavailableError(f"{setting}: {exc}") from None
    return SandboxPlan(
        limits=limits,
        host_provider=config.sandbox_host_provider,
        runtime_image=runtime_image,
        job_storage_pvc_claim=config.sandbox_job_storage_pvc_claim,
        environment_sub_path=config.sandbox_environment_sub_path,
        workspace_sub_path=config.sandbox_workspace_sub_path,
        resources=resources,
        host_provider_options=host_provider_options,
        egress_allow=() if target.model_type == "none" else egress_allow,
        policy_base_urls=() if target.model_type == "none" else tuple(config.sandbox_policy_base_urls),
        episode_backend=config.sandbox_episode_backend,
        allow_insecure_memory_backend=config.sandbox_allow_insecure_memory_backend,
        approved_images=tuple(config.sandbox_approved_images),
        container_storage_bytes=container_storage_bytes,
        container_storage_discard=docker is not None and docker.container_storage_discard,
        job_mount_root=config.sandbox_job_mount_root,
        rollout_protocol=config.sandbox_rollout_protocol,
    )


def _docker_profile(config: EvaluatorConfig) -> SandboxDockerProfile:
    """The deployment's Docker profile for a job that sets ``docker: true``, refused where it can't apply."""
    if config.sandbox_docker_profile is None:
        raise SandboxUnavailableError(
            "`docker: true` needs the deployment's `sandbox_docker_profile`, which this deployment does not set"
        )
    if config.sandbox_host_provider != OPENSANDBOX_PROVIDER:
        raise SandboxUnavailableError(
            f"`docker: true` needs the `opensandbox` host provider with a Kata runtime class; the "
            f"`{config.sandbox_host_provider}` host provider can't run the Docker-enabled Gym host"
        )
    return config.sandbox_docker_profile


def _merged(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """``override`` over ``base``: nested mappings merge key by key, and any other value replaces."""
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        merged[key] = _merged(current, value) if isinstance(current, Mapping) and isinstance(value, Mapping) else value
    return merged


def require_fileset_environment_sandboxed(
    target: GymRunnerTarget, config: EvaluatorConfig, *, profile: str | None = None
) -> None:
    """Refuse a custom environment that colocated execution would silently ignore."""
    if not has_staged_environment(target):
        return
    if not config.sandboxed_gym_for_profile(profile):
        what = (
            "A registered agent's Gym package"
            if isinstance(target.source, RegisteredAgentSource)
            else "Gym environment FileSets"
        )
        raise SandboxUnavailableError(
            f"{what} require sandboxed execution. Enable sandboxing for the selected profile via "
            "`sandboxed_gym_profiles` or `sandboxed_gym_default`, or select a Gym agent by "
            "`component` without `target.environment`, so colocated GymAgentTaskRunner cannot ignore the staged package."
        )
    require_sandbox_available(config, target)
    require_no_plaintext_credentials(target)


def job_storage_pvc_name(profile: BaseExecutionProfile) -> str | None:
    """PVC claim used by Kubernetes/Volcano execution-profile job storage, if any."""
    if not isinstance(profile, KubernetesJobExecutionProfile | VolcanoJobExecutionProfile):
        return None
    pvc_name = profile.config.storage.pvc_name
    return pvc_name or None


def require_fileset_sandbox_storage_identity(
    target: GymRunnerTarget,
    config: EvaluatorConfig,
    *,
    execution_profile: BaseExecutionProfile | None,
) -> None:
    """Fail when staging would write PVC A and OpenSandbox would mount PVC B."""
    if not has_staged_environment(target) or config.sandbox_host_provider in _PROVIDERS_WITHOUT_PVC:
        return
    job_claim = job_storage_pvc_name(execution_profile) if execution_profile is not None else None
    sandbox_claim = config.sandbox_job_storage_pvc_claim
    if job_claim is None or sandbox_claim is None:
        return
    if job_claim != sandbox_claim:
        raise SandboxUnavailableError(
            f"FileSet-backed Gym execution stages onto the Jobs execution-profile storage PVC "
            f"{job_claim!r} but OpenSandbox mounts `sandbox_job_storage_pvc_claim` {sandbox_claim!r}. "
            f"Set `sandbox_job_storage_pvc_claim` to {job_claim!r} so the staged environment is the "
            "one the Gym host mounts."
        )


def _egress_rules(plan: SandboxPlan) -> list[dict[str, Any]]:
    """Parse `host:port` egress entries into the host spec's rule shape.

    A malformed entry raises rather than being skipped: an allowlist that silently drops what it
    cannot parse grants less than the operator asked for, and the run then fails at a network call
    with nothing pointing back at the typo.
    """
    rules: list[dict[str, Any]] = []
    for entry in plan.egress_allow:
        host, separator, port = entry.rpartition(":")
        if not separator or not host or not port.isdigit():
            raise SandboxUnavailableError(f"`sandbox_egress_allow` entries must be `host:port`; got {entry!r}")
        rules.append({"host": host, "port": int(port)})
    return rules


def staged_environment_format(persistent_storage_path: Path | None) -> EnvironmentFormat | None:
    """The format of the package the stage step left on this job's storage, or ``None``.

    ``None`` covers no storage path, no staged tree and an unreadable manifest alike: the host
    revalidates the package itself and reports a bad one with a better error than this could.
    """
    if persistent_storage_path is None:
        return None
    manifest_path = persistent_storage_path / ENVIRONMENT_STORAGE_DIR / ENVIRONMENT_MANIFEST_FILENAME
    try:
        raw_manifest = manifest_path.read_bytes()
    except OSError:
        return None
    try:
        return parse_environment_manifest(raw_manifest).format
    except GymEnvironmentPackageError:
        return None


def job_mount_path(plan: SandboxPlan, name: str) -> str:
    """Where the job's ``name`` directory (environment, dataset or work) is in the Gym host's sandbox."""
    return posixpath.join(plan.job_mount_root, name)


def staged_environment_mount_path(plan: SandboxPlan | None) -> str | None:
    """Where the host finds the staged environment, for files written into it that name their own location.

    ``None`` while it is the default, so the stage step's spec stays one that a worker from before this setting
    accepts.
    """
    if plan is None or plan.job_mount_root == DEFAULT_SANDBOX_JOB_MOUNT_ROOT:
        return None
    return job_mount_path(plan, ENVIRONMENT_MOUNT_NAME)


def environment_offline(plan: SandboxPlan, environment_format: EnvironmentFormat | None) -> bool:
    """Derived, never submitted: ``wheels-v1`` promises no index, an empty allowlist promises no other fetch.

    The Docker provider records the allowlist without enforcing it, so emptiness means nothing there.
    """
    if plan.host_provider == DOCKER_PROVIDER:
        return False
    return environment_format == EnvironmentFormat.WHEELS_V1 and not plan.egress_allow


def host_env(target: GymRunnerTarget, *, workspace: str) -> dict[str, str]:
    """The target's own environment variables, for the Gym host container.

    Two sources, both belonging to the job rather than the deployment: ``env_vars`` travels on the
    spec, and ``env_secrets`` was resolved by the service into *this* container's environment, which
    is the only place its value exists. Without this the host runs with neither, and an environment
    that needs a model API key fails inside the sandbox with no indication that the credential it
    was given never arrived.

    Credential-shaped ``env_vars`` never reach here: ``require_no_plaintext_credentials`` refuses
    the run instead, since the sandbox executes the environment's own code.
    """
    env = dict(target.env_vars)
    try:
        env.update(env_secret_values(target.env_secrets, JobEnvSecretSource(workspace=workspace)))
    except ValueError as error:
        raise SandboxUnavailableError(str(error)) from error
    return env


def rollout_parallelism(concurrency: int) -> tuple[int, int]:
    """``(rollout_chunk_size, rollout_max_in_flight)`` running at most ``concurrency`` rollouts at once."""
    chunk_size = math.ceil(concurrency / _MAX_ROLLOUT_POSTS_IN_FLIGHT)
    return chunk_size, concurrency // chunk_size


def serve_config(
    target: GymRunnerTarget,
    plan: SandboxPlan,
    *,
    job_id: str,
    sandbox_id: str,
    workspace: str = "default",
    persistent_storage_path: Path | None = None,
) -> dict[str, Any]:
    """Assemble the ``SandboxedGymServeConfig`` payload for one evaluation.

    Job-derived and deployment-derived settings meet here and nowhere else: the target supplies the
    environment selection and its own environment variables, the resolved plan supplies the cluster
    facts, and the broker token and rollout URL are minted by the session itself.

    ``job_id`` is the job's name, which names its storage. ``sandbox_id`` is what its sandboxes are
    labelled, owned and swept by, so it must be unique across workspaces: the job's entity UUID on the
    platform. A name would let a job in one workspace sweep another workspace's job of the same name.
    """
    environment_pvc_claim = plan.job_storage_pvc_claim
    if plan.host_provider in _PROVIDERS_WITHOUT_PVC and not environment_pvc_claim:
        # A Docker host resolves this directory under its configured root_dir; a sandbox-backend host with
        # nothing staged has no root_dir and ignores it, but the serve config still needs a name. The job's unique
        # id, because platform job names can repeat across workspaces.
        environment_pvc_claim = sandbox_id
    host_provider_options = dict(plan.host_provider_options)
    if plan.host_provider == OPENSANDBOX_PROVIDER:
        # The service can compile with an older wheel. The worker owns the Gym revision
        # the host must report, even if the serialized plan supplies a different value.
        revision = getattr(gym_host_models, "PINNED_GYM_REVISION", None)
        if not revision:
            raise SandboxUnavailableError(
                "OpenSandbox requires Gym revision checks. Upgrade the Gym task image or install "
                "a nemo-sandboxed-gym release that supports required_gym_revision."
            )
        host_provider_options["required_gym_revision"] = revision
    fileset_environment = has_staged_environment(target)

    if fileset_environment:
        # Each FileSet is staged onto this job's persistent directory. A shared environment mount
        # would miss that tree (and let concurrent jobs clobber each other).
        environment_sub_path = f"jobs/{workspace}/{job_id}/{plan.environment_sub_path}"
        workspace_sub_path = f"jobs/{workspace}/{job_id}/{plan.workspace_sub_path}"
    else:
        environment_sub_path = plan.environment_sub_path
        # Job-scoped, unlike the shared read-only environment mount: the configured workspace
        # sub-path is deployment-wide, so two concurrent evaluations would otherwise scribble over
        # each other's state in one directory.
        workspace_sub_path = f"{plan.workspace_sub_path.rstrip('/')}/{job_id}"

    # Without a PVC, a staged environment is read from the job's own storage directory: a Docker host binds it,
    # and a sandbox-backend host copies from it into the sandbox. Point the provider's root_dir there instead of
    # reconstructing a Kubernetes PVC layout under its configured root, and name the directories the stage step
    # wrote rather than the deployment's PVC sub-paths. Keep this trusted runtime path out of the submitted target.
    if fileset_environment and plan.host_provider in _PROVIDERS_WITHOUT_PVC:
        if persistent_storage_path is None:
            raise SandboxUnavailableError(
                f"the {plan.host_provider} Gym host provider reads the staged environment from the job's storage, "
                "but this job has no persistent storage path"
            )
        persistent_storage_path = persistent_storage_path.resolve()
        host_provider_options["root_dir"] = str(persistent_storage_path.parent)
        environment_pvc_claim = persistent_storage_path.name
        environment_sub_path = ENVIRONMENT_STORAGE_DIR
        workspace_sub_path = WORKSPACE_STORAGE_DIR

    chunk_size, max_in_flight = rollout_parallelism(target.concurrency)
    if target.collection_timeout_s is None:
        chunk_deadline_s = float(gym_host_models.DEFAULT_HOST_TTL_S)
    else:
        chunk_deadline_s = target.collection_timeout_s + _HOST_DEADLINE_GRACE_S

    offline = fileset_environment and environment_offline(plan, staged_environment_format(persistent_storage_path))
    env = host_env(target, workspace=workspace)
    if "NHX_GYM_RECORD_ROLLOUTS" in env:
        raise SandboxUnavailableError("Evals owns NHX_GYM_RECORD_ROLLOUTS")
    if plan.record_rollouts:
        env["NHX_GYM_RECORD_ROLLOUTS"] = "1"
    if offline and UV_OFFLINE_ENV_KEY in env:
        # The host keeps a pre-set UV_OFFLINE, so a job-authored value would override the deployment's decision.
        raise SandboxUnavailableError(
            f"`env_vars` sets {UV_OFFLINE_ENV_KEY}, but the deployment runs this wheels-v1 environment offline "
            "and owns that setting; remove it from the target"
        )
    if ROUTE_FAILURES_TO_SIDECAR_ENV_KEY in env:
        raise SandboxUnavailableError(
            f"`env_vars` sets {ROUTE_FAILURES_TO_SIDECAR_ENV_KEY}, but Evals owns that setting: every evaluation "
            "reports a failed rollout as a failed trial; remove it from the target"
        )
    # A failed rollout comes back as Gym's failure row, which the runner turns into a FAILED trial carrying
    # its cause, and the rest of the batch is still scored. Without it Gym raises on the first failed `/run`
    # and the job loses every rollout. Evals' hosts only: GRPO provisions its own, which keep Gym's default.
    env[ROUTE_FAILURES_TO_SIDECAR_ENV_KEY] = "1"

    environment_mount_path = job_mount_path(plan, ENVIRONMENT_MOUNT_NAME)
    host_limits: dict[str, Any] = {}
    broker_limits: dict[str, Any] = {}
    if limits := plan.limits:
        host_limits.update(ttl_s=limits.host_ttl_s, max_request_bytes=limits.max_request_bytes)
        if limits.min_dispatch_budget_s is not None:
            if target.collection_timeout_s is None:
                raise SandboxUnavailableError("Bounded admission requires collection_timeout_s")
            # Even a rollout sent as the window closes reaches its own deadline before collection ends, so one
            # that hangs fails alone instead of taking the finished rollouts with it.
            chunk_deadline_s = float(limits.min_dispatch_budget_s - ROLLOUT_REPORT_MARGIN_S)
            host_limits.update(
                rollout_max_attempts=1,
                rollout_admission_window_s=target.collection_timeout_s - limits.min_dispatch_budget_s,
            )
        broker_limits.update(
            max_ttl_s=limits.episode_ttl_s,
            default_ttl_s=min(300, limits.episode_ttl_s),
            max_exec_timeout_s=limits.max_exec_timeout_s,
            default_exec_timeout_s=min(180, limits.max_exec_timeout_s),
            max_request_bytes=limits.max_request_bytes,
            reject_excess_timeouts=True,
            derive_resource_limits=True,
        )
        if plan.episode_backend == OPENSANDBOX_PROVIDER:
            # Never copy host-specific credentials or headers into the episode backend.
            broker_limits["backend_options"] = {
                "connection": {"protocol": host_provider_options["connection"]["protocol"], "use_server_proxy": True}
            }
    # By default a sandbox may reach the worker's resolvers, which in a cluster means cluster DNS. A model-free
    # run has no name to look up, not even the broker's: Evals never sets a broker name, so it publishes an IP.
    resolvers = {"resolver_addresses": ()} if target.model_type == "none" else {}
    return {
        "job_id": sandbox_id,
        **({"start_not_after": target.start_not_after.isoformat()} if target.start_not_after is not None else {}),
        "host_provider": plan.host_provider,
        "environment_path": environment_mount_path if fileset_environment else None,
        "environment_offline": offline,
        # GRPO leaves this off: its documented wheels-v1 contract vendors Gym's own closure.
        "reuse_image_gym_install": True,
        "sandbox": {
            **host_limits,
            "image": plan.runtime_image,
            "env_mount_path": environment_mount_path,
            "dataset_mount_path": job_mount_path(plan, "dataset"),
            "work_mount_path": job_mount_path(plan, "work"),
            # One claim, two sub-paths. The environment mount is read-only and the workspace is not,
            # so they must not resolve to the same directory.
            "environment_pvc_claim": environment_pvc_claim,
            "environment_sub_path": environment_sub_path,
            "workspace_pvc_claim": environment_pvc_claim,
            "workspace_sub_path": workspace_sub_path,
            "resources": plan.resources,
            "rollout_chunk_size": chunk_size,
            "rollout_max_in_flight": max_in_flight,
            "bootstrap_timeout_s": target.startup_timeout_s,
            "rollout_timeout_s": chunk_deadline_s,
            "host_provider_options": host_provider_options,
            "network_policy": {"egress_allow": _egress_rules(plan), **resolvers},
            "container_storage_bytes": plan.container_storage_bytes,
            "container_storage_discard": plan.container_storage_discard,
            "rollout_protocol": plan.rollout_protocol,
        },
        "episode_broker": {
            "job_id": sandbox_id,
            **broker_limits,
            # Codex episodes reach their model at the Gym host's address. The host keeps DNS to find the provider.
            **({"resolver_addresses": ()} if target.agent_ref_name == "deepswe_codex_agent" else resolvers),
            "backend": plan.episode_backend,
            **({"private_model_routes": True} if target.agent_ref_name == "deepswe_codex_agent" else {}),
            "allow_insecure_memory_backend": plan.allow_insecure_memory_backend,
            "approved_images": plan.approved_images,
        },
        # The host reaches a model through these. The broker's own address is added by the
        # orchestrator, so it is deliberately absent here.
        "policy_base_urls": plan.policy_base_urls,
        "gym_global_config": gym_global_config(target),
        "host_env": env,
    }


def _require_rollout_recording(host: gym_host_models.GymHostHandle) -> None:
    """A matching Gym revision alone does not guarantee active collector recording."""
    message = "Bounded rollouts require active rollout recording. Upgrade the Gym host image and enable recording."
    try:
        with gym_host_models.open_host(host, host.health_url, timeout=30) as response:
            health = json.load(response)
    except (OSError, ValueError) as exc:
        raise SandboxUnavailableError(f"Could not verify Gym host health. {message}") from exc
    features = health.get("features") if isinstance(health, dict) else None
    if not isinstance(features, list) or "rollout_recording_v1" not in features or health.get("status") != "ready":
        raise SandboxUnavailableError(message)


class SessionBackedGymRunner:
    """Provisions a sandboxed Gym host for the duration of one ``run_tasks`` and collects from it.

    The session's lifetime is the run's, which is why provisioning happens here rather than at
    target-resolution time: a host outliving its run is a leaked pod holding a PVC, and one created
    before the run is charged for whatever setup happens in between. Torn down in ``finally``, so a
    failed collection reclaims it too.
    """

    #: Job id used when the run has none -- an in-process run outside the platform. The broker requires a
    #: non-empty id because it scopes episode ownership and orphan reconciliation by it.
    LOCAL_JOB_ID = "agent-eval-local"

    def __init__(
        self,
        *,
        target: GymRunnerTarget,
        plan: SandboxPlan,
        job_id: str | None,
        job_uid: str | None = None,
        workspace: str = "default",
        persistent_storage_path: Path | None = None,
        progress: RolloutProgress | None = None,
        attempt_id: str | None = None,
    ) -> None:
        """Keep the resolved plan and the job's storage identity for ``run_tasks``.

        ``workspace`` and ``persistent_storage_path`` exist so a FileSet-backed host mounts the
        tree the stage step wrote, rather than a shared deployment-wide environment cache.

        A platform job's sandboxes are labelled with ``job_uid``, its entity UUID, not ``job_id``, its
        name: names are unique only within a workspace, and the job's sandbox sweeps match the label.

        ``progress`` receives each chunk of rollouts as the host returns it.
        """
        if job_id and not job_uid:
            raise SandboxUnavailableError(
                f"{NEMO_JOB_UID_ENVVAR} is not set for job {job_id!r}. Sandboxed Gym labels a job's sandboxes "
                "with the job's unique id; the job name is not unique across workspaces. Upgrade the jobs "
                "controller, which sets it."
            )
        self._target = target
        self._plan = plan
        self._job_id = job_id or self.LOCAL_JOB_ID
        self._sandbox_id = job_uid if job_id and job_uid else self.LOCAL_JOB_ID
        # A platform job sweeps by its unique id, which no other job shares. LOCAL_JOB_ID is shared by every
        # local run, so a local run doesn't sweep: it could destroy the host of another local run in progress.
        self._should_sweep_before_start = self._sandbox_id != self.LOCAL_JOB_ID
        self._workspace = workspace
        self._persistent_storage_path = persistent_storage_path
        self._progress = progress
        self._attempt_id = attempt_id
        self._delegate: Any | None = None
        self._rollout_settings: dict[str, Any] = {}

    def runner_info(self) -> Any:
        """Identify the run before a session exists, so provenance does not depend on provisioning."""
        from nhx_evals_sdk.agent_eval.trials import RunnerInfo

        info = (
            self._delegate.runner_info()
            if self._delegate is not None
            else RunnerInfo(
                name="gym", kind="runner", config={"mode": "sandboxed", "reward_key": self._target.reward_key}
            )
        )
        return info.model_copy(
            update={
                "config": {
                    **info.config,
                    **self._rollout_settings,
                    "resources_server": self._target.resources_server,
                    "agent": self._target.agent,
                    "env_secrets": {name: ref.root for name, ref in self._target.env_secrets.items()},
                }
            }
        )

    def run_aggregate_scores(self) -> Any:
        if self._delegate is None:
            return []
        return self._delegate.run_aggregate_scores()

    def scoring_metrics(self, task: Any, trials: Any) -> Any:
        """The task's metrics, with its Gym reward metric extended to the reward components its trials report.

        ``SandboxedGymAgentTaskRunner``'s ``TrialAwareMetricsProvider`` hook, which ``AgentEvaluator`` calls
        on the runner it was handed: this one, not the delegate. Without it a multi-reward server's
        components stay in trial metadata unscored.
        """
        from nhx_evals_sdk.agent_eval.runtimes.gym.results import gym_scoring_metrics

        return gym_scoring_metrics(task, trials, scoring=self._target.scoring)

    async def run_tasks(self, tasks: Any, config: Any = None) -> Any:
        import sandboxed_gym.orchestrator as gym_orchestrator
        from nhx_evals_sdk.agent_eval.runtimes.gym.results import reject_reward_views
        from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import (
            SandboxedGymAgentTaskRunner,
            SandboxedGymRuntimeConfig,
        )
        from sandboxed_gym import SandboxedGymOrchestrator, SandboxedGymServeConfig
        from sandboxed_gym.job_reaper import reap_job_sandboxes

        self._target.require_start_window()
        reject_reward_views(tasks, self._target.scoring)
        private_model = self._target.agent_ref_name == "deepswe_codex_agent"
        if private_model and not self._plan.record_rollouts:
            raise SandboxUnavailableError("Private DeepSWE routes require a bounded profile with rollout recording")
        if self._plan.record_rollouts:
            from nemo_evals.jobs.gym_scoring import require_scalar_metrics, scoring_row, scoring_rows

            require_scalar_metrics(tasks)

        payload = serve_config(
            self._target,
            self._plan,
            job_id=self._job_id,
            sandbox_id=self._sandbox_id,
            workspace=self._workspace,
            persistent_storage_path=self._persistent_storage_path,
        )
        serve = SandboxedGymServeConfig.model_validate(payload)
        self._rollout_settings = {
            "rollout_chunk_size": serve.sandbox.rollout_chunk_size,
            "rollout_max_in_flight": serve.sandbox.rollout_max_in_flight,
            "rollout_timeout_s": serve.sandbox.rollout_timeout_s,
            "startup_timeout_s": serve.sandbox.bootstrap_timeout_s,
            "collection_timeout_s": self._target.collection_timeout_s,
            "environment_offline": serve.environment_offline,
            "rollout_protocol": serve.sandbox.rollout_protocol,
        }
        # Sandboxes an earlier attempt of this job left behind, when its pod was killed before its own
        # sweep ran: a rerun reuses the job's storage, and they would keep writing to it. This run starts
        # the job's only Gym session, so nothing of its own exists yet. Never raises: a sweep that fails
        # leaves things as they were. A platform job only; see ``__init__``.
        serve.require_start_window()
        if self._should_sweep_before_start:
            await asyncio.to_thread(
                reap_job_sandboxes,
                serve.job_id,
                host_provider=serve.host_provider,
                host_provider_options=serve.sandbox.host_provider_options,
            )
        # Armed here, on the event loop's thread, because only the main thread can install a signal
        # handler: `start` arms the same reaper, but in a worker thread it gets only `atexit`. A cancel
        # (SIGTERM) then can't unwind past `start` blocked on the host's readiness, or past a blocked
        # rollout, before the kubelet's SIGKILL, so `atexit` never runs and the host outlives the job.
        # With the handler, SIGTERM destroys every sandbox labelled with this job, then exits by the signal.
        serve.require_start_window()
        gym_orchestrator.install_job_sandbox_reaper(
            serve.job_id,
            host_provider=serve.host_provider,
            host_provider_options=serve.sandbox.host_provider_options,
        )
        orchestrator = SandboxedGymOrchestrator()
        # `start` provisions a host and blocks on its readiness probe, so it runs off the event loop.
        launches = None
        evidence = []
        if self._plan.record_rollouts and (
            self._target.resources_server == "deepswe_resources_server" or private_model
        ):
            from nemo_evals.jobs.gym_launches import Launches
            from nemo_helix_plugin.jobs.constants import NEMO_JOB_TASK_ENVVAR
            from sandboxed_gym.broker import EpisodeBrokerServer

            pod_uid = os.environ.get(NEMO_JOB_TASK_ENVVAR)
            if not pod_uid or not self._attempt_id or config is None or not config.run_id or not config.work_dir:
                raise SandboxUnavailableError("Missing Gym attempt, worker or bundle directory")
            launches = Launches(tasks, live=self._target.model_type != "none")
            broker = EpisodeBrokerServer(serve.broker_config(), observer=launches)
            session = await asyncio.to_thread(orchestrator.start, serve, broker=broker)
        else:
            session = await asyncio.to_thread(orchestrator.start, serve)
        try:
            descriptor = session.descriptor()
            if self._plan.record_rollouts:
                await asyncio.to_thread(_require_rollout_recording, session.host)

            async def collect(examples, **kwargs):
                if not self._plan.record_rollouts:
                    return await session.arun_rollouts(examples, **kwargs)
                if on_results := kwargs.get("on_results"):
                    # Progress counts each row as final scoring will.
                    kwargs["on_results"] = lambda rows: on_results([scoring_row(row) for row in rows])
                rows = await session.arun_rollouts(examples, **kwargs)
                projected = scoring_rows(rows, len(examples))
                if launches is not None:
                    from nemo_evals.jobs.gym_scoring import audit_row

                    evidence.extend(audit_row(row) for row in rows)
                return projected

            self._delegate = SandboxedGymAgentTaskRunner(
                config=SandboxedGymRuntimeConfig(
                    private_rollout_ids=private_model,
                    rollout_url=descriptor.rollout_url,
                    auth_token=descriptor.rollout_auth_token,
                    headers=dict(descriptor.headers),
                    agent_ref_name=self._target.agent_ref_name or self._target.agent,
                    num_repeats=self._target.num_repeats,
                    reward_key=self._target.reward_key,
                    scoring=self._target.scoring,
                ),
                collect=functools.partial(
                    collect_reporting,
                    functools.partial(collect_within, collect, timeout_s=self._target.collection_timeout_s),
                    progress=self._progress,
                ),
            )
            trials = await self._delegate.run_tasks(tasks, config)
        finally:
            await asyncio.to_thread(session.shutdown)
        if launches is not None:
            launches.attach(evidence)
            audit = dict(
                job_id=self._sandbox_id,
                attempt_id=self._attempt_id,
                pod_uid=pod_uid,
                run_id=config.run_id,
                task_ids=[task.id for task in tasks],
                rows=evidence,
                teardown=dict(
                    host_closed=session.shutdown_complete,
                    episodes_closed=launches.all_closed(),
                    episode_counts=launches.counts(),
                ),
            )
            # The existing SDK bundle is the only publication boundary.
            path = Path(config.work_dir) / "gym-collection.json"
            path.write_text(json.dumps(audit, allow_nan=False))
        return trials


async def collect_reporting(
    collect: Callable[..., Awaitable[list[Any]]],
    examples: list[dict[str, Any]],
    *,
    progress: RolloutProgress | None,
) -> list[Any]:
    """Run ``collect``, telling ``progress`` how many rollouts it plans and each chunk of results as it returns."""
    if progress is None:
        return await collect(examples)
    await tell(progress.planned(len(examples)))
    try:
        return await collect(examples, on_results=progress.finished)
    finally:
        await tell(progress.stopped())


async def collect_within(
    collect: Callable[..., Awaitable[list[Any]]],
    examples: list[dict[str, Any]],
    *,
    timeout_s: float | None,
    on_results: Callable[[list[Any]], Awaitable[None]] | None = None,
) -> list[Any]:
    """Run ``collect`` under one absolute deadline, or none when ``timeout_s`` is ``None``."""
    try:
        async with asyncio.timeout(timeout_s) as deadline:
            if on_results is None:
                return await collect(examples)
            return await collect(examples, on_results=on_results)
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        raise CollectionTimeoutError(
            f"sandboxed Gym rollout collection exceeded collection_timeout_s={timeout_s:g}s; collection aborted."
        ) from exc


def sandbox_plan_from_environment() -> SandboxPlan | None:
    """The plan the compiler resolved for this job, or ``None`` when Gym runs colocated."""
    raw = os.environ.get(GYM_SANDBOX_PLAN_ENVVAR)
    if not raw:
        return None
    return SandboxPlan.model_validate_json(raw)
