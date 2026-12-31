# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve OpenShell credential requests using secrets stored in Helix."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Literal, NotRequired, TypedDict

import grpc
from google.protobuf.message import Message
from nemo_deployments_plugin.entities import Deployment
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nemo_helix_plugin.iam.types import AuthzRequest
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.openshell.types import PLATFORM_ACCESS_EXPIRY_MARGIN_SECONDS, GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.owned import AsyncOpenShellSecretsClient, OpenShellBindingRead
from openshell._proto import credential_driver_pb2 as driver_pb
from openshell._proto import credential_driver_pb2_grpc as driver_grpc  # ty: ignore[unresolved-import]
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from . import wire
from .delegated_access import DelegatedAccessExchange
from .owned import OWNED_HANDLE_PREFIX, OwnedCredentials
from .registry import Binding, BindingRegistry, ProviderOwner
from .tickets import RegistrationDenied

DRIVER_NAME = "nemo"
CAPABILITY = "openshell.credentials.contract"

logger = logging.getLogger(__name__)

OwnerKind = Literal["provider", "sandbox-ssh", "sandbox-instance", "workspace-secret"]

# OpenShell's SecretOwner::legacy_scope sends non-provider owners as
# provider="<kind>-<id>", provider_id="<id>" and one fixed credential key.
OWNER_KIND_CREDENTIAL_KEYS: dict[OwnerKind, str] = {
    "sandbox-ssh": "SSH_HOST_PRIVATE_KEY",
    "sandbox-instance": "SHARED_INSTANCE_LAUNCH_MATERIAL",
    "workspace-secret": "value",
}

UNSUPPORTED_WORKSPACE_SECRET = (
    "OpenShell workspace secrets are not supported by the NeMo credential driver; "
    "use Helix-managed renewal (renewal_mode: helix) instead of OpenShell-native refresh."
)


class UnsupportedOwnerKind(Exception):
    """An OpenShell owner kind whose values this driver deliberately does not store or resolve."""


class Handle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    driver: str = DRIVER_NAME
    handle: str = ""
    metadata: dict[str, str] = Field(default_factory=dict)

    def identifier(self) -> str:
        if self.driver != DRIVER_NAME or not self.handle or self.metadata:
            raise RegistrationDenied("Invalid credential handle.")
        return self.handle


class StoreRequest(ProviderOwner):
    value: SecretStr
    existing_handle: Handle | None = None
    object_id: str = ""


class LookupRequest(ProviderOwner):
    handle: Handle
    request_id: str = ""


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credentials: list[LookupRequest] = Field(min_length=1, max_length=32)


class ResolvedCredential(TypedDict):
    request_id: str
    value: str
    expiration_time: NotRequired[str]


def claimed_owner_kind(provider: str) -> OwnerKind:
    """Name the owner kind a provider field claims, without validating its shape."""
    return next((kind for kind in OWNER_KIND_CREDENTIAL_KEYS if provider.startswith(f"{kind}-")), "provider")


def owner_kind(owner: ProviderOwner) -> OwnerKind:
    """Classify an owner sent by OpenShell 0.1.6 through 0.1.12 and validate internal owner shapes."""
    kind = claimed_owner_kind(owner.provider)
    if kind == "provider":
        return kind
    if owner.provider != f"{kind}-{owner.provider_id}" or owner.credential_key != OWNER_KIND_CREDENTIAL_KEYS[kind]:
        raise RegistrationDenied("Invalid internal credential owner.")
    if kind == "workspace-secret":
        raise UnsupportedOwnerKind(UNSUPPORTED_WORKSPACE_SECRET)
    return kind


def request_owner_kinds(raw: dict[str, Any]) -> str:
    """Summarize the owner kinds a raw request claims, for logs that must not carry values."""
    items = raw.get("credentials", [raw])
    kinds = {
        claimed_owner_kind(item["provider"])
        for item in items
        if isinstance(item, dict) and isinstance(item.get("provider"), str)
    }
    return ",".join(sorted(kinds)) or "none"


