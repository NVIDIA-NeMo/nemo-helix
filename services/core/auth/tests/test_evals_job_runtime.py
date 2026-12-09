# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evals job-runtime routes under the real platform authentication, policy and Entity Store.

A build Job's token carries the grant Evals set on the Job, as the workload token exchange (Kubernetes, Docker) or the
subprocess backend signs it. Only that grant admits the Job, and only to the record it names.
"""

import asyncio
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_evals.agent_layers.models import AgentLayerEntity, AgentLayerRequest, layer_entity_name
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.agent_layers.runtime import RuntimeLayerRecords
from nemo_evals.api.schemas import TaskInput
from nemo_evals.api.service.task_service import TaskService
from nemo_evals.api.task_definitions.harbor import HarborArchiveSource, HarborTaskDefinition, HarborTaskHash
from nemo_evals.entities import TaskEntity, TaskRevisionEntity
from nemo_evals.image_builds.models import ImageBuildRequest, TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.image_builds.runtime import RuntimeBuildRecords
from nemo_evals.image_builds.service import BuildJob, ImageBuildService
from nemo_evals.job_grants import AgentLayerBuildGrant, TaskImageBuildGrant, encode
from nemo_evals.job_records import RecordConflictError
from nemo_evals.revisions import get_revision
from nemo_evals.service import EvaluatorPluginService
from nemo_helix_plugin.auth import SERVICE_ATTRIBUTES_CLAIM
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nhx.common.auth import Principal
from nhx.common.auth.workload_tokens import (
    _encode_access_token,
    granted_workload_scope,
    issue_service_workload_access_token,
    issue_subprocess_job_access_token,
    workload_signing_key,
)
from nhx.common.config import AuthConfig, get_auth_config
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.core.entities.service import EntitiesService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

CREATOR = Principal(id="creator@example.com", email="creator@example.com")
EVALS_HEADERS = {"X-NHX-Principal-Id": "service:evals", "X-NHX-Internal": "true"}
AGENT_KEY = "b" * 24
Attributes = dict[str, dict]


class TestEvalsService(NemoServiceAdapter):
    __test__ = False

    def __init__(self):
        super().__init__(EvaluatorPluginService())


class _Jobs:
    async def create(self, request: CreateHelixJobRequest) -> str:
        return f"id-{request.name}"

    async def get(self, name: str) -> BuildJob | None:
        return None


async def _allow(workspace: str) -> None:
    pass


@dataclass
class Platform:
    ctx: ClientContext
    build: TaskImageBuildEntity
    layer: AgentLayerEntity
    #: The same build in ``other``, a workspace no wildcard role binding opens to everyone.
    other_build: TaskImageBuildEntity
    key_file: Path

    @property
    def build_spec(self) -> TaskImageBuildSpec:
        return TaskImageBuildSpec(
            workspace="default", task="sort-task", revision_digest=self.build.revision_digest, attempt=1
        )

    @property
    def layer_spec(self) -> AgentLayerBuildSpec:
        return AgentLayerBuildSpec(
            workspace="default",
            task="sort-task",
            revision_digest=self.build.revision_digest,
            agent_key=AGENT_KEY,
            attempt=1,
        )

    @property
    def build_path(self) -> str:
        return _runtime(self.build.revision_digest, "image-builds/1")

    @property
    def layer_path(self) -> str:
        return _runtime(self.build.revision_digest, f"agent-layers/{AGENT_KEY}/1")

    def entities(self) -> EntityClient:
        """The Entity Store as Evals, for the creator: what the routes use."""
        headers = EVALS_HEADERS | {"X-NHX-Principal-On-Behalf-Of": CREATOR.id}
        return EntityClient(AsyncEntitiesClient.from_client(self.ctx.async_client.with_headers(headers)))


def _runtime(digest: str, record: str, *, workspace: str = "default") -> str:
    """A job-runtime route of ``sort-task``'s revision ``digest``."""
    return f"/apis/evals/v2/workspaces/{workspace}/job-runtime/tasks/sort-task/revisions/{digest}/{record}"


def _bind(platform: Platform, principal_id: str, workspace: str, role: str) -> None:
    bound = platform.ctx.test_client.post(
        "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
        headers=EVALS_HEADERS | {"X-NHX-Principal-Id": "service:integration-test"},
        json={"principal": principal_id, "workspace": workspace, "role": role},
    )
    assert bound.status_code == 200, bound.text


