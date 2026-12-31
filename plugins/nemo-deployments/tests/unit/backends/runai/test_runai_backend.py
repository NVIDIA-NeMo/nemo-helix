# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from collections.abc import Iterator
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import nemo_deployments_plugin.entities as ent
import pytest
from backends.runai.runai_helpers import EXECUTOR, NS, make_config
from kubernetes.client import V1Container, V1ObjectMeta, V1Pod, V1PodSpec
from nemo_deployments_plugin import deployment_auth
from nemo_deployments_plugin.backends import labels as lb
from nemo_deployments_plugin.backends.base import BackendStatusUpdate
from nemo_deployments_plugin.backends.k8s import backend as k8s_backend
from nemo_deployments_plugin.backends.k8s.backend import K8sDeploymentBackend
from nemo_deployments_plugin.backends.runai import backend as be
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.client import RunaiApiError
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from nemo_helix_plugin.client.errors import NemoClientError

WORKLOAD = be.runai_workload_name("default", "dep1")
LOCAL = f"http://{WORKLOAD}.{NS}.svc.cluster.local"
OWNER = {lb.DEPLOYMENT_WORKSPACE_LABEL: "default", lb.DEPLOYMENT_NAME_LABEL: "dep1"}


def _workload(phase: str = "Running", **fields: Any) -> m.Workload:
    base = {"id": "wl", "name": WORKLOAD, "type": "Inference", "projectId": "4500001", "phase": phase}
    return m.Workload.model_validate(base | fields)


@pytest.fixture
def runai() -> AsyncMock:
    return AsyncMock(**{"find_inference.return_value": None, "get_inference_labels.return_value": OWNER})


@pytest.fixture
def caller() -> AsyncMock:
    return AsyncMock()


class Secrets(NamedTuple):
    write: AsyncMock
    delete: AsyncMock


@pytest.fixture
def secrets() -> Secrets:
    return Secrets(AsyncMock(), AsyncMock())


@pytest.fixture
def stored_config() -> ent.DeploymentConfig:
    return make_config()


@pytest.fixture
def backend(
    runai: AsyncMock, caller: AsyncMock, secrets: Secrets, stored_config: ent.DeploymentConfig
) -> Iterator[be.RunaiDeploymentBackend]:
    deployment = ent.Deployment(name="dep1", workspace="default", deployment_config="cfg")

    def get_entity(
        entity_type: type[ent.Deployment] | type[ent.DeploymentConfig], name: str, *, workspace: str
    ) -> ent.Deployment | ent.DeploymentConfig:
        entity = deployment if entity_type is ent.Deployment else stored_config
        assert (entity.name, entity.workspace) == (name, workspace)
        return entity

    with (
        patch("nemo_deployments_plugin.backends.k8s.backend.KubernetesClients", return_value=MagicMock()),
        patch("nemo_deployments_plugin.backends.k8s.backend.AsyncEntitiesClient"),
        patch(
            "nemo_deployments_plugin.backends.k8s.backend.NemoEntitiesClient",
            return_value=MagicMock(get=AsyncMock(side_effect=get_entity)),
        ),
        patch.object(be, "write_secret", secrets.write),
        patch.object(be, "delete_secret", secrets.delete),
    ):
        backend = be.RunaiDeploymentBackend(MagicMock(), EXECUTOR)
        backend._runai_client = runai
        backend._caller_client = caller
        backend._project = m.Project.model_validate(
            {"id": 4500001, "name": "helix", "clusterId": "c1", "status": {"namespace": NS}}
        )
        backend._knative = AsyncMock(return_value={"status": {"address": {"url": LOCAL}}})  # type: ignore[method-assign]
        yield backend


