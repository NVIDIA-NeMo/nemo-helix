# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate Gym failure reports on workers where NeMo-Gym cannot be installed.

Mirror the wire fields in nemo_gym/core/failure_records.py and FAILURE_KINDS
in failure_kinds.py at the host pin b4c8b03d. Unknown reports fail closed.
"""

import re
from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

_KINDS = frozenset(
    """
    agent_command_not_allowed agent_invalid_output agent_limit agent_request_failed agent_route_failed
    agent_run_error agent_runtime_unsupported agent_timeout cancelled cohort_incomplete collection_dispatch_failed
    collection_resume_refused driver_install_failed environment_episode_failed environment_prepare_failed
    environment_protocol_violation environment_server_failed environment_server_timeout git_worktree_commit_rejected
    harbor_failed harness_termination_unconfirmed infrastructure_error judge_failed judge_no_verdict judge_skipped
    judge_unparseable kill_shaped model_context_limit model_output_limit model_policy_response_timeout
    model_request_error model_request_rejected model_server_queue_timeout model_transport_error persistence_failed
    provider_command_outcome_unknown provider_command_timeout provider_create_pending provider_create_timeout
    provider_create_unrecorded provider_credentials_rejected provider_internal_error provider_io_timeout
    provider_not_ready provider_oom_killed provider_protocol_error provider_pty_busy provider_pty_unavailable
    provider_quota_exhausted provider_request_failed provider_request_rejected provider_setup_failed
    provider_status_unavailable provider_unavailable rollout_allocation_ended server_spinup_timeout
    server_start_failed session_expired session_lost session_release_failed shutdown transport_local_resource
    transport_peer_drop transport_timeout transport_unreachable verifier_error
    """.split()
)


class _SandboxDetails(BaseModel, extra="forbid", strict=True):
    sandbox_id: str | None = Field(None, max_length=256)
    execution_id: str | None = Field(None, max_length=256)
    provider: str | None = Field(None, max_length=256)
    provider_status_reason: str | None = Field(None, max_length=2000)
    exit_code: int | None = None


class _ModelDetails(BaseModel, extra="forbid", strict=True):
    provider_request_id: str | None = Field(None, max_length=256)
    request_upload_complete: bool | None = None
    server_requests_waiting: int | None = Field(None, ge=0)
    server_requests_running: int | None = Field(None, ge=0)


class _ForeignError(BaseModel, extra="forbid", strict=True):
    exception_type: str = Field(min_length=1, max_length=256)
    message: str = Field(max_length=2000)
    http_status: int | None = Field(None, ge=100, le=599)


class _Event(BaseModel, extra="forbid", strict=True):
    event_id: str = Field(min_length=1, max_length=128)
    boundary: Literal["sandbox", "model", "harness", "agent", "resources_server", "environment", "collection"]
    failure_kind: str
    failure_reason: str = Field("", max_length=2000)
    exception_type: str | None = Field(None, max_length=256)
    operation: str | None = Field(None, max_length=256)
    operation_id: str | None = Field(None, max_length=128)
    attempt_id: str | None = Field(None, max_length=128)
    stage: Literal["admission", "seed", "agent", "verification", "cleanup"] | None = None
    http_status: int | None = Field(None, ge=100, le=599)
    foreign_error: _ForeignError | None = None
    details: dict[str, Any] | None = None
    cause_id: str | None = Field(None, max_length=128)


def reliable_rollout_events(row: Mapping[str, Any]) -> bool:
    """Allow recovered diagnostics and reject incomplete reports or masked resends."""
    events = row.get("_ng_failure_events", {})
    if row.get("_ng_failure_events_omitted", False) is not False or not isinstance(events, dict):
        return False
    failure_id = row.get("_ng_failure_id")
    if failure_id is not None and (not isinstance(failure_id, str) or failure_id not in events):
        return False
    causes: dict[str, tuple[str]] = {}
    for key, raw in events.items():
        try:
            event = _Event.model_validate(raw)
            if event.details is not None:
                schema = {"sandbox": _SandboxDetails, "model": _ModelDetails}.get(event.boundary)
                if schema is None:
                    return False
                schema.model_validate(event.details)
        except ValidationError:
            return False
        if event.event_id != key:
            return False
        if event.failure_kind not in _KINDS and not re.fullmatch(
            r"[a-z][a-z0-9_]*:[a-z][a-z0-9_]*", event.failure_kind
        ):
            return False
        if event.cause_id is not None:
            if event.cause_id not in events:
                return False
            causes[key] = (event.cause_id,)
        if (
            event.boundary == "collection"
            and event.failure_kind == "transport_peer_drop"
            and event.operation == "scored_despite_failure"
        ):
            return False
    # Gym requires every cause chain to terminate within this report.
    if causes:
        try:
            TopologicalSorter(causes).prepare()
        except CycleError:
            return False
    return True