async def _store_records(
    ctx: ClientContext, monkeypatch: pytest.MonkeyPatch, workspace: str = "default"
) -> tuple[TaskImageBuildEntity, AgentLayerEntity]:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.archive import NativeTask

    async def verify(spec, files_client):
        return NativeTask("sort-task", spec.instruction, spec.config)

    monkeypatch.setattr("nemo_evals.api.service.task_service.verify_definition", verify)
    entities = EntityClient(AsyncEntitiesClient.from_client(ctx.async_client.with_headers(EVALS_HEADERS)))
    tasks = TaskService(entities, Mock(), files_client=Mock(), authorize_metric_read=AsyncMock())
    spec = HarborTaskDefinition(
        kind="harbor",
        native_task_id="sort-task",
        harbor_hash=HarborTaskHash(digest="b" * 64, harbor_version="0.20.0"),
        source=HarborArchiveSource(fileset_ref="default/archives#sort-task/task_archive", files_hash="a" * 64),
        config={},
    )
    await tasks.create_task("sort-task", TaskInput(spec=spec), workspace=workspace)
    head = await entities.get(TaskEntity, name="sort-task", workspace=workspace)
    digest = (await get_revision(entities, TaskRevisionEntity, head)).content_hash
    await ImageBuildService(entities, _Jobs(), _allow).request_build(
        workspace, "sort-task", digest, ImageBuildRequest()
    )
    build = await entities.get(
        TaskImageBuildEntity, name=build_entity_name(digest, 1), workspace=workspace, parent=head.id
    )
    layer = AgentLayerEntity(
        name=layer_entity_name(digest, AGENT_KEY, 1),
        workspace=workspace,
        task=f"{workspace}/sort-task",
        revision_digest=digest,
        agent_key=AGENT_KEY,
        agent=AgentLayerRequest(name="claude-code"),
        attempt=1,
        job="agent-layer-build-x-1",
    )
    layer._parent = head.id
    return build, await entities.create(layer)


@pytest.fixture(scope="module")
def platform(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Platform]:
    tmp = tmp_path_factory.mktemp("job-runtime")
    key_file = tmp / "workload-key.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        create_test_client(
            TestEvalsService,
            EntitiesService,
            client_type=ClientContext,
            auth_enabled=True,
            tmp_dir=tmp,
            workspaces=["default", "other"],
            projects=[],
            auth_bundle_cache_seconds=3600,
            auth_policy_data_refresh_interval=3600,
        ) as ctx,
    ):
        build, layer = asyncio.run(_store_records(ctx, monkeypatch))
        other_build, _ = asyncio.run(_store_records(ctx, monkeypatch, "other"))
        yield Platform(ctx, build, layer, other_build, key_file)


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


def _pod_token(
    auth: AuthConfig, attributes: Attributes | None, subject: Principal = CREATOR, *, job_uid: str | None = None
) -> str:
    """The shape of a token exchanged for a Kubernetes or Docker Job's delegation, naming its Job when ``job_uid``."""
    claims: dict = {"sub": subject.id, "email": subject.email, "act": {"sub": "system:serviceaccount:jobs:runner"}}
    if attributes is not None:
        claims[SERVICE_ATTRIBUTES_CLAIM] = attributes
    if job_uid is not None:
        claims["nhx_workload_job_uid"] = job_uid
    return _encode_access_token(
        auth, workload_signing_key(auth), subject_claims=claims, scope=granted_workload_scope(auth, None)
    )


def _subprocess_token(auth: AuthConfig, attributes: Attributes | None, subject: Principal = CREATOR) -> str:
    """The token the subprocess backend mints for a task: ``nhx:jobs:runtime`` acting for the submitter."""
    return issue_subprocess_job_access_token(auth, task_id="task-1", submitter=subject, service_attributes=attributes)


_MINTS = pytest.mark.parametrize("mint", [_pod_token, _subprocess_token], ids=["pod", "subprocess"])


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_grant(platform: Platform, *, service: str = "evals", record_id: str | None = None, **spec) -> Attributes:
    """What Evals sets on the build's Job, as Auth signs it into the Job's tokens."""
    grant = TaskImageBuildGrant.for_spec(platform.build_spec.model_copy(update=spec), record_id or platform.build.id)
    return {service: encode(grant)}


def _layer_grant(platform: Platform) -> Attributes:
    return {"evals": encode(AgentLayerBuildGrant.for_spec(platform.layer_spec, platform.layer.id))}


def _progress(record, **changes) -> dict:
    return {
        "id": record.id,
        "db_version": record.db_version,
        "status": "running",
        "images": [],
        "error": None,
        **changes,
    }


