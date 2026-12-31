# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Point Harbor agents at the Inference Gateway: check a gateway model at submit, wire it in the job."""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, status
from harbor.models.task.config import NetworkMode, NetworkPolicy, TaskConfig
from harbor.models.trial.config import AgentConfig as TrialAgentConfig
from harbor.trial.network_policy import resolve_agent_phase_policy
from nemo_agents_plugin.config import AgentsConfig
from nemo_agents_plugin.fabric.gateway_models import (
    gateway_model,
    gateway_models,
    is_gateway_url,
    model_base_url,
    model_configs,
)
from nemo_agents_plugin.runner.deployments_backend import resolve_agent_gateway_url, rewrite_fabric_config_base_urls
from nemo_agents_plugin.utils import get_base_url, get_internal_base_url
from nemo_evals.gateway.middleware.closed_book import MIDDLEWARE_NAME as CLOSED_BOOK_MIDDLEWARE
from nemo_evals.gateway.middleware.closed_book import ends_closed_book
from nemo_evals.gateway.middleware.evals_access import virtual_model_refusal
from nemo_evals.gateway.middleware.trial_recording import MIDDLEWARE_NAME, TrialRecordingConfig
from nemo_evals.gateway.policy import ModelAccess, ModelPolicy
from nemo_evals.gateway.tokens import TrialClaims
from nemo_evals.jobs.agent_spec import (
    GymRunnerTarget,
    HarborRunnerTarget,
    RegisteredAgentSource,
    registered_agent_config,
)
from nemo_evals.jobs.gateway_agents import GATEWAY_PLACEHOLDER_KEY
from nemo_evals.jobs.metric_resolution import HelixMetricModelResolver
from nemo_evals.jobs.secret_env import SecretEnvError
from nemo_evals.jobs.utils import run_with_isolated_async_client
from nemo_evals.source_authorization import SourceReadAuthorizer, authorize_source_read
from nemo_helix_plugin.auth import (
    current_auth_context,
    is_service_identity_id,
    platform_access_keys_enabled,
    platform_auth_enabled,
)
from nemo_helix_plugin.auth.access_keys.types import validate_service_attributes
from nemo_helix_plugin.client.adapter import AsyncHelixClient, client_from_platform
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NemoClientError, NotFoundError
from nemo_helix_plugin.client.tls import NHX_CLIENT_SSL_CERT_FILE_ENVVAR, client_certificate_authority_from_env
from nemo_helix_plugin.config import LOOPBACK_ADDRESSES
from nemo_helix_plugin.inference_middleware_models import VirtualModel
from nemo_helix_plugin.jobs.api_factory import EnvironmentVariable
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.refs import (
    is_passthrough_virtual_model,
    model_entity_route_openai_url,
    parse_workspace_name_ref,
    split_adapter_ref,
    workspace_openai_route_url,
)
from nemo_helix_plugin.virtual_models.client import AsyncVirtualModelsClient, VirtualModelsClient
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborEnvironmentConfig, HarborRuntimeConfig
from nhx_evals_sdk.values import ModelRef
from nhx_evals_sdk.values.common import SecretRef

logger = logging.getLogger(__name__)


async def _resolve_gateway_model(
    model: ModelRef, *, async_sdk: AsyncHelixClient | None, authorize: SourceReadAuthorizer | None
) -> AsyncHelixClient:
    """Resolve ``model`` through the platform client, returning ``async_sdk`` once verified."""
    if async_sdk is None:
        raise ValueError("resolving a gateway model requires a platform client")
    models_client = client_from_platform(async_sdk, AsyncModelsClient)
    await HelixMetricModelResolver(models_client, authorize=authorize).resolve_model(model)
    return async_sdk


async def _check_gym_gateway_model(
    model: ModelRef, *, async_sdk: AsyncHelixClient | None, authorize: SourceReadAuthorizer | None
) -> None:
    if split_adapter_ref(model.root)[1] is not None:
        raise ValueError(
            f"a Gym `gateway_model` can't name a LoRA adapter ({model.root}): the job's gateway key "
            "may call only the VirtualModels it lists, and the gateway refuses an adapter requested through one. "
            "To evaluate an adapter, set `policy_*` in `hydra_params` and the key in `env_secrets` instead"
        )
    if platform_auth_enabled():
        if not platform_access_keys_enabled():
            raise ValueError(
                "platform auth is on, so a Gym `gateway_model` requires Scoped Access Keys: "
                "enable `auth.access_keys.enabled` on the platform"
            )
        submitter = current_auth_context()
        if submitter is not None and is_service_identity_id(submitter.principal_on_behalf_of or submitter.principal_id):
            raise ValueError(
                "a Gym `gateway_model` needs a per-job Scoped Access Key, which service accounts and platform "
                "services cannot mint: submit as a user, or set `policy_*` in `hydra_params` and the key in "
                "`env_secrets` instead"
            )
    await _resolve_gateway_model(model, async_sdk=async_sdk, authorize=authorize)


