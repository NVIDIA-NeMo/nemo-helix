# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Who may call a job-runtime route: the build Job a grant names (``admit``), or a Job writing its own result
(``admit_job``).

Evals creates a task-image or agent-layer build Job as ``service:evals`` acting for the user and sets the Job's
``service_attributes`` to one grant: the build's spec and its record's immutable ID. Jobs stores it under ``evals`` and
Auth signs it into every workload access token of that Job, so a job-runtime route knows, with no extra request, which
build record the calling Job may read and write. This is the only module that writes or reads a grant.
"""

from __future__ import annotations

from typing import ClassVar, NamedTuple, Self

from fastapi import HTTPException, status
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.gateway.tokens import EVALS_SERVICE
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_helix_plugin.auth import RuntimeAuthClient
from nemo_helix_plugin.authz import CallerKind
from pydantic import BaseModel, Field, JsonValue, ValidationError

_ONLY_THE_OWN_JOB = "Only the build Job Evals started for this record may use this route"
_ONLY_THE_JOB_ITSELF = "Only the Job's own current attempt may write its result record"


class TaskImageBuildGrant(TaskImageBuildSpec):
    """A task-image build Job's grant: its build and the ID of the record Evals created for it."""

    #: Each kind under its own key, so a layer grant can't open a build route, or the reverse.
    key: ClassVar[str] = "task_image_build"

    record_id: str = Field(min_length=1)

    @classmethod
    def for_spec(cls, spec: TaskImageBuildSpec, record_id: str) -> Self:
        return cls(**spec.model_dump(), record_id=record_id)


class AgentLayerBuildGrant(AgentLayerBuildSpec):
    """An agent-layer Job's grant: its layer and the ID of the record Evals created for it."""

    key: ClassVar[str] = "agent_layer_build"

    record_id: str = Field(min_length=1)

    @classmethod
    def for_spec(cls, spec: AgentLayerBuildSpec, record_id: str) -> Self:
        return cls(**spec.model_dump(), record_id=record_id)


Grant = TaskImageBuildGrant | AgentLayerBuildGrant


def encode(grant: Grant) -> dict[str, JsonValue]:
    """The Job request's ``service_attributes`` for ``grant``."""
    return {grant.key: grant.model_dump(mode="json")}


def admit(auth: RuntimeAuthClient, grant_type: type[Grant], spec: BaseModel) -> str | None:
    """Admit a job-runtime request for ``spec``, or raise 403; returns the record ID the caller's grant binds.

    ``None`` admits without a bound record: auth off, or, with exchange off, the worker's trusted headers
    (``service:evals`` acting for the submitter). Every bearer token needs the grant, ``service:evals`` included.
    Runs before any read, so a refused caller learns nothing about the record.
    """
    if not auth.auth_enabled:
        return None
    if auth.principal.effective_caller_kind == CallerKind.SERVICE_PRINCIPAL:
        # The delegated Entity Store client would become undelegated for a service, skipping the workspace check.
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ONLY_THE_OWN_JOB)
    if auth.trusted_header_identity and auth.caller_service_name == EVALS_SERVICE and auth.principal.is_delegated:
        return None
    raw = (auth.workload_service_attributes(EVALS_SERVICE) or {}).get(grant_type.key)
    try:
        grant = grant_type.model_validate(raw)
    except ValidationError:
        # Missing, malformed or partial: a refusal, never a 500.
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ONLY_THE_OWN_JOB) from None
    if grant.model_dump(mode="json", exclude={"record_id"}) != spec.model_dump(mode="json"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ONLY_THE_OWN_JOB)
    return grant.record_id


class JobIdentity(NamedTuple):
    """The Job and attempt a verified workload access token was exchanged for."""

    job_id: str
    attempt_id: str


def admit_job(auth: RuntimeAuthClient) -> JobIdentity | None:
    """Admit a Job writing its own result, or raise 403; returns the Job and attempt its token names.

    ``None`` admits with nothing to check, as :func:`admit` does: auth off, or, with exchange off, the worker's
    trusted headers (``service:evals`` acting for the submitter). Any other caller needs a Job token that names the
    Job and the attempt it runs for: Auth mints both for a Kubernetes or Docker Job, and the Jobs controller signs
    both into a subprocess Job's token. No grant: both claims come from the Jobs controller, never the Job, so a
    Job can name only itself and its current attempt. A token that names neither is refused. Which Job may write
    which record is decided after the route reads the Job. Runs before any read, so a refused caller learns
    nothing about the Job.
    """
    if not auth.auth_enabled:
        return None
    if auth.principal.effective_caller_kind == CallerKind.SERVICE_PRINCIPAL:
        # As admit(): the record is written for the submitter, so the caller must act for one.
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ONLY_THE_JOB_ITSELF)
    if auth.trusted_header_identity and auth.caller_service_name == EVALS_SERVICE and auth.principal.is_delegated:
        return None
    job_id, attempt_id = auth.workload_job_id, auth.workload_attempt_id
    if job_id is None or attempt_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ONLY_THE_JOB_ITSELF)
    return JobIdentity(job_id, attempt_id)
