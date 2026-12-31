# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model deployment reconciliation logic for Models Controller."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from logging import getLogger
from typing import Awaitable, Callable, Optional

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    ConflictError,
    NemoHTTPError,
    NemoResponseValidationError,
    NemoTransportError,
    NotFoundError,
)
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import (
    CreateModelProviderRequest,
    ModelDeployment,
    ModelDeploymentStatus,
    ModelProvider,
    ModelProviderStatus,
    PatchModelProviderRequest,
    UpdateModelDeploymentStatusRequest,
)
from nhx.common.auth import AuthContext
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config
from nhx.common.entities.constants import MAX_LENGTH_255
from nhx.common.entities.utils import parse_entity_ref
from nhx.core.models.config import ControllerConfig
from nhx.core.models.controllers.backends.backends import DeploymentStatusUpdate, ServiceBackend
from nhx.core.models.controllers.backends.common import deleting_elapsed_seconds
from nhx.core.models.controllers.backends.registry import BackendRegistry
from nhx.core.models.controllers.context import ModelContext
from nhx.core.models.controllers.entity_cache import ModelEntityCache

logger = getLogger(__name__)


class ProviderRegistrationError(Exception):
    """The deployment provider could not be identified for registration."""


class RecoveryAction(Enum):
    """Result of checking whether drift recovery should proceed."""

    PROCEED = auto()  # Attempt recovery now
    BACKOFF = auto()  # In backoff period, skip this cycle
    EXHAUSTED = auto()  # Max attempts reached, mark as failed


@dataclass
class DriftRecoveryState:
    """Tracks drift recovery attempts for a single deployment."""

    attempts: int = 0
    last_attempt_at: datetime | None = None


class DriftRecoveryCache:
    """Manages drift recovery state for deployments.

    Handles tracking of recovery attempts, exponential backoff timing,
    and max retry limits for deployments whose backend resources were lost.
    """

    def __init__(self, max_attempts: int, base_delay_seconds: int, max_delay_seconds: int) -> None:
        """Initialize the drift recovery cache.

        Args:
            max_attempts: Maximum recovery attempts before giving up
            base_delay_seconds: Base delay for exponential backoff
            max_delay_seconds: Maximum delay cap for exponential backoff
        """
        self._states: dict[str, DriftRecoveryState] = {}
        self._max_attempts = max_attempts
        self._base_delay_seconds = base_delay_seconds
        self._max_delay_seconds = max_delay_seconds

    @property
    def max_attempts(self) -> int:
        """Maximum recovery attempts before giving up."""
        return self._max_attempts

    def add(self, deployment_id: str) -> None:
        """Add deployment to recovery tracking (idempotent).

        Creates a new DriftRecoveryState if not already present.
        Safe to call multiple times for the same deployment.
        """
        if deployment_id not in self._states:
            self._states[deployment_id] = DriftRecoveryState()

    def remove(self, deployment_id: str) -> None:
        """Remove deployment from recovery tracking.

        Called when deployment recovers successfully (reaches READY).
        Safe to call even if deployment is not being tracked.
        """
        self._states.pop(deployment_id, None)

    def should_recover(self, deployment_id: str) -> RecoveryAction:
        """Check if recovery should proceed for a deployment.

        Returns:
            RecoveryAction.PROCEED: Attempt recovery now
            RecoveryAction.BACKOFF: In backoff period, skip this cycle
            RecoveryAction.EXHAUSTED: Max attempts reached, should mark as failed
        """
        state = self._states.get(deployment_id)
        if state is None:
            return RecoveryAction.PROCEED

        # Check max attempts
        if state.attempts >= self._max_attempts:
            return RecoveryAction.EXHAUSTED

        # Check exponential backoff
        if state.last_attempt_at:
            backoff_seconds = min(
                self._base_delay_seconds * (2**state.attempts),
                self._max_delay_seconds,
            )
            elapsed = (datetime.now(timezone.utc) - state.last_attempt_at).total_seconds()
            if elapsed < backoff_seconds:
                return RecoveryAction.BACKOFF

        return RecoveryAction.PROCEED

    def add_attempt(self, deployment_id: str) -> int:
        """Record a recovery attempt.

        Increments the attempt counter and records the timestamp.
        Automatically adds state if not present.

        Returns:
            The new attempt count after incrementing.
        """
        self.add(deployment_id)
        state = self._states[deployment_id]
        state.attempts += 1
        state.last_attempt_at = datetime.now(timezone.utc)
        return state.attempts

    def get_attempts(self, deployment_id: str) -> int:
        """Get current attempt count for a deployment."""
        state = self._states.get(deployment_id)
        return state.attempts if state else 0


