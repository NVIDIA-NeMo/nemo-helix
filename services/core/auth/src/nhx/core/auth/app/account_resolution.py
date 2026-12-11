# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stable account resolution for authz policy input enrichment."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.callback_identity import (
    PLUGIN_INSTALLATION_POLICY_FIELD,
    PLUGIN_PRINCIPAL_PREFIX,
    canonical_installation_id,
)
from nemo_helix_plugin.discovery import discover_entry_points
from nhx.common.auth.principal_identifier import (
    InvalidPrincipalIdentifier,
    parse_principal_identifier,
    parse_service_name,
)
from nhx.common.controller.registry import BUILT_IN_CONTROLLERS
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.entities.app.repository import (
    AccountIdentityConflictError,
    AccountIdentityStore,
    AccountIdentityUnavailableError,
    get_async_session_maker,
    initialize_async_engine,
)
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from nhx.core.entities.config import EntitiesConfig
from nhx.core.entities.initialize import initialize_database
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

CallerKind = Literal["principal", "service_principal"]
AccountType = Literal["user", "service"]

_TRUSTED_IDENTIFIER_RE = re.compile(r"^[a-zA-Z0-9@._\-:+/]+$")
_ACCESS_KEYS_PATH = "/apis/auth/v2/access-keys"
_BUILT_IN_SERVICE_NAMES = {
    "auth",
    "customizer",
    "entities",
    "files",
    "guardrails",
    "hello-world",
    "inference-gateway",
    "intake",
    "jobs",
    "jobs-controller",
    "models",
    "models-controller",
    "platform",
    "platform-seed",
    "rl",
    "secrets",
    "studio",
    "unsloth",
}


class AccountResolutionError(RuntimeError):
    """Raised when a principal cannot be resolved to a stable account."""


class ServicePrincipalNotAllowedError(AccountResolutionError):
    """Raised when a service principal is unknown or malformed."""


@dataclass(frozen=True)
class ResolvedAccountContext:
    """Account context copied into Rego input and the authz response."""

    actor_account_id: str | None = None
    actor_aliases: list[str] = field(default_factory=list)
    caller_kind: CallerKind = "principal"
    subject_account_id: str | None = None
    subject_aliases: list[str] = field(default_factory=list)

    def to_policy_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"caller_kind": self.caller_kind}
        if self.actor_account_id:
            fields["actor_account_id"] = self.actor_account_id
        if self.actor_aliases:
            fields["actor_aliases"] = list(self.actor_aliases)
        if self.subject_account_id:
            fields["subject_account_id"] = self.subject_account_id
        if self.subject_aliases:
            fields["subject_aliases"] = list(self.subject_aliases)
        return fields


def _dedupe_aliases(values: list[str | None]) -> list[str]:
    aliases: list[str] = []
    for value in values:
        if value is None:
            continue
        alias = value.strip()
        if not alias or alias == "*" or not _TRUSTED_IDENTIFIER_RE.match(alias):
            continue
        if alias not in aliases:
            aliases.append(alias)
    return aliases


def _string_value(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if isinstance(value, str):
        value = value.strip()
        if value:
            return value
    return None


def _list_of_strings(data: Mapping[str, Any], key: str) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list):
        return []
    return _dedupe_aliases([item if isinstance(item, str) else None for item in value])


def _caller_kind_from_principal_id(auth_input: Mapping[str, Any]) -> CallerKind:
    principal_id = _string_value(auth_input, "principal_id") or ""
    if not principal_id:
        return "principal"
    try:
        return parse_principal_identifier(principal_id, validate=False).caller_kind
    except InvalidPrincipalIdentifier as exc:
        raise ServicePrincipalNotAllowedError(str(exc)) from exc


def _issues_access_key(auth_input: Mapping[str, Any]) -> bool:
    """Whether the request being authorized mints a Scoped Access Key.

    Two POST routes do: create (``/access-keys``) and rotate (``/access-keys/{jti}/rotate``, which issues
    the replacement). A key outlives the cached identity that authorized it, so issuing one must see the
    identity's current status rather than a cached copy.
    """
    method = _string_value(auth_input, "method")
    path = _string_value(auth_input, "path")
    if method is None or path is None or method.upper() != "POST":
        return False
    path = path.rstrip("/")
    is_create = path == _ACCESS_KEYS_PATH
    is_rotate = path.startswith(f"{_ACCESS_KEYS_PATH}/") and path.endswith("/rotate")
    return is_create or is_rotate


def _account_type_from_descriptor(descriptor: Mapping[str, Any]) -> AccountType:
    account_type = _string_value(descriptor, "account_type") or "user"
    if account_type == "user":
        return "user"
    if account_type == "service":
        return "service"
    raise AccountResolutionError("Identity descriptor has invalid account_type")