async def check_gateway_model(
    target: object,
    *,
    async_sdk: AsyncHelixClient | None,
    authorize: SourceReadAuthorizer | None,
) -> None:
    """Refuse a Harbor or Gym target whose gateway model is missing, unreadable by the caller, or uncallable.

    Raises:
        ValueError: No model or VirtualModel has the name, or platform auth is on and the target cannot
            authenticate to the gateway. For Gym, also an adapter, which its job's key can't call.
    """
    if isinstance(target, GymRunnerTarget):
        if target.gateway_model is not None:
            await _check_gym_gateway_model(target.gateway_model, async_sdk=async_sdk, authorize=authorize)
        return
    if not isinstance(target, HarborRunnerTarget) or target.gateway_model is None:
        return
    env = target.gateway_agent_env
    assert env is not None
    if platform_auth_enabled() and env.api_key_env not in target.env_secrets:
        raise ValueError(
            f"platform auth is on, so the agent needs a key to call the Inference Gateway: put a Helix access key "
            f"scoped to `inference` in env_secrets under {env.api_key_env}"
        )
    await _resolve_gateway_model(target.gateway_model, async_sdk=async_sdk, authorize=authorize)


#: The sandbox environment setting (OpenSandbox or backend) that lists the hosts a no-network sandbox may still reach.
AGENT_CHANNEL_HOSTS_KWARG = "agent_channel_hosts"
#: The sandbox environment setting (OpenSandbox or backend) naming the CA bundle its sandbox trusts for the gateway.
GATEWAY_CA_FILE_KWARG = "gateway_ca_file"
#: Step variable carrying the agents plugin's ``deployments.gateway_url_override`` to a task Job.
GATEWAY_URL_OVERRIDE_ENVVAR = "NEMO_EVALS_GATEWAY_URL_OVERRIDE"


def sandbox_agent_channel(environment: HarborEnvironmentConfig | None) -> list[str]:
    """The hosts a task Job's sandbox ``environment`` lets a no-network sandbox reach; none for one without a channel."""
    hosts = environment.kwargs.get(AGENT_CHANNEL_HOSTS_KWARG) if environment is not None else None
    return [host for host in hosts if isinstance(host, str)] if isinstance(hosts, list) else []


def agent_gateway_origin(*, sandboxed: bool, agent_channel: Sequence[str] = ()) -> str:
    """The platform origin an agent reaches from its task container.

    ``sandboxed`` is a Kubernetes task Job's OpenSandbox sandbox. It reaches the in-cluster API, or the agents
    plugin's ``deployments.gateway_url_override`` the Job was compiled with, by the name its ``agent_channel`` allows.
    Otherwise the task runs in Harbor's Docker task container, which reaches a loopback platform through
    ``host.docker.internal``.

    Raises:
        ValueError: The gateway is HTTPS and the sandbox would have to reach it by a name other than its own,
            which its certificate may not cover.
    """
    base_url = get_base_url()
    if not sandboxed:
        return resolve_agent_gateway_url(base_url, mode="docker")
    internal_base_url = get_internal_base_url()
    if internal_base_url is None and urlsplit(base_url).hostname not in LOOPBACK_ADDRESSES:
        internal_base_url = base_url
    origin = urlsplit(
        resolve_agent_gateway_url(
            base_url,
            mode="k8s",
            override=os.environ.get(GATEWAY_URL_OVERRIDE_ENVVAR) or None,
            internal_base_url=internal_base_url,
        )
    )
    name = agent_channel_name(origin.hostname or "", agent_channel)
    if name is None or name == origin.hostname:
        return origin.geturl()
    if origin.scheme == "https":
        raise ValueError(
            f"gateway_name_mismatch: sandboxes reach the gateway as {name}, but its certificate is for "
            f"{origin.hostname}: set deployments.gateway_url_override to https://{name}"
            f"{'' if origin.port is None else f':{origin.port}'}, with a certificate for that name"
        )
    netloc = name if origin.port is None else f"{name}:{origin.port}"
    return urlunsplit(origin._replace(netloc=netloc))


