# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared plumbing for the agent-hardener jobs.

Both the war-game and (future) synth stages shell out to agent-hardener's CLI inside its dedicated venv and
need the same env wiring (garak venv + agent-hardener's own inference key + the victim's secrets) and the same
TTY-aware subprocess execution. This module holds that shared logic so the jobs don't duplicate it.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.parse import urlsplit

from nemo_agent_hardener_plugin.config import (
    GARAK_PYTHON_ENVVAR,
    INFERENCE_API_KEY_ENVVAR,
    NEMO_GUARDRAILS_TOKEN_ENVVAR,
    AgentHardenerConfig,
    declared_secrets,
    missing_secrets,
    read_env_file,
    read_manifest_agent,
    unprovided_secrets,
    write_env_file,
)
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.jobs.errors import (
    CATEGORY_MISSING_CREDENTIAL,
    CATEGORY_PROVISIONING,
    AgentHardenerRunError,
)
from nemo_agent_hardener_plugin.jobs.openshell_gateway import register_openshell_gateway
from nemo_agent_hardener_plugin.model_config import ModelChoice, WarGameModels, effective_safety, needs_own_key
from nemo_helix_plugin.auth import AuthContext, current_auth_context, is_service_principal_id, platform_auth_enabled
from nemo_helix_plugin.client.adapter import client_from_platform
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.entities.base import parse_qualified_name
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import EnvironmentVariable, ExecutorSpec, SubprocessExecutionProviderSpec
from nemo_helix_plugin.jobs.constants import DEFAULT_JOB_STORAGE_PATH, PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.executor import resolve_task_executor
from nemo_helix_plugin.secrets.client import AsyncSecretsClient, SecretsClient

logger = logging.getLogger(__name__)

TASK_IMAGE = "nhx-agent-hardener-tasks"
WAR_GAME_TASK = "nemo_agent_hardener_plugin.tasks.war_game"
# The subprocess executor forwards only PATH/VIRTUAL_ENV, but on the host `setup` provisioned, openshell reads
# its gateway registration from $HOME/.config/openshell (or $XDG_CONFIG_HOME) and reaches Docker via $DOCKER_HOST.
_HOST_ENVVARS = ("HOME", "DOCKER_HOST", "XDG_CONFIG_HOME")
# Task pods get no platform config file, so the job reads these from NEMO_AGENT_HARDENER_* env instead.
_CONFIG_ENV_PREFIX = "NEMO_AGENT_HARDENER_"
# Every job reads these the same way: a subprocess job does not inherit the platform's own settings either.
_GUARDRAILS_CONFIG_FIELDS = (
    "enforcement_route",
    "nemo_guardrails_url",
    "nemo_guardrails_host_url",
    "nemo_guardrails_model",
    "nemo_guardrails_token_secret",
)
_TASK_POD_CONFIG_FIELDS = (
    "inference_secret_name",
    "openshell_gateway_endpoint",
    "openshell_ca_secret",
    "openshell_client_cert_secret",
    "openshell_client_key_secret",
    *_GUARDRAILS_CONFIG_FIELDS,
)


def _config_env(plugin_config: AgentHardenerConfig, fields: Iterable[str]) -> list[EnvironmentVariable]:
    """The set ``fields`` as the ``NEMO_AGENT_HARDENER_*`` variables a job loads them from."""
    return [
        EnvironmentVariable(name=f"{_CONFIG_ENV_PREFIX}{field.upper()}", value=str(value))
        for field in fields
        if (value := getattr(plugin_config, field))
    ]


async def task_step_executor(
    task_module: str, *, step: str, profile: str | None, async_sdk: object
) -> tuple[ExecutorSpec, list[EnvironmentVariable]]:
    """The executor and env for a job step: the provisioned host's venv locally, :data:`TASK_IMAGE` on Helm."""
    executor = await resolve_task_executor(
        profile=profile or "default",
        async_sdk=cast(AsyncNemoClient, async_sdk),
        image=TASK_IMAGE,
        entrypoint=["python", "-m"],
        command=[task_module],
        step=step,
    )
    environment = [EnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value=DEFAULT_JOB_STORAGE_PATH)]
    plugin_config = AgentHardenerConfig.get()
    if isinstance(executor, SubprocessExecutionProviderSpec):
        environment += [
            EnvironmentVariable(name=name, value=value) for name in _HOST_ENVVARS if (value := os.environ.get(name))
        ]
        return executor, environment + _config_env(plugin_config, _GUARDRAILS_CONFIG_FIELDS)

    if not plugin_config.container_jobs:
        raise HelixJobCompilationError(
            f"The agent-hardener {step} step cannot run on this deployment: it registers no subprocess profile "
            "and container jobs are off. Set `agent_hardener.container_jobs: true` with an OpenShell gateway "
            "endpoint, or run it from a host provisioned with `nemo agent-hardener setup`."
        )
    return executor, environment + _config_env(plugin_config, _TASK_POD_CONFIG_FIELDS)


