# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from collections.abc import Iterator
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import nemo_deployments_plugin.entities as ent
import pytest
from backends.runai.runai_helpers import EXECUTOR, NS, compile_dict, make_config
from nemo_deployments_plugin.backends import labels as lb
from nemo_deployments_plugin.backends.base import BackendStatusUpdate
from nemo_deployments_plugin.backends.k8s.backend import K8sDeploymentBackend
from nemo_deployments_plugin.backends.runai import backend as be
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.client import RunaiApiError
from nemo_deployments_plugin.backends.runai.compiler import RunaiConfigError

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
def backend(runai: AsyncMock, caller: AsyncMock, secrets: Secrets) -> Iterator[be.RunaiDeploymentBackend]:
    with (
        patch("nemo_deployments_plugin.backends.k8s.backend.KubernetesClients", return_value=MagicMock()),
        patch("nemo_deployments_plugin.backends.k8s.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.k8s.backend.NemoEntitiesClient"),
        patch.object(be, "resolve_deployment_secret_env", AsyncMock(return_value={})),
        patch.object(be, "write_secret", secrets.write),
        patch.object(be, "delete_secret", secrets.delete),
    ):
        backend = be.RunaiDeploymentBackend(MagicMock(), EXECUTOR)
        backend._runai_client = runai
        backend._caller_client = caller
        backend._project = m.Project.model_validate(
            {"id": 4500001, "name": "helix", "clusterId": "c1", "status": {"namespace": NS}}
        )
        backend._load_deployment_config = AsyncMock(return_value=make_config())  # type: ignore[method-assign]
        deployment = ent.Deployment(name="dep1", workspace="default", deployment_config="cfg")
        backend._load_deployment_context = AsyncMock(return_value=(deployment, make_config(), {}))  # type: ignore[method-assign]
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
async def test_namespace_override_is_rejected(backend: be.RunaiDeploymentBackend, runai: AsyncMock) -> None:
    update = await backend.create_deployment(
        workspace="default", name="dep1", config_name="cfg", labels={}, backend_config={"k8s": {"namespace": "other"}}
    )
    assert (update.status, NS in update.status_message) == ("FAILED", True)
    runai.create_inference.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_auth_overlay_does_not_block_runai(backend: be.RunaiDeploymentBackend, runai: AsyncMock) -> None:
    backend._entities = MagicMock(get=AsyncMock(return_value=make_config()))
    with (
        patch("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", return_value=True),
        patch("nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        stamped = await K8sDeploymentBackend._load_deployment_config(backend, "default", "cfg")
        assert stamped.auth_proxy_sidecar and stamped.workload_identity
        with pytest.raises(RunaiConfigError, match="auth proxy sidecar"):
            compile_dict(stamped)
        backend._load_deployment_config = AsyncMock(return_value=stamped)  # type: ignore[method-assign]
        assert (await _create(backend)).status == "STARTING"  # the stamped sidecar is not reported as unsupported
    runai.create_inference.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_explicit_workload_identity_is_rejected_not_dropped(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock
) -> None:
    # Even the bare spec the platform would have added anyway: the caller asked for it.
    config = make_config().model_copy(
        update={"workload_identity": ent.WorkloadIdentitySpec(enabled=True), "explicit_workload_identity": True}
    )
    backend._load_deployment_config = AsyncMock(return_value=config)  # type: ignore[method-assign]
    with patch("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", return_value=True):
        update = await _create(backend)
    assert (update.status, "workload identity" in update.status_message) == ("FAILED", True)
    runai.create_inference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_policy", ["Never", "OnFailure"])
async def test_jobs_keep_the_kubernetes_backend_and_its_platform_auth(
    backend: be.RunaiDeploymentBackend, runai: AsyncMock, restart_policy: str
) -> None:
    backend._load_deployment_config = AsyncMock(return_value=make_config(restart_policy))  # type: ignore[method-assign]
    with (
        patch.object(K8sDeploymentBackend, "create_deployment", AsyncMock(return_value="k8s")) as k8s_create,
        patch.object(be, "without_platform_auth") as strip,
    ):
        assert await _create(backend) == "k8s"
    k8s_create.assert_awaited_once()
    strip.assert_not_called()  # whatever the Kubernetes backend loads keeps its auth proxy and workload identity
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
    backend: be.RunaiDeploymentBackend, runai: AsyncMock
) -> None:
    deployment = ent.Deployment(name="dep1", workspace="default", deployment_config="cfg")
    result = BackendStatusUpdate(status="STARTING", status_message="job")
    k8s = {name: AsyncMock(return_value=result) for name in ("create_deployment", "read_status", "delete_deployment")}
    with patch.multiple(K8sDeploymentBackend, **k8s):
        backend._load_deployment_config = AsyncMock(side_effect=RuntimeError("store down"))  # type: ignore[method-assign]
        assert (await _create(backend)).status == "FAILED"  # no silent fallback to the Kubernetes backend
        backend._load_deployment_config = AsyncMock(return_value=make_config("Never"))  # type: ignore[method-assign]
        backend._load_deployment_context = AsyncMock(return_value=(deployment, make_config("Never"), {}))  # type: ignore[method-assign]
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
    # Not READY once it has expired, but UNKNOWN so that models keeps retrying instead of timing out as PENDING.
    assert (update.status, "secrets down" in update.status_message) == ("UNKNOWN", True)
    backend._written_tokens.clear()
    assert (await read()).status == "UNKNOWN"  # or without any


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