@_MINTS
def test_the_build_job_reads_and_records_its_build(platform: Platform, mint) -> None:
    async def load_and_save() -> tuple[TaskImageBuildEntity, TaskRevisionEntity, TaskImageBuildEntity]:
        records = RuntimeBuildRecords(platform.ctx.async_client.with_headers(headers), platform.build_spec)
        loaded, revision = await records.load()
        loaded.error = f"noted by {mint.__name__}"
        return loaded, revision, await records.save(loaded)

    with _workload_exchange(platform) as auth:
        headers = _bearer(mint(auth, _build_grant(platform)))
        loaded, revision, saved = asyncio.run(load_and_save())

    assert loaded.id == platform.build.id
    assert revision.content_hash == platform.build.revision_digest
    assert saved.error == f"noted by {mint.__name__}"
    assert saved.db_version == loaded.db_version + 1
    assert saved.updated_by is not None and CREATOR.id in saved.updated_by


@_MINTS
def test_the_layer_job_reads_and_records_its_layer(platform: Platform, mint) -> None:
    async def load_and_save() -> tuple[AgentLayerEntity, AgentLayerEntity]:
        records = RuntimeLayerRecords(platform.ctx.async_client.with_headers(headers), platform.layer_spec)
        loaded, _ = await records.load()
        loaded.error = f"noted by {mint.__name__}"
        return loaded, await records.save(loaded)

    with _workload_exchange(platform) as auth:
        headers = _bearer(mint(auth, _layer_grant(platform)))
        loaded, saved = asyncio.run(load_and_save())

    assert loaded.id == platform.layer.id
    assert saved.error == f"noted by {mint.__name__}"


@pytest.mark.parametrize(
    "granted",
    ["another-attempt", "another-workspace", "another-record", "by-another-service", "a-layer", "nothing"],
)
@_MINTS
def test_any_other_workload_is_refused_on_the_build_route(platform: Platform, mint, granted: str) -> None:
    """A Job a user created, even one Evals adopts as the build's Job, is granted nothing: only services set
    attributes on the Jobs they create."""
    attributes = {
        "another-attempt": _build_grant(platform, attempt=2),
        "another-workspace": _build_grant(platform, workspace="other"),
        "another-record": _build_grant(platform, record_id="task_image_build-recreated"),
        "by-another-service": _build_grant(platform, service="agents"),
        "a-layer": _layer_grant(platform),
        "nothing": None,
    }[granted]
    with _workload_exchange(platform) as auth:
        headers = _bearer(mint(auth, attributes))
        assert platform.ctx.test_client.get(platform.build_path, headers=headers).status_code == 403
        refused = platform.ctx.test_client.put(platform.build_path, headers=headers, json=_progress(platform.build))
        assert refused.status_code == 403


def test_a_token_naming_another_job_is_refused_on_the_build_route(platform: Platform) -> None:
    """With the build's grant, a token exchanged for another Job is refused: the build is bound to its own Job."""
    with _workload_exchange(platform) as auth:
        grant = _build_grant(platform)
        loaded = platform.ctx.test_client.get(platform.build_path, headers=_bearer(_pod_token(auth, grant)))
        job_uid = loaded.json()["build"]["job_id"]
        assert job_uid

        own = _bearer(_pod_token(auth, grant, job_uid=job_uid))
        assert platform.ctx.test_client.get(platform.build_path, headers=own).status_code == 200
        other = _bearer(_pod_token(auth, grant, job_uid="another-job"))
        assert platform.ctx.test_client.get(platform.build_path, headers=other).status_code == 403
        refused = platform.ctx.test_client.put(platform.build_path, headers=other, json=_progress(platform.build))
        assert refused.status_code == 403