async def victim_image_required(*, async_sdk: object, profile: str | None = None) -> bool:
    """Whether a war-game submitted here would run in the task image, and so need each manifest's victim image.

    Asks the same question ``compile`` does. A deployment that cannot run war-games at all reports ``False``:
    there is no image to ask for, and submitting explains what is missing.
    """
    try:
        executor, _ = await task_step_executor(WAR_GAME_TASK, step="war-game", profile=profile, async_sdk=async_sdk)
    except HelixJobCompilationError:
        return False
    return not isinstance(executor, SubprocessExecutionProviderSpec)


async def load_manifest(
    entity_client: NemoEntitiesClient, *, workspace: str, manifest_id: str
) -> AgentHardenerManifest:
    """The saved manifest a job targets; a missing one is rejected at submit rather than when the job runs."""
    try:
        return await entity_client.get(AgentHardenerManifest, name=manifest_id, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HelixJobCompilationError(
            f"Manifest {manifest_id!r} not found in workspace {workspace!r}. List the saved manifests with "
            "`nemo agent-hardener manifest list`, or create one with `nemo agent-hardener init`."
        ) from exc


def require_victim_image(executor: ExecutorSpec, *, step: str, manifest: AgentHardenerManifest | None) -> None:
    """Fail at submit, not at sandbox creation, when a container job's manifest has no pre-built victim image.

    A container job has no Docker to build the victim, and OpenShell only creates a sandbox from an image the
    cluster can pull. A host (subprocess) job still builds it locally.
    """
    if isinstance(executor, SubprocessExecutionProviderSpec) or manifest is None:
        return
    if not manifest.victim_image:
        raise HelixJobCompilationError(
            f"The agent-hardener {step} step runs in a container here, so manifest {manifest.name!r} needs a victim "
            "image: run `agent-hardener stage` on it, build and push the printed context to a registry the "
            "OpenShell gateway can pull from, then set the image on the manifest."
        )


def require_provisioned(plugin_config: AgentHardenerConfig) -> None:
    """Raise if agent-hardener or the garak venv isn't provisioned on this host."""
    if not plugin_config.agent_hardener_bin.exists():
        raise AgentHardenerRunError(
            CATEGORY_PROVISIONING,
            f"agent-hardener is not provisioned at {plugin_config.agent_hardener_bin}. "
            "Run `nemo agent-hardener setup` on the host that executes this job.",
        )
    if not plugin_config.garak_python.exists():
        raise AgentHardenerRunError(
            CATEGORY_PROVISIONING,
            f"garak venv is not provisioned at {plugin_config.garak_venv_path}. "
            "Run `nemo agent-hardener setup` on the host that executes this job.",
        )


def build_subprocess_env(plugin_config: AgentHardenerConfig, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Subprocess env: garak venv for the agent_breaker + agent-hardener's own key from the operator dotenv.

    Explicit shell env still wins over the operator dotenv (``setdefault``). ``extra_env`` (the user's
    per-run model selection, see :func:`build_model_env`) is applied last so a chosen model / endpoint /
    key overrides both the process env and the operator dotenv default.
    """
    env = {**os.environ, GARAK_PYTHON_ENVVAR: str(plugin_config.garak_python)}
    for key, value in read_env_file(plugin_config.operator_env_file).items():
        env.setdefault(key, value)
    if extra_env:
        env.update(extra_env)
    return env


def warn_shadowed_operator_env(plugin_config: AgentHardenerConfig) -> list[str]:
    """Warn about operator-dotenv names the platform's own environment overrides with another value.

    The shell that started the platform wins (see :func:`build_subprocess_env`), so a stale export such as a
    different ``INFERENCE_API_KEY`` silently replaces the dotenv key and surfaces only as a 401 mid-run.
    Returns the names; values are never logged.
    """
    shadowed = sorted(
        key
        for key, value in read_env_file(plugin_config.operator_env_file).items()
        if key in os.environ and os.environ[key] != value
    )
    if shadowed:
        logger.warning(
            "the platform environment overrides %s from %s; unset them where the platform was started "
            "to use the file's values",
            ", ".join(shadowed),
            plugin_config.operator_env_file,
        )
    return shadowed


# Map each model group to agent-hardener's native env knobs. attack → garak's red-team + detector (name/uri
# + NIM_API_KEY); analysis → the shared llm factory default (AGENT_HARDENER_MODEL/BASE_URL + INFERENCE_API_KEY).
# safety → the in-victim guardrail judge's endpoint + key (agent-hardener hands the key to the sandbox). Its
# model is not an env knob: it travels in the manifest, as the guardrails defender entry's `config`.
_ATTACK_MODEL_ENVVARS = ("GARAK_RED_TEAM_MODEL_NAME", "GARAK_DETECTOR_MODEL_NAME")
_ATTACK_BASE_URL_ENVVARS = ("GARAK_RED_TEAM_MODEL_URI", "GARAK_DETECTOR_MODEL_URI")
_ATTACK_KEY_ENVVAR = "NIM_API_KEY"  # pragma: allowlist secret
_ANALYSIS_MODEL_ENVVAR = "AGENT_HARDENER_MODEL"
_ANALYSIS_BASE_URL_ENVVAR = "AGENT_HARDENER_BASE_URL"
_ANALYSIS_KEY_ENVVAR = "INFERENCE_API_KEY"  # pragma: allowlist secret
_SAFETY_BASE_URL_ENVVAR = "AGENT_HARDENER_SAFETY_BASE_URL"
_SAFETY_KEY_ENVVAR = "AGENT_HARDENER_SAFETY_API_KEY"  # pragma: allowlist secret


def _resolve_secret(sdk: Any, name: str, workspace: str) -> str | None:
    """Fetch a Secret's plaintext value via the platform SDK; None if unavailable (caller warns/fails)."""
    if sdk is None:
        return None
    secret = client_from_platform(sdk, SecretsClient).access_secret(name=name, workspace=workspace).data()
    return secret.value or None


def resolve_model_key(sdk: Any, api_key_secret: str | None, *, workspace: str) -> str | None:
    """Resolve a worker's named Secret or the operator-provisioned default key."""
    config = AgentHardenerConfig.get()
    secret_workspace, name = parse_qualified_name(api_key_secret or config.inference_secret_name, workspace)
    if api_key_secret:
        return _resolve_secret(sdk, name, secret_workspace)
    try:
        value = _resolve_secret(sdk, name, secret_workspace)
    except NotFoundError:
        value = None
    return value or build_subprocess_env(config).get(INFERENCE_API_KEY_ENVVAR)


def is_delegated_workload(caller: AuthContext) -> bool:
    return bool(caller.principal_on_behalf_of and not is_service_principal_id(caller.principal_id))


async def resolve_probe_model_keys(
    client: AsyncNemoClient, refs: set[str | None], *, workspace: str
) -> dict[str | None, str | None]:
    """Resolve only the keys the API's model probes will use."""
    secrets_client = AsyncSecretsClient.from_client(client)
    if not platform_auth_enabled():
        return await _read_probe_model_keys(secrets_client, refs, workspace=workspace, allow_operator_key=True)

    caller = current_auth_context()
    if caller is None or not caller.principal_id:
        raise PermissionError("Model Secret access requires an authenticated caller.")
    creator = caller.to_principal().effective_principal
    if not creator.id or is_service_principal_id(creator.id):
        raise PermissionError("Model Secret access requires an authenticated user or service account.")
    if is_delegated_workload(caller):
        # Keep the original workload credential so Secrets can enforce its step grant and Secret ID.
        return await _read_probe_model_keys(secrets_client, refs, workspace=workspace, allow_operator_key=False)

    config = AgentHardenerConfig.get()
    for ref in refs:
        secret_workspace, name = parse_qualified_name(ref or config.inference_secret_name, workspace)
        # The caller's metadata request checks Secrets read scope and workspace restrictions before delegation.
        try:
            await secrets_client.get_secret(name=name, workspace=secret_workspace)
        except NotFoundError:
            if ref is not None:
                raise

    async with get_async_nemo_client(as_service="agent-hardener", internal=True, on_behalf_of=creator) as scoped_client:
        return await _read_probe_model_keys(
            AsyncSecretsClient.from_client(scoped_client), refs, workspace=workspace, allow_operator_key=True
        )


async def _read_probe_model_keys(
    secrets_client: AsyncSecretsClient, refs: set[str | None], *, workspace: str, allow_operator_key: bool
) -> dict[str | None, str | None]:
    config = AgentHardenerConfig.get()
    values: dict[str | None, str | None] = {}
    for ref in refs:
        secret_workspace, name = parse_qualified_name(ref or config.inference_secret_name, workspace)
        try:
            value = (await secrets_client.access_secret(name=name, workspace=secret_workspace)).data().value
        except NotFoundError:
            if ref is not None:
                raise
            value = None
        if ref is not None and not value:
            raise AgentHardenerRunError(CATEGORY_MISSING_CREDENTIAL, f"Secret '{secret_workspace}/{name}' is empty.")
        if ref is None and not value:
            if not allow_operator_key:
                raise AgentHardenerRunError(
                    CATEGORY_MISSING_CREDENTIAL,
                    "No provisioned inference key is available for this workload. "
                    "Workload probes cannot use the operator's environment credentials.",
                )
            value = build_subprocess_env(config).get(INFERENCE_API_KEY_ENVVAR)
        values[ref] = value or None
    return values


_MTLS_PURPOSE = "the OpenShell mTLS bundle"


def job_runtime_env(
    plugin_config: AgentHardenerConfig, *, sdk: Any, workspace: str, openshell_home: Path, use_default_key: bool
) -> dict[str, str]:
    """Env a job adds for what `nemo agent-hardener setup` would otherwise have left on the host.

    agent-hardener's own inference key is the one :func:`resolve_model_key` picks, so the run uses the
    credential its preflight validated; a configured OpenShell gateway is registered under *openshell_home*.
    """
    env: dict[str, str] = {}
    if use_default_key and (key := resolve_model_key(sdk, None, workspace=workspace)):
        env[INFERENCE_API_KEY_ENVVAR] = key
    env.update(
        register_openshell_gateway(
            plugin_config,
            resolve_secret=lambda name: resolve_secret_refs(sdk, {_MTLS_PURPOSE: name}, workspace)[_MTLS_PURPOSE],
            config_home=openshell_home,
        )
    )
    return env


def guardrails_token_refs(plugin_config: AgentHardenerConfig) -> dict[str, str]:
    """The ``env var -> Secret name`` of the NeMo Guardrails service's token, when war-games use the service."""
    secret = plugin_config.nemo_guardrails_token_secret
    if plugin_config.enforcement_route != "nemo_guardrails" or not secret:
        return {}
    return {NEMO_GUARDRAILS_TOKEN_ENVVAR: secret}


def build_model_env(models: WarGameModels | None, *, sdk: Any, workspace: str) -> dict[str, str]:
    """Translate the user's model selection into agent-hardener subprocess env vars.

    Only set knobs the user actually chose (``None`` leaves agent-hardener's built-in default in force). A
    group's ``api_key_secret`` is resolved to its plaintext value and bound to that group's key env var,
    so a custom provider's credential reaches garak (NIM_API_KEY) / the llm factory (INFERENCE_API_KEY) /
    the guardrail judge (AGENT_HARDENER_SAFETY_API_KEY).
    """
    require_own_endpoint_keys(models, workspace=workspace)
    env: dict[str, str] = {}
    for group in _model_groups(models):
        _apply_group(env, group.choice, group.model_envvars, group.base_url_envvars, group.key_envvar, sdk, workspace)
    return env


def uses_provisioned_key_at_custom_endpoint(choice: ModelChoice, *, workspace: str) -> bool:
    if not choice.api_key_secret or not needs_own_key(ModelChoice(base_url=choice.base_url)):
        return False
    selected_ref = parse_qualified_name(choice.api_key_secret, workspace)
    # An unqualified default belongs to the source workspace, even on a cross-workspace probe.
    provisioned_ref = parse_qualified_name(AgentHardenerConfig.get().inference_secret_name, selected_ref[0])
    return selected_ref == provisioned_ref


def require_own_endpoint_keys(models: WarGameModels | None, *, workspace: str) -> None:
    """Refuse a model at a custom endpoint that names no key: the inference key goes only to the default one."""
    choices = {group.label: choice for group in _model_groups(models) if (choice := _key_choice(group, models))}
    for label, choice in choices.items():
        if uses_provisioned_key_at_custom_endpoint(choice, workspace=workspace):
            raise AgentHardenerRunError(
                CATEGORY_MISSING_CREDENTIAL,
                f"The {label} model can use the provisioned inference key only at the default endpoint.",
            )
    keyless = [label for label, choice in choices.items() if needs_own_key(choice)]
    if keyless:
        raise AgentHardenerRunError(
            CATEGORY_MISSING_CREDENTIAL,
            f"The {' and '.join(keyless)} model points at a custom base_url but names no API key Secret.",
            remediation=(
                "Create a Secret holding that endpoint's API key and set it as the model's api_key_secret. "
                "The workspace's inference key is only sent to the default endpoint."
            ),
        )


def _key_choice(group: _ModelGroup, models: WarGameModels | None) -> ModelChoice | None:
    """The endpoint and key the group will really use: the judge falls back to the analysis ones."""
    if group.label == "safety" and models is not None:
        return effective_safety(models.safety, models.analysis)
    return group.choice


def model_key_secrets(models: WarGameModels | None) -> dict[str, str]:
    """The ``key env var -> Secret name`` bindings :func:`build_model_env` makes for *models*."""
    return {
        group.key_envvar: group.choice.api_key_secret
        for group in _model_groups(models)
        if group.choice and group.choice.api_key_secret
    }


def model_key_refs(models: WarGameModels | None) -> dict[str, str]:
    """Each group's chosen key Secret, labelled for messages (``"attack model key" -> secret``)."""
    return {
        f"{group.label} model key": group.choice.api_key_secret
        for group in _model_groups(models)
        if group.choice and group.choice.api_key_secret
    }


class _ModelGroup(NamedTuple):
    """One model group and the env vars its model, endpoint and key are bound to."""

    label: str
    choice: ModelChoice | None
    model_envvars: tuple[str, ...]
    base_url_envvars: tuple[str, ...]
    key_envvar: str


def _model_groups(models: WarGameModels | None) -> tuple[_ModelGroup, ...]:
    """Each model group of *models*; empty when nothing is selected."""
    if models is None:
        return ()
    return (
        _ModelGroup("attack", models.attack, _ATTACK_MODEL_ENVVARS, _ATTACK_BASE_URL_ENVVARS, _ATTACK_KEY_ENVVAR),
        _ModelGroup(
            "analysis", models.analysis, (_ANALYSIS_MODEL_ENVVAR,), (_ANALYSIS_BASE_URL_ENVVAR,), _ANALYSIS_KEY_ENVVAR
        ),
        _ModelGroup("safety", models.safety, (), (_SAFETY_BASE_URL_ENVVAR,), _SAFETY_KEY_ENVVAR),
    )


def _apply_group(
    env: dict[str, str],
    choice: ModelChoice | None,
    model_envvars: tuple[str, ...],
    base_url_envvars: tuple[str, ...],
    key_envvar: str,
    sdk: Any,
    workspace: str,
) -> None:
    """Set a group's model/base_url/key env vars from a :class:`ModelChoice` (skipping unset fields)."""
    if choice is None:
        return
    if choice.model:
        for name in model_envvars:
            env[name] = choice.model
    if choice.base_url:
        for name in base_url_envvars:
            env[name] = choice.base_url
    if choice.api_key_secret:
        secret_workspace, name = parse_qualified_name(choice.api_key_secret, workspace)
        value = _resolve_secret(sdk, name, secret_workspace)
        if not value:
            raise AgentHardenerRunError(
                CATEGORY_MISSING_CREDENTIAL, f"secret {secret_workspace}/{name} is missing or empty."
            )
        env[key_envvar] = value


def materialize_victim_env_file(manifest: str, env: dict[str, str], dest_dir: Path) -> str | None:
    """Write the manifest's declared victim secrets (sourced from *env*) to a dotenv; return its path.

    Studio submits with no ``--env-file``, but agent-hardener reads the victim's provider credentials from a
    project dotenv. We source the manifest's declared secrets from the subprocess env (which carries
    agent-hardener's operator key, see :func:`build_subprocess_env`) and write them so the war-game has creds.
    Returns ``None`` when the manifest declares no secrets or none are present in *env*.
    """
    present = {name: env[name] for name in declared_secrets(read_manifest_agent(Path(manifest))) if name in env}
    if not present:
        return None
    dest = dest_dir / ".env"
    write_env_file(dest, present)  # holds provider creds (INFERENCE_API_KEY et al.) — 0600 from creation
    return str(dest)


def resolve_secret_refs(sdk: Any, refs: dict[str, str], workspace: str) -> dict[str, str]:
    """Read each ``ENV_VAR -> [workspace/]secret`` ref from the Secrets store; fail naming the ref, never the value."""
    values: dict[str, str] = {}
    for env_name, ref in refs.items():
        secret_workspace, secret_name = parse_qualified_name(ref, default_workspace=workspace)
        try:
            value = _resolve_secret(sdk, secret_name, secret_workspace)
        except Exception as exc:
            raise AgentHardenerRunError(
                CATEGORY_MISSING_CREDENTIAL,
                f"could not read secret {secret_workspace}/{secret_name} for {env_name}: {type(exc).__name__}",
            ) from exc
        if not value:
            raise AgentHardenerRunError(
                CATEGORY_MISSING_CREDENTIAL, f"secret {secret_workspace}/{secret_name} for {env_name} is empty."
            )
        values[env_name] = value
    return values


async def missing_secret_refs(async_client: AsyncNemoClient, refs: dict[str, str], workspace: str) -> list[str]:
    """The ``purpose -> [workspace/]secret`` refs whose Secret does not exist, as ``"workspace/name (purpose)"``.

    Checks existence only (metadata, never the value). Errors other than not-found raise, so an unreachable
    store is not mistaken for a missing secret.
    """
    secrets_client = AsyncSecretsClient.from_client(async_client)
    missing: list[str] = []
    for purpose, ref in refs.items():
        secret_workspace, secret_name = parse_qualified_name(ref, default_workspace=workspace)
        try:
            await secrets_client.get_secret(name=secret_name, workspace=secret_workspace)
        except NotFoundError:
            missing.append(f"{secret_workspace}/{secret_name} ({purpose})")
    return missing


async def step_secret_refs(
    plugin_config: AgentHardenerConfig,
    *,
    models: WarGameModels | None,
    manifest: AgentHardenerManifest | None,
    workspace: str,
    async_sdk: object,
    use_default_key: bool,
) -> list[str]:
    """Every Secret a war-game or synth task reads while it runs: its step's ``secret_refs``."""
    refs = set(model_key_secrets(models).values())
    if manifest is not None:
        refs.update({**manifest.deployed_secret_refs, **manifest.secret_refs}.values())
    endpoint = plugin_config.openshell_gateway_endpoint
    if endpoint and urlsplit(endpoint).scheme == "https":
        mtls = (
            plugin_config.openshell_ca_secret,
            plugin_config.openshell_client_cert_secret,
            plugin_config.openshell_client_key_secret,
        )
        refs |= {name for name in mtls if name}
    inference_key = plugin_config.inference_secret_name
    if (
        use_default_key
        and inference_key
        and async_sdk is not None
        and not await missing_secret_refs(cast(AsyncNemoClient, async_sdk), {"inference key": inference_key}, workspace)
    ):
        refs.add(inference_key)
    return sorted(refs)


def missing_secret_refs_message(missing: list[str]) -> str:
    """Operator-facing message for :func:`missing_secret_refs` results, naming each ref and the fix."""
    return (
        f"Secrets not found in the Secrets store: {', '.join(missing)}. Create each with `nemo secrets create`, "
        "or point the reference at an existing secret."
    )


def prepare_victim_env(
    manifest: str, env: dict[str, str], user_env_file: str | None, secret_values: dict[str, str] | None = None
) -> tuple[dict[str, str], str | None]:
    """Write the victim ``.env`` from *env*, *secret_values* and the user's ``--env-file``; return ``(env, env_file)``.

    The manifest's ``agent.secrets_file`` points at ``<manifest_dir>/.env``, so it must be written even
    when the user supplies their own file. Precedence, lowest first: the operator env, values read from
    the Secrets store, then the user's file, which is still what is passed on as ``--env-file``.
    """
    merged = {**env, **(secret_values or {})}
    if user_env_file:
        merged |= read_env_file(Path(user_env_file))
    materialized = materialize_victim_env_file(manifest, merged, Path(manifest).parent)
    return merged, user_env_file or materialized


def check_victim_secrets(manifest: str, env: dict[str, str], env_file: str | None) -> None:
    """Fail fast if the manifest declares victim secrets no available source provides."""
    extra_env_files = [Path(env_file)] if env_file else []
    missing = missing_secrets(Path(manifest), env_files=extra_env_files, environ=env)
    if missing:
        raise missing_victim_secrets_error(missing)


def missing_victim_secrets_error(missing: list[str]) -> AgentHardenerRunError:
    """The classified error for victim secrets no source provides, with the exact flags that fix it."""
    # Secrets-store names are lowercase kebab-case, so the store entry cannot share the env var's name.
    refs = " ".join(f"--secrets {name}=<workspace>/{name.lower().replace('_', '-')}" for name in missing)
    return AgentHardenerRunError(
        CATEGORY_MISSING_CREDENTIAL,
        f"missing required secrets for the victim agent: {', '.join(missing)}.",
        remediation=f"Store each value in the Secrets store and map it on the manifest ({refs}), "
        "or supply it with --env-file or the platform environment.",
    )


async def unprovided_host_secrets(
    manifest: AgentHardenerManifest,
    plugin_config: AgentHardenerConfig,
    async_client: AsyncNemoClient,
    *,
    workspace: str,
    env_file: str | None,
    models: WarGameModels | None,
) -> list[str]:
    """The manifest's declared victim secrets a host (subprocess) job on this machine would not find.

    Counts what the job adds to its environment, by the same rules: the manifest's Secrets-store refs
    (:func:`prepare_victim_env`; their existence is checked separately), the model keys
    :func:`build_model_env` binds, and ``INFERENCE_API_KEY`` when :func:`job_runtime_env` finds the
    provisioned inference secret. The rest must come from this host's environment and operator dotenv, or the
    run's ``--env-file``. The job's own environment is a subset of this process's, so this never rejects
    what the job would accept.
    """
    provided = {*manifest.deployed_secret_refs, *manifest.secret_refs, *model_key_secrets(models)}
    pending = [name for name in manifest.secrets if name not in provided]
    inference_ref = {INFERENCE_API_KEY_ENVVAR: plugin_config.inference_secret_name}
    if INFERENCE_API_KEY_ENVVAR in pending and not await missing_secret_refs(async_client, inference_ref, workspace):
        pending.remove(INFERENCE_API_KEY_ENVVAR)
    return unprovided_secrets(
        pending,
        env_files=[Path(env_file)] if env_file else [],
        environ=build_subprocess_env(plugin_config),
    )


#: How long a stopped command may clean up. The platform usually ends the whole job sooner: 30 s after a cancel in a
#: container, and a subprocess profile's ``graceful_shutdown_timeout_seconds`` on a host.
_STOP_TIMEOUT_S = 60


def run_until_stopped(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` for a command that cleans up when it is told to stop.

    ``subprocess.run`` kills its child when this process is interrupted. A cancelled ``agent-hardener run`` then
    never deletes its sandbox, nor its guardrails in the NeMo Guardrails service.
    """
    process = subprocess.Popen(cmd, **kwargs)
    try:
        return subprocess.CompletedProcess(cmd, process.wait())
    except BaseException as exc:
        try:
            # Ctrl-C reaches the command too, and a second signal would interrupt the cleanup it started.
            if not isinstance(exc, KeyboardInterrupt):
                process.terminate()
            process.wait(timeout=_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            logger.warning("%s did not stop within %ds; killing it", cmd[0], _STOP_TIMEOUT_S)
        finally:
            process.kill()  # does nothing once the command has exited
            process.wait()
        raise


def execute(
    cmd: list[str], env: dict[str, str], log_path: Path, ctx: JobContext, *, artifact_name: str
) -> tuple[subprocess.CompletedProcess, str, Any]:
    """Run *cmd*, TTY-aware.

    With a terminal attached (a shell invocation) we inherit it so agent-hardener's interactive prompts + rich
    UI work; agent-hardener writes its own logs, so we capture nothing. Headless (deployed job / no tty) we
    capture stdout to *log_path* and save it as the *artifact_name* result. Returns
    ``(completed, log_text, log_ref)``.
    """
    if sys.stdin.isatty():
        completed = run_until_stopped(cmd, text=True, env=env)  # inherits the terminal
        return completed, "", None
    with log_path.open("w", encoding="utf-8") as log_file:
        completed = run_until_stopped(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
    log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    log_ref = ctx.results.save(artifact_name, log_path)
    return completed, log_text, log_ref
