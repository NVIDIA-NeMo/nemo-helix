# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reproduction: an agent-hardener Job calling the Entity Store directly under workload token exchange.

Under token exchange a Job's token is the Jobs ServiceAccount acting for the submitter. ``entities.*`` is held only by
the ``service_only`` ``ServiceEntityStore`` role, which applies to a real ``service:*`` caller, so the Entity Store
refuses the Job with 403 and no role binding can fix it. The API process, which calls as ``service:agent-hardener``
for the submitter, is unaffected: that is the control.

A Job reaches the Entity Store through Hardener service routes (manifest PATCH, run create/replace/read), which act
for the submitter; the one ``xfail`` documents that the raw Entity Store stays closed to a Job.
"""

import asyncio
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest, AgentHardenerRun
from nemo_agent_hardener_plugin.jobs import records, victim_build, victim_context
from nemo_agent_hardener_plugin.jobs.manifest import _read_saved_manifest
from nemo_agent_hardener_plugin.service import AgentHardenerPluginService
from nemo_helix_plugin.agent_hardener.client import AgentHardenerClient, AsyncAgentHardenerClient
from nemo_helix_plugin.agent_hardener.types import EventIn, RunRecord
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nhx.common.auth import Principal
from nhx.common.auth.workload_tokens import (
    _encode_access_token,
    granted_workload_scope,
    issue_subprocess_job_access_token,
    workload_signing_key,
)
from nhx.common.config import AuthConfig, get_auth_config
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.core.entities.service import EntitiesService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

SUBMITTER = Principal(id="submitter@example.com", email="submitter@example.com")
#: The API process: ``service:agent-hardener`` acting for the submitter.
API_HEADERS = {
    "X-NHX-Principal-Id": "service:agent-hardener",
    "X-NHX-Internal": "true",
    "X-NHX-Principal-On-Behalf-Of": SUBMITTER.id,
}
MANIFEST = "victim-manifest"
RUN = "run-1"
CONTROL_MANIFEST = "control-manifest"
CONTROL_RUN = "control-run"
SUITE = [{"request": "What is my balance?", "category": "benign"}]
PROJECT_FILESET = "default/victim-project"
IMAGE = "registry.test/nhx/default/ah-victim-victim-manifest@sha256:" + "d" * 64


class _HardenerService(NemoServiceAdapter):
    __test__ = False

    def __init__(self):
        super().__init__(AgentHardenerPluginService())


@dataclass
class Platform:
    ctx: ClientContext
    key_file: Path

    def api_entities(self) -> EntityClient:
        """The Entity Store as the API process, for the submitter."""
        return EntityClient(AsyncEntitiesClient.from_client(self.ctx.async_client.with_headers(API_HEADERS)))


@pytest.fixture(scope="module")
def platform(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Platform]:
    tmp = tmp_path_factory.mktemp("hardener-job-entities")
    key_file = tmp / "workload-key.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    with create_test_client(
        _HardenerService,
        EntitiesService,
        client_type=ClientContext,
        auth_enabled=True,
        tmp_dir=tmp,
        workspaces=["default", "other"],
        projects=[],
        auth_bundle_cache_seconds=3600,
        auth_policy_data_refresh_interval=3600,
    ) as ctx:
        platform = Platform(ctx, key_file)
        asyncio.run(
            platform.api_entities().create(
                AgentHardenerManifest(name=MANIFEST, workspace="default", project_fileset=PROJECT_FILESET)
            )
        )
        asyncio.run(
            platform.api_entities().create(
                AgentHardenerRun(
                    name=RUN,
                    workspace="default",
                    agent="default/finance",
                    port=8080,
                    manifest_id=MANIFEST,
                    status="running",
                )
            )
        )
        asyncio.run(
            platform.api_entities().create(
                AgentHardenerManifest(name=CONTROL_MANIFEST, workspace="default", project_fileset=PROJECT_FILESET)
            )
        )
        asyncio.run(
            platform.api_entities().create(
                AgentHardenerRun(
                    name=CONTROL_RUN,
                    workspace="default",
                    agent="default/finance",
                    port=8080,
                    manifest_id=CONTROL_MANIFEST,
                    status="running",
                )
            )
        )
        yield platform


@contextmanager
def _workload_exchange(platform: Platform) -> Generator[AuthConfig]:
    """Run the platform in workload token-exchange mode, where trusted identity headers are refused."""
    auth = get_auth_config()
    with (
        patch.object(auth, "token_signing", TokenSigningConfig(key_id="test", private_key_file=str(platform.key_file))),
        patch.object(
            auth,
            "oidc",
            OIDCConfig(
                enabled=True,
                issuer="https://idp.example.test",
                audience="test-audience",
                workload=OIDCWorkloadConfig(client_id="jobs-test"),
            ),
        ),
    ):
        yield auth


def _job_token(auth: AuthConfig) -> str:
    """The token exchanged for a Kubernetes Job: the Jobs ServiceAccount acting for the submitter."""
    claims = {
        "sub": SUBMITTER.id,
        "email": SUBMITTER.email,
        "act": {"sub": "system:serviceaccount:jobs:runner"},
    }
    return _encode_access_token(
        auth, workload_signing_key(auth), subject_claims=claims, scope=granted_workload_scope(auth, None)
    )


def _job_sdk(platform: Platform, auth: AuthConfig) -> NemoClient:
    """The synchronous task client an in-job helper receives as ``sdk``, carrying the Job's exchanged token."""
    return platform.ctx.client.with_headers({"Authorization": f"Bearer {_job_token(auth)}"})