def colocated_gateway_origin(platform_client: NemoClient | AsyncNemoClient) -> str:
    """The platform origin a process running inside the job, such as a colocated Gym subprocess, reaches."""
    internal = get_internal_base_url()
    return (internal or str(platform_client.base_url)).rstrip("/")


def gateway_model_openai_route(model: ModelRef, *, origin: str) -> tuple[str, str]:
    """The OpenAI-compatible gateway route serving ``model``, and the model name a request to it sends."""
    base, adapter = split_adapter_ref(model.root)
    workspace, name = parse_workspace_name_ref(base, label="Gateway model")
    if adapter is not None:
        # An adapter has no route of its own: the gateway reads the composite id from the body and serves it
        # through its base.
        return workspace_openai_route_url(base_url=origin, workspace=workspace), model.root
    return model_entity_route_openai_url(base_url=origin, workspace=workspace, name=name), name


def point_agent_at_gateway_model(
    config: HarborRuntimeConfig, target: HarborRunnerTarget, origin: str
) -> HarborRuntimeConfig:
    """``config`` with the agent's base URL set to its gateway model's route, and its key read from ``env_secrets``.

    Without a key in the target's ``env_secrets``, the key is the placeholder :func:`add_gateway_key_placeholder` puts
    in the job's environment.
    """
    env = target.gateway_agent_env
    if target.gateway_model is None or env is None:
        return config
    route = gateway_model_openai_route(target.gateway_model, origin=origin)[0].removesuffix("/v1")
    env_secrets = config.env_secrets
    if env.api_key_env not in env_secrets:
        env_secrets = {**env_secrets, env.api_key_env: SecretRef(GATEWAY_PLACEHOLDER_KEY)}
    return config.model_copy(
        update={"env_vars": {**config.env_vars, env.base_url_env: route + env.route_suffix}, "env_secrets": env_secrets}
    )


def trust_the_gateway_ca(config: HarborRuntimeConfig, origin: str) -> HarborRuntimeConfig:
    """``config`` whose sandbox trusts the CA this job trusts for the platform, when ``origin`` is HTTPS."""
    ca_file = client_certificate_authority_from_env(
        cert_file_envvars=(NHX_CLIENT_SSL_CERT_FILE_ENVVAR, "SSL_CERT_FILE")
    )
    if config.environment is None or urlsplit(origin).scheme != "https" or ca_file is None:
        return config
    kwargs = {**config.environment.kwargs, GATEWAY_CA_FILE_KWARG: ca_file}
    return config.model_copy(update={"environment": config.environment.model_copy(update={"kwargs": kwargs})})


def add_gateway_key_placeholder(environment: list[EnvironmentVariable], target: object) -> list[EnvironmentVariable]:
    """``environment`` plus a gateway agent's placeholder key, when its target supplies no key of its own.

    Raises:
        SecretEnvError: The job's environment already sources the agent's key variable from a secret.
    """
    if not isinstance(target, HarborRunnerTarget) or target.gateway_model is None:
        return environment
    env = target.gateway_agent_env
    if env is None or env.api_key_env in target.env_secrets:
        return environment
    if any(variable.name == env.api_key_env for variable in environment):
        raise SecretEnvError(
            f"{env.api_key_env} is already sourced from a secret in this job, so the agent would be handed it to call "
            f"the Inference Gateway: put the agent's own key in the target's env_secrets under {env.api_key_env}, or "
            "use a secret under another name"
        )
    return [*environment, EnvironmentVariable(name=env.api_key_env, value=GATEWAY_PLACEHOLDER_KEY)]


def platform_gateway_url_override() -> str | None:
    """The agents plugin's ``deployments.gateway_url_override``, which a task Job can't read."""
    return AgentsConfig.get().deployments.gateway_url_override


def add_gateway_url_override(environment: list[EnvironmentVariable], override: str | None) -> list[EnvironmentVariable]:
    """``environment`` plus ``override``, for :func:`agent_gateway_origin` in the task Job."""
    if override is None:
        return environment
    return [*environment, EnvironmentVariable(name=GATEWAY_URL_OVERRIDE_ENVVAR, value=override)]