def _create(backend: be.RunaiDeploymentBackend) -> Any:
    return backend.create_deployment(workspace="default", name="dep1", config_name="cfg", labels={}, backend_config={})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "owner", "error", "created", "status"),
    [
        (None, OWNER, None, 1, "STARTING"),
        (_workload(), OWNER, None, 0, "STARTING"),
        (_workload(), {}, None, 0, "FAILED"),  # a foreign workload is never adopted
        ([None, _workload()], OWNER, RunaiApiError(409, "exists"), 1, "STARTING"),  # lost a race to ourselves
        (None, OWNER, RunaiApiError(409, "exists"), 1, "FAILED"),  # the conflict is not our workload
        (None, OWNER, RunaiApiError(403, "denied"), 1, "FAILED"),
    ],
)
async def test_create(
    backend: be.RunaiDeploymentBackend,
    runai: AsyncMock,
    existing: Any,
    owner: Any,
    error: Any,
    created: int,
    status: str,
) -> None:
    if isinstance(existing, list):
        runai.find_inference.side_effect = existing
    else:
        runai.find_inference.return_value = existing
    runai.get_inference_labels.return_value = owner
    runai.create_inference.side_effect = error
    assert (await _create(backend)).status == status
    assert runai.create_inference.await_count == created


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["allowed", "denied", "no-reference"])
async def test_inference_secret_reads_use_the_deployment_creator(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, stored_config: ent.DeploymentConfig, outcome: str
) -> None:
    creator = AuthContext(principal_id="alice@example.com")
    if outcome != "no-reference":
        stored_config.containers[0].env = [
            ent.EnvVar(name="API_TOKEN", secretRef=ent.SecretRef(workspace="default", name="token"))
        ]
    access = AsyncMock(return_value=MagicMock())
    access.return_value.data.return_value.value = "synthetic-token"
    if outcome == "denied":
        access.side_effect = NemoClientError("denied")
    with (
        patch("nemo_deployments_plugin.secrets.platform_auth_enabled", return_value=True),
        patch("nemo_deployments_plugin.secrets.get_async_nemo_client") as delegated,
        patch("nemo_deployments_plugin.secrets.AsyncSecretsClient.from_client") as client,
        patch.object(be.k8s_compiler, "create_secret") as create_secret,
    ):
        client.return_value.access_secret = access
        result = await backend.create_deployment(
            workspace="default", name="dep1", config_name="cfg", labels={}, backend_config={}, auth_context=creator
        )

    if outcome == "no-reference":
        delegated.assert_not_called()
        access.assert_not_awaited()
    else:
        delegated.assert_called_once_with(as_service="deployments", internal=True, on_behalf_of=creator.to_principal())
        client.assert_called_once_with(delegated.return_value.__aenter__.return_value)
        access.assert_awaited_once_with(workspace="default", name="token")
    if outcome == "denied":
        assert result.status == "FAILED"
        runai.create_inference.assert_not_awaited()
    else:
        assert result.status == "STARTING"
        runai.create_inference.assert_awaited_once()
    if outcome == "allowed":
        create_secret.assert_called_once()
        assert create_secret.call_args.kwargs["body"].string_data == {"API_TOKEN": "synthetic-token"}
    else:
        create_secret.assert_not_called()


@pytest.mark.asyncio
async def test_namespace_override_is_rejected(backend: be.RunaiDeploymentBackend, runai: AsyncMock) -> None:
    update = await backend.create_deployment(
        workspace="default", name="dep1", config_name="cfg", labels={}, backend_config={"k8s": {"namespace": "other"}}
    )
    assert (update.status, NS in update.status_message) == ("FAILED", True)
    runai.create_inference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_auth", [False, True])