def _available_service_names(config: AuthServiceConfig) -> set[str]:
    names = set(_BUILT_IN_SERVICE_NAMES)
    names.update(name for name, registration in BUILT_IN_CONTROLLERS.items() if registration.service_identity)
    names.update(config.allowed_service_principals)
    try:
        from nhx.platform_runner.registry import get_available_services

        names.update(get_available_services().keys())
    except Exception:
        logger.debug("Could not load Helix service registry for service principal allowlist", exc_info=True)
    # The inference gateway authenticates each middleware it loads as service:<entry-point name>.
    names.update(discover_entry_points("nemo.inference_middleware").keys())
    return names


def _descriptor_from_input(auth_input: Mapping[str, Any]) -> dict[str, Any] | None:
    principal_id = _string_value(auth_input, "principal_id")
    if principal_id is None:
        return None

    try:
        parsed_principal = parse_principal_identifier(principal_id, label="principal_id", validate=False)
    except InvalidPrincipalIdentifier as exc:
        raise ServicePrincipalNotAllowedError(str(exc)) from exc

    if parsed_principal.is_service_principal():
        service_name = parsed_principal.service_name
        if service_name is None:
            raise ServicePrincipalNotAllowedError("Malformed service principal")
        return {
            "issuer": "nemo:service",
            "subject": service_name,
            "subject_claim": "service",
            "account_type": "service",
            "display_name": service_name,
            "authz_aliases": [principal_id],
        }

    email = _string_value(auth_input, "principal_email")
    if _string_value(auth_input, "on_behalf_of_principal_id") is not None:
        email = None
    return {
        "issuer": "nemo:trusted-header",
        "subject": principal_id,
        "subject_claim": "principal_id",
        "account_type": "user",
        "display_name": email or principal_id,
        "primary_email": email,
        "authz_aliases": _dedupe_aliases([principal_id, email]),
    }


def _on_behalf_descriptor_from_input(auth_input: Mapping[str, Any]) -> dict[str, Any] | None:
    on_behalf_of = _string_value(auth_input, "on_behalf_of_principal_id")
    if on_behalf_of is None:
        return None
    try:
        parsed_on_behalf_of = parse_principal_identifier(
            on_behalf_of,
            label="on_behalf_of_principal_id",
            validate=False,
        )
    except InvalidPrincipalIdentifier as exc:
        raise ServicePrincipalNotAllowedError(str(exc)) from exc
    if parsed_on_behalf_of.is_service_principal():
        service_name = parsed_on_behalf_of.service_name
        if service_name is None:
            raise ServicePrincipalNotAllowedError("Malformed service principal")
        return {
            "issuer": "nemo:service",
            "subject": service_name,
            "subject_claim": "service",
            "account_type": "service",
            "display_name": service_name,
            "authz_aliases": [on_behalf_of],
        }
    email = _string_value(auth_input, "principal_email")
    return {
        "issuer": "nemo:trusted-header",
        "subject": on_behalf_of,
        "subject_claim": "on_behalf_of_principal_id",
        "account_type": "user",
        "display_name": email or on_behalf_of,
        "primary_email": email,
        "authz_aliases": _dedupe_aliases([on_behalf_of, email]),
    }


async def get_account_session_maker() -> async_sessionmaker[AsyncSession]:
    try:
        return await get_async_session_maker()
    except RuntimeError:
        entities_config = EntitiesConfig.get()
        await initialize_async_engine(entities_config)
        await initialize_database(run_migrations=entities_config.run_migrations)
        return await get_async_session_maker()


async def _account_identity_store() -> AccountIdentityStore:
    return AccountIdentityStore(await get_account_session_maker())