def _virtual_model(model: Mapping[str, Any]) -> ModelRef | None:
    """The VirtualModel one Fabric model config calls through the gateway, or ``None`` if its route names none."""
    found = gateway_model(model)
    return ModelRef(found.virtual_model) if found is not None and found.virtual_model is not None else None


def fabric_gateway_route(config: Mapping[str, Any]) -> tuple[ModelRef, str] | None:
    """The gateway model a Fabric config's default model calls, and the variable it reads its key from.

    ``None`` when the default model doesn't call the Inference Gateway.
    """
    model = (config.get("models") or {}).get("default")
    found = gateway_model(model) if isinstance(model, Mapping) else None
    if found is None or found.virtual_model is None:
        return None
    return ModelRef(found.virtual_model), found.api_key_env


def fabric_gateway_key_envs(config: Mapping[str, Any]) -> list[str]:
    """The variables a Fabric config's gateway models read their key from, the default model's first, each once."""
    default = (config.get("models") or {}).get("default")
    found = [model for model in gateway_models(config) if model.virtual_model is not None]
    found.sort(key=lambda model: model.config is not default)
    return list(dict.fromkeys(model.api_key_env for model in found))


def fabric_gateway_models(config: Mapping[str, Any]) -> list[ModelRef]:
    """Every gateway model a Fabric config's shared and harness models call, each once.

    Raises:
        ValueError: A model's URL is a template, or calls the gateway on a route that names no virtual model.
    """
    refs: list[ModelRef] = []
    for model in model_configs(config):
        url = model_base_url(model) or ""
        if "$" in url:
            raise ValueError(f"a model's base_url {url!r} is a template, so where it calls can't be checked")
        ref = _virtual_model(model)
        if ref is None and is_gateway_url(url):
            raise ValueError(f"a model calls the gateway at {urlsplit(url).path!r}, which names no virtual model")
        if ref is not None and ref not in refs:
            refs.append(ref)
    return refs


def fabric_calls_only_gateway(config: Mapping[str, Any]) -> bool:
    """Whether every shared and harness model of a Fabric config calls the Inference Gateway."""
    return all(_virtual_model(model) is not None for model in model_configs(config))


def rebase_registered_agent_config(target: HarborRunnerTarget, agent_kwargs: dict[str, Any], origin: str) -> None:
    """Point a registered agent's gateway URLs, in ``agent_kwargs["fabric_config"]``, at ``origin``."""
    config = agent_kwargs.get("fabric_config")
    if isinstance(target.source, RegisteredAgentSource) and isinstance(config, dict):
        agent_kwargs["fabric_config"] = rewrite_fabric_config_base_urls(config, origin)


#: Harbor's built-in agents that call no model, so they have no model route to check.
MODEL_FREE_HARBOR_AGENTS = frozenset({"oracle", "nop"})


def closed_book_run(target: object) -> bool:
    """Whether a run is closed-book: its Harbor target is labelled so and its agent calls a model.

    No-network tasks don't make a run closed-book: their sandbox has no network, but the model provider may.
    """
    return (
        isinstance(target, HarborRunnerTarget)
        and target.closed_book
        and target.agent_name not in MODEL_FREE_HARBOR_AGENTS
    )


def open_book_notice(target: object, tasks: Iterable[tuple[str, Mapping[str, Any]]]) -> str | None:
    """One submit notice for a run whose no-network tasks run open-book, or None.

    ``tasks`` are (task id, task.toml config) pairs. A run gets the notice when its Harbor agent calls a model, it isn't
    labelled closed-book, and some task's agent runs with no network. The notice counts those tasks and names none.
    """
    if not isinstance(target, HarborRunnerTarget) or target.closed_book:
        return None
    if target.agent_name in MODEL_FREE_HARBOR_AGENTS:
        return None
    count = len(no_network_task_ids(tasks))
    if not count:
        return None
    tasks_run = "task and runs" if count == 1 else "tasks and runs"
    sandbox = "Its sandbox has" if count == 1 else "Their sandboxes have"
    return (
        f"This run has {count} no-network {tasks_run} open-book. {sandbox} no network, but the model provider may "
        'still use hosted tools such as web search. To enforce closed-book, set "closed_book": true on the target '
        "and use a virtual model that includes closed-book middleware (must be last middleware entry)."
    )


