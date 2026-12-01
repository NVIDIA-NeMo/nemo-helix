# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve environment references and merge their settings for agent launch.

EnvironmentSpec values override agent defaults. Jobs and deployment callers
snapshot the result so later environment edits do not change a running workload.
Secret references stay separate from agent config: process-env bindings go in
``secrets`` and OpenShell injection bindings go in ``providers``. Callers check
backend compatibility with ``require_runtime_support`` before launch.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from nemo_agents_plugin.entities import (
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    AgentComputeSpec,
    AgentEnvironment,
    AgentEnvironmentInline,
    AgentEnvironmentSpec,
    ComputeSpecInline,
    EnvironmentSpecInline,
)
from nemo_helix_plugin.entities.base import parse_qualified_name
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from nemo_helix_plugin.openshell.environment import OpenShellEnvironmentSettings
from nemo_helix_plugin.openshell.types import GatewayProviderBinding as ResolvedProviderFulfillment
from nemo_helix_plugin.secrets.client import AsyncSecretsClient


class EnvironmentResolutionError(ValueError):
    """Raised when an AgentEnvironment or one of its specs cannot be resolved."""


@dataclass(frozen=True)
class ResolvedEnvironment:
    """Concrete environment/compute specs resolved from an AgentEnvironment."""

    environment_spec: EnvironmentSpecInline | None = None
    compute_spec: ComputeSpecInline | None = None


@dataclass(frozen=True)
class MergedEnvironment:
    """Merged agent config and the secret references its backend must supply.

    ``secrets`` maps process-env names to references, including declared MCP
    credentials. ``providers`` maps OpenShell bindings to resolved references;
    those credentials must not fall back to process-env injection.
    """

    config: dict[str, Any]
    secrets: dict[str, str]
    providers: dict[str, ResolvedProviderFulfillment] = field(default_factory=dict)

    def require_runtime_support(self, backend: str = "") -> None:
        """Reject providers on other backends and process-env secrets on OpenShell."""
        if backend == "openshell" and self.secrets:
            raise EnvironmentResolutionError(
                "OpenShell secrets require external injection bindings in settings.openshell.providers; "
                "process-environment secret injection is not supported."
            )
        if self.providers and backend != "openshell":
            raise EnvironmentResolutionError(
                "Provider fulfillments require a configured OpenShell execution backend; "
                "provider-bound secrets cannot fall back to process-environment injection."
            )


