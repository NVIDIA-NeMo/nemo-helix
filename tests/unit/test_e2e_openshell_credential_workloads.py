# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The OpenShell credential E2E's workload launchers, without an installation."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nhx.core.jobs.app.dispatcher import validate_job_environment

from e2e import openshell_credential_workloads as workloads

PROBE = workloads.CredentialProbe(
    image="local/probe:test",
    provider_profile="credential-e2e-service",
    secret_ref="default/service-key",
    service_url="http://service.test",
    probe_id="probe-1",
    platform_url="http://platform.test:18080",
    forbidden_helix_path="/apis/forbidden",
)


def test_credential_job_is_accepted_by_jobs_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jobs reserves NHX_BASE_URL in step environments; the platform injects it into the sandbox instead."""
    jobs_client = MagicMock()
    jobs_client.create_job.return_value.data.return_value = SimpleNamespace(name="job", id="job-id", attempt_id="a1")
    monkeypatch.setattr(workloads.JobsClient, "from_client", MagicMock(return_value=jobs_client))

    workloads.launch_credential_job(MagicMock(), workspace="default", execution_profile="credential-e2e", probe=PROBE)

    validate_job_environment(jobs_client.create_job.call_args.kwargs["body"].platform_spec, "default")


def test_credential_deployment_still_gets_the_platform_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Deployments OpenShell backend reads NHX_BASE_URL from the container env, so the probe must set it there."""
    entities = MagicMock()
    monkeypatch.setattr(workloads, "SyncEntityClient", MagicMock(return_value=entities))
    deployments_client = MagicMock()
    deployments_client.create_deployment.return_value.data.return_value = SimpleNamespace(name="dep", id="dep-id")
    monkeypatch.setattr(workloads.DeploymentsClient, "from_client", MagicMock(return_value=deployments_client))

    workloads.launch_credential_deployment(
        MagicMock(), entity_store_client=MagicMock(), workspace="default", executor="credential-e2e", probe=PROBE
    )

    (config,) = entities.create.call_args.args
    env = {var.name: var.value for var in config.containers[0].env}
    assert env["NHX_BASE_URL"] == PROBE.platform_url
