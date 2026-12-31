# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve Platform secret references at substrate execution boundaries."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from nemo_deployments_plugin.entities import DeploymentConfig, EnvVar, SecretRef
from nemo_helix_plugin.auth import AuthContext, is_service_principal_id, platform_auth_enabled
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, NemoClientError, NotFoundError
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.config import get_platform_config
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest, HelixSecretUpdateRequest


class SecretResolutionError(RuntimeError):
    """A required environment secret could not be resolved."""


def platform_ngc_secret_ref() -> SecretRef | None:
    """Return the configured NGC secret reference without reading its value."""
    config = get_platform_config()
    parts = config.ngc_api_key_secret.strip().split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return SecretRef(workspace=parts[0], name=parts[1])


def has_secret_references(config: DeploymentConfig) -> bool:
    return any(
        item.secret_ref is not None
        for container in (*config.init_containers, *config.containers)
        for item in container.env
    )


async def write_secret(client: AsyncNemoClient, workspace: str, name: str, value: str, description: str) -> None:
    """Create a Platform secret, or replace its value when it already exists."""
    secrets = AsyncSecretsClient.from_client(client)
    try:
        await secrets.create_secret(
            workspace=workspace, body=HelixSecretCreateRequest(name=name, value=value, description=description)
        )
    except ConflictError:
        await secrets.update_secret(workspace=workspace, name=name, body=HelixSecretUpdateRequest(value=value))


async def delete_secret(client: AsyncNemoClient, workspace: str, name: str) -> None:
    """Delete a Platform secret; one that is already gone is fine."""
    try:
        await AsyncSecretsClient.from_client(client).delete_secret(workspace=workspace, name=name)
    except NotFoundError:
        pass


@asynccontextmanager
async def _secret_client(
    client: AsyncNemoClient, auth_context: AuthContext | None
) -> AsyncGenerator[AsyncSecretsClient]:
    if not platform_auth_enabled():
        yield AsyncSecretsClient.from_client(client)
        return
    if auth_context is None or not auth_context.principal_id:
        raise SecretResolutionError("Platform secret access requires a captured user or service-account creator.")
    if auth_context.principal_on_behalf_of and not is_service_principal_id(auth_context.principal_id):
        raise SecretResolutionError("Platform secret access cannot forward a workload creator's grants.")
    creator = auth_context.to_principal().effective_principal
    if not creator.id or is_service_principal_id(creator.id):
        raise SecretResolutionError("Platform secret access requires a captured user or service-account creator.")
    async with get_async_nemo_client(as_service="deployments", internal=True, on_behalf_of=creator) as delegated_client:
        yield AsyncSecretsClient.from_client(delegated_client)


async def resolve_deployment_config_secrets(
    client: AsyncNemoClient, config: DeploymentConfig, *, auth_context: AuthContext | None = None
) -> DeploymentConfig:
    """Return an execution-only copy whose Secret references have plaintext values."""
    resolved = config.model_copy(deep=True)
    if not has_secret_references(config):
        return resolved

    async with _secret_client(client, auth_context) as secrets_client:
        for container in (*resolved.init_containers, *resolved.containers):
            env: list[EnvVar] = []
            for item in container.env:
                if item.secret_ref is None:
                    env.append(item)
                elif (value := await _resolve_secret_value(secrets_client, item)) is not None:
                    env.append(EnvVar(name=item.name, value=value))
            container.env = env
    return resolved


async def resolve_deployment_secret_env(
    client: AsyncNemoClient, config: DeploymentConfig, *, auth_context: AuthContext | None = None
) -> dict[str, str]:
    """Collect Secret values for Kubernetes to mount without adding them to the pod manifest."""
    secret_env: dict[str, str] = {}
    if not has_secret_references(config):
        return secret_env

    async with _secret_client(client, auth_context) as secrets_client:
        for container in (*config.init_containers, *config.containers):
            for item in container.env:
                if (
                    item.secret_ref is not None
                    and (value := await _resolve_secret_value(secrets_client, item)) is not None
                ):
                    secret_env[item.name] = value
    return secret_env


async def _resolve_secret_value(secrets_client: AsyncSecretsClient, item: EnvVar) -> str | None:
    """Resolve the plaintext value for a secret-backed env var.

    NGC credentials are best-effort: when neither the configured secret nor the
    process-environment fallback is available, return ``None`` so callers can
    omit the variable and mock/local NIM images can still start. All other
    references are resolved via the Secrets service; a missing secret is a hard
    error, as is any secret-service access failure.
    """
    if item.secret_ref is None:
        raise SecretResolutionError(f"Environment variable {item.name!r} has no secret reference to resolve")
    try:
        response = await secrets_client.access_secret(name=item.secret_ref.name, workspace=item.secret_ref.workspace)
        if value := response.data().value:
            return value
    except NotFoundError:
        pass
    except NemoClientError as exc:
        raise SecretResolutionError("Platform secret access failed") from exc

    # Only reached when the Secrets service had no value: fall back to the NGC
    # process-env only for the platform NGC key, otherwise it is a hard error.
    is_ngc = item.name == "NGC_API_KEY" and item.secret_ref == platform_ngc_secret_ref()
    if is_ngc:
        return os.environ.get(get_platform_config().ngc_api_key_env_var)
    raise SecretResolutionError(
        f"Secret {item.secret_ref.workspace}/{item.secret_ref.name} for environment "
        f"variable {item.name!r} could not be resolved"
    )