async def test_runai_inference_creates_without_resolving_kubernetes_auth(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, stored_auth: bool
) -> None:
    backend._runai_config = backend._runai_config.model_copy(update={"authorization_type": "authenticatedUsers"})
    with (
        patch.object(deployment_auth, "platform_auth_enabled", return_value=True),
        patch.object(deployment_auth, "is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        config = make_config()
        if stored_auth:
            config = deployment_auth.resolve_deployment_auth_config(config)
            assert config.auth_proxy_sidecar and config.workload_identity
        with (
            patch.object(backend._entities, "get", return_value=config),
            patch.object(
                k8s_backend, "resolve_deployment_auth_config", wraps=deployment_auth.resolve_deployment_auth_config
            ) as resolve_auth,
        ):
            assert (await _create(backend)).status == "STARTING"
        resolve_auth.assert_not_called()

    runai.create_inference.assert_awaited_once()
    (request,) = runai.create_inference.call_args.args
    assert request.spec.serving_port.authorization_type == "authenticatedUsers"


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_enabled", [False, True])
async def test_runai_inference_lifecycle_uses_the_same_config_with_platform_auth_on_or_off(
    backend: be.RunaiDeploymentBackend,
    runai: AsyncMock,
    stored_config: ent.DeploymentConfig,
    auth_enabled: bool,
) -> None:
    stored_config.containers[0].env.append(ent.EnvVar(name=WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR, value="/app/token"))
    pod = V1Pod(metadata=V1ObjectMeta(name="runai-pod"), spec=V1PodSpec(containers=[V1Container(name=WORKLOAD)]))
    core_v1 = MagicMock(
        list_namespaced_pod=MagicMock(return_value=MagicMock(items=[pod])),
        read_namespaced_pod_log=MagicMock(return_value=MagicMock(data=b"inference started\n")),
    )
    backend._clients = MagicMock(core_v1=core_v1)
    cleanup_result = BackendStatusUpdate(status="SUCCEEDED", status_message="Kubernetes resources removed")

    with (
        patch.object(deployment_auth, "platform_auth_enabled", return_value=auth_enabled),
        patch.object(deployment_auth, "is_workload_identity_token_exchange_enabled", return_value=True),
        patch.object(backend._deployment_ops, "delete_deployment", return_value=cleanup_result) as k8s_delete,
    ):
        created = await _create(backend)
        assert created.status == "STARTING"
        runai.create_inference.assert_awaited_once()

        runai.find_inference.return_value = _workload()
        status = await backend.read_status(workspace="default", name="dep1")
        logs = await backend.get_logs(workspace="default", name="dep1")
        deleted = await backend.delete_deployment("default", "dep1")

    assert status.status == "READY", status.status_message
    assert logs.lines == ["inference started"]
    assert deleted.status == "SUCCEEDED", deleted.status_message
    runai.delete_inference.assert_awaited_once_with("wl")
    k8s_delete.assert_awaited_once()
    assert k8s_delete.call_args.kwargs["config"] is stored_config
    assert k8s_delete.call_args.kwargs["expected_labels"] == lb.deployment_identity_labels(
        "default",
        "dep1",
        stored_config.restart_policy,
        config_name=stored_config.name,
        backoff_limit=stored_config.backoff_limit,
    )


@pytest.mark.asyncio
async def test_an_explicit_workload_identity_is_rejected_not_dropped(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock
) -> None:
    # Even the bare spec the platform would have added anyway: the caller asked for it.
    config = make_config().model_copy(
        update={"workload_identity": ent.WorkloadIdentitySpec(enabled=True), "explicit_workload_identity": True}
    )
    with patch.object(backend._entities, "get", return_value=config):
        update = await _create(backend)
    assert (update.status, "workload identity" in update.status_message) == ("FAILED", True)
    runai.create_inference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_policy", ["Never", "OnFailure"])
async def test_jobs_keep_the_kubernetes_backend_and_its_platform_auth(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, restart_policy: ent.RestartPolicy
) -> None:
    result = BackendStatusUpdate(status="STARTING", status_message="job")
    with (
        patch.object(backend._entities, "get", return_value=make_config(restart_policy)),
        patch.object(deployment_auth, "platform_auth_enabled", return_value=True),
        patch.object(deployment_auth, "is_workload_identity_token_exchange_enabled", return_value=True),
        patch.object(k8s_backend, "resolve_deployment_secret_env", return_value={}),
        patch.object(backend._job_ops, "create_job", return_value=result) as create_job,
    ):
        assert await _create(backend) is result

    create_job.assert_awaited_once()
    config = create_job.call_args.kwargs["config"]
    assert config.restart_policy == restart_policy
    assert config.auth_proxy_sidecar
    assert config.workload_identity.enabled
    runai.create_inference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "owner", "expected"), [(None, OWNER, []), (_workload(), {}, "not managed by")])
