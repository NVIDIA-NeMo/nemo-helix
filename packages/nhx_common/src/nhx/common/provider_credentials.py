# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Record the account that authorizes a model provider to use a Secret."""

import hashlib
import json

from nhx.common.auth import AuthContext, Principal
from pydantic import BaseModel

_AUTHORIZATION_KEY = "models"
_INVALID_AUTHORIZATION = "The model provider has no valid authorization for its configured Secret."


class ProviderCredentialError(Exception):
    pass


class ProviderCredentialAuthorization(BaseModel):
    secret_name: str
    secret_id: str | None
    host_url: str
    auth_header_format: str | None = None
    authorizer: AuthContext


def record_provider_authorization(
    creator: AuthContext, authorization: ProviderCredentialAuthorization | None
) -> AuthContext:
    attributes = dict(creator.service_attributes)
    if authorization is None:
        attributes.pop(_AUTHORIZATION_KEY, None)
    else:
        attributes[_AUTHORIZATION_KEY] = authorization.model_dump(mode="json")
    return creator.model_copy(update={"service_attributes": attributes})


def provider_response_context(creator: AuthContext) -> AuthContext:
    """Let internal callers detect a new authorization without exposing the authorizer's claims."""
    stored = creator.service_attributes.get(_AUTHORIZATION_KEY)
    attributes = {}
    if stored is not None:
        encoded = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
        attributes[_AUTHORIZATION_KEY] = {"revision": hashlib.sha256(encoded).hexdigest()}
    return creator.model_copy(update={"service_attributes": attributes})


def verified_provider_authorizer(principal: Principal) -> Principal:
    if principal.is_delegated or principal.verified_workload_delegation:
        if not principal.on_behalf_of:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION)
        if principal.caller_kind != "service_principal" and not principal.verified_workload_delegation:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    subject = principal.effective_principal
    if not subject.id or subject.caller_kind == "service_principal":
        raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    return subject