async def require_reachable_models_callable(
    target: object,
    *,
    async_sdk: AsyncHelixClient | None,
    authorize: SourceReadAuthorizer | None,
) -> None:
    """Refuse a run whose job key would reach a VirtualModel the key's own rules refuse.

    The job's key may call each gateway model the agent calls and every VirtualModel those route to, through any depth,
    and the gateway refuses each call that breaks the key's rules (see :func:`virtual_model_refusal`). A run with such a
    VirtualModel would fail on its first call, so it is refused here, naming the VirtualModel and the router that
    reaches it. A closed-book run is also refused unless every VirtualModel it can reach is closed-book capable, and
    its agent's model calls all go through the gateway.

    Raises:
        ValueError: A VirtualModel the run can reach refuses its key's calls, or a closed-book run can't be held
            closed-book: its agent can reach a VirtualModel that isn't closed-book capable, its registered agent's
            default model doesn't call the gateway, or its agent calls a model elsewhere.
    """
    closed = closed_book_run(target)
    why = "closed_book runs"
    try:
        models = _gateway_models(target)
    except ValueError as exc:
        if not closed:
            return  # Unnameable: the job's key is issued with no model list, and the trial logs that.
        raise ValueError(f"closed_book_required: {why} need a closed-book model route: {exc}") from exc
    if closed:
        if (
            isinstance(target, HarborRunnerTarget)
            and isinstance(target.source, RegisteredAgentSource)
            and (config := registered_agent_config(target)) is not None
            and fabric_gateway_route(config) is None
        ):
            raise ValueError(
                f"closed_book_required: {why} need the agent's default model to call the Inference Gateway, which "
                "issues each trial its credential"
            )
        if not calls_only_gateway_models(target):
            raise ValueError(
                f"closed_book_required: {why} need every model the agent calls to go through the Inference Gateway, "
                "and its config calls one elsewhere"
            )
        if not models:
            raise ValueError(
                f"closed_book_required: {why} need the agent's model calls to go through a closed-book VirtualModel: "
                f'give a built-in agent one as `model: {{"ref": ...}}`, or point a registered agent\'s models at one '
                "through the Inference Gateway"
            )
    if not models:
        return
    if not closed and isinstance(target, HarborRunnerTarget) and trial_gateway(target) is None:
        return  # Harbor issues no trial key without a gateway default model, so there is no key policy to enforce.
    if async_sdk is None:
        if closed:
            raise ValueError("checking a closed-book model route requires a platform client")
        return  # Without a platform client no key is issued, so there is no policy to enforce.
    reached = await _reachable_virtual_models(models, async_sdk=async_sdk, authorize=authorize)
    policy = ModelPolicy(
        model_access=ModelAccess.CLOSED if closed else ModelAccess.OPEN,
        models=tuple(reached),
    )
    if platform_auth_enabled():
        validate_service_attributes(
            TrialClaims(
                session="submit-check",
                intake_workspace="default",
                model_access=policy.model_access,
                models=policy.models,
            ).service_attributes()
        )
    for ref, (virtual_model, router) in reached.items():
        if virtual_model is None:
            if closed:
                raise _not_closed_book(why, ref)
            if router is not None:
                raise ValueError(f"VirtualModel {ref}, reached through {router}'s routes_to, was not found")
            continue  # Not found yet: the gateway refuses it on the call, as its model already resolved.
        if closed and not ends_closed_book(virtual_model.request_middleware):
            raise _not_closed_book(why, ref)
        if virtual_model_refusal(policy, ref, virtual_model) is not None:
            via = f", reached through {router}'s routes_to" if router is not None else ""
            raise ValueError(
                f"a run's gateway key may call only pinned VirtualModels, and {ref} sets no `default_model_entity`"
                f"{via}, so its caller could name any model through it. Set its `default_model_entity`, or name a "
                "model whose own route serves it"
            )


def _not_closed_book(why: str, ref: str) -> ValueError:
    return ValueError(
        f"closed_book_required: {why} need a closed-book model route, and {ref} isn't one: make "
        f"`{CLOSED_BOOK_MIDDLEWARE}` the last entry of its VirtualModel's request_middleware"
    )


def calls_only_gateway_models(target: object) -> bool:
    """Whether every model a Harbor target's trials call goes through the Inference Gateway."""
    if not isinstance(target, HarborRunnerTarget) or not isinstance(target.source, RegisteredAgentSource):
        return True
    config = registered_agent_config(target)
    return config is None or fabric_calls_only_gateway(config)