async def test_logs_are_only_read_for_owned_workloads(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, existing: Any, owner: Any, expected: Any
) -> None:
    runai.find_inference.return_value = existing
    runai.get_inference_labels.return_value = owner
    list_pods = MagicMock()
    backend._clients = MagicMock(core_v1=MagicMock(list_namespaced_pod=list_pods))
    logs = await backend.get_logs(workspace="default", name="dep1")
    assert (logs.lines == expected) if isinstance(expected, list) else expected in logs.lines[0]
    list_pods.assert_not_called()


@pytest.mark.asyncio
async def test_unreadable_or_job_configs_never_reach_runai(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, stored_config: ent.DeploymentConfig
) -> None:
    stored_config.restart_policy = "Never"
    result = BackendStatusUpdate(status="STARTING", status_message="job")
    k8s = {name: AsyncMock(return_value=result) for name in ("create_deployment", "read_status", "delete_deployment")}
    with patch.multiple(K8sDeploymentBackend, **k8s):
        with patch.object(backend._entities, "get", side_effect=RuntimeError("store down")):
            assert (await _create(backend)).status == "FAILED"
        k8s["create_deployment"].assert_not_awaited()
        assert await _create(backend) is result
        assert await backend.read_status(workspace="default", name="dep1") is result
        assert await backend.delete_deployment("default", "dep1") is result
    runai.create_inference.assert_not_awaited()
    runai.find_inference.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_status(backend: be.RunaiDeploymentBackend, runai: AsyncMock) -> None:
    async def read() -> BackendStatusUpdate:
        return await backend.read_status(workspace="default", name="dep1")

    assert (await read()).status == "LOST"
    runai.find_inference.return_value = _workload()
    update = await read()
    assert (update.status, [e.url for e in update.endpoints]) == ("READY", [LOCAL])
    backend._runai_config = backend._runai_config.model_copy(update={"access": "external"})
    backend._knative = AsyncMock(  # type: ignore[method-assign]
        return_value={"status": {"address": {"url": LOCAL}, "url": "https://wl.sslip.io"}}
    )
    assert [e.name for e in (await read()).endpoints] == ["http", "external"]
    runai.find_inference.return_value = _workload("Pending", conditions=[{"status": "False", "message": "no GPU"}])
    update = await read()
    assert (update.status, "no GPU" in update.status_message) == ("STARTING", True)
    runai.find_inference.return_value = _workload()
    backend._knative = AsyncMock(side_effect=RuntimeError("forbidden"))  # type: ignore[method-assign]
    update = await read()
    assert (update.status, update.endpoints) == ("STARTING", [])  # Running, but Knative reports no endpoint yet
    runai.get_inference_labels.return_value = {}
    update = await read()
    assert (update.status, "not managed" in update.status_message) == ("FAILED", True)
    runai.get_inference_labels.return_value = OWNER
    for error in (httpx.ConnectError("refused"), RuntimeError("boom")):
        runai.find_inference.side_effect = error
        assert (await read()).status == "UNKNOWN"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "owner", "status", "deleted"),
    [(None, OWNER, "SUCCEEDED", 1), (RunaiApiError(500, "boom"), OWNER, "FAILED", 1), (None, {}, "FAILED", 0)],
)
async def test_delete(
    backend: be.RunaiDeploymentBackend,
    runai: AsyncMock,
    secrets: Secrets,
    error: Any,
    owner: Any,
    status: str,
    deleted: int,
) -> None:
    runai.find_inference.return_value = _workload()
    runai.get_inference_labels.return_value = owner
    runai.delete_inference.side_effect = error
    ok = AsyncMock(return_value=BackendStatusUpdate(status="SUCCEEDED"))
    with patch.object(K8sDeploymentBackend, "delete_deployment", ok):
        assert (await backend.delete_deployment("default", "dep1")).status == status
    assert runai.delete_inference.await_count == deleted
    assert secrets.delete.await_count == int(status == "SUCCEEDED")


