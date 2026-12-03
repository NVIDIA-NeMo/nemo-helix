# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workspace limits of service accounts, resolved for a PDP input.

A service account's limit is the set of workspace IDs stored with it (``service_account_workspaces``). The auth
service finds the account from the ``service-account:<id>`` principal of the caller and of the on-behalf-of
principal: through the identity that key issuance creates for it (issuer ``nemo:service-account``), or, for an ID that
already is an account ID (``service-account:account-<id>``), directly. The account the PDP resolves for such a
principal in its input is a different, user-type one, so it can't be used here. Every key of the account has the same
limit, and no key ID or other header is needed. The policy gets ``access_key_workspaces``: the names of the active
workspaces the request may touch, or ``null`` when no limit applies.

    service account limited to [team-a, team-b], no delegation  -> ["team-a", "team-b"]
    service acting for an account limited to [team-a]           -> ["team-a"]
    every workspace of the account deleted                      -> []   (denies everything)
    service account whose identity is deactivated               -> []   (denies everything)
    service account with no stored workspaces, or any other principal -> null

A principal that maps to several accounts (an issuance identity and an account of its own ID) is held to the limit of
each, so the result is their intersection. An account with no stored workspaces adds no limit.

``wait_role`` sets ``role_binding_probe`` to ask about role bindings alone.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from nhx.common.auth.principal_identifier import (
    SERVICE_ACCOUNT_PRINCIPAL_PREFIX,
    InvalidPrincipalIdentifier,
    parse_principal_identifier,
)
from nhx.core.auth.app.access_key_credentials import SERVICE_ACCOUNT_IDENTITY_ISSUER
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.entities.app.repository import (
    AccountIdentityStore,
    AccountIdentityUnavailableError,
    ServiceAccountWorkspaceStore,
)

logger = logging.getLogger(__name__)

ACCESS_KEY_WORKSPACES_FIELD = "access_key_workspaces"
# Set by AuthClient.wait_role, which polls role bindings for a principal rather than authorizing a request.
ROLE_BINDING_PROBE_FIELD = "role_binding_probe"


class AccessKeyWorkspaceLimitUnavailableError(RuntimeError):
    """Raised when a service account's workspace limit can't be read, so the request must fail closed."""


def _string_field(auth_input: Mapping[str, Any], key: str) -> str | None:
    value = auth_input.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_ACCOUNT_ID_PREFIX = "account-"
_PRINCIPAL_FIELDS = ("principal_id", "on_behalf_of_principal_id")


def _service_account_subjects(auth_input: Mapping[str, Any]) -> list[str]:
    """IDs of the service accounts the caller and the on-behalf-of principal are, without the principal prefix."""
    subjects: list[str] = []
    for principal_field in _PRINCIPAL_FIELDS:
        principal_id = _string_field(auth_input, principal_field)
        if principal_id is None:
            continue
        try:
            parsed = parse_principal_identifier(principal_id, validate=False)
        except InvalidPrincipalIdentifier:
            continue
        # Internal services have no account limit, and has_role sends the same principal in both slots.
        subject = principal_id.removeprefix(SERVICE_ACCOUNT_PRINCIPAL_PREFIX)
        if parsed.is_service_account() and subject not in subjects:
            subjects.append(subject)
    return subjects


async def _account_ids(identity_store: AccountIdentityStore, subject: str) -> list[str]:
    """Accounts a ``service-account:<subject>`` principal may have stored workspaces under.

    Raises AccountIdentityUnavailableError when the account's identity exists but is not active.
    """
    account_ids: list[str] = []
    if identity := await identity_store.get_active_identity(issuer=SERVICE_ACCOUNT_IDENTITY_ISSUER, subject=subject):
        account_ids.append(identity.account_id)
    if subject.startswith(_ACCOUNT_ID_PREFIX) and subject not in account_ids:
        account_ids.append(subject)
    return account_ids


async def _limits_of(
    identity_store: AccountIdentityStore, store: ServiceAccountWorkspaceStore, subject: str
) -> list[set[str]]:
    """The limit of each account a principal maps to; a principal bound to several is held to all of them."""
    try:
        account_ids = await _account_ids(identity_store, subject)
    except AccountIdentityUnavailableError:
        # A deactivated service account is denied everywhere, which an empty limit does.
        return [set()]
    limits: list[set[str]] = []
    for account_id in account_ids:
        if workspace_ids := await store.workspace_ids_for_account(account_id):
            limits.append(set(await store.active_workspace_names(workspace_ids)))
    return limits


def _is_role_binding_probe(entrypoint: str, auth_input: Mapping[str, Any]) -> bool:
    # Only internal services can call the PDP, so an external caller can't set the flag. It is honoured only for a
    # role check, which is all wait_role sends.
    return entrypoint == "has_role" and auth_input.get(ROLE_BINDING_PROBE_FIELD) is True


async def resolve_access_key_workspaces(entrypoint: str, auth_input: Mapping[str, Any]) -> list[str] | None:
    """Return the workspace names the request is limited to, or None when no limit applies."""
    if _is_role_binding_probe(entrypoint, auth_input):
        return None
    subjects = _service_account_subjects(auth_input)
    if not subjects:
        return None
    try:
        session_maker = await get_account_session_maker()
        identity_store = AccountIdentityStore(session_maker)
        store = ServiceAccountWorkspaceStore(session_maker)
        limits: list[set[str]] = []
        for subject in subjects:
            limits.extend(await _limits_of(identity_store, store, subject))
    except Exception as exc:
        # Whatever went wrong, the limit is unknown, so the request must not be allowed.
        logger.error("Could not read service account workspace limits: %s", exc)
        raise AccessKeyWorkspaceLimitUnavailableError("Service account workspace limits are unavailable") from exc

    if not limits:
        return None
    return sorted(set.intersection(*limits))