def _gateway_models(target: object) -> list[ModelRef]:
    """The gateway models a run's agent calls: a Gym run's one, a built-in agent's one, or every one a registered
    agent's config names.

    Raises:
        ValueError: A registered agent's config names a gateway model evals can't read.
    """
    if isinstance(target, GymRunnerTarget):
        return [target.gateway_model] if target.gateway_model is not None else []
    if not isinstance(target, HarborRunnerTarget):
        return []
    if target.gateway_model is not None:
        return [target.gateway_model]
    if isinstance(target.source, RegisteredAgentSource) and (config := registered_agent_config(target)) is not None:
        return fabric_gateway_models(config)
    return []


def trial_gateway(target: object) -> tuple[ModelRef, list[str]] | None:
    """The gateway model a Harbor target's trials call, and every variable their agent reads a gateway key from."""
    if not isinstance(target, HarborRunnerTarget):
        return None
    if target.gateway_model is not None and target.gateway_agent_env is not None:
        return target.gateway_model, [target.gateway_agent_env.api_key_env]
    if isinstance(target.source, RegisteredAgentSource) and (config := registered_agent_config(target)) is not None:
        route = fabric_gateway_route(config)
        return (route[0], fabric_gateway_key_envs(config)) if route is not None else None
    return None


def trial_models(target: object, primary: ModelRef) -> list[ModelRef] | None:
    """Every gateway model a Harbor target's trials call, ``primary`` first; ``None`` when they can't all be named."""
    try:
        models = _gateway_models(target)
    except ValueError:
        return None
    return [primary, *(model for model in models if model != primary)]


async def _reachable_virtual_models(
    models: list[ModelRef], *, async_sdk: AsyncHelixClient, authorize: SourceReadAuthorizer | None
) -> dict[str, tuple[VirtualModel | None, str | None]]:
    """Each VirtualModel a job's key may reach, breadth-first from ``models``, each read once.

    Maps ``workspace/name`` to the VirtualModel (``None`` when not found) and the router that calls it back (``None``
    for one of ``models``).
    """
    reached: dict[str, tuple[VirtualModel | None, str | None]] = {}
    pending: list[tuple[ModelRef, str | None]] = [(model, None) for model in models]
    while pending:
        model, router = pending.pop(0)
        ref = gateway_model_id(model)
        if ref in reached:
            continue
        virtual_model = await _read_virtual_model(model, async_sdk=async_sdk, authorize=authorize)
        reached[ref] = (virtual_model, router)
        if virtual_model is not None:
            pending.extend((ModelRef(routed), ref) for routed in routes_to(virtual_model))
    return reached


async def _read_virtual_model(
    model: ModelRef, *, async_sdk: AsyncHelixClient, authorize: SourceReadAuthorizer | None
) -> VirtualModel | None:
    """The VirtualModel a gateway model names, or ``None`` when it isn't found yet."""
    workspace, name = parse_workspace_name_ref(split_adapter_ref(model.root)[0], label="Gateway model")
    vm_denied: HTTPException | None = None
    try:
        await authorize_source_read(authorize, "virtual_model", workspace, name)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_403_FORBIDDEN:
            raise
        await authorize_source_read(authorize, "model", workspace, name)
        vm_denied = exc
    try:
        virtual_model = (
            await client_from_platform(async_sdk, AsyncVirtualModelsClient).get_virtual_model(
                name=name, workspace=workspace
            )
        ).data()
    except NotFoundError:
        return None
    if vm_denied is not None and not is_passthrough_virtual_model(virtual_model, workspace, name):
        raise vm_denied
    return virtual_model


def gateway_model_id(model: ModelRef) -> str:
    """``workspace/name`` of the model a gateway model reference names, as the gateway identifies it; an adapter's base."""
    workspace, name = parse_workspace_name_ref(split_adapter_ref(model.root)[0], label="Gateway model")
    return f"{workspace}/{name}"


def no_network_task_ids(tasks: Iterable[tuple[str, Mapping[str, Any]]]) -> list[str]:
    """The ids of the tasks among (task id, task.toml config) pairs whose agent runs, in any step, with no network."""
    return [
        task_id
        for task_id, config in tasks
        if any(policy.network_mode == NetworkMode.NO_NETWORK for policy in _agent_network_policies(config))
    ]


def _agent_network_policies(config: Mapping[str, Any]) -> list[NetworkPolicy]:
    """The network policies the agent runs under across a task's steps."""
    task = TaskConfig.model_validate(config)
    baseline = task.environment.resolve_baseline()
    return [resolve_agent_phase_policy(task, TrialAgentConfig(), baseline, step) for step in task.steps or [None]]