def test_knative_service_treats_null_as_absent() -> None:
    assert m.KnativeService.model_validate({"status": None, "metadata": {}}).local_url is None


@pytest.mark.asyncio
async def test_authenticated_users_deployments_publish_a_refreshed_token_secret(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, caller: AsyncMock, secrets: Secrets
) -> None:
    backend._runai_config = backend._runai_config.model_copy(update={"authorization_type": "authenticatedUsers"})
    runai.find_inference.return_value = _workload()
    expiry = time.monotonic() + 1800
    caller.token.side_effect = [(t, expiry) for t in ("t1", "t1", "t2", "t3", "t3", "t3")]
    write = secrets.write
    secret = be.runai_token_secret_name("default", "dep1")

    async def read() -> BackendStatusUpdate:
        return await backend.read_status(workspace="default", name="dep1")

    update = await read()
    assert (update.status, [e.auth_secret for e in update.endpoints]) == ("READY", [secret])
    runai.token.assert_not_called()  # the management identity never mints tokens that platform secrets hold
    await read()  # the same token is not rewritten
    await read()  # a renewed one is
    assert [call.args[3] for call in write.await_args_list] == ["t1", "t2"]
    write.side_effect = RuntimeError("secrets down")
    assert (await read()).status == "READY"  # keeps the last token, which is still valid
    now = time.monotonic()
    backend._written_tokens[secret] = be.WrittenToken("t2", now - 1, now - 5)
    update = await read()
    assert (update.status, "secrets down" in update.status_message) == ("STARTING", True)  # not once it expires
    backend._written_tokens.clear()
    assert (await read()).status == "STARTING"  # or without any


@pytest.mark.asyncio
async def test_token_secret_is_restored_when_it_is_deleted_behind_our_back(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, caller: AsyncMock, secrets: Secrets
) -> None:
    backend._runai_config = backend._runai_config.model_copy(update={"authorization_type": "authenticatedUsers"})
    runai.find_inference.return_value = _workload()
    expiry = time.monotonic() + 1800
    caller.token.return_value = ("t1", expiry)
    secret = be.runai_token_secret_name("default", "dep1")
    backend._written_tokens[secret] = be.WrittenToken("t1", expiry, time.monotonic() - 1)
    await backend.read_status(workspace="default", name="dep1")
    secrets.write.assert_not_awaited()  # recently written
    backend._written_tokens[secret] = be.WrittenToken(
        "t1", expiry, time.monotonic() - 2 * be.TOKEN_SECRET_REWRITE_SECONDS
    )
    await backend.read_status(workspace="default", name="dep1")
    assert secrets.write.await_count == 1  # the same token is rewritten once the interval has passed


@pytest.mark.asyncio
async def test_clients_use_their_own_credentials_secrets(backend: be.RunaiDeploymentBackend) -> None:
    backend._runai_client = backend._caller_client = None
    credentials = AsyncMock(return_value=("i", "s"))
    backend._credentials = credentials  # type: ignore[method-assign]
    for client, secret in (
        (backend._runai(), "runai-deployments-credentials"),
        (backend._caller(), "runai-inference-credentials"),
    ):
        await client._credentials()
        credentials.assert_awaited_with(secret)
