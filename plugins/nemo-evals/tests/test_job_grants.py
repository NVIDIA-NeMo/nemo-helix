# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which callers a job-runtime route admits, and the record a grant binds them to."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.job_grants import AgentLayerBuildGrant, TaskImageBuildGrant, admit, encode

_BUILD = TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest="a" * 64, attempt=1)
_LAYER = AgentLayerBuildSpec(
    workspace="default", task="sort-task", revision_digest="a" * 64, agent_key="b" * 24, attempt=1
)


def _caller(job_auth, principal_id: str, on_behalf_of: str | None = None, **mode):
    """A caller with auth on; by default a bearer token under exchange, as a Job's is."""
    return job_auth(principal_id, on_behalf_of, **{"enabled": True, "exchange": True, "bearer": True, **mode})


def _job(job_auth, attributes: dict | None):
    """A Job's verified workload access token: its service account acting for the submitter."""
    return _caller(job_auth, "service-account:job-sa", "user:alice", attributes=attributes)


def _refused(auth, grant_type, spec) -> None:
    with pytest.raises(HTTPException) as refused:
        admit(auth, grant_type, spec)
    assert refused.value.status_code == 403


@pytest.mark.parametrize(
    ("grant", "grant_type", "spec"),
    [
        (TaskImageBuildGrant.for_spec(_BUILD, "build-1"), TaskImageBuildGrant, _BUILD),
        (AgentLayerBuildGrant.for_spec(_LAYER, "layer-1"), AgentLayerBuildGrant, _LAYER),
    ],
)
def test_the_jobs_own_grant_admits_it_and_binds_its_record(job_auth, grant, grant_type, spec) -> None:
    attributes = encode(grant)

    assert admit(_job(job_auth, {"evals": attributes}), grant_type, spec) == grant.record_id


def test_each_kind_is_granted_under_its_own_key() -> None:
    assert set(encode(TaskImageBuildGrant.for_spec(_BUILD, "b"))) == {"task_image_build"}
    assert set(encode(AgentLayerBuildGrant.for_spec(_LAYER, "l"))) == {"agent_layer_build"}


def test_a_layer_grant_cant_open_a_build_route_or_the_reverse(job_auth) -> None:
    layer = encode(AgentLayerBuildGrant.for_spec(_LAYER, "layer-1"))
    build = encode(TaskImageBuildGrant.for_spec(_BUILD, "build-1"))

    _refused(_job(job_auth, {"evals": layer}), TaskImageBuildGrant, _BUILD)
    _refused(_job(job_auth, {"evals": build}), AgentLayerBuildGrant, _LAYER)


@pytest.mark.parametrize(
    ("grant_type", "spec", "other"),
    [
        (TaskImageBuildGrant, _BUILD, {"task": "other-task"}),
        (TaskImageBuildGrant, _BUILD, {"workspace": "other"}),
        (TaskImageBuildGrant, _BUILD, {"revision_digest": "c" * 64}),
        (TaskImageBuildGrant, _BUILD, {"attempt": 2}),
        (AgentLayerBuildGrant, _LAYER, {"agent_key": "c" * 24}),
    ],
)
def test_a_grant_for_another_build_or_agent_is_refused(job_auth, grant_type, spec, other: dict) -> None:
    grant = grant_type.for_spec(spec.model_copy(update=other), "record-1")

    _refused(_job(job_auth, {"evals": encode(grant)}), grant_type, spec)


@pytest.mark.parametrize(
    "value",
    [
        "build-1",
        ["build-1"],
        _BUILD.model_dump(),  # no record_id
        {**_BUILD.model_dump(), "record_id": ""},
        {**_BUILD.model_dump(), "record_id": "build-1", "extra": True},
        {"task": "sort-task", "record_id": "build-1"},  # partial
    ],
)
def test_a_malformed_grant_is_refused_not_an_error(job_auth, value) -> None:
    _refused(_job(job_auth, {"evals": {"task_image_build": value}}), TaskImageBuildGrant, _BUILD)


def test_a_token_without_a_grant_is_refused(job_auth) -> None:
    _refused(_job(job_auth, None), TaskImageBuildGrant, _BUILD)
    _refused(_job(job_auth, {"other-service": {"task_image_build": {}}}), TaskImageBuildGrant, _BUILD)


def test_auth_off_admits_without_a_bound_record(job_auth) -> None:
    assert admit(job_auth(""), TaskImageBuildGrant, _BUILD) is None


def test_with_exchange_off_the_workers_trusted_headers_are_admitted(job_auth) -> None:
    """Exchange off, the worker calls as service:evals acting for the submitter; there is no signed grant to read."""
    worker = _caller(job_auth, "service:evals", "user:alice", exchange=False, bearer=False)

    assert admit(worker, TaskImageBuildGrant, _BUILD) is None


@pytest.mark.parametrize(
    ("principal", "mode"),
    [
        # Undelegated service:evals headers.
        (("service:evals",), {"exchange": False, "bearer": False}),
        # Any bearer token needs the grant, service:evals included.
        (("service:evals", "user:alice"), {"exchange": False}),
        # With exchange on, trusted headers are refused by middleware; the handler doesn't rely on that.
        (("service:evals", "user:alice"), {"bearer": False}),
        # A user's own token.
        (("user:alice",), {}),
        # Another service's own token.
        (("service:jobs",), {}),
    ],
)
def test_other_callers_need_the_grant(job_auth, principal: tuple, mode: dict) -> None:
    _refused(_caller(job_auth, *principal, **mode), TaskImageBuildGrant, _BUILD)


@pytest.mark.parametrize(
    ("principal", "mode"),
    [
        (("service:evals", "service:jobs"), {"exchange": False, "bearer": False}),
        (
            ("service-account:job-sa", "service:jobs"),
            {"attributes": {"evals": encode(TaskImageBuildGrant.for_spec(_BUILD, "build-1"))}},
        ),
    ],
)
def test_a_caller_acting_for_a_service_is_refused_even_with_its_grant(job_auth, principal: tuple, mode: dict) -> None:
    """Evals' Entity Store client would drop the delegation for a service, and with it the workspace check."""
    _refused(_caller(job_auth, *principal, **mode), TaskImageBuildGrant, _BUILD)
