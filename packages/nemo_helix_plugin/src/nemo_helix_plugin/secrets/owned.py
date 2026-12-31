# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Private Secrets protocol for OpenShell credential storage."""

import hashlib
import json
import re
from abc import abstractmethod
from typing import Annotated

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.endpoint import post
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.secrets.types import HelixSecretAccessResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_serializer, field_validator

DRIVER_PRINCIPAL = "service:openshell-credential-driver"
DEFAULT_OWNED_SECRETS_WORKSPACE = "openshell-internal"
OWNED_CREDENTIAL_NOT_FOUND = "Owned credential not found"
OWNED_HANDLE_PREFIX = "owned-v1-"
OWNED_CREDENTIAL_ENTITY_TYPE = "openshell_owned_credential"
BINDING_ACCESS_PATH = "/v2/internal/openshell/bindings/access"
OWNED_SECRETS_PATH = "/v2/workspaces/{workspace}/internal/openshell/credentials"

HexSecret = Annotated[SecretStr, Field(min_length=64, max_length=64)]
ScopePart = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class OwnedCredentialScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gateway: ScopePart
    owner_workspace: ScopePart
    provider: ScopePart
    provider_id: ScopePart
    slot: ScopePart
    handle: str = Field(pattern=r"^owned-v1-[A-Za-z0-9_-]{43}$")


class OwnedCredentialLocator(OwnedCredentialScope):
    capability: HexSecret

    @field_validator("capability")
    @classmethod
    def validate_capability(cls, capability: SecretStr) -> SecretStr:
        if re.fullmatch(r"[0-9a-f]{64}", capability.get_secret_value()) is None:
            raise ValueError("Invalid owned credential capability")
        return capability

    @field_serializer("capability", when_used="json")
    def serialize_capability(self, value: SecretStr) -> str:
        return value.get_secret_value()

    def storage_name(self, workspace: str) -> str:
        scope = json.dumps(
            [
                workspace,
                self.gateway,
                self.owner_workspace,
                self.provider,
                self.provider_id,
                self.slot,
                self.handle,
                self.capability.get_secret_value(),
            ]
        )
        return "credential-" + hashlib.sha256(scope.encode()).hexdigest()[:48]


class OwnedCredentialLookup(OwnedCredentialLocator):
    legacy_name: str | None = Field(default=None, pattern=r"^credential-[0-9a-f]{48}$")


class OwnedCredentialCreate(OwnedCredentialLocator):
    value: SecretStr = Field(min_length=1, max_length=65536)

    @field_serializer("value", when_used="json")
    def serialize_value(self, value: SecretStr) -> str:
        return value.get_secret_value()


class OpenShellBindingRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gateway: ScopePart
    ticket: SecretStr = Field(max_length=8192)

    @field_serializer("ticket", when_used="json")
    def serialize_ticket(self, value: SecretStr) -> str:
        return value.get_secret_value()


class OwnedCredentialValue(BaseModel):
    value: SecretStr

    @field_serializer("value", when_used="json")
    def serialize_secret(self, value: SecretStr) -> str:
        return value.get_secret_value()


@post("/apis/secrets" + OWNED_SECRETS_PATH)
@abstractmethod
def create_owned_credential(*, workspace: str, body: OwnedCredentialCreate) -> None: ...


@post("/apis/secrets" + OWNED_SECRETS_PATH + "/access")
@abstractmethod
def access_owned_credential(*, workspace: str, body: OwnedCredentialLookup) -> OwnedCredentialValue: ...


@post("/apis/secrets" + OWNED_SECRETS_PATH + "/delete")
@abstractmethod
def delete_owned_credential(*, workspace: str, body: OwnedCredentialLookup) -> None: ...


@post("/apis/secrets" + BINDING_ACCESS_PATH)
@abstractmethod
def access_bound_secret(*, body: OpenShellBindingRead) -> HelixSecretAccessResponse: ...


class AsyncOpenShellSecretsClient(AsyncNemoClient):
    """Client for the authenticated OpenShell driver's credential storage."""

    create_owned_credential = method(create_owned_credential)
    access_owned_credential = method(access_owned_credential)
    delete_owned_credential = method(delete_owned_credential)
    access_bound_secret = method(access_bound_secret)