def check_tasks_reach_the_gateway(
    target: object, tasks: Iterable[tuple[str, Mapping[str, Any]]], agent_channel: Sequence[str]
) -> None:
    """Refuse no-network and allowlist tasks whose sandboxes couldn't reach the gateway model the agent calls.

    ``tasks`` are (task id, task.toml config) pairs. Such a sandbox reaches the profile's ``agent_channel``
    hosts and, in allowlist mode, the task's own ``allowed_hosts``.

    Raises:
        ValueError: Some no-network or allowlist task's sandbox can't reach the gateway.
    """
    if not isinstance(target, HarborRunnerTarget) or target.gateway_model is None:
        return
    restricted = {
        task_id: [policy for policy in _agent_network_policies(config) if policy.network_mode != NetworkMode.PUBLIC]
        for task_id, config in tasks
    }
    if not any(restricted.values()):
        return
    host = urlsplit(agent_gateway_origin(sandboxed=True)).hostname or ""
    if agent_channel_name(host, agent_channel) is not None:
        return
    # Without a channel entry the agent calls the gateway by ``host`` itself, so an allowlist must allow that name.
    unreachable = [
        task_id
        for task_id, policies in restricted.items()
        if any(
            policy.network_mode == NetworkMode.NO_NETWORK or agent_channel_name(host, policy.allowed_hosts) != host
            for policy in policies
        )
    ]
    if unreachable:
        raise ValueError(
            f"gateway_unreachable: no-network or allowlist tasks {unreachable} can't reach the Inference Gateway at "
            f"{host}: add {host}, its fully qualified name, or an IP range containing it to the sandbox profile's "
            "agent_channel"
        )


def agent_channel_name(host: str, agent_channel: Sequence[str]) -> str | None:
    """The name an agent in a sandbox uses for ``host``: as its ``agent_channel`` allows it, else None.

    An entry allows the host when it is the host, an IP range containing it, or the host followed by more DNS
    labels, such as the fully qualified name of a Kubernetes service. The sandbox resolves only the names it
    allows, so the agent is given that one.
    """
    host = host.strip().rstrip(".").lower()
    entries = [entry.strip().rstrip(".").lower() for entry in agent_channel]
    for entry in entries:
        if entry == host:
            return host
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network(entry, strict=False):
                return host
        except ValueError:
            continue
    return next((entry for entry in entries if host and entry.startswith(f"{host}.")), None)


def trial_recording_gap(virtual_model: VirtualModel) -> str | None:
    """Why calls through ``virtual_model`` aren't fully recorded in their trials; ``None`` when they are."""
    if not any(call.name == MIDDLEWARE_NAME for call in virtual_model.response_middleware):
        return (
            f"it doesn't list {MIDDLEWARE_NAME} in response_middleware, so the run's gateway calls won't "
            "be recorded in their trials"
        )
    if not any(call.name == MIDDLEWARE_NAME for call in virtual_model.request_middleware):
        return (
            f"it lists {MIDDLEWARE_NAME} in response_middleware but not request_middleware, so each "
            "call's span starts when the gateway has the reply rather than when the call arrived"
        )
    return None


def routes_to(virtual_model: VirtualModel) -> tuple[str, ...]:
    """The VirtualModels ``virtual_model``'s router calls back, as its trial-recording middleware's config lists them."""
    refs: dict[str, None] = {}
    for call in (*virtual_model.request_middleware, *virtual_model.response_middleware):
        if call.name == MIDDLEWARE_NAME and call.config:
            refs.update(dict.fromkeys(TrialRecordingConfig.model_validate(call.config).routes_to))
    return tuple(refs)


class TrialRoute(NamedTuple):
    closed_book: bool
    records_calls: bool
    routes_to: tuple[str, ...] = ()
    readable: bool = True


