# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from helpers import make_deployment, make_deployment_config, make_volume
from nemo_deployments_plugin.backends.base import BackendStatusUpdate
from nemo_deployments_plugin.backends.registry import ExecutorRegistry
from nemo_deployments_plugin.config import ControllerConfig
from nemo_deployments_plugin.entities import (
    Deployment,
    DeploymentConfig,
    DockerVolumeConfig,
    Prerequisite,
    StatusEvent,
    Volume,
    VolumeBackendConfig,
    VolumeMount,
)
from nemo_deployments_plugin.reconciler.deployment_reconciler import DeploymentReconciler
from nemo_deployments_plugin.reconciler.orphan_cleanup import reconcile_orphans
from nemo_deployments_plugin.types import DeploymentStatus
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.openshell.types import GatewayProviderBinding, ProviderAccessRevoked
from reconciler.conftest import MockDeploymentBackend

NO_VOLUMES: dict[tuple[str, str], Volume] = {}


@pytest.mark.parametrize(
    "status,error",
    [
        ("STARTING", RuntimeError),
        ("STARTING", ProviderAccessRevoked),
        ("READY", RuntimeError),
        ("READY", ProviderAccessRevoked),
        ("SUCCEEDED", RuntimeError),
        ("FAILED", RuntimeError),
    ],
)
async def test_provider_renewal_retries_without_recreating_workload(deployment_reconciler, mock_backend, status, error):
    dep = make_deployment()
    dep.status = "READY"
    dep.with_auth_context(AuthContext(principal_id="user-1"))
    cfg = make_deployment_config()
    cfg.gateway_providers = {
        "service": GatewayProviderBinding(profile="service-read", credentials={"API_TOKEN": "token"})
    }
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.supports_gateway_providers = True
    mock_backend.read_status_result = BackendStatusUpdate(status=status)
    mock_backend.renew_gateway_credentials = AsyncMock(side_effect=error("sensitive RPC detail"))
    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)
    assert dep.status == status
    assert not mock_backend.create_calls
    if status in ("STARTING", "READY"):
        args = mock_backend.renew_gateway_credentials.call_args.kwargs
        assert args["workload"].id == dep.id
        assert args["auth_context"].principal_id == "user-1"
        assert ("access was removed" if error is ProviderAccessRevoked else "retrying") in dep.status_message
        assert "sensitive" not in dep.status_message
        mock_backend.renew_gateway_credentials.side_effect = None
        mock_backend.read_status_result = BackendStatusUpdate(status="READY", status_message="running")
        await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)
        assert dep.status_message == "running"
    else:
        mock_backend.renew_gateway_credentials.assert_not_awaited()


NOW = datetime(2026, 6, 30, 12, 0, 0, tzinfo=timezone.utc)
STARTING_TIMEOUT_SECONDS = 60
DELETING_TIMEOUT_SECONDS = 60


@pytest.fixture
def patch_reconciler_now():
    with patch(
        "nemo_deployments_plugin.reconciler.deployment_reconciler.datetime",
        wraps=datetime,
    ) as mock_dt:
        mock_dt.now.return_value = NOW
        yield mock_dt


def _starting_timeout_reconciler(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    *,
    starting_timeout_seconds: int = STARTING_TIMEOUT_SECONDS,
    deleting_timeout_seconds: int = DELETING_TIMEOUT_SECONDS,
) -> DeploymentReconciler:
    return DeploymentReconciler(
        mock_entities,
        ExecutorRegistry({"default": mock_backend}, default_executor="default"),
        ControllerConfig(
            drift_recovery_max_attempts=3,
            drift_recovery_initial_delay_seconds=1,
            drift_recovery_max_delay_seconds=10,
            starting_timeout_seconds=starting_timeout_seconds,
            deleting_timeout_seconds=deleting_timeout_seconds,
        ),
    )


def _deployment_stuck_starting(*, elapsed_seconds: int) -> Deployment:
    starting_at = NOW - timedelta(seconds=elapsed_seconds)
    dep = make_deployment()
    dep.status = "STARTING"
    dep.status_history = [
        StatusEvent(status="STARTING", message="created", timestamp=starting_at.isoformat()),
    ]
    return dep