async def resolve_environment(
    environment: str | AgentEnvironmentInline | None,
    *,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> ResolvedEnvironment:
    """Resolve an AgentEnvironment (ref | inline | None) into concrete specs.

    Dereferences the environment and its ``environment_spec`` / ``compute_spec``
    refs. Missing refs raise :class:`EnvironmentResolutionError`. ``None`` yields
    an empty :class:`ResolvedEnvironment` (no environment configured).
    """
    if environment is None:
        return ResolvedEnvironment()

    resolved_env = await _resolve_agent_environment(environment, workspace=workspace, entity_client=entity_client)
    environment_spec = await _resolve_environment_spec(
        resolved_env.environment_spec, workspace=workspace, entity_client=entity_client
    )
    compute_spec = await _resolve_compute_spec(
        resolved_env.compute_spec, workspace=workspace, entity_client=entity_client
    )
    return ResolvedEnvironment(environment_spec=environment_spec, compute_spec=compute_spec)


async def resolve_layered_environment(
    agent_environment: str | AgentEnvironmentInline | None,
    requested_environment: str | AgentEnvironmentInline | None,
    *,
    agent_workspace: str,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> ResolvedEnvironment:
    """Resolve an agent's default environment with a run's requested environment layered on top.

    The agent's environment resolves in the agent's workspace, and its unqualified secret refs are pinned
    there, so a run from another workspace reads the secrets the agent was registered with. The requested
    EnvironmentSpec is layered key by key (see :func:`layer_environment_specs`); a requested ComputeSpec
    replaces the agent's.
    """
    default = await resolve_environment(agent_environment, workspace=agent_workspace, entity_client=entity_client)
    requested = await resolve_environment(requested_environment, workspace=workspace, entity_client=entity_client)
    default_spec = (
        qualify_environment_secrets(default.environment_spec, workspace=agent_workspace)
        if default.environment_spec is not None
        else None
    )
    return ResolvedEnvironment(
        environment_spec=layer_environment_specs(default_spec, requested.environment_spec),
        compute_spec=requested.compute_spec or default.compute_spec,
    )


def qualify_environment_secrets(spec: EnvironmentSpecInline, *, workspace: str) -> EnvironmentSpecInline:
    """Return *spec* with every top-level and MCP secret ref written as ``workspace/name``."""

    def _qualify(refs: dict[str, str]) -> dict[str, str]:
        return {
            env_name: "/".join(parse_qualified_name(ref, default_workspace=workspace)) for env_name, ref in refs.items()
        }

    return _inline_spec(spec).model_copy(
        update={
            "secrets": _qualify(spec.secrets),
            "mcp": {
                name: fulfillment.model_copy(update={"secrets": _qualify(fulfillment.secrets)})
                for name, fulfillment in spec.mcp.items()
            },
        }
    )


def layer_environment_specs(
    base: EnvironmentSpecInline | None, override: EnvironmentSpecInline | None
) -> EnvironmentSpecInline | None:
    """Layer *override* onto *base*: dict fields merge with override keys winning, set scalars replace.

    A name the override binds as plaintext drops the base's secret of that name, and the reverse, so
    overriding a credential never trips the secret-vs-plaintext collision check.
    """
    if base is None:
        return override
    if override is None:
        return base
    base = _inline_spec(base)
    override = _inline_spec(override)
    layered: dict[str, Any] = {
        **{name: getattr(base, name) for name in base.model_fields_set},
        **{name: getattr(override, name) for name in override.model_fields_set},
    }
    layered["env"] = {k: v for k, v in base.env.items() if k not in override.secrets} | override.env
    layered["secrets"] = {k: v for k, v in base.secrets.items() if k not in override.env} | override.secrets
    for name in ("mcp", "connection", "metadata", "settings"):
        layered[name] = getattr(base, name) | getattr(override, name)
    return EnvironmentSpecInline(**layered)


def environment_secret_refs(spec: EnvironmentSpecInline, *, workspace: str) -> set[tuple[str, str]]:
    """Every secret *spec* binds, as ``(workspace, name)``: top-level, MCP and OpenShell provider credentials."""
    refs = [*spec.secrets.values()]
    for fulfillment in spec.mcp.values():
        refs.extend(fulfillment.secrets.values())
    for provider in _openshell_settings(spec).providers.values():
        refs.extend(provider.credentials.values())
    return {parse_qualified_name(ref, default_workspace=workspace) for ref in refs}


async def authorize_secret_references(refs: set[tuple[str, str]], *, secrets_client: AsyncSecretsClient) -> None:
    """Read each secret's metadata with *secrets_client*'s identity, which needs ``secrets.read``, not values.

    Raises the client's ``NotFoundError`` / ``PermissionDeniedError`` for the first ref that fails.
    """
    for secret_workspace, name in sorted(refs):
        await secrets_client.get_secret(workspace=secret_workspace, name=name)


def _inline_spec(spec: EnvironmentSpecInline) -> EnvironmentSpecInline:
    """Drop entity identity from a stored spec, keeping which fields were explicitly set."""
    if type(spec) is EnvironmentSpecInline:
        return spec
    names = spec.model_fields_set & EnvironmentSpecInline.model_fields.keys()
    return EnvironmentSpecInline(**{name: getattr(spec, name) for name in names})


async def _resolve_agent_environment(
    environment: str | AgentEnvironmentInline,
    *,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> AgentEnvironmentInline:
    if isinstance(environment, str):
        ref_workspace, name = parse_qualified_name(environment, default_workspace=workspace)
        try:
            return await entity_client.get(AgentEnvironment, name=name, workspace=ref_workspace)
        except NemoEntityNotFoundError as exc:
            raise EnvironmentResolutionError(
                f"AgentEnvironment '{name}' not found in workspace '{ref_workspace}'."
            ) from exc
    return environment


async def _resolve_environment_spec(
    spec: str | EnvironmentSpecInline | None,
    *,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> EnvironmentSpecInline | None:
    if spec is None:
        return None
    if isinstance(spec, str):
        ref_workspace, name = parse_qualified_name(spec, default_workspace=workspace)
        try:
            return await entity_client.get(AgentEnvironmentSpec, name=name, workspace=ref_workspace)
        except NemoEntityNotFoundError as exc:
            raise EnvironmentResolutionError(
                f"AgentEnvironmentSpec '{name}' not found in workspace '{ref_workspace}'."
            ) from exc
    return spec


async def _resolve_compute_spec(
    spec: str | ComputeSpecInline | None,
    *,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> ComputeSpecInline | None:
    if spec is None:
        return None
    if isinstance(spec, str):
        ref_workspace, name = parse_qualified_name(spec, default_workspace=workspace)
        try:
            return await entity_client.get(AgentComputeSpec, name=name, workspace=ref_workspace)
        except NemoEntityNotFoundError as exc:
            raise EnvironmentResolutionError(
                f"AgentComputeSpec '{name}' not found in workspace '{ref_workspace}'."
            ) from exc
    return spec


def merge_environment_spec_into_agent_config(
    config: dict[str, Any],
    env_spec: EnvironmentSpecInline | None,
    *,
    workspace: str = "default",
) -> MergedEnvironment:
    """Merge a resolved EnvironmentSpec into a ``nemo-agents-spec-v1`` config.

    Returns a :class:`MergedEnvironment` holding a deep-copied merged config and
    the collected secret-env references (top-level + per-MCP). Merge precedence is
    EnvironmentSpec-wins: the Agent config supplies defaults and the spec overrides
    them where it sets a value; fields the spec leaves unset keep the Agent default.

    Only ``nemo-agents-spec-v1`` (Fabric) configs are merged; other formats are
    returned unchanged (they have no environment concept to fulfill).
    """
    if env_spec is None:
        return MergedEnvironment(config=config, secrets={})
    if config.get("config_format") != NEMO_AGENTS_SPEC_CONFIG_FORMAT:
        if _openshell_settings(env_spec).providers:
            raise EnvironmentResolutionError("Provider fulfillments require a nemo-agents-spec-v1 agent config.")
        return MergedEnvironment(config=config, secrets=dict(env_spec.secrets))

    merged = copy.deepcopy(config)
    _merge_environment_block(merged, env_spec)
    _merge_process_env(merged, env_spec)
    _merge_model_provider_override(merged, env_spec)
    secrets = _collect_secrets(merged, env_spec)
    providers = _resolve_provider_bindings(merged, env_spec, secrets, workspace=workspace)
    return MergedEnvironment(config=merged, secrets=secrets, providers=providers)


def _openshell_settings(env_spec: EnvironmentSpecInline) -> OpenShellEnvironmentSettings:
    try:
        settings = OpenShellEnvironmentSettings.model_validate(env_spec.settings.get("openshell", {}))
        settings.validate_slots()
    except ValueError as exc:
        raise EnvironmentResolutionError(str(exc)) from exc
    return settings


def _resolve_provider_bindings(
    config: dict[str, Any],
    env_spec: EnvironmentSpecInline,
    secrets: dict[str, str],
    *,
    workspace: str,
) -> dict[str, ResolvedProviderFulfillment]:
    """Collect provider references and reject exposure through process environments."""
    settings = _openshell_settings(env_spec)
    if not settings.providers:
        return {}
    providers = {
        name: ResolvedProviderFulfillment(
            profile=provider.profile,
            credentials=dict(provider.credentials),
        )
        for name, provider in settings.providers.items()
    }
    slots = {slot: ref for provider in providers.values() for slot, ref in provider.credentials.items()}
    _reject_plaintext_secret_collisions(config, slots)
    protected_refs = {parse_qualified_name(ref, default_workspace=workspace) for ref in slots.values()}
    for env_name, ref in secrets.items():
        if env_name in slots or parse_qualified_name(ref, default_workspace=workspace) in protected_refs:
            raise EnvironmentResolutionError(
                f"Secret env var {env_name!r} conflicts with a provider credential. "
                "Provider credentials must not also be injected into the agent or an MCP process."
            )

    return providers


def _merge_environment_block(config: dict[str, Any], env_spec: EnvironmentSpecInline) -> None:
    """Override FabricConfig.environment mirror fields with the EnvironmentSpec's values."""
    environment = config.setdefault("environment", {})
    if not isinstance(environment, dict):
        return

    # Scalar mirror fields: the EnvironmentSpec overrides the Agent's value only
    # when it EXPLICITLY set the field. ``model_fields_set`` distinguishes an
    # explicit value from a schema default - important for ``provider``, whose
    # default is "local" (not None); without this guard a spec that never set
    # ``provider`` would clobber an Agent's "docker"/"k8s" with "local". The
    # spec's ``workspace_path``/``artifacts_path`` map onto the config's
    # ``workspace``/``artifacts`` (the harness paths); the entity/tenant
    # ``workspace`` is unrelated and never merged here.
    scalar_fields = {
        "provider": "provider",
        "workspace_path": "workspace",
        "artifacts_path": "artifacts",
        "control_location": "control_location",
        "ownership": "ownership",
    }
    for spec_attr, config_key in scalar_fields.items():
        if spec_attr not in env_spec.model_fields_set:
            continue
        value = getattr(env_spec, spec_attr)
        if value is not None:
            environment[config_key] = value

    # Dict mirror fields: Agent supplies the base, EnvironmentSpec keys win on collision.
    for config_key in ("connection", "metadata", "settings"):
        spec_value = getattr(env_spec, config_key)
        if config_key == "settings":
            spec_value = {key: value for key, value in spec_value.items() if key != "openshell"}
            existing = environment.get("settings")
            if isinstance(existing, dict):
                existing.pop("openshell", None)
        if spec_value:
            environment[config_key] = {**environment.get(config_key, {}), **spec_value}


def _merge_process_env(config: dict[str, Any], env_spec: EnvironmentSpecInline) -> None:
    """Merge plaintext env vars into environment.env (EnvironmentSpec keys win)."""
    if not env_spec.env:
        return
    environment = config.setdefault("environment", {})
    if not isinstance(environment, dict):
        return
    existing = environment.get("env")
    existing = existing if isinstance(existing, dict) else {}
    environment["env"] = {**existing, **env_spec.env}


def _merge_model_provider_override(config: dict[str, Any], env_spec: EnvironmentSpecInline) -> None:
    """Apply an external model-provider override to models.default (overrides the Agent)."""
    override = env_spec.model_provider_override
    if override is None:
        return
    models = config.setdefault("models", {})
    if not isinstance(models, dict):
        return
    model = models.setdefault("default", {})
    if not isinstance(model, dict):
        return
    model["base_url"] = override.base_url
    if override.provider is not None:
        model["provider"] = override.provider
    if override.api_key is not None:
        model["api_key_env"] = override.api_key


def _collect_secrets(config: dict[str, Any], env_spec: EnvironmentSpecInline) -> dict[str, str]:
    """Collect secret-env references and fulfill Agent-declared MCP servers.

    Returns ENV_VAR_NAME -> Secrets-service ref for both the spec's top-level
    ``secrets`` and every declared MCP server's ``secrets``. Secret refs are never
    written into the config as plaintext: the caller injects the resolved value
    into the process env under ENV_VAR_NAME, and MCP servers read that value by
    name (env-var-name indirection). Non-secret MCP ``env`` is still merged into
    the server config; the fulfillment overrides the Agent's url/env on collision.

    Raises :class:`EnvironmentResolutionError` when the same env var name maps to
    two different secret references (an ambiguous, unresolvable collision), or
    when a name is bound both as a secret and as a plaintext value (in the merged
    ``environment.env`` or a declared MCP server's ``env``) - the effective
    credential would otherwise depend on runtime env construction order.
    """
    secrets: dict[str, str] = {}

    def _record(env_name: str, ref: str) -> None:
        existing = secrets.get(env_name)
        if existing is not None and existing != ref:
            raise EnvironmentResolutionError(
                f"Secret env var {env_name!r} is bound to conflicting references "
                f"{existing!r} and {ref!r} in the environment spec."
            )
        secrets[env_name] = ref

    for env_name, ref in env_spec.secrets.items():
        _record(env_name, ref)

    if env_spec.mcp:
        mcp = config.setdefault("mcp", {})
        servers = mcp.setdefault("servers", {}) if isinstance(mcp, dict) else None
        if isinstance(servers, dict):
            for name, fulfillment in env_spec.mcp.items():
                server = servers.get(name)
                # Only fulfill servers the Agent declared; skip undeclared names.
                if not isinstance(server, dict):
                    continue
                # url: the fulfillment's endpoint overrides the Agent's.
                server["url"] = fulfillment.url
                # Non-secret env merges into the server config (fulfillment wins).
                if fulfillment.env:
                    existing_env = server.get("env")
                    existing_env = existing_env if isinstance(existing_env, dict) else {}
                    server["env"] = {**existing_env, **fulfillment.env}
                # Secret refs are collected for injection into the process env,
                # NOT stored in the server config as a literal reference string.
                for env_name, ref in fulfillment.secrets.items():
                    _record(env_name, ref)

    _reject_plaintext_secret_collisions(config, secrets)
    return secrets


def _reject_plaintext_secret_collisions(config: dict[str, Any], secrets: dict[str, str]) -> None:
    """Reject any secret-bound env name that is also bound as a plaintext value.

    A name present both in ``secrets`` (injected as a secret-backed env var) and
    as a plaintext value in the merged ``environment.env`` or a declared MCP
    server's ``env`` would double-bind: the effective value would depend on
    runtime env construction order. Reject it up front.
    """
    if not secrets:
        return

    def _check(env_map: Any, where: str) -> None:
        if not isinstance(env_map, dict):
            return
        clash = sorted(name for name in secrets if name in env_map)
        if clash:
            raise EnvironmentResolutionError(
                f"Env var(s) {', '.join(clash)} are bound both as a secret and as a "
                f"plaintext value ({where}). Use one or the other."
            )

    environment = config.get("environment")
    if isinstance(environment, dict):
        _check(environment.get("env"), "environment.env")

    mcp = config.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    if isinstance(servers, dict):
        for name, server in servers.items():
            if isinstance(server, dict):
                _check(server.get("env"), f"mcp.servers.{name}.env")