def test_a_build_grant_is_refused_on_the_layer_route(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        headers = _bearer(_pod_token(auth, _build_grant(platform)))
        assert platform.ctx.test_client.get(platform.layer_path, headers=headers).status_code == 403


def test_the_evals_service_token_without_a_grant_is_refused(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        token = issue_service_workload_access_token(auth, service_name="evals", on_behalf_of=CREATOR)
        assert platform.ctx.test_client.get(platform.build_path, headers=_bearer(token)).status_code == 403


def test_the_build_job_still_cannot_read_entities_directly(platform: Platform) -> None:
    """The Job reaches its record only through these routes; its credential gains no Entity Store access."""
    with _workload_exchange(platform) as auth:
        headers = _bearer(_pod_token(auth, _build_grant(platform)))
        raw = platform.ctx.test_client.get(
            "/apis/entities/v2/workspaces/default/entities/task/sort-task", headers=headers
        )
    assert raw.status_code == 403, raw.text


def test_the_entity_store_checks_the_submitters_workspace_access(platform: Platform) -> None:
    """Evals reads as the submitter, so the Entity Store's workspace check still applies to the Job."""
    member = Principal(id="member@example.com", email="member@example.com")
    outsider = Principal(id="outsider@example.com", email="outsider@example.com")
    _bind(platform, member.id, "other", "Viewer")
    build = platform.other_build
    path = _runtime(build.revision_digest, "image-builds/1", workspace="other")
    spec = {"workspace": "other", "revision_digest": build.revision_digest}

    with _workload_exchange(platform) as auth:
        grant = _build_grant(platform, record_id=build.id, **spec)
        for submitter, expected in ((member, 200), (outsider, 403)):
            headers = _bearer(_pod_token(auth, grant, subject=submitter))
            assert platform.ctx.test_client.get(path, headers=headers).status_code == expected, submitter.id


def test_a_user_cannot_use_the_routes(platform: Platform) -> None:
    owner = {"X-NHX-Principal-Id": "owner@example.com"}
    _bind(platform, owner["X-NHX-Principal-Id"], "default", "Owner")
    assert platform.ctx.test_client.get(platform.build_path, headers=owner).status_code == 403
    refused = platform.ctx.test_client.put(platform.build_path, headers=owner, json=_progress(platform.build))
    assert refused.status_code == 403


def test_the_evals_service_identity_is_admitted_without_token_exchange(platform: Platform) -> None:
    """Without token exchange a Job authenticates as the Evals service acting for its creator."""
    headers = EVALS_HEADERS | {"X-NHX-Principal-On-Behalf-Of": CREATOR.id}
    assert platform.ctx.test_client.get(platform.build_path, headers=headers).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [EVALS_HEADERS, EVALS_HEADERS | {"X-NHX-Principal-On-Behalf-Of": "service:jobs"}],
    ids=["undelegated", "acting-for-a-service"],
)
def test_other_evals_service_headers_are_refused_without_token_exchange(platform: Platform, headers: dict) -> None:
    assert platform.ctx.test_client.get(platform.build_path, headers=headers).status_code == 403


def test_a_stale_write_is_refused_and_a_replayed_one_returns_the_record(platform: Platform) -> None:
    async def current() -> TaskImageBuildEntity:
        head = await platform.entities().get(TaskEntity, name="sort-task", workspace="default")
        name = build_entity_name(platform.build.revision_digest, 1)
        return await platform.entities().get(TaskImageBuildEntity, name=name, workspace="default", parent=head.id)

    record = asyncio.run(current())
    with _workload_exchange(platform) as auth:
        headers = _bearer(_pod_token(auth, _build_grant(platform)))
        body = _progress(record, error="replayed")
        first = platform.ctx.test_client.put(platform.build_path, headers=headers, json=body)
        again = platform.ctx.test_client.put(platform.build_path, headers=headers, json=body)
        stale = platform.ctx.test_client.put(platform.build_path, headers=headers, json=_progress(record, error="late"))

    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json()["db_version"] == first.json()["db_version"] == record.db_version + 1
    assert stale.status_code == 409
    assert asyncio.run(current()).error == "replayed"


def test_a_runner_whose_write_is_refused_raises_a_conflict(platform: Platform) -> None:
    async def save_twice() -> None:
        records = RuntimeBuildRecords(platform.ctx.async_client.with_headers(headers), platform.build_spec)
        loaded, _ = await records.load()
        other = RuntimeBuildRecords(platform.ctx.async_client.with_headers(headers), platform.build_spec)
        newer, _ = await other.load()
        newer.error = "newer"
        await other.save(newer)
        loaded.error = "late"
        await records.save(loaded)

    with _workload_exchange(platform) as auth:
        headers = _bearer(_pod_token(auth, _build_grant(platform)))
        with pytest.raises(RecordConflictError):
            asyncio.run(save_twice())


def test_a_job_cannot_rewrite_what_its_build_is(platform: Platform) -> None:
    with _workload_exchange(platform) as auth:
        headers = _bearer(_pod_token(auth, _build_grant(platform)))
        rewritten = platform.ctx.test_client.put(
            platform.build_path,
            headers=headers,
            json=_progress(platform.build, job="another-job", allowed_registries=["evil.example"]),
        )
        assert rewritten.status_code == 422
