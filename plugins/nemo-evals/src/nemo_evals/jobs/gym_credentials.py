# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-job Inference Gateway credentials for Gym targets that set ``gateway_model``.

A Gym job gets one credential carrying an evals trial's claims, limited to its gateway model, from the same issuer as
Harbor's trial keys (:mod:`nemo_evals.gateway.keys`), and revokes it when the job ends. Issuing is separate from
delivery: :func:`gym_gateway_key` yields the credential, and the runtime hands it to Gym. A colocated Gym subprocess
reads it from an environment variable through Gym's Hydra config (:func:`colocated_gym_gateway`).

Scoped Access Keys can't be minted by service accounts or platform services, so
:func:`nemo_evals.jobs.gateway_models.check_gateway_model` refuses those submitters up front.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from nemo_evals.gateway.keys import REQUEST_TIMEOUT_SEC, IssuedKey, issue_gateway_key, revoke_gateway_key
from nemo_evals.gateway.policy import ModelPolicy
from nemo_evals.gateway.tokens import TrialClaims
from nemo_evals.intake.mapping import session_id_for
from nemo_evals.jobs.gateway_models import gateway_model_openai_route
from nemo_evals.jobs.utils import loop_local_http_client
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.oidc import discover_nhx_config
from nhx_evals_sdk.values import ModelRef

logger = logging.getLogger(__name__)

ACCESS_KEY_NAME_PREFIX = "nemo-evals-gym "
API_KEY_ENV_PREFIX = "NEMO_GYM_POLICY_KEY_"
#: The trial id the job's one credential names in its Intake session; Gym's rollouts are not Harbor trials.
GYM_JOB_TRIAL = "gym"


@dataclass(frozen=True)
class GymGatewayAccess:
    """How a colocated Gym subprocess reaches the Inference Gateway for one job."""

    origin: str
    api_key_env: str


def gym_job_claims(
    *,
    run_id: str,
    intake_workspace: str,
    job_attempt_id: str | None,
    evaluation: str | None,
    policy: ModelPolicy,
) -> TrialClaims:
    """The claims a Gym job's gateway credential carries: the job's session and the models it may call."""
    return TrialClaims(
        session=session_id_for(run_id, GYM_JOB_TRIAL),
        intake_workspace=intake_workspace,
        job_attempt_id=job_attempt_id,
        evaluation=evaluation,
        model_access=policy.model_access,
        models=policy.models,
    )


def gym_policy_params_for_gateway_model(model: ModelRef, access: GymGatewayAccess) -> dict[str, str]:
    """Build Gym ``policy_*`` Hydra overrides for a platform ``gateway_model``."""
    route, model_name = gateway_model_openai_route(model, origin=access.origin)
    return {
        "policy_base_url": route,
        "policy_model_name": model_name,
        "policy_api_key": f"${{oc.env:{access.api_key_env}}}",
    }


@contextmanager
def gym_gateway_key(client: AsyncNemoClient, claims: TrialClaims, *, run_id: str) -> Generator[str]:
    """Issue the Gym job its gateway credential carrying ``claims``, and revoke it on exit."""
    # Imported here so the evals service does not load openai at startup.
    from nhx_evals_sdk.execution.metric_execution import run_sync

    auth_enabled = discover_nhx_config(str(client.base_url)).auth_enabled

    async def issue() -> IssuedKey:
        async with loop_local_http_client(client, timeout=REQUEST_TIMEOUT_SEC) as http_client:
            return await issue_gateway_key(
                client.with_http_client(http_client),
                claims,
                name=f"{ACCESS_KEY_NAME_PREFIX}{run_id}",
                description="Inference Gateway key for one Gym evaluation job; revoked when the job ends.",
                auth_enabled=auth_enabled,
            )

    key = run_sync(issue)
    try:
        yield key.token
    finally:
        if key.jti is not None:
            jti = key.jti

            async def revoke() -> None:
                async with loop_local_http_client(client, timeout=REQUEST_TIMEOUT_SEC) as http_client:
                    await revoke_gateway_key(client.with_http_client(http_client), jti)

            try:
                run_sync(revoke)
            except Exception:
                logger.warning("Could not revoke Gym job access key %s", jti, exc_info=True)


@contextmanager
def colocated_gym_gateway(token: str, *, origin: str) -> Generator[GymGatewayAccess]:
    """Expose ``token`` to a colocated Gym subprocess in a variable of its own, removed on exit."""
    access = GymGatewayAccess(origin=origin, api_key_env=f"{API_KEY_ENV_PREFIX}{uuid.uuid4().hex}")
    os.environ[access.api_key_env] = token
    try:
        yield access
    finally:
        os.environ.pop(access.api_key_env, None)