class ModelDeploymentReconciler:
    """
    Handles reconciliation of model deployments with their backing service infrastructure.

    This class manages the lifecycle of ModelDeployment objects by coordinating with
    service backends and managing associated ModelProvider resources.
    """

    def __init__(
        self,
        client: AsyncNemoClient,
        backend_registry: BackendRegistry,
        controller_config: ControllerConfig,
        entity_cache: ModelEntityCache,
        emit_heartbeat: Callable[[], None],
    ) -> None:
        """Initialize the deployment reconciler.

        Args:
            client: Typed platform client for Models API interactions
            backend_registry: Registry of available service backends
            controller_config: Controller configuration containing deployment settings
            entity_cache: Stages model updates for retry across reconciliation passes
            emit_heartbeat: Called as each unit of work finishes so a long pass is
                distinguishable from a stalled one
        """
        self._client = client
        self._models_client = AsyncModelsClient.from_client(client)
        self._backend_registry = backend_registry
        self._controller_config = controller_config
        self._entity_cache = entity_cache
        self._emit_heartbeat = emit_heartbeat
        self._drift_recovery_cache = DriftRecoveryCache(
            max_attempts=controller_config.drift_recovery_max_attempts,
            base_delay_seconds=controller_config.drift_recovery_base_delay_seconds,
            max_delay_seconds=controller_config.drift_recovery_max_delay_seconds,
        )

    def get_service_backend(self) -> ServiceBackend:
        """Get the service backend.

        Currently only one backend (docker or k8s) is enabled at a time. In the future,
        when multiple backends can run in parallel, this may take a deployment id and
        return the backend responsible for that deployment.
        """
        return self._backend_registry.get_backend()

    async def _update_deployment_status(
        self,
        deployment: ModelDeployment,
        *,
        status: ModelDeploymentStatus,
        status_message: str = "",
        provider: ModelProvider | None = None,
    ) -> ModelDeployment:
        """Write a controller-owned deployment status update via the typed Models client."""
        return (
            await self._models_client.update_deployment_status(
                name=deployment.name,
                workspace=deployment.workspace,
                body=UpdateModelDeploymentStatusRequest(
                    status=status,
                    status_message=status_message,
                    model_provider_id=f"{provider.workspace}/{provider.name}" if provider else None,
                    model_provider_uid=provider.id if provider else None,
                ),
                query_params={"version": str(deployment.entity_version)},
            )
        ).data()

    async def reconcile_deployments(self, deployment_contexts: list[ModelContext]) -> None:
        """Process deployments and reconcile their state with backends.

        Maps deployment status to the appropriate backend function and reconciles each deployment.
        Uses pre-fetched data from ModelContext to avoid repeated retrieval calls.

        Args:
            deployment_contexts: List of deployment contexts with pre-fetched related data
        """
        for ctx in deployment_contexts:
            deployment = ctx.model_deployment
            if deployment is None:
                logger.warning("Skipping deployment reconciliation for context with no model_deployment")
                self._emit_heartbeat()
                continue
            model_deployment_id = f"{deployment.workspace}/{deployment.name}"
            try:
                backend = self.get_service_backend()

                match deployment.status:
                    case ModelDeploymentStatus.CREATED:
                        # Lambda needed to bind ctx (the reconcile context bundles
                        # the deployment, config, and model entity).
                        await self._reconcile_individual_deployment(
                            deployment,
                            lambda _dep, _ctx=ctx: backend.create_model_deployment(_ctx),
                            "create",
                            existing_provider=ctx.model_provider,
                        )
                    case ModelDeploymentStatus.PENDING | ModelDeploymentStatus.READY | ModelDeploymentStatus.UNKNOWN:
                        # Check status and handle drift/backend issues. The ctx
                        # carries the config + entity so backends that advance
                        # creation in the status path (k8s vLLM) can compile the
                        # serving objects.
                        status_update = await backend.get_model_deployment_status(ctx)

                        if status_update.status == ModelDeploymentStatus.LOST:
                            # Drift detected - attempt recovery
                            await self._handle_drift_recovery(deployment, ctx, backend)
                            continue
                        elif status_update.status == ModelDeploymentStatus.UNKNOWN:
                            # Backend communication failure - track attempts, eventually error out
                            await self._handle_unknown_status(deployment, status_update)
                            continue
                        elif status_update.status in (ModelDeploymentStatus.READY, ModelDeploymentStatus.ERROR):
                            # Clear recovery state - deployment is healthy or in terminal state
                            self._drift_recovery_cache.remove(model_deployment_id)

                        # Process the status update. ``status_update`` is already
                        # fetched above, so ``_reconcile_individual_deployment``
                        # won't invoke this callable; it's passed only for the
                        # generic signature (bind ctx for type consistency).
                        action = "check status of" if deployment.status == ModelDeploymentStatus.PENDING else "monitor"
                        await self._reconcile_individual_deployment(
                            deployment,
                            lambda _dep, _ctx=ctx: backend.get_model_deployment_status(_ctx),
                            action,
                            existing_provider=ctx.model_provider,
                            status_update=status_update,
                        )
                    case ModelDeploymentStatus.DELETING:
                        await self._reconcile_individual_deployment(
                            deployment,
                            lambda d: backend.delete_model_deployment(
                                d.workspace,
                                d.name,
                                deleting_elapsed_seconds=deleting_elapsed_seconds(d),
                            ),
                            "delete",
                            existing_provider=ctx.model_provider,
                        )
                    case ModelDeploymentStatus.DELETED:
                        # Check if deployment has been in DELETED state long enough to hard-delete
                        await self._handle_deleted_deployment(deployment)
            except Exception as e:
                logger.exception(f"Error processing deployment {model_deployment_id}: {e}")
            finally:
                self._emit_heartbeat()

    async def reconcile_orphans(self, known_deployment_ids: set[str]) -> None:
        """Delete backend deployments that are not in the known set (orphans).

        Uses the same backend as reconcile_deployments (via get_service_backend).
        Lists managed deployment names, diffs against known_deployment_ids, and deletes any
        that exist on the backend but not in the API-backed set.

        Args:
            known_deployment_ids: Set of "workspace/name" from retrieve_non_terminal_deployments().
        """
        backend = self.get_service_backend()
        try:
            backend_names = await backend.list_managed_deployment_names()
        except Exception as e:
            logger.warning("Error listing managed deployments for orphan reconciliation: %s", e, exc_info=True)
            return
        orphans = set(backend_names) - known_deployment_ids
        for deployment_id in orphans:
            try:
                ref = parse_entity_ref(deployment_id)
            except ValueError:
                logger.warning("Invalid deployment id from backend: %r, skipping", deployment_id)
                continue
            workspace, name = ref.workspace, ref.name
            try:
                logger.info("Deleting orphan deployment %s", deployment_id)
                await backend.delete_model_deployment(workspace, name)
            except Exception as e:
                logger.warning(
                    "Failed to delete orphan %s: %s",
                    deployment_id,
                    e,
                    exc_info=True,
                )
            finally:
                self._emit_heartbeat()

    async def gc_error_deployments(self, error_deployments: list[ModelDeployment]) -> None:
        """Garbage-collect backend resources for ERROR deployments past their TTL.

        Queries each deployment's updated_at timestamp and compares against
        the configured error_deployment_ttl_seconds. Deployments past the TTL
        have their backend resources deleted and are transitioned to DELETING,
        which feeds into the normal DELETING -> DELETED -> hard-delete flow.

        Args:
            error_deployments: List of deployments currently in ERROR state
        """
        ttl_seconds = self._controller_config.error_deployment_ttl_seconds
        grace_period = timedelta(seconds=ttl_seconds)
        current_time = datetime.now(timezone.utc)
        backend = self.get_service_backend()

        for deployment in error_deployments:
            deployment_id = f"{deployment.workspace}/{deployment.name}"
            try:
                updated_at = deployment.updated_at
                if updated_at is None:
                    logger.warning(
                        "ERROR deployment has no updated_at, skipping GC",
                        extra={"deployment": deployment_id},
                    )
                    continue

                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)

                time_in_error = current_time - updated_at

                if time_in_error < grace_period:
                    remaining = (grace_period - time_in_error).total_seconds()
                    logger.debug(
                        "ERROR deployment not yet past GC TTL",
                        extra={
                            "deployment": deployment_id,
                            "time_in_error_s": time_in_error.total_seconds(),
                            "remaining_s": remaining,
                        },
                    )
                    continue

                logger.info(
                    "Garbage collecting ERROR deployment past TTL",
                    extra={
                        "deployment": deployment_id,
                        "time_in_error_s": time_in_error.total_seconds(),
                        "ttl_s": ttl_seconds,
                    },
                )

                try:
                    await backend.delete_model_deployment(deployment.workspace, deployment.name)
                except Exception:
                    logger.warning(
                        "Backend delete failed during ERROR GC, proceeding with status transition",
                        extra={"deployment": deployment_id},
                        exc_info=True,
                    )

                provider_cleanup_failed = False
                try:
                    await self._delete_model_provider(deployment)
                except Exception:
                    provider_cleanup_failed = True
                    logger.warning(
                        "Provider cleanup failed during ERROR GC, proceeding with status transition",
                        extra={"deployment": deployment_id},
                        exc_info=True,
                    )

                original_message = deployment.status_message or ""
                gc_message = (
                    f"Backend resources garbage collected after "
                    f"{time_in_error.total_seconds():.0f}s in ERROR state "
                    f"(TTL: {ttl_seconds}s)."
                )
                if provider_cleanup_failed:
                    gc_message = f"{gc_message} Provider cleanup failed."
                if original_message:
                    gc_message = f"{gc_message} Original error: {original_message}"

                await self._update_deployment_status(
                    deployment,
                    status=ModelDeploymentStatus.DELETING,
                    status_message=gc_message,
                )

                logger.info(
                    "ERROR deployment transitioned to DELETING by GC",
                    extra={"deployment": deployment_id},
                )

            except Exception:
                logger.warning(
                    "Failed to garbage collect ERROR deployment",
                    extra={"deployment": deployment_id},
                    exc_info=True,
                )
            finally:
                self._emit_heartbeat()

    async def _reconcile_individual_deployment(
        self,
        deployment: ModelDeployment,
        backend_func: Callable[[ModelDeployment], Awaitable[DeploymentStatusUpdate]],
        action_description: str,
        existing_provider: Optional[ModelProvider] = None,
        status_update: Optional[DeploymentStatusUpdate] = None,
    ) -> None:
        """Generic reconciliation pattern for any deployment state.

        Args:
            deployment: The ModelDeployment to reconcile
            backend_func: A callable that takes deployment and returns DeploymentStatusUpdate
            action_description: Human-readable description of the action (e.g., "create", "delete")
            existing_provider: Optional pre-fetched ModelProvider to avoid retrieval
            status_update: Optional pre-fetched status update. If provided, skips calling backend_func.
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"

        logger.debug(
            f"Reconciling deployment {model_deployment_id} "
            f"(version: {deployment.entity_version}, status: {deployment.status}) - action: {action_description}"
        )

        provider: ModelProvider | None = None
        try:
            # Use pre-fetched status if provided, otherwise call the backend
            if status_update is None:
                status_update = await backend_func(deployment)

            status_msg = (
                f"Backend {action_description} status update for {model_deployment_id}: "
                f"{status_update.status} - {status_update.status_message}"
            )
            if (
                action_description == "monitor"
                and status_update.status == ModelDeploymentStatus.READY
                and not (status_update.status_message or "").strip()
            ):
                # DEBUG level for routine READY monitoring with nothing to report.
                logger.debug(status_msg)
            else:
                # INFO level in all other cases (create/delete/check status, non-READY, READY with a real message, etc.)
                logger.info(status_msg)

            provider = await self._reconcile_model_provider(deployment, status_update, existing_provider)

            if status_update.status == ModelDeploymentStatus.READY and provider is None:
                timed_out = status_update.pending_timeout_reached
                try:
                    await self._update_deployment_status(
                        deployment,
                        status=ModelDeploymentStatus.ERROR if timed_out else ModelDeploymentStatus.PENDING,
                        status_message=(
                            "Deployment timed out waiting for provider registration."
                            if timed_out
                            else "Could not register the deployment's model provider. Will retry."
                        ),
                    )
                except ConflictError as e:
                    logger.debug(f"Deployment status conflict: {e}")
                except Exception:
                    logger.exception("Failed to record provider registration status for %s", model_deployment_id)
                return

            await self._update_deployment_status(
                deployment,
                status=status_update.status,
                status_message=status_update.status_message,
                provider=provider,
            )

        except ConflictError as e:
            logger.debug(f"Deployment status conflict: {e}")
            return
        except Exception as e:
            if provider is not None and (
                isinstance(e, (NemoTransportError, NemoResponseValidationError))
                or isinstance(e, NemoHTTPError)
                and (e.status_code in (408, 429) or e.status_code >= 500)
            ):
                logger.warning("Could not record READY for %s. Will retry.", model_deployment_id, exc_info=True)
                return
            logger.exception(f"Failed to {action_description} deployment {model_deployment_id}: {e}")
            try:
                await self._update_deployment_status(
                    deployment,
                    status=ModelDeploymentStatus.ERROR,
                    status_message=f"Failed to {action_description} deployment {model_deployment_id}",
                )
            except ConflictError as e:
                logger.debug(f"Deployment status conflict: {e}")
                return
            except Exception as update_error:
                logger.exception(f"Failed to update deployment status to ERROR: {update_error}")

    async def _handle_drift_recovery(
        self,
        deployment: ModelDeployment,
        ctx: ModelContext,
        backend: ServiceBackend,
    ) -> None:
        """Handle drift recovery when backend returns LOST status.

        Attempts to recreate backend resources with exponential backoff.
        Sets deployment to ERROR after max attempts exceeded.

        Args:
            deployment: The ModelDeployment that needs recovery
            ctx: ModelContext containing pre-fetched config and entity
            backend: The ServiceBackend to use for recreation
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"
        cache = self._drift_recovery_cache
        max_attempts = cache.max_attempts

        # Ensure state is tracked
        cache.add(model_deployment_id)

        # Check if we should proceed with recovery
        match cache.should_recover(model_deployment_id):
            case RecoveryAction.EXHAUSTED:
                attempts = cache.get_attempts(model_deployment_id)
                logger.error(f"Drift recovery failed for {model_deployment_id} after {attempts} attempts")
                try:
                    await self._update_deployment_status(
                        deployment,
                        status=ModelDeploymentStatus.ERROR,
                        status_message=(
                            f"Drift recovery failed after {attempts} attempts. "
                            f"Backend resources could not be recreated. Manual intervention required."
                        ),
                    )
                except ConflictError as e:
                    logger.debug(f"Deployment status conflict: {e}")
                    return
                except Exception as e:
                    logger.exception(f"Failed to update deployment status to ERROR: {e}")
                return

            case RecoveryAction.BACKOFF:
                logger.debug(f"Drift recovery for {model_deployment_id} in backoff period, skipping this cycle")
                return

            case RecoveryAction.PROCEED:
                pass  # Continue to recovery attempt below

        # Record attempt and get the new count
        attempt_count = cache.add_attempt(model_deployment_id)
        logger.info(f"Attempting drift recovery for {model_deployment_id} (attempt {attempt_count}/{max_attempts})")

        try:
            # Call create_model_deployment to recreate resources
            status_update = await backend.create_model_deployment(ctx)

            # Build recovery message
            recovery_message = (
                f"Recovering deployment - backend resources were recreated "
                f"(attempt {attempt_count}/{max_attempts}). "
                f"{status_update.status_message}"
            )

            await self._update_deployment_status(
                deployment,
                status=status_update.status,
                status_message=recovery_message,
            )

            logger.debug(f"Drift recovery initiated for {model_deployment_id}, status: {status_update.status}")

        except ConflictError as e:
            logger.debug(f"Deployment status conflict: {e}")
            return

        except Exception as e:
            logger.exception(f"Error during drift recovery for {model_deployment_id}: {e}")
            # Update status to PENDING with error info for visibility, but don't set ERROR
            # The next cycle will retry (respecting backoff) and can detect if recovery succeeded
            try:
                await self._update_deployment_status(
                    deployment,
                    status=ModelDeploymentStatus.PENDING,
                    status_message=f"Recovery attempt {attempt_count}/{max_attempts} failed: {e}. Will retry.",
                )
            except Exception:
                pass  # Best effort - don't fail if status update fails

    async def _handle_unknown_status(
        self,
        deployment: ModelDeployment,
        status_update: DeploymentStatusUpdate,
    ) -> None:
        """Handle UNKNOWN status when backend cannot determine deployment state.

        This typically occurs when the backend (e.g., Docker, K8s) is temporarily
        unavailable. Uses the same retry tracking as drift recovery to eventually
        transition to ERROR if the issue persists.

        Args:
            deployment: The ModelDeployment with unknown status
            status_update: The status update from the backend containing error details
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"
        cache = self._drift_recovery_cache
        max_attempts = cache.max_attempts

        # Ensure state is tracked
        cache.add(model_deployment_id)

        # Check if we should proceed or if we've exhausted retries
        match cache.should_recover(model_deployment_id):
            case RecoveryAction.EXHAUSTED:
                attempts = cache.get_attempts(model_deployment_id)
                logger.error(f"Backend communication failed for {model_deployment_id} after {attempts} attempts")
                try:
                    await self._update_deployment_status(
                        deployment,
                        status=ModelDeploymentStatus.ERROR,
                        status_message=(
                            f"Unable to communicate with backend after {attempts} attempts. "
                            f"Last error: {status_update.status_message}. Manual intervention required."
                        ),
                    )
                except ConflictError as e:
                    logger.debug(f"Deployment status conflict: {e}")
                    return
                except Exception as e:
                    logger.exception(f"Failed to update deployment status to ERROR: {e}")
                return

            case RecoveryAction.BACKOFF:
                logger.debug(f"Backend check for {model_deployment_id} in backoff period, skipping this cycle")
                return

            case RecoveryAction.PROCEED:
                pass  # Continue to update status below

        # Record attempt and update status with visibility
        attempt_count = cache.add_attempt(model_deployment_id)
        logger.warning(
            f"Backend returned UNKNOWN for {model_deployment_id} "
            f"(attempt {attempt_count}/{max_attempts}): {status_update.status_message}"
        )

        try:
            await self._update_deployment_status(
                deployment,
                status=ModelDeploymentStatus.UNKNOWN,
                status_message=(
                    f"Unable to determine deployment status (attempt {attempt_count}/{max_attempts}). "
                    f"{status_update.status_message}"
                ),
            )
        except ConflictError as e:
            logger.debug(f"Deployment status conflict: {e}")
            return
        except Exception as e:
            logger.exception(f"Failed to update deployment status: {e}")

    async def _reconcile_model_provider(
        self,
        deployment: ModelDeployment,
        status_update: DeploymentStatusUpdate,
        existing_provider: Optional[ModelProvider] = None,
    ) -> ModelProvider | None:
        """Manage ModelProvider lifecycle based on ModelDeployment status changes.

        Args:
            deployment: The ModelDeployment object
            status_update: The status update from the backend, containing status and host_url
            existing_provider: Optional pre-fetched ModelProvider to avoid retrieval

        Returns:
            The linked provider when available.
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"

        if status_update.status in (ModelDeploymentStatus.DELETING, ModelDeploymentStatus.DELETED):
            await self._delete_model_provider(deployment)
            return None

        try:
            if status_update.status == ModelDeploymentStatus.READY:
                return await self._ensure_model_provider(
                    deployment,
                    status_update.host_url,
                    existing_provider,
                    api_key_secret_name=status_update.api_key_secret_name,
                )
            return None
        except Exception:
            logger.warning("Failed to register model provider for %s", model_deployment_id, exc_info=True)
            return None

    def _provider_write_client(self, deployment: ModelDeployment, secret_name: str | None) -> AsyncModelsClient:
        """Authorize Secret-backed provider writes as the account that requested the deployment."""
        if not secret_name or not get_auth_config().enabled:
            return self._models_client

        context = deployment.auth_context
        if context is None or not context.principal_id:
            raise PermissionError("Secret-backed provider registration requires a deployment identity")
        principal = AuthContext.model_validate(context.model_dump()).to_principal()
        subject = principal.effective_principal
        if (
            not subject.id
            or subject.caller_kind == "service_principal"
            or (principal.is_delegated and principal.caller_kind != "service_principal")
        ):
            raise PermissionError("Invalid deployment identity for Secret-backed provider registration")

        client = get_async_nemo_client(
            as_service="models", internal=True, on_behalf_of=subject, http_client=self._client.http_client
        )
        return AsyncModelsClient.from_client(client)

    @staticmethod
    def _provider_serves_deployment(deployment: ModelDeployment, provider: ModelProvider) -> bool:
        if provider.workspace != deployment.workspace or not provider.model_deployment_id:
            return False
        if provider.model_deployment_uid is not None and provider.model_deployment_uid != deployment.id:
            return False
        try:
            association = parse_entity_ref(provider.model_deployment_id, default_workspace=provider.workspace)
        except ValueError:
            return False
        return (association.workspace, association.name) == (deployment.workspace, deployment.name)

    def _provider_matches_deployment(self, deployment: ModelDeployment, provider: ModelProvider) -> bool:
        if deployment.model_provider_uid:
            linked = provider.id == deployment.model_provider_uid
        else:
            linked = f"{provider.workspace}/{provider.name}" == deployment.model_provider_id
        return linked and self._provider_serves_deployment(deployment, provider)

    async def find_deployment_provider(self, deployment: ModelDeployment) -> ModelProvider | None:
        """Read the authoritative provider, using the exact name only for legacy deployments."""
        try:
            if deployment.model_provider_uid:
                provider = (
                    await self._models_client.get_provider_by_id(
                        workspace=deployment.workspace, provider_id=deployment.model_provider_uid
                    )
                ).data()
            elif deployment.model_provider_id:
                ref = parse_entity_ref(deployment.model_provider_id)
                if ref.workspace != deployment.workspace:
                    return None
                provider = (await self._models_client.get_provider(workspace=ref.workspace, name=ref.name)).data()
            else:
                return None
        except (NotFoundError, ValueError):
            return None

        return provider if self._provider_matches_deployment(deployment, provider) else None

    async def _ensure_model_provider(
        self,
        deployment: ModelDeployment,
        host_url: Optional[str],
        existing_provider: Optional[ModelProvider] = None,
        *,
        api_key_secret_name: Optional[str] = None,
    ) -> ModelProvider | None:
        """Ensure a ModelProvider exists for the deployment.

        Args:
            deployment: The ModelDeployment object
            host_url: The host URL provided by the backend for reaching the deployment
            existing_provider: Optional pre-fetched ModelProvider to avoid retrieval
            api_key_secret_name: Secret with the token the host requires, when the backend reports one

        Returns:
            The existing or newly created provider.
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"

        if not host_url:
            logger.warning(
                f"No host_url provided for deployment {model_deployment_id}, skipping ModelProvider creation"
            )
            return None

        if existing_provider is None or not self._provider_matches_deployment(deployment, existing_provider):
            existing_provider = await self.find_deployment_provider(deployment)

        if existing_provider is None and not api_key_secret_name and get_auth_config().enabled:
            # Look for a retained Secret on the stale link before creating a keyless provider.
            try:
                stale_provider = None
                if deployment.model_provider_uid:
                    stale_provider = (
                        await self._models_client.get_provider_by_id(
                            workspace=deployment.workspace, provider_id=deployment.model_provider_uid
                        )
                    ).data()
                elif deployment.model_provider_id:
                    ref = parse_entity_ref(deployment.model_provider_id)
                    if ref.workspace == deployment.workspace:
                        stale_provider = (
                            await self._models_client.get_provider(name=ref.name, workspace=ref.workspace)
                        ).data()
                retained_secret = stale_provider.http_config.api_key_secret_name if stale_provider else None
            except (NotFoundError, ValueError):
                retained_secret = None
            if retained_secret:
                raise ProviderRegistrationError("Cannot retain a Secret without a provider linked to the deployment")

        if existing_provider is not None:
            try:
                current = existing_provider.http_config
            except ValueError:
                logger.warning(
                    "Cannot use linked ModelProvider %s for %s as an HTTP provider; will create a new one",
                    deployment.model_provider_id,
                    model_deployment_id,
                )
            else:
                return await self._update_http_provider(
                    deployment, existing_provider, current, host_url, api_key_secret_name
                )

        if not deployment.id:
            raise ProviderRegistrationError("Deployment ID is required to register a provider")
        suffix = deployment.id
        if deployment.model_provider_uid:
            suffix += f"_{deployment.model_provider_uid}"
        elif deployment.model_provider_id:
            suffix += "_replacement"
        provider_workspace = deployment.workspace
        max_name_length = MAX_LENGTH_255 - len(provider_workspace) - 1
        prefix_length = max_name_length - len(suffix) - 1
        fallback_name = f"{deployment.name[:prefix_length]}_{suffix}" if prefix_length >= 0 else None
        # Check the fallback first in case the default name became free after an interrupted write.
        provider_name = deployment.name if len(deployment.name) <= max_name_length else None
        for name in (fallback_name, provider_name):
            if name is None:
                continue
            try:
                recovered = (await self._models_client.get_provider(name=name, workspace=provider_workspace)).data()
            except NotFoundError:
                continue
            if name == provider_name:
                provider_name = None
            if (
                recovered.name == name
                and recovered.model_deployment_uid == deployment.id
                and self._provider_serves_deployment(deployment, recovered)
            ):
                try:
                    current = recovered.http_config
                except ValueError:
                    if name == fallback_name:
                        raise
                    continue
                return await self._update_http_provider(
                    deployment, recovered, current, host_url, api_key_secret_name, recovered=True
                )
            if name == fallback_name:
                raise ProviderRegistrationError("Registration name is occupied by a provider for another deployment")

        provider_name = provider_name or fallback_name
        if provider_name is None:
            raise ProviderRegistrationError("Deployment reference is too long to register a provider")

        client = self._provider_write_client(deployment, api_key_secret_name)
        created = (
            await client.create_provider(
                workspace=provider_workspace,
                body=CreateModelProviderRequest(
                    name=provider_name,
                    host_url=host_url,
                    api_key_secret_name=api_key_secret_name,
                    description=f"Auto-created provider for deployment {deployment.name}",
                    project=deployment.project,
                    model_deployment_id=model_deployment_id,
                    model_deployment_uid=deployment.id,
                    status=ModelProviderStatus.READY,
                ),
            )
        ).data()
        if not created.id:
            raise ProviderRegistrationError("Created deployment provider is missing its ID")
        logger.info("Created ModelProvider %s for %s", created.id, model_deployment_id)
        return created

    async def _update_http_provider(
        self,
        deployment: ModelDeployment,
        provider: ModelProvider,
        current: GenericHTTPBackendConfig,
        host_url: str,
        api_key_secret_name: str | None,
        *,
        recovered: bool = False,
    ) -> ModelProvider:
        if not provider.id:
            raise ProviderRegistrationError("Deployment provider is missing its ID")
        secret_name = api_key_secret_name or current.api_key_secret_name
        # A recovered Secret-backed provider must be authorized as the deployment account.
        if current.host_url != host_url or secret_name != current.api_key_secret_name or (recovered and secret_name):
            if provider.db_version is None:
                raise ProviderRegistrationError("A provider revision is required for a patch")
            request = (
                PatchModelProviderRequest(host_url=host_url, api_key_secret_name=secret_name)
                if secret_name != current.api_key_secret_name
                else PatchModelProviderRequest(host_url=host_url)
            )
            client = self._provider_write_client(deployment, secret_name)
            await client.patch_provider(
                provider_id=provider.id,
                workspace=deployment.workspace,
                query_params={"expected_db_version": provider.db_version},
                body=request,
            )
        return provider

    async def _delete_model_provider(self, deployment: ModelDeployment) -> None:
        provider = await self.find_deployment_provider(deployment)
        if provider is None:
            return
        if not provider.id or provider.db_version is None:
            raise ProviderRegistrationError("Cannot delete a deployment provider without its ID and revision")
        try:
            await self._models_client.delete_provider_by_id(
                workspace=deployment.workspace,
                provider_id=provider.id,
                query_params={"expected_db_version": provider.db_version},
            )
        except NotFoundError:
            logger.debug("Deployment provider %s was already deleted", provider.id)
            return

        # Keep the links observed before deletion so a failed update can be retried.
        for served_model in provider.served_models or ():
            try:
                model = parse_entity_ref(served_model.model_entity_id)
            except ValueError:
                continue
            self._entity_cache.stage_provider_unlink(
                model.workspace, model.name, f"{provider.workspace}/{provider.name}"
            )

    async def _handle_deleted_deployment(self, deployment: ModelDeployment) -> None:
        """Handle DELETED deployments by hard-deleting them after the grace period.

        Args:
            deployment: The ModelDeployment in DELETED state
        """
        model_deployment_id = f"{deployment.workspace}/{deployment.name}"

        # Check if deployment has been DELETED long enough to remove from database
        current_time = datetime.now(timezone.utc)

        # Ensure updated_at is timezone-aware (if naive, assume UTC)
        updated_at = deployment.updated_at
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)

        time_since_deletion = current_time - updated_at
        grace_period = timedelta(seconds=self._controller_config.model_deployment_garbage_collection_ttl_seconds)

        if time_since_deletion >= grace_period:
            logger.info(
                f"Deployment {model_deployment_id} (version {deployment.entity_version}) has been DELETED "
                f"for {time_since_deletion.total_seconds():.0f}s (grace period: {self._controller_config.model_deployment_garbage_collection_ttl_seconds}s), "
                "hard-deleting from database"
            )
            try:
                # Hard-delete this specific version by calling the delete API again on a DELETED deployment
                await self._models_client.delete_deployment_version(
                    name=str(deployment.entity_version),  # version number
                    workspace=deployment.workspace,  # workspace
                    deployment=deployment.name,  # deployment name
                )
                logger.info(
                    f"Successfully hard-deleted deployment {model_deployment_id} version {deployment.entity_version}"
                )
            except NotFoundError:
                logger.debug(f"Deployment {model_deployment_id} already removed from database")
            except Exception as e:
                logger.exception(f"Failed to hard-delete deployment {model_deployment_id}: {e}")
        else:
            remaining_time = (grace_period - time_since_deletion).total_seconds()
            logger.debug(
                f"Deployment {model_deployment_id} (version {deployment.entity_version}) has been DELETED "
                f"for {time_since_deletion.total_seconds():.0f}s, will hard-delete in {remaining_time:.0f}s"
            )