def validation_reason(exc: ValidationError) -> str:
    """Name the failing fields and error types; pydantic messages can echo secret input."""
    fields = sorted(
        {
            f"{'.'.join(str(part) for part in error['loc']) or 'request'} ({error['type']})"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        }
    )
    return f"Invalid credential request: {', '.join(fields)}."


class CredentialDriver(driver_grpc.CredentialDriverServicer):
    """Resolve provider references and store OpenShell's own keys in Helix Secrets.

    Provider registrations retain their workload and creator authorization checks;
    deleting a reference leaves the user's secret intact. OpenShell's internal
    owners store values in a private workspace until the gateway deletes them.
    """

    def __init__(
        self,
        registry: BindingRegistry,
        secrets_client: AsyncSecretsClient,
        *,
        cache_lifetime: int = 300,
        auth_enabled: bool = True,
        clock: Callable[[], float] = time.time,
        owned: OwnedCredentials | None = None,
        delegated_access: DelegatedAccessExchange | None = None,
    ) -> None:
        if not 1 <= cache_lifetime <= 3600:
            raise ValueError("Credential cache lifetime must be between 1 and 3600 seconds.")
        self.registry = registry
        self.secrets_client = secrets_client
        self.openshell_secrets_client = AsyncOpenShellSecretsClient.from_client(secrets_client)
        self.cache_lifetime = cache_lifetime
        self.auth_enabled = auth_enabled
        self.clock = clock
        self.owned = owned
        self.delegated_access = delegated_access

    def _owned_credentials(self) -> OwnedCredentials:
        if self.owned is None:
            raise RegistrationDenied("Internal credential storage is not configured.")
        return self.owned

    def _require_auth_mode(self, principal_id: str | None) -> None:
        if self.auth_enabled != (principal_id is not None):
            raise RegistrationDenied("Binding authentication mode does not match this driver.")

    async def _require_creator_access(self, principal_id: str | None, workspace: str) -> None:
        if principal_id is None:
            return  # Explicit auth-disabled bindings do not query the PDP.
        if principal_id.startswith("service:"):
            raise RegistrationDenied("A binding requires a user or service-account creator.")
        response = await AsyncIAMClient.from_client(self.secrets_client).evaluate_authorization(
            entrypoint="has_permissions",
            body=AuthzRequest(
                input={
                    "principal_id": principal_id,
                    "workspace": workspace,
                    "permissions": ["secrets.read"],
                }
            ),
        )
        if response.data().result.get("allowed") is not True:
            raise RegistrationDenied("The workload creator cannot use this secret.")

    async def _delegated_access_token(self, proof: str) -> tuple[str, int]:
        """Exchange a workload proof; the value expires shortly before the token does.

        The cache lifetime does not apply. It bounds how long a rotated secret
        stays in use, and a token cannot be rotated. The controller schedules
        renewal from the token's lifetime, so a shorter lease here would lapse.
        """
        if self.delegated_access is None or not self.auth_enabled:
            raise RegistrationDenied("Delegated Helix access is not configured for this driver.")
        token = await self.delegated_access.access_token(proof)
        deadline = token.expires_at - PLATFORM_ACCESS_EXPIRY_MARGIN_SECONDS
        if deadline <= int(self.clock()):
            raise RegistrationDenied("Delegated Helix access token expires too soon to serve.")
        return token.value, deadline

    async def _require_active_workload(self, workload: GatewayWorkload | None) -> None:
        if workload is None:
            return  # Standalone tickets retain their bounded binding lifetime.
        if workload.kind == "job":
            if not workload.attempt_id or not workload.step_name:
                raise RegistrationDenied("Missing job execution identity.")
            jobs = AsyncJobsClient.from_client(self.secrets_client)
            job = (await jobs.get_job(workspace=workload.workspace, name=workload.name)).data()
            step = (await jobs.get_job_step(workspace=workload.workspace, job=job.id, name=workload.step_name)).data()
            active = {"created", "pending", "active"}
            if (
                step.id != workload.id
                or job.attempt_id != workload.attempt_id
                or step.attempt_id != workload.attempt_id
                or job.status not in active
                or step.status not in active
            ):
                raise RegistrationDenied("Job execution is no longer active.")
        else:
            entities = NemoEntitiesClient(AsyncEntitiesClient.from_client(self.secrets_client))
            try:
                deployment = await entities.get(Deployment, workload.name, workspace=workload.workspace)
            except NemoEntityNotFoundError:
                raise RegistrationDenied("Deployment no longer exists.") from None
            if (
                deployment.id != workload.id
                or deployment.desired_state != "READY"
                or deployment.status
                not in {
                    "PENDING",
                    "STARTING",
                    "READY",
                    "LOST",
                }
            ):
                raise RegistrationDenied("Deployment is no longer active.")

    async def dispatch[Response: Message](
        self, method: str, request: Message, context: grpc.aio.ServicerContext, response_type: type[Response]
    ) -> Response:
        # Logs and gRPC details carry only constant reasons, field names, HTTP
        # status codes and exception class names: never request values,
        # tickets, token-bearing HTTP errors, database paths, or exception reprs.
        raw: dict[str, Any] = {}
        try:
            raw = wire.data(request)
            response = await self._dispatch(method, raw)
            if not isinstance(response, response_type):
                raise TypeError(f"{method} built {type(response).__name__}")
            return response
        except UnsupportedOwnerKind as exc:
            code, reason, details = grpc.StatusCode.FAILED_PRECONDITION, str(exc), str(exc)
        except RegistrationDenied as exc:
            code, reason = grpc.StatusCode.PERMISSION_DENIED, str(exc)
            details = f"Credential binding request denied: {reason}"
        except ValidationError as exc:
            code, reason = grpc.StatusCode.PERMISSION_DENIED, validation_reason(exc)
            details = f"Credential binding request denied: {reason}"
        except NemoHTTPError as exc:
            code = (
                grpc.StatusCode.PERMISSION_DENIED if exc.status_code in (401, 403, 404) else grpc.StatusCode.UNAVAILABLE
            )
            reason = details = f"NeMo secret access failed with HTTP {exc.status_code}."
        except (NemoTransportError, SQLAlchemyError, OSError, TimeoutError) as exc:
            code, details = grpc.StatusCode.UNAVAILABLE, "Credential backend unavailable."
            reason = f"{details} ({type(exc).__name__})"
        except Exception as exc:
            code, details = grpc.StatusCode.INTERNAL, "Credential driver failed."
            reason = f"{details} ({type(exc).__name__})"
        logger.warning(
            "Credential driver %s failed with %s for owner kind %s: %s",
            method,
            code.name,
            request_owner_kinds(raw),
            reason,
        )
        await context.abort(code, details)
        raise RuntimeError("gRPC abort did not terminate the request")

    async def _dispatch(self, method: str, raw: dict[str, Any]) -> Message:
        if method == "GetCapabilities":
            gateway = raw.get("gateway", {})
            if (
                gateway.get("protocol_version", {}).get("major") != 1
                or CAPABILITY not in gateway.get("supported_capabilities", [])
                or set(gateway.get("required_capabilities", [])) - {CAPABILITY}
            ):
                raise RegistrationDenied("Incompatible gateway credential protocol.")
            return wire.message(
                "GetCredentialDriverCapabilitiesResponse",
                {
                    "driver_name": DRIVER_NAME,
                    "backend_kind": "nemo-secrets",
                    "supports_expires_at": True,
                    "extension": {
                        "protocol_version": {"major": 1},
                        "implementation_name": "nemo-helix/credential-driver",
                        "implementation_version": "experimental-v1",
                        "supported_capabilities": [CAPABILITY],
                        "required_capabilities": [CAPABILITY],
                    },
                },
            )
        if method == "StoreCredential":
            request = StoreRequest.model_validate(raw)
            owner = ProviderOwner.model_validate(request.model_dump(include=ProviderOwner.model_fields.keys()))
            existing_handle = request.existing_handle.identifier() if request.existing_handle else ""
            if owner_kind(owner) != "provider":
                async with asyncio.timeout(15):
                    handle = await self._owned_credentials().store(
                        owner, request.value, object_id=request.object_id, existing_handle=existing_handle
                    )
            else:
                claims = self.registry.tickets.verify(request.value)
                self._require_auth_mode(claims.principal_id)
                if self.auth_enabled and claims.workload is None:
                    raise RegistrationDenied("An authenticated binding requires a live workload.")
                if claims.workload_proof is not None:
                    # Fail provisioning rather than the workload's first Helix call.
                    if self.delegated_access is None:
                        raise RegistrationDenied("Delegated Helix access is not configured for this driver.")
                    async with asyncio.timeout(15):
                        await self.delegated_access.require_available()
                handle = await asyncio.to_thread(
                    self.registry.register,
                    owner,
                    request.value,
                    object_id=request.object_id,
                    existing_handle=existing_handle,
                )
            return wire.message("StoreCredentialResponse", {"handle": {"driver": DRIVER_NAME, "handle": handle}})
        if method == "DeleteCredential":
            request = LookupRequest.model_validate(raw)
            owner = ProviderOwner.model_validate(request.model_dump(include=ProviderOwner.model_fields.keys()))
            handle = request.handle.identifier()
            if handle.startswith(OWNED_HANDLE_PREFIX):
                async with asyncio.timeout(15):
                    await self._owned_credentials().delete(owner, handle)
            else:
                await asyncio.to_thread(self.registry.delete, owner, handle)
            return wire.message("DeleteCredentialResponse")
        if method == "ResolveCredentials":
            requests = ResolveRequest.model_validate(raw).credentials
            ids = [item.request_id for item in requests]
            if not all(ids) or len(set(ids)) != len(ids):
                raise RegistrationDenied("Invalid batch request identities.")
            # Validate every binding before making any Secrets API calls.
            bindings: list[Binding | None] = []
            for item in requests:
                owner = ProviderOwner.model_validate(item.model_dump(include=ProviderOwner.model_fields.keys()))
                owner_kind(owner)  # Rejects malformed or unsupported owners before any lookup.
                handle = item.handle.identifier()
                if handle.startswith(OWNED_HANDLE_PREFIX):
                    await asyncio.to_thread(self._owned_credentials().validate, owner, handle)
                    bindings.append(None)
                else:
                    binding = await asyncio.to_thread(self.registry.resolve, owner, handle)
                    self._require_auth_mode(binding.claims.principal_id)
                    bindings.append(binding)
            results: list[ResolvedCredential] = []
            deadlines: list[int | None] = []
            for item, binding in zip(requests, bindings, strict=True):
                if binding is None:
                    owner = ProviderOwner.model_validate(item.model_dump(include=ProviderOwner.model_fields.keys()))
                    async with asyncio.timeout(15):
                        value = await self._owned_credentials().resolve(owner, item.handle.identifier())
                    results.append({"request_id": item.request_id, "value": value})
                    deadlines.append(None)
                    continue
                # A slow later read must not extend the lease of an earlier
                # value in the batch. Start its lifetime before remote access.
                deadline = int(self.clock()) + self.cache_lifetime
                if binding.claims.workload is None:
                    deadline = min(deadline, binding.claims.binding_expires_at)
                if binding.claims.workload_proof is not None:
                    # Helix authorizes the proof itself: the delegation carries the
                    # creator, so the driver's own identity plays no part here.
                    async with asyncio.timeout(15):
                        await self._require_active_workload(binding.claims.workload)
                        value, deadline = await self._delegated_access_token(binding.claims.workload_proof)
                    deadlines.append(deadline)
                    results.append({"request_id": item.request_id, "value": value})
                    continue
                deadlines.append(deadline)
                secret_workspace, secret_name = binding.claims.secret_workspace, binding.claims.secret_name
                if secret_workspace is None or secret_name is None:
                    raise RegistrationDenied("Credential binding names no secret.")
                async with asyncio.timeout(15):
                    await self._require_active_workload(binding.claims.workload)
                    await self._require_creator_access(binding.claims.principal_id, secret_workspace)
                    if self.auth_enabled:
                        response = await self.openshell_secrets_client.access_bound_secret(
                            body=OpenShellBindingRead(gateway=self.registry.tickets.gateway_id, ticket=binding.ticket)
                        )
                    else:
                        response = await self.secrets_client.access_secret(workspace=secret_workspace, name=secret_name)
                secret = response.data()
                if (secret.workspace, secret.name) != (secret_workspace, secret_name):
                    raise RegistrationDenied("Secret response scope mismatch.")
                results.append({"request_id": item.request_id, "value": secret.value})
            # Check revocation and expiry after the last remote authorization check in the batch.
            owned_handles: list[tuple[ProviderOwner, str]] = []
            for item, result, binding, deadline in zip(requests, results, bindings, deadlines, strict=True):
                if binding is None:
                    owner = ProviderOwner.model_validate(item.model_dump(include=ProviderOwner.model_fields.keys()))
                    owned_handles.append((owner, item.handle.identifier()))
                    continue
                async with asyncio.timeout(15):
                    await self._require_active_workload(binding.claims.workload)
                    if binding.claims.secret_workspace is not None:
                        await self._require_creator_access(binding.claims.principal_id, binding.claims.secret_workspace)
                assert deadline is not None
                result["expiration_time"] = datetime.fromtimestamp(deadline, tz=timezone.utc).isoformat()
            await asyncio.to_thread(
                self.registry.recheck_resolutions,
                [binding for binding in bindings if binding is not None],
                owned_handles,
            )
            if any(deadline <= int(self.clock()) for deadline in deadlines if deadline is not None):
                raise RegistrationDenied("Credential resolution exceeded its cache lifetime.")
            return wire.message("ResolveCredentialsResponse", {"credentials": results})
        raise RegistrationDenied("Unsupported credential operation.")

    async def GetCapabilities(
        self, request: driver_pb.GetCredentialDriverCapabilitiesRequest, context: grpc.aio.ServicerContext
    ) -> driver_pb.GetCredentialDriverCapabilitiesResponse:
        return await self.dispatch(
            "GetCapabilities", request, context, driver_pb.GetCredentialDriverCapabilitiesResponse
        )

    async def StoreCredential(
        self, request: driver_pb.StoreCredentialRequest, context: grpc.aio.ServicerContext
    ) -> driver_pb.StoreCredentialResponse:
        return await self.dispatch("StoreCredential", request, context, driver_pb.StoreCredentialResponse)

    async def ResolveCredentials(
        self, request: driver_pb.ResolveCredentialsRequest, context: grpc.aio.ServicerContext
    ) -> driver_pb.ResolveCredentialsResponse:
        return await self.dispatch("ResolveCredentials", request, context, driver_pb.ResolveCredentialsResponse)

    async def DeleteCredential(
        self, request: driver_pb.DeleteCredentialRequest, context: grpc.aio.ServicerContext
    ) -> driver_pb.DeleteCredentialResponse:
        return await self.dispatch("DeleteCredential", request, context, driver_pb.DeleteCredentialResponse)

    async def ListCredentials(
        self, request: driver_pb.ListCredentialsRequest, context: grpc.aio.ServicerContext
    ) -> driver_pb.ListCredentialsResponse:
        await context.abort(grpc.StatusCode.UNIMPLEMENTED, "Credential enumeration is not supported.")
        raise RuntimeError("gRPC abort did not terminate the request")

    def add_to_server(self, server: grpc.aio.Server) -> None:
        driver_grpc.add_CredentialDriverServicer_to_server(self, server)