def _api_sdk(platform: Platform) -> NemoClient:
    """The submitter calling the Hardener routes directly, outside exchange mode, as the local CLI does."""
    return platform.ctx.client.with_headers({"X-NHX-Principal-Id": SUBMITTER.id, "X-NHX-Internal": "true"})


def _manifest_path(name: str = MANIFEST) -> str:
    return f"/apis/entities/v2/workspaces/default/entities/agent_hardener_manifest/{name}"


def test_control_the_api_process_reads_and_updates_the_manifest(platform: Platform) -> None:
    """Auth is on and the caller is ``service:agent-hardener`` for the submitter: the Entity Store allows it."""

    async def read_and_update() -> AgentHardenerManifest:
        entities = platform.api_entities()
        manifest = await entities.get(AgentHardenerManifest, name=MANIFEST, workspace="default")
        manifest.victim_image = IMAGE
        return await entities.update(manifest)

    assert asyncio.run(read_and_update()).victim_image == IMAGE


@pytest.mark.xfail(strict=True, reason="a Job's exchanged token is refused by the service-only entities.* role")
def test_a_job_reads_the_manifest_from_the_entity_store(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        headers = {"Authorization": f"Bearer {_job_token(auth)}"}
        assert platform.ctx.test_client.get(_manifest_path(), headers=headers).status_code == 200


def test_a_job_records_the_victim_image_on_the_manifest(platform: Platform) -> None:
    """The in-job call ``nemo agent-hardener stage --build`` makes once the image is built."""

    async def record(token: str) -> None:
        client = platform.ctx.async_client.with_headers({"Authorization": f"Bearer {token}"})
        await victim_build._record_victim_image(
            AsyncAgentHardenerClient.from_client(client),
            workspace="default",
            manifest_id=MANIFEST,
            image_ref=IMAGE,
            project_fileset=PROJECT_FILESET,
        )

    with _workload_exchange(platform) as auth:
        asyncio.run(record(_job_token(auth)))


def test_the_refusal_is_a_403_from_the_entity_store_not_a_missing_record(platform: Platform) -> None:
    """Pins the cause: the same token is refused for a record that does not exist, and for the one that does."""
    with _workload_exchange(platform) as auth:
        headers = {"Authorization": f"Bearer {_job_token(auth)}"}
        statuses = {
            platform.ctx.test_client.get(_manifest_path(name), headers=headers).status_code
            for name in (MANIFEST, "no-such-manifest")
        }

        async def read() -> None:
            client = platform.ctx.async_client.with_headers(headers)
            await EntityClient(AsyncEntitiesClient.from_client(client)).get(
                AgentHardenerManifest, name=MANIFEST, workspace="default"
            )

        with pytest.raises(PermissionDeniedError):
            asyncio.run(read())
    assert statuses == {403}


# --- The remaining in-job calls -------------------------------------------------------------------------------------


def test_a_job_reads_the_manifest_through_the_hardener_service(platform: Platform) -> None:
    """Not affected: ``_read_saved_manifest`` (the war-game's rounds, models, secrets and materialization) calls the
    Hardener service's manifest route, which reads the Entity Store for the Job's submitter."""
    with _workload_exchange(platform) as auth:
        manifest = _read_saved_manifest(_job_sdk(platform, auth), MANIFEST, "default")
    assert manifest.name == MANIFEST


def test_a_job_reads_the_project_fileset_for_a_victim_build(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        sdk = _job_sdk(platform, auth)
        assert victim_context._project_fileset(sdk, MANIFEST, "default") == PROJECT_FILESET


def test_a_job_creates_its_run_record(platform: Platform) -> None:
    data = {"agent": "default/finance", "port": 8080, "status": "running", "manifest_id": MANIFEST}
    with _workload_exchange(platform) as auth:
        assert records._create_run(_job_sdk(platform, auth), workspace="default", data=data) is not None


def test_a_job_reads_back_its_run_record(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        facts = records._run_facts(_job_sdk(platform, auth), workspace="default", name=RUN)
    assert facts == ("default/finance", 8080)


def test_a_job_finalizes_its_run_record(platform: Platform) -> None:
    data = {"agent": "default/finance", "port": 8080, "status": "completed", "returncode": 0, "manifest_id": MANIFEST}
    with _workload_exchange(platform) as auth:
        records._update_run(_job_sdk(platform, auth), workspace="default", name=RUN, data=data)
    run = asyncio.run(platform.api_entities().get(AgentHardenerRun, name=RUN, workspace="default"))
    assert run.status == "completed"


def test_a_job_caches_the_benign_suite_on_the_manifest(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        records._persist_benign_suite(_job_sdk(platform, auth), workspace="default", manifest_id=MANIFEST, suite=SUITE)
    manifest = asyncio.run(platform.api_entities().get(AgentHardenerManifest, name=MANIFEST, workspace="default"))
    assert manifest.benign_suite == SUITE


def test_control_the_same_helpers_succeed_for_the_submitter_directly(platform: Platform) -> None:
    """The xfails above fail because of the caller, not the calls: for the submitter directly each one does its work."""
    sdk = _api_sdk(platform)
    assert victim_context._project_fileset(sdk, CONTROL_MANIFEST, "default") == PROJECT_FILESET
    data = {"agent": "default/finance", "port": 8080, "status": "running", "manifest_id": CONTROL_MANIFEST}
    assert records._create_run(sdk, workspace="default", data=data) is not None
    assert records._run_facts(sdk, workspace="default", name=CONTROL_RUN) == ("default/finance", 8080)
    records._update_run(sdk, workspace="default", name=CONTROL_RUN, data={**data, "status": "completed"})
    records._persist_benign_suite(sdk, workspace="default", manifest_id=CONTROL_MANIFEST, suite=SUITE)
    entities = platform.api_entities()
    run = asyncio.run(entities.get(AgentHardenerRun, name=CONTROL_RUN, workspace="default"))
    manifest = asyncio.run(entities.get(AgentHardenerManifest, name=CONTROL_MANIFEST, workspace="default"))
    assert run.status == "completed"
    assert manifest.benign_suite == SUITE


def test_a_job_records_the_run_through_the_service_and_the_submitter_sees_it(platform: Platform) -> None:
    """The run record is written by the service for the submitter: the submitter is the one recorded as its writer."""
    data = {"agent": "default/finance", "port": 8080, "status": "running", "manifest_id": MANIFEST}
    with _workload_exchange(platform) as auth:
        sdk = _job_sdk(platform, auth)
        name = records._create_run(sdk, workspace="default", data=data)
        assert name
        records._update_run(sdk, workspace="default", name=name, data={**data, "status": "failed"})
    run = asyncio.run(platform.api_entities().get(AgentHardenerRun, name=name, workspace="default"))
    assert run.status == "failed"
    assert run.created_by is not None and SUBMITTER.id in run.created_by


def test_a_job_still_posts_run_events_through_the_service(platform: Platform) -> None:
    """Control for the pattern: the existing events ingest route is already a Job-to-service route."""
    with _workload_exchange(platform) as auth:
        sdk = _job_sdk(platform, auth)
        AgentHardenerClient.from_client(sdk).ingest_event(
            workspace="default", name=RUN, body=EventIn(event="round_started", payload={}, seq=1, sink_id="job")
        )


def _subprocess_token(auth: AuthConfig) -> str:
    """The token the subprocess backend mints for a task: ``nhx:jobs:runtime`` acting for the submitter."""
    return issue_subprocess_job_access_token(auth, task_id="task-1", submitter=SUBMITTER, service_attributes=None)


@pytest.mark.parametrize("mint", [_job_token, _subprocess_token], ids=["pod", "subprocess"])
def test_every_job_token_shape_records_through_the_service(platform: Platform, mint) -> None:
    """Pod (Kubernetes/Docker exchange) and subprocess Jobs both write their records through the Hardener routes."""
    data = {"agent": "default/finance", "port": 8080, "status": "running", "manifest_id": MANIFEST}
    with _workload_exchange(platform) as auth:
        sdk = platform.ctx.client.with_headers({"Authorization": f"Bearer {mint(auth)}"})
        name = records._create_run(sdk, workspace="default", data=data)
        assert name
        records._update_run(sdk, workspace="default", name=name, data={**data, "status": "completed"})
        assert records._run_facts(sdk, workspace="default", name=name) == ("default/finance", 8080)
        records._persist_benign_suite(sdk, workspace="default", manifest_id=MANIFEST, suite=SUITE)
        assert victim_context._project_fileset(sdk, MANIFEST, "default") == PROJECT_FILESET
    run = asyncio.run(platform.api_entities().get(AgentHardenerRun, name=name, workspace="default"))
    assert run.status == "completed"


def test_a_job_cannot_write_in_a_workspace_its_submitter_cannot(platform: Platform) -> None:
    """The service writes for the submitter, so the Entity Store still checks the submitter's workspace access.

    ``other`` exists but no role binding opens it to the submitter; ``default`` does.
    """
    data = {"agent": "default/finance", "status": "running"}
    with _workload_exchange(platform) as auth:
        sdk = platform.ctx.client.with_headers({"Authorization": f"Bearer {_job_token(auth)}"})
        hardener = AgentHardenerClient.from_client(sdk)
        assert hardener.create_run(workspace="default", body=RunRecord(**data)).data().name
        with pytest.raises(PermissionDeniedError):
            hardener.create_run(workspace="other", body=RunRecord(**data))


def test_a_service_principal_cannot_write_run_records(platform: Platform) -> None:
    """The run routes take principals only: a ``service:*`` caller would skip the submitter's workspace check."""
    service = {"X-NHX-Principal-Id": "service:agent-hardener", "X-NHX-Internal": "true"}
    base = "/apis/agent-hardener/v2/workspaces/default/runs"
    created = platform.ctx.test_client.post(base, headers=service, json={"status": "running"})
    replaced = platform.ctx.test_client.put(f"{base}/{RUN}", headers=service, json={"status": "failed"})
    assert (created.status_code, replaced.status_code) == (403, 403)