def check_trial_route(client: NemoClient | AsyncNemoClient, gateway_model: ModelRef) -> TrialRoute:
    """What the gateway model's route offers trials, warning when it won't record their calls.

    The route is closed-book capable when its VirtualModel ends its request middleware with the closed-book
    middleware, records calls when it lists the trial-recording middleware in its response middleware, and leads to
    the VirtualModels that middleware's ``routes_to`` lists. A VirtualModel that can't be read offers none of these.
    """
    workspace, name = parse_workspace_name_ref(split_adapter_ref(gateway_model.root)[0], label="Gateway model")

    async def get(async_client: AsyncNemoClient) -> VirtualModel:
        models = AsyncVirtualModelsClient.from_client(async_client)
        return (await models.get_virtual_model(workspace=workspace, name=name)).data()

    try:
        if isinstance(client, AsyncNemoClient):
            virtual_model = run_with_isolated_async_client(client, get)
        else:
            virtual_model = (
                VirtualModelsClient.from_client(client).get_virtual_model(workspace=workspace, name=name).data()
            )
    except NemoClientError as e:
        logger.warning(
            "Couldn't read virtual model %s to check that it records the run's gateway calls in their trials: %s",
            gateway_model.root,
            e,
        )
        return TrialRoute(closed_book=False, records_calls=False, readable=False)
    if (gap := trial_recording_gap(virtual_model)) is not None:
        logger.warning("Virtual model %s: %s", gateway_model.root, gap)
    return TrialRoute(
        closed_book=ends_closed_book(virtual_model.request_middleware),
        records_calls=any(call.name == MIDDLEWARE_NAME for call in virtual_model.response_middleware),
        routes_to=routes_to(virtual_model),
    )


class GatewayModelPolicy(NamedTuple):
    """The model policy an evals credential carries, and whether the gateway records every call it allows."""

    policy: ModelPolicy
    records_calls: bool


def gateway_model_policy(
    client: NemoClient | AsyncNemoClient,
    primary: ModelRef,
    models: list[ModelRef] | None,
    *,
    closed: bool,
    calls_only_gateway: bool = True,
    require_readable: bool = False,
) -> GatewayModelPolicy:
    """The policy of a credential whose caller calls ``models`` through the gateway, ``primary`` among them.

    The policy allows ``models`` and every VirtualModel their routers call back through the gateway, or any model when
    ``models`` is ``None`` because they can't all be named. ``calls_only_gateway`` is whether the caller makes no model
    call outside the gateway, which recording every call also needs.

    Raises:
        ValueError: ``closed`` and the reachable models can't all be named or held closed-book.
        RuntimeError: ``require_readable`` is set and a VirtualModel could not be read to discover its callbacks.
    """
    routes = {primary.root: check_trial_route(client, primary)}
    if require_readable and not routes[primary.root].readable:
        raise RuntimeError(f"Couldn't read virtual model {primary.root} to build the gateway key allow-list")

    def route_of(model: ModelRef) -> TrialRoute:
        if model.root not in routes:
            route = check_trial_route(client, model)
            if require_readable and not route.readable:
                raise RuntimeError(f"Couldn't read virtual model {model.root} to build the gateway key allow-list")
            routes[model.root] = route
        return routes[model.root]

    reachable = _with_routed_models(models, route_of) if models is not None else None
    if closed:
        _require_closed_book_capable(reachable, route_of)
    return GatewayModelPolicy(
        policy=ModelPolicy(
            model_access=ModelAccess.CLOSED if closed else ModelAccess.OPEN,
            models=tuple(gateway_model_id(model) for model in reachable) if reachable is not None else None,
        ),
        records_calls=(
            reachable is not None and calls_only_gateway and all(route_of(model).records_calls for model in reachable)
        ),
    )


def _with_routed_models(models: list[ModelRef], route_of: Callable[[ModelRef], TrialRoute]) -> list[ModelRef]:
    """``models``, then every VirtualModel their routers call back through the gateway, through any depth, each once."""
    reachable = list(models)
    seen = {model.root for model in reachable}
    pending = list(reachable)
    while pending:
        for routed in route_of(pending.pop(0)).routes_to:
            if routed not in seen:
                seen.add(routed)
                reachable.append(ModelRef(routed))
                pending.append(ModelRef(routed))
    return reachable


def _require_closed_book_capable(reachable: list[ModelRef] | None, route_of: Callable[[ModelRef], TrialRoute]) -> None:
    """Refuse a closed-book run whose trials could reach a VirtualModel that can't keep them closed-book.

    Raises:
        ValueError: The agent's models can't all be named, or one it can reach isn't closed-book capable.
    """
    if reachable is None:
        raise ValueError(
            "closed_book: the agent's config names a gateway model evals can't read, so the run can't be held "
            "closed-book"
        )
    open_models = [model.root for model in reachable if not route_of(model).closed_book]
    if open_models:
        raise ValueError(
            f"closed_book: {', '.join(open_models)} can't keep trials closed-book; end each one's "
            f"request_middleware with {CLOSED_BOOK_MIDDLEWARE}"
        )
