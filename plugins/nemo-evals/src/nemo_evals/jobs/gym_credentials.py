# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-job Inference Gateway credentials and routing for colocated Gym targets.

With platform auth on, a colocated Gym job mints one ``inference``-scoped Scoped Access Key, hands it to the Gym
subprocess through an environment variable that Gym's Hydra config reads with ``${oc.env:...}``, and revokes it
on exit. Scoped Access Keys can't be minted by service accounts or platform services, so
:func:`nemo_evals.jobs.gateway_models.check_gateway_model` refuses those submitters up front.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

import httpx
from nemo_agents_plugin.utils import get_internal_base_url
from nemo_evals.jobs.agent_spec import GymRunnerTarget
from nemo_evals.jobs.gateway_agents import GATEWAY_PLACEHOLDER_KEY
from nemo_evals.jobs.gateway_models import gateway_model_openai_route
from nemo_helix_plugin.auth.access_keys.client import AccessKeysClient, AsyncAccessKeysClient
from nemo_helix_plugin.auth.access_keys.types import AccessKeyCreateRequest
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.oidc import discover_nhx_config
from nemo_helix_plugin.client.tls import client_verify_from_env
from nhx_evals_sdk.values import ModelRef

logger = logging.getLogger(__name__)

ACCESS_KEY_SCOPE = "inference"
ACCESS_KEY_NAME_PREFIX = "nemo-evals-gym "
API_KEY_ENV_PREFIX = "NEMO_GYM_POLICY_KEY_"
REQUEST_TIMEOUT_SEC = 10.0
UNBOUNDED_RUN_KEY_LIFETIME_SEC = 24 * 60 * 60
#: Headroom over the Gym run's own timeouts for `gym env validate`, dependency installs, and teardown.
KEY_LIFETIME_MARGIN_SEC = 60 * 60


@dataclass(frozen=True)
class GymGatewayAccess:
    """How a colocated Gym subprocess reaches the Inference Gateway for one job."""

    origin: str
    api_key_env: str


def colocated_gym_gateway_origin(platform_client: NemoClient | AsyncNemoClient) -> str:
    """Platform origin reachable by a colocated Gym subprocess running inside the job process."""
    internal = get_internal_base_url()
    return (internal or str(platform_client.base_url)).rstrip("/")


def gym_policy_params_for_gateway_model(model: ModelRef, access: GymGatewayAccess) -> dict[str, str]:
    """Build Gym ``policy_*`` Hydra overrides for a platform ``gateway_model``."""
    route, model_name = gateway_model_openai_route(model, origin=access.origin)
    return {
        "policy_base_url": route,
        "policy_model_name": model_name,
        "policy_api_key": f"${{oc.env:{access.api_key_env}}}",
    }


def key_lifetime_seconds(target: GymRunnerTarget) -> int:
    """How long the job's key must outlive Gym startup, collection, and teardown; a day when collection is unbounded."""
    if target.collection_timeout_s is None:
        return UNBOUNDED_RUN_KEY_LIFETIME_SEC
    run_bound = target.startup_timeout_s + target.collection_timeout_s + 2 * target.shutdown_grace_s
    return math.ceil(run_bound) + KEY_LIFETIME_MARGIN_SEC


def _access_keys_sync(client: NemoClient) -> AccessKeysClient:
    return AccessKeysClient.from_client(client.with_options(timeout=REQUEST_TIMEOUT_SEC))


def _create_key_sync(client: NemoClient, body: AccessKeyCreateRequest) -> tuple[str, str]:
    created = _access_keys_sync(client).create_access_key(body=body).data()
    return created.jti, created.token


def _revoke_key_sync(client: NemoClient, jti: str) -> None:
    _access_keys_sync(client).revoke_access_key(jti=jti)


def _loop_local_http_client(client: AsyncNemoClient) -> httpx.AsyncClient:
    # Copy the auth-refresh request hooks so the loop-local transport stays authenticated.
    event_hooks = {event: list(hooks) for event, hooks in client._client.event_hooks.items()}
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SEC, verify=client_verify_from_env(), event_hooks=event_hooks)


def _access_keys_async(client: AsyncNemoClient, http_client: httpx.AsyncClient) -> AsyncAccessKeysClient:
    scoped = client.with_http_client(http_client).with_options(timeout=REQUEST_TIMEOUT_SEC)
    return AsyncAccessKeysClient.from_client(scoped)


async def _create_key_async(client: AsyncNemoClient, body: AccessKeyCreateRequest) -> tuple[str, str]:
    async with _loop_local_http_client(client) as http_client:
        created = (await _access_keys_async(client, http_client).create_access_key(body=body)).data()
        return created.jti, created.token


async def _revoke_key_async(client: AsyncNemoClient, jti: str) -> None:
    async with _loop_local_http_client(client) as http_client, asyncio.timeout(REQUEST_TIMEOUT_SEC):
        await _access_keys_async(client, http_client).revoke_access_key(jti=jti)


@contextmanager
def gym_gateway_access(
    platform_client: NemoClient | AsyncNemoClient,
    target: GymRunnerTarget,
    *,
    run_id: str,
) -> Generator[GymGatewayAccess]:
    """Mint a per-job ``inference``-scoped key for colocated Gym, expose it via env, and revoke it on exit."""
    # Imported here so the evals service does not load openai at startup.
    from nhx_evals_sdk.execution.metric_execution import run_sync

    access = GymGatewayAccess(
        origin=colocated_gym_gateway_origin(platform_client),
        api_key_env=f"{API_KEY_ENV_PREFIX}{uuid.uuid4().hex}",
    )
    auth_enabled = discover_nhx_config(str(platform_client.base_url)).auth_enabled
    jti: str | None = None
    try:
        if not auth_enabled:
            token = GATEWAY_PLACEHOLDER_KEY
        else:
            body = AccessKeyCreateRequest(
                name=f"{ACCESS_KEY_NAME_PREFIX}{run_id}"[:128],
                description="Inference Gateway key for one Gym evaluation job; revoked when the job ends.",
                expires_in_seconds=key_lifetime_seconds(target),
                scope=[ACCESS_KEY_SCOPE],
            )
            if isinstance(platform_client, NemoClient):
                jti, token = _create_key_sync(platform_client, body)
            else:
                jti, token = run_sync(lambda: _create_key_async(platform_client, body))
        os.environ[access.api_key_env] = token
        yield access
    finally:
        os.environ.pop(access.api_key_env, None)
        if jti is not None:
            try:
                if isinstance(platform_client, NemoClient):
                    _revoke_key_sync(platform_client, jti)
                else:
                    run_sync(lambda: _revoke_key_async(platform_client, jti))
            except Exception:
                logger.warning("Could not revoke Gym job access key %s", jti, exc_info=True)