async def _reconcile_stuck_starting(
    reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    dep: Deployment,
) -> None:
    cfg = make_deployment_config()
    reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(status="STARTING", status_message="waiting")
    await reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)


@pytest.mark.asyncio
async def test_pending_creates_deployment(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert len(mock_backend.create_calls) == 1
    assert dep.status == "STARTING"
    mock_entities.update.assert_awaited()


@pytest.mark.asyncio
async def test_prerequisite_gating_stays_pending(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment("server")
    dep.deployment_config = "server"
    cfg = make_deployment_config("server")
    dep.prerequisites = [Prerequisite(deployment_name="puller", condition="succeeded")]
    deployment_reconciler.set_config_cache({("default", "server"): cfg})

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "PENDING"
    assert "Waiting" in dep.status_message
    assert mock_backend.create_calls == []


@pytest.mark.asyncio
async def test_prerequisite_failure_marks_parent_failed(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    puller = make_deployment("puller")
    puller.deployment_config = "puller"
    puller.status = "FAILED"
    server = make_deployment("server")
    server.deployment_config = "server"
    cfg = make_deployment_config("server")
    server.prerequisites = [Prerequisite(deployment_name="puller")]
    deployment_reconciler.set_config_cache({("default", "server"): cfg})
    by_name = {("default", "puller"): puller}

    await deployment_reconciler.reconcile_one(
        server,
        deployments_by_name=by_name,
        volumes_by_name=NO_VOLUMES,
    )

    assert server.status == "FAILED"
    assert mock_backend.create_calls == []


@pytest.mark.asyncio
async def test_ready_monitoring(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "READY"
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(status="READY", status_message="healthy")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert mock_backend.read_calls == [("default", "dep1")]
    assert dep.status == "READY"


@pytest.mark.asyncio
async def test_unknown_status_retries_then_fails(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = DeploymentReconciler(
        mock_entities,
        ExecutorRegistry({"default": mock_backend}, default_executor="default"),
        ControllerConfig(
            drift_recovery_max_attempts=3,
            drift_recovery_initial_delay_seconds=0,
            drift_recovery_max_delay_seconds=0,
        ),
    )
    dep = make_deployment()
    dep.status = "STARTING"
    cfg = make_deployment_config()
    reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(
        status="UNKNOWN",
        status_message="Docker API error while checking container status: connection reset",
    )

    for _ in range(4):
        await reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "FAILED"
    assert "Unable to communicate with backend after 3 attempts" in dep.status_message


@pytest.mark.asyncio
async def test_unknown_status_records_attempt_before_exhaustion(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "STARTING"
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(
        status="UNKNOWN",
        status_message="Docker daemon unavailable",
    )

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "UNKNOWN"
    assert "attempt 1/3" in dep.status_message


@pytest.mark.asyncio
async def test_on_failure_succeeded_terminal(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "STARTING"
    cfg = make_deployment_config()
    cfg.restart_policy = "OnFailure"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(
        status="SUCCEEDED",
        status_message="completed",
        exit_code=0,
    )

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "SUCCEEDED"
    assert dep.exit_code == 0


@pytest.mark.asyncio
async def test_starting_timeout_fails_at_boundary(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_starting(elapsed_seconds=STARTING_TIMEOUT_SECONDS)

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert "stuck in STARTING" in dep.status_message
    assert dep.error_details is not None
    assert dep.error_details["reason"] == "starting_timeout"
    assert dep.error_details["elapsed_seconds"] == STARTING_TIMEOUT_SECONDS
    assert dep.error_details["timeout_seconds"] == STARTING_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_starting_timeout_before_boundary_stays_starting(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_starting(elapsed_seconds=STARTING_TIMEOUT_SECONDS - 1)

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "STARTING"
    assert dep.error_details is None


@pytest.mark.asyncio
async def test_starting_timeout_disabled_when_zero(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend, starting_timeout_seconds=0)
    dep = _deployment_stuck_starting(elapsed_seconds=7200)

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "STARTING"
    assert dep.error_details is None


@pytest.mark.asyncio
async def test_starting_timeout_uses_latest_starting_episode(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    """After drift recovery, elapsed time should reset from the latest STARTING entry."""
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = make_deployment()
    dep.status = "STARTING"
    old_starting = NOW - timedelta(hours=2)
    recent_starting = NOW - timedelta(seconds=30)
    dep.status_history = [
        StatusEvent(status="STARTING", message="created", timestamp=old_starting.isoformat()),
        StatusEvent(status="READY", message="healthy", timestamp=(NOW - timedelta(hours=1)).isoformat()),
        StatusEvent(status="LOST", message="backend lost", timestamp=(NOW - timedelta(minutes=45)).isoformat()),
        StatusEvent(status="STARTING", message="recovering", timestamp=recent_starting.isoformat()),
    ]

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "STARTING"
    assert dep.error_details is None


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_status", ["READY", "LOST", "UNKNOWN"])
async def test_starting_transition_gets_fresh_timeout(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
    previous_status: DeploymentStatus,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_starting(elapsed_seconds=20 * 3600)
    dep.status = previous_status
    dep.status_history.append(
        StatusEvent(status=previous_status, timestamp=(NOW - timedelta(hours=19)).isoformat()),
    )

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "STARTING"
    assert dep.status_history[-1].timestamp == NOW.isoformat()
    assert dep.error_details is None
    mock_entities.update.assert_awaited_once()

    patch_reconciler_now.now.return_value = NOW + timedelta(seconds=STARTING_TIMEOUT_SECONDS)
    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert dep.error_details is not None
    assert dep.error_details["elapsed_seconds"] == STARTING_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_starting_timeout_ignores_message_updates(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_starting(elapsed_seconds=STARTING_TIMEOUT_SECONDS - 1)
    dep.status_history.append(
        StatusEvent(status="STARTING", message="pulling image", timestamp=(NOW - timedelta(seconds=10)).isoformat()),
    )

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)
    assert dep.status == "STARTING"
    assert dep.status_history[-1].message == "waiting"

    patch_reconciler_now.now.return_value = NOW + timedelta(seconds=1)
    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert dep.error_details is not None
    assert dep.error_details["elapsed_seconds"] == STARTING_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_readiness_recovery_ends_starting_episode(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_starting(elapsed_seconds=20 * 3600)
    dep.status = "READY"
    dep.status_history.append(
        StatusEvent(status="READY", timestamp=(NOW - timedelta(hours=19)).isoformat()),
    )
    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    patch_reconciler_now.now.return_value = NOW + timedelta(seconds=30)
    mock_backend.read_status_result = BackendStatusUpdate(status="READY", status_message="healthy")
    await reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)
    assert dep.status == "READY"
    assert dep.error_details is None

    next_outage = NOW + timedelta(hours=2)
    patch_reconciler_now.now.return_value = next_outage
    await _reconcile_stuck_starting(reconciler, mock_backend, dep)
    assert dep.status == "STARTING"
    assert dep.status_history[-1].timestamp == next_outage.isoformat()

    patch_reconciler_now.now.return_value = next_outage + timedelta(seconds=STARTING_TIMEOUT_SECONDS - 1)
    await _reconcile_stuck_starting(reconciler, mock_backend, dep)
    assert dep.status == "STARTING"
    assert dep.error_details is None


@pytest.mark.asyncio
async def test_starting_timeout_falls_back_to_first_history_entry(
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    patch_reconciler_now,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = make_deployment()
    dep.status = "STARTING"
    dep.status_history = [
        StatusEvent(status="PENDING", message="waiting", timestamp=(NOW - timedelta(seconds=60)).isoformat()),
    ]

    await _reconcile_stuck_starting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert dep.error_details is not None
    assert dep.error_details["reason"] == "starting_timeout"


@pytest.mark.asyncio
async def test_desired_stopped_deletes(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert mock_backend.deployment_delete_calls == [("default", "dep1")]
    mock_entities.delete_by_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_desired_stopped_delete_conflict_is_handled_for_retry(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_entities.delete_by_id.side_effect = NemoEntityConflictError("conflict")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert mock_backend.deployment_delete_calls == [("default", "dep1")]
    mock_entities.delete_by_id.assert_awaited_once_with(Deployment, dep.id, expected_db_version=dep.db_version)


@pytest.mark.asyncio
async def test_delete_proceeds_when_config_missing(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    mock_entities.get.side_effect = NemoEntityNotFoundError("missing")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert mock_backend.deployment_delete_calls == [("default", "dep1")]
    mock_entities.delete_by_id.assert_awaited_once()


def _deployment_stuck_deleting(*, elapsed_seconds: int) -> Deployment:
    deleting_at = NOW - timedelta(seconds=elapsed_seconds)
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    dep.status = "DELETING"
    dep.status_history = [
        StatusEvent(status="DELETING", message="Stopping deployment", timestamp=deleting_at.isoformat()),
    ]
    return dep


async def _reconcile_stuck_deleting(
    reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    dep: Deployment,
) -> None:
    cfg = make_deployment_config()
    reconciler.set_config_cache({("default", "cfg1"): cfg})
    await reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)


@pytest.mark.asyncio
async def test_delete_retains_deleting_when_backend_returns_failed(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    mock_backend.delete_status = BackendStatusUpdate(status="FAILED", status_message="delete failed")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "DELETING"
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delete_deployment",
    [
        AsyncMock(return_value=BackendStatusUpdate(status="FAILED", status_message="docker paused")),
        AsyncMock(side_effect=RuntimeError("docker paused")),
    ],
)
async def test_delete_retry_surfaces_backend_reason_without_resetting_timeout(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
    delete_deployment: AsyncMock,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS - 1)
    history = list(dep.status_history)
    mock_backend.delete_deployment = delete_deployment

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)
    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status == "DELETING"
    assert dep.status_message == "Waiting for backend to delete deployment: docker paused"
    assert dep.status_history == history
    mock_entities.update.assert_awaited_once()
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_retry_omits_empty_backend_reason(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=0)
    mock_backend.delete_status = BackendStatusUpdate(status="DELETING")

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status_message == "Waiting for backend to delete deployment"


@pytest.mark.asyncio
async def test_delete_uses_db_version_from_deleting_save(
    deployment_reconciler: DeploymentReconciler,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    saved = dep.model_copy(deep=True)
    saved._db_version = dep.db_version + 1
    mock_entities.update.side_effect = lambda entity: saved

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    mock_entities.delete_by_id.assert_awaited_once_with(Deployment, saved.id, expected_db_version=saved.db_version)


@pytest.mark.asyncio
async def test_delete_timeout_fails_at_boundary(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS)

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert dep.error_details is not None
    assert dep.error_details["reason"] == "deleting_timeout"
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_timeout_keeps_deleting_reason(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS)
    dep.status_message = "Waiting for backend to delete deployment: container still stopping"

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status == "FAILED"
    assert dep.status_message.endswith(
        "Last status: Waiting for backend to delete deployment: container still stopping"
    )
    assert dep.error_details is not None
    assert dep.error_details["reason"] == "deleting_timeout"
    assert dep.error_details["last_status_message"] == (
        "Waiting for backend to delete deployment: container still stopping"
    )
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_timeout_failure_is_not_re_evaluated(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS + 120)
    dep.status = "FAILED"
    dep.error_details = {
        "reason": "deleting_timeout",
        "elapsed_seconds": DELETING_TIMEOUT_SECONDS + 120,
        "timeout_seconds": DELETING_TIMEOUT_SECONDS,
    }

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)
    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    mock_entities.update.assert_not_awaited()
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_reopened_after_timeout_retries_backend(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS + 120)
    dep.status_history.append(StatusEvent(status="FAILED", message="stuck", timestamp=NOW.isoformat()))
    # A user delete reopens a timed-out delete by setting status without a history event.
    dep.status = "DELETING"
    dep.error_details = {"reason": "deleting_timeout"}

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status_history[-1].status == "DELETING"
    assert dep.status_history[-1].timestamp == NOW.isoformat()
    assert dep.error_details is None
    mock_entities.delete_by_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_timeout_before_boundary_stays_deleting(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS - 1)
    mock_backend.delete_status = BackendStatusUpdate(status="DELETING", status_message="still terminating")

    original_history = list(dep.status_history)
    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status == "DELETING"
    mock_entities.delete_by_id.assert_not_awaited()
    assert dep.error_details is None
    assert dep.status_history == original_history
    assert dep.status_message == "Waiting for backend to delete deployment: still terminating"
    mock_entities.update.assert_awaited_once_with(dep)


@pytest.mark.asyncio
async def test_delete_timeout_disabled_when_zero(
    patch_reconciler_now,
    mock_entities: AsyncMock,
    mock_backend: MockDeploymentBackend,
) -> None:
    reconciler = _starting_timeout_reconciler(
        mock_entities,
        mock_backend,
        deleting_timeout_seconds=0,
    )
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS + 60)

    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)

    assert dep.status == "DELETING"
    mock_entities.delete_by_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_retains_deleting_when_backend_delete_fails(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    mock_backend.delete_deployment = AsyncMock(side_effect=RuntimeError("delete failed"))

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "DELETING"
    mock_entities.delete_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_clears_drift_recovery_cache(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    dep.desired_state = "STOPPED"
    deployment_reconciler._drift_cache.add_attempt("default/dep1")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert deployment_reconciler._drift_cache.get_attempts("default/dep1") == 0


@pytest.mark.asyncio
async def test_drift_recovery_recreate(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "LOST"
    cfg = make_deployment_config()
    cfg.restart_policy = "Always"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(status="LOST", status_message="missing")
    mock_backend.create_status = BackendStatusUpdate(status="STARTING", status_message="recreated")

    dep.status = "LOST"
    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert len(mock_backend.create_calls) == 1
    assert dep.status == "STARTING"
    assert "Recovering" in dep.status_message


@pytest.mark.asyncio
async def test_drift_recovery_exhausted(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "LOST"
    cfg = make_deployment_config()
    cfg.restart_policy = "Always"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    deployment_reconciler._drift_cache.add_attempt("default/dep1")
    deployment_reconciler._drift_cache.add_attempt("default/dep1")
    deployment_reconciler._drift_cache.add_attempt("default/dep1")

    mock_backend.read_status_result = BackendStatusUpdate(status="LOST")
    dep.status = "LOST"
    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "FAILED"
    assert "Drift recovery failed" in dep.status_message


@pytest.mark.asyncio
async def test_conflict_from_save_is_handled_for_retry(
    deployment_reconciler: DeploymentReconciler,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    cfg = make_deployment_config()
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_entities.update.side_effect = NemoEntityConflictError("conflict")

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name=NO_VOLUMES,
    )

    mock_entities.update.assert_awaited()


@pytest.mark.asyncio
async def test_missing_config_marks_failed(
    deployment_reconciler: DeploymentReconciler,
    mock_entities: AsyncMock,
) -> None:
    dep = make_deployment()
    mock_entities.get.side_effect = NemoEntityNotFoundError("missing")

    await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)

    assert dep.status == "FAILED"
    assert "DeploymentConfig" in dep.status_message


@pytest.mark.asyncio
async def test_executor_not_found_marks_failed(
    deployment_reconciler: DeploymentReconciler,
    mock_entities: AsyncMock,
) -> None:
    from nemo_deployments_plugin.backends.registry import ExecutorRegistry

    empty_registry = ExecutorRegistry({}, default_executor=None)
    reconciler = DeploymentReconciler(mock_entities, empty_registry, deployment_reconciler._controller_config)
    dep = make_deployment()
    cfg = make_deployment_config()
    reconciler.set_config_cache({("default", "cfg1"): cfg})

    await reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name=NO_VOLUMES,
    )

    assert dep.status == "FAILED"
    assert "executor" in dep.status_message.lower()


@pytest.mark.asyncio
async def test_orphan_cleanup_deletes_unknown(
    mock_backend: MockDeploymentBackend,
) -> None:
    mock_backend.managed_names = ["default/orphan", "default/known"]
    await reconcile_orphans([mock_backend], {"default/known"})
    assert mock_backend.deployment_delete_calls == [("default", "orphan")]


@pytest.mark.asyncio
async def test_orphan_cleanup_skips_invalid_ids(
    mock_backend: MockDeploymentBackend,
) -> None:
    mock_backend.managed_names = ["default/valid", "/invalid", "ws/", "default/orphan"]
    await reconcile_orphans([mock_backend], {"default/valid"})
    assert mock_backend.deployment_delete_calls == [("default", "orphan")]


@pytest.mark.asyncio
async def test_on_failure_failed_exit(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "STARTING"
    cfg = make_deployment_config()
    cfg.restart_policy = "OnFailure"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(
        status="FAILED",
        status_message="exit 1",
        exit_code=1,
    )

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name=NO_VOLUMES,
    )

    assert dep.status == "FAILED"
    assert dep.exit_code == 1


@pytest.mark.asyncio
async def test_drift_recovery_ignore(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "LOST"
    cfg = make_deployment_config()
    cfg.restart_policy = "Always"
    cfg.drift_recovery.action = "ignore"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(status="LOST", status_message="gone")

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name=NO_VOLUMES,
    )

    assert dep.status == "LOST"
    assert "ignored" in dep.status_message.lower()
    assert mock_backend.create_calls == []


@pytest.mark.asyncio
async def test_drift_recovery_backoff_skips_recreate(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "LOST"
    cfg = make_deployment_config()
    cfg.restart_policy = "Always"
    cfg.drift_recovery.initial_delay_seconds = 3600
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    deployment_reconciler._drift_cache.add_attempt("default/dep1")
    mock_backend.read_status_result = BackendStatusUpdate(status="LOST")

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name=NO_VOLUMES,
    )

    assert mock_backend.create_calls == []
    assert dep.status == "LOST"


@pytest.mark.asyncio
async def test_volume_mount_gating(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    from helpers import make_volume
    from nemo_deployments_plugin.entities import VolumeMount

    dep = make_deployment()
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    vol = make_volume("data")

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name={("default", "data"): vol},
    )

    assert dep.status == "STARTING"
    assert len(mock_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_volume_mount_gating_waits_for_missing_volume(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    from nemo_deployments_plugin.entities import VolumeMount

    dep = make_deployment()
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})

    await deployment_reconciler.reconcile_one(
        dep,
        deployments_by_name={},
        volumes_by_name={},
    )

    assert dep.status == "PENDING"
    assert "volume" in dep.status_message.lower()
    assert mock_backend.create_calls == []


@pytest.mark.asyncio
async def test_prerequisite_ready_through_reconciler(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    worker = make_deployment("worker")
    worker.deployment_config = "worker"
    worker.status = "READY"
    server = make_deployment("server")
    server.deployment_config = "server"
    cfg = make_deployment_config("server")
    server.prerequisites = [Prerequisite(deployment_name="worker", condition="ready")]
    deployment_reconciler.set_config_cache({("default", "server"): cfg})
    by_name = {("default", "worker"): worker}

    await deployment_reconciler.reconcile_one(
        server,
        deployments_by_name=by_name,
        volumes_by_name=NO_VOLUMES,
    )

    assert server.status == "STARTING"
    assert len(mock_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_drift_recovery_create_failure_stays_lost_and_backoffs(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    dep = make_deployment()
    dep.status = "LOST"
    cfg = make_deployment_config()
    cfg.restart_policy = "Always"
    deployment_reconciler.set_config_cache({("default", "cfg1"): cfg})
    mock_backend.read_status_result = BackendStatusUpdate(status="LOST", status_message="missing")

    async def _failing_create(**kwargs: object) -> BackendStatusUpdate:
        mock_backend.create_calls.append(kwargs)
        raise RuntimeError("create failed")

    mock_backend.create_deployment = AsyncMock(side_effect=_failing_create)

    # Freeze the clock drift recovery reads so the second reconcile always lands inside the backoff window.
    with patch(
        "nemo_deployments_plugin.reconciler.drift_recovery.datetime",
        wraps=datetime,
    ) as mock_dt:
        mock_dt.now.return_value = NOW

        await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)
        assert dep.status == "LOST"
        assert "Will retry" in dep.status_message
        assert len(mock_backend.create_calls) == 1

        await deployment_reconciler.reconcile_one(dep, deployments_by_name={}, volumes_by_name=NO_VOLUMES)
        assert dep.status == "LOST"
        assert dep.status != "FAILED"
        assert len(mock_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_succeeded_prerequisite_in_index_allows_create(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    puller = make_deployment("puller")
    puller.deployment_config = "puller"
    puller.status = "SUCCEEDED"
    puller.exit_code = 0
    server = make_deployment("server")
    server.deployment_config = "server"
    cfg = make_deployment_config("server")
    server.prerequisites = [Prerequisite(deployment_name="puller", condition="succeeded")]
    deployment_reconciler.set_config_cache({("default", "server"): cfg})
    by_name = {("default", "puller"): puller}

    await deployment_reconciler.reconcile_one(
        server,
        deployments_by_name=by_name,
        volumes_by_name=NO_VOLUMES,
    )

    assert server.status == "STARTING"
    assert len(mock_backend.create_calls) == 1


@pytest.mark.parametrize("create_failed", [False, True])
async def test_provider_cleanup_survives_restart_and_deletion_timeout(
    patch_reconciler_now, mock_entities, mock_backend, create_failed
):
    dep = _deployment_stuck_deleting(elapsed_seconds=DELETING_TIMEOUT_SECONDS - 1)
    reconciler = _starting_timeout_reconciler(mock_entities, mock_backend)
    mock_backend.delete_status = BackendStatusUpdate(
        status="DELETING",
        status_message="Retrying sandbox and provider cleanup.",
        error_details={"reason": "provider_cleanup_pending"},
    )
    if create_failed:
        dep.status = "PENDING"
        dep.desired_state = "READY"
        dep.status_history = []
        mock_backend.create_deployment = AsyncMock(return_value=mock_backend.delete_status)
    await _reconcile_stuck_deleting(reconciler, mock_backend, dep)
    mock_entities.update.assert_awaited()
    mock_entities.delete_by_id.assert_not_awaited()
    dep = Deployment.model_validate(dep.model_dump())
    patch_reconciler_now.now.return_value = NOW + timedelta(seconds=DELETING_TIMEOUT_SECONDS * 2)
    restarted = _starting_timeout_reconciler(mock_entities, mock_backend)
    await _reconcile_stuck_deleting(restarted, mock_backend, dep)
    assert dep.status == "DELETING"
    mock_entities.delete_by_id.assert_not_awaited()
    mock_backend.delete_status = BackendStatusUpdate(status="SUCCEEDED")
    await _reconcile_stuck_deleting(restarted, mock_backend, dep)
    mock_entities.delete_by_id.assert_awaited_once()


class _InitializingVolumesBackend(MockDeploymentBackend):
    """Stands in for Docker: a missing named volume is created on mount, skipping its init chmod."""

    requires_initialized_volumes = True


def _pending_init_chmod_volume(name: str = "data") -> Volume:
    vol = make_volume(name)
    vol.backend_config = VolumeBackendConfig(docker=DockerVolumeConfig(initChmod="0777"))
    return vol


def _config_mounting(volume_name: str = "data") -> DeploymentConfig:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name=volume_name, mountPath="/data")]
    return cfg


@pytest.mark.asyncio
async def test_pending_init_volume_blocks_create_when_volume_backend_requires_initialization(
    mock_entities: AsyncMock,
    controller_config: ControllerConfig,
) -> None:
    backend = _InitializingVolumesBackend()
    reconciler = DeploymentReconciler(
        mock_entities, ExecutorRegistry({"docker": backend}, default_executor="docker"), controller_config
    )
    reconciler.set_config_cache({("default", "cfg1"): _config_mounting()})
    dep = make_deployment()

    await reconciler.reconcile_one(
        dep, deployments_by_name={}, volumes_by_name={("default", "data"): _pending_init_chmod_volume()}
    )

    assert backend.create_calls == []
    assert dep.status == "PENDING"
    assert "initialized" in dep.status_message


@pytest.mark.asyncio
async def test_pending_init_volume_is_mountable_when_volume_backend_binds_on_first_consumer(
    deployment_reconciler: DeploymentReconciler,
    mock_backend: MockDeploymentBackend,
) -> None:
    # k8s WaitForFirstConsumer: the deployment is the consumer that binds the PVC.
    deployment_reconciler.set_config_cache({("default", "cfg1"): _config_mounting()})
    dep = make_deployment()

    await deployment_reconciler.reconcile_one(
        dep, deployments_by_name={}, volumes_by_name={("default", "data"): _pending_init_chmod_volume()}
    )

    assert len(mock_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_volume_gate_follows_the_volume_backend_not_the_deployment_executor(
    mock_entities: AsyncMock,
    controller_config: ControllerConfig,
) -> None:
    # Volumes are created by the default executor (k8s here), which leaves a first-consumer PVC
    # PENDING. Gating on the Docker deployment's executor instead would wait forever.
    k8s_backend = MockDeploymentBackend()
    docker_backend = _InitializingVolumesBackend()
    registry = ExecutorRegistry({"k8s": k8s_backend, "docker": docker_backend}, default_executor="k8s")
    reconciler = DeploymentReconciler(mock_entities, registry, controller_config)
    reconciler.set_config_cache({("default", "cfg1"): _config_mounting()})
    dep = make_deployment()
    dep.executor = "docker"

    await reconciler.reconcile_one(
        dep, deployments_by_name={}, volumes_by_name={("default", "data"): _pending_init_chmod_volume()}
    )

    assert len(docker_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_volume_gate_does_not_hold_a_deployment_whose_executor_binds_on_first_consumer(
    mock_entities: AsyncMock,
    controller_config: ControllerConfig,
) -> None:
    # Volumes are created by the default executor (Docker here), but this deployment runs on a named
    # k8s executor, which doesn't use that Docker setup. It decides on its own whether to proceed.
    docker_backend = _InitializingVolumesBackend()
    k8s_backend = MockDeploymentBackend()
    registry = ExecutorRegistry({"docker": docker_backend, "k8s": k8s_backend}, default_executor="docker")
    reconciler = DeploymentReconciler(mock_entities, registry, controller_config)
    reconciler.set_config_cache({("default", "cfg1"): _config_mounting()})
    dep = make_deployment()
    dep.executor = "k8s"

    await reconciler.reconcile_one(
        dep, deployments_by_name={}, volumes_by_name={("default", "data"): _pending_init_chmod_volume()}
    )

    assert len(k8s_backend.create_calls) == 1


@pytest.mark.asyncio
async def test_volume_gate_lets_a_deployment_with_a_missing_executor_fail(
    mock_entities: AsyncMock,
    controller_config: ControllerConfig,
) -> None:
    # A deployment naming an executor that isn't registered fails instead of waiting on the volume gate.
    docker_backend = _InitializingVolumesBackend()
    registry = ExecutorRegistry({"docker": docker_backend}, default_executor="docker")
    reconciler = DeploymentReconciler(mock_entities, registry, controller_config)
    reconciler.set_config_cache({("default", "cfg1"): _config_mounting()})
    dep = make_deployment()
    dep.executor = "gone"

    await reconciler.reconcile_one(
        dep, deployments_by_name={}, volumes_by_name={("default", "data"): _pending_init_chmod_volume()}
    )

    assert docker_backend.create_calls == []
    assert dep.status == "FAILED"