class AccountResolver:
    """Resolve PDP input principals to stable account context."""

    def __init__(self, config: AuthServiceConfig) -> None:
        self.config = config

    async def resolve_authz_input(self, auth_input: Mapping[str, Any]) -> ResolvedAccountContext:
        """Resolve account context for a PDP input document."""
        use_cache = not _issues_access_key(auth_input)
        principal = _string_value(auth_input, "principal_id") or ""
        if principal.startswith(PLUGIN_PRINCIPAL_PREFIX):
            return await self._resolve_installed_plugin(principal, auth_input, use_cache=use_cache)
        context = ResolvedAccountContext(
            actor_account_id=_string_value(auth_input, "actor_account_id"),
            actor_aliases=_list_of_strings(auth_input, "actor_aliases"),
            caller_kind=_caller_kind_from_principal_id(auth_input),
            subject_account_id=_string_value(auth_input, "subject_account_id"),
            subject_aliases=_list_of_strings(auth_input, "subject_aliases"),
        )

        identity_resolution = auth_input.get("identity_resolution")
        resolution_map = identity_resolution if isinstance(identity_resolution, Mapping) else {}

        principal_descriptor = resolution_map.get("principal")
        if not isinstance(principal_descriptor, Mapping):
            principal_descriptor = _descriptor_from_input(auth_input)
        if context.actor_account_id is None and principal_descriptor is not None:
            account_id, aliases, resolved_caller_kind = await self._resolve_descriptor(
                principal_descriptor, use_cache=use_cache
            )
            context = ResolvedAccountContext(
                actor_account_id=account_id,
                actor_aliases=aliases,
                caller_kind=resolved_caller_kind,
                subject_account_id=context.subject_account_id,
                subject_aliases=context.subject_aliases,
            )

        on_behalf_descriptor = resolution_map.get("on_behalf_of")
        if not isinstance(on_behalf_descriptor, Mapping):
            on_behalf_descriptor = _on_behalf_descriptor_from_input(auth_input)
        if context.subject_account_id is None and on_behalf_descriptor is not None:
            account_id, aliases, _ = await self._resolve_descriptor(on_behalf_descriptor, use_cache=use_cache)
            context = ResolvedAccountContext(
                actor_account_id=context.actor_account_id,
                actor_aliases=context.actor_aliases,
                caller_kind=context.caller_kind,
                subject_account_id=account_id,
                subject_aliases=aliases,
            )

        return context

    async def _resolve_installed_plugin(
        self, principal: str, auth_input: Mapping[str, Any], *, use_cache: bool
    ) -> ResolvedAccountContext:
        # This opt-in applies to this exact direct actor, not arbitrary aliases or
        # caller-provided identity_resolution descriptors. Authorization still needs IAM.
        generation = canonical_installation_id(auth_input.get(PLUGIN_INSTALLATION_POLICY_FIELD))
        if not generation or auth_input.get("on_behalf_of_principal_id"):
            raise ServicePrincipalNotAllowedError("Missing direct plugin installation proof")
        maker = await get_account_session_maker()
        async with maker() as session:
            active = await session.scalar(
                select(DBEntity.id).where(
                    DBEntity.workspace == SYSTEM_WORKSPACE,
                    DBEntity.parent.is_(None),
                    DBEntity.entity_type == "plugins_installation",
                    DBEntity.name == principal.removeprefix(PLUGIN_PRINCIPAL_PREFIX),
                    DBEntity.data["authenticated_workload"].as_boolean().is_(True),
                    DBEntity.data["desired"].as_string() == "enabled",
                    DBEntity.data["phase"].as_string() == "ready",
                    DBEntity.data["resources"]["installation_id"].as_string() == generation,
                )
            )
        if not active:
            raise ServicePrincipalNotAllowedError("Plugin installation is not active")
        descriptor = _descriptor_from_input({"principal_id": principal})
        if descriptor is None:
            raise ServicePrincipalNotAllowedError("Malformed plugin principal")
        account_id, aliases, kind = await self._resolve_descriptor(
            descriptor, use_cache=use_cache, installed_service=principal.removeprefix("service:")
        )
        return ResolvedAccountContext(actor_account_id=account_id, actor_aliases=aliases, caller_kind=kind)

    async def _resolve_descriptor(
        self, descriptor: Mapping[str, Any], *, use_cache: bool = True, installed_service: str | None = None
    ) -> tuple[str, list[str], CallerKind]:
        issuer = _string_value(descriptor, "issuer")
        subject = _string_value(descriptor, "subject")
        subject_claim = _string_value(descriptor, "subject_claim") or "sub"
        account_type = _account_type_from_descriptor(descriptor)
        if issuer is None or subject is None:
            raise AccountResolutionError("Identity descriptor is missing issuer or subject")

        caller_kind: CallerKind = "service_principal" if account_type == "service" else "principal"
        if account_type == "service" and subject != installed_service:
            self._require_allowed_service(subject)

        claims_snapshot = descriptor.get("claims_snapshot")
        if not isinstance(claims_snapshot, dict):
            claims_snapshot = {}

        store = await _account_identity_store()
        try:
            record = await store.resolve_or_materialize(
                issuer=issuer,
                subject=subject,
                subject_claim=subject_claim,
                account_type=account_type,
                display_name=_string_value(descriptor, "display_name"),
                primary_email=_string_value(descriptor, "primary_email"),
                link_key=_string_value(descriptor, "link_key"),
                link_key_claim=_string_value(descriptor, "link_key_claim"),
                claims_snapshot=claims_snapshot,
                linked_via=_string_value(descriptor, "linked_via") or "resolver_materialization",
                linked_by=_string_value(descriptor, "linked_by"),
                use_cache=use_cache,
            )
        except (AccountIdentityConflictError, AccountIdentityUnavailableError) as exc:
            raise AccountResolutionError(str(exc)) from exc

        aliases = _list_of_strings(descriptor, "authz_aliases")
        if account_type == "service":
            aliases = _dedupe_aliases([f"service:{subject}", *aliases])
        else:
            aliases = _dedupe_aliases([subject, *aliases])
        return record.account_id, aliases, caller_kind

    def _require_allowed_service(self, service_name: str) -> None:
        try:
            service_name = parse_service_name(service_name)
        except InvalidPrincipalIdentifier as exc:
            raise ServicePrincipalNotAllowedError(f"Malformed service principal: service:{service_name}") from exc
        if service_name not in _available_service_names(self.config):
            raise ServicePrincipalNotAllowedError(f"Unknown service principal: service:{service_name}")


async def resolve_authz_account_context(
    auth_input: Mapping[str, Any],
    config: AuthServiceConfig,
) -> ResolvedAccountContext:
    """Resolve stable account context for a PDP input document."""
    return await AccountResolver(config).resolve_authz_input(auth_input)
