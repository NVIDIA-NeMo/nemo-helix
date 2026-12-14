# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helpers for controller-managed workload identity subject tokens."""

from __future__ import annotations

import copy

import nhx.common.auth.workload_identity as _workload_identity
from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext
from nemo_helix_plugin.secrets.grants import ReadableSecretsGrant
from nhx.common.auth import SyncWorkloadDelegationStore
from nhx.common.entities import SyncEntityClient

WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS = _workload_identity.WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS
build_token_archive = _workload_identity.build_token_archive
workload_delegation_expires_at = _workload_identity.workload_delegation_expires_at


def step_service_attributes(step: HelixJobStepWithContext) -> ServiceAttributes:
    """The grants a step's workload tokens carry: its Job's, plus the Secrets the step declares."""
    granted = copy.deepcopy(step.auth_context.service_attributes) if step.auth_context is not None else {}
    readable = step.step_spec.declared_secrets(step.workspace) if step.step_spec is not None else []
    return {**granted, **ReadableSecretsGrant(readable=readable).service_attributes()}


def create_authenticated_workload_delegation_store(nemo_client: NemoClient) -> SyncWorkloadDelegationStore:
    """Create a jobs service-scoped workload delegation store from a platform client."""
    entity_client = SyncEntityClient(EntitiesClient.from_client(nemo_client)).as_service("jobs", internal=True)
    return SyncWorkloadDelegationStore(entity_client)
