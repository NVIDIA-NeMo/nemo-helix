# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only provider write negotiation for setup, before it changes a secret."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.client.types import PreparedRequest, RetryPolicy
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import ModelProvider

_PROVIDER_PATH = "/apis/models/v2/workspaces/{workspace}/providers"


class ProviderConnectionAPI(StrEnum):
    LEGACY_PUT = "legacy_put"
    NESTED_PUT = "nested_put"
    NESTED_PATCH = "nested_patch"


@dataclass(frozen=True)
class ProviderWritePlan:
    api: ProviderConnectionAPI
    existing: ModelProvider | None
    # Only fields advertised as writable by a PUT-only server are copied back.
    put_fields: frozenset[str] = frozenset()


# The published 0.11 line and already-cut 0.12 line predate provider PATCH.
# This is only a fallback when OpenAPI is absent, not a promise that 0.13 has PATCH.
_LEGACY_PUT_FIELDS = frozenset(
    {
        "project",
        "description",
        "host_url",
        "api_key_secret_name",
        "auth_header_format",
        "enabled_models",
        "default_extra_body",
        "default_extra_headers",
        "required_extra_body",
        "required_extra_headers",
        "model_deployment_id",
        "calls_back_as_caller",
        "status",
        "status_message",
    }
)


_MAX_SCHEMA_DEPTH = 12


def _get_document(client: ModelsClient, path: str) -> dict[str, Any]:
    request: PreparedRequest[dict[str, Any]] = PreparedRequest(
        path_template=path,
        path_params={},
        method="GET",
        content=None,
        content_type=None,
        response_type=dict,
    )
    return client.with_options(timeout=10.0).send(request, retry=RetryPolicy(max_retries=0)).data()


def _resolve_schema(document: dict[str, Any], schema: Any) -> dict[str, Any]:
    """Follow local component refs only; never fetch schema-controlled URLs."""
    seen: set[str] = set()
    while isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/components/schemas/") or ref in seen:
            raise ValueError("Unsupported provider schema reference")
        seen.add(ref)
        schema = document["components"]["schemas"][ref.removeprefix("#/components/schemas/")]
    if not isinstance(schema, dict):
        raise ValueError("Invalid provider schema")
    return schema


def _properties(document: dict[str, Any], schema: Any, depth: int = 0) -> dict[str, Any]:
    if depth > _MAX_SCHEMA_DEPTH:
        raise ValueError(f"Provider schema is nested more than {_MAX_SCHEMA_DEPTH} levels deep")
    schema = _resolve_schema(document, schema)
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise ValueError("Invalid provider schema properties")
    properties = dict(properties)
    for part in schema.get("allOf", []):
        properties.update(_properties(document, part, depth + 1))
    return properties


def _request_properties(document: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    operation = document["paths"][path][method]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    return _properties(document, schema)


def _allows_string(document: dict[str, Any], schema: Any) -> bool:
    schema = _resolve_schema(document, schema)
    if schema.get("type") == "string":
        return True
    return any(
        _resolve_schema(document, part).get("type") == "string" for part in schema.get("anyOf", schema.get("oneOf", []))
    )


def _supports_nested_http(document: dict[str, Any], properties: dict[str, Any]) -> bool:
    if not {"backend_type", "backend_config"} <= properties.keys():
        return False
    config = _resolve_schema(document, properties["backend_config"])
    choices = config.get("anyOf", config.get("oneOf", [config]))
    # Nullable unions can wrap the union of backend configurations.
    for choice in choices:
        choice = _resolve_schema(document, choice)
        for candidate in choice.get("anyOf", [choice]):
            fields = _properties(document, candidate)
            if {"host_url", "api_key_secret_name", "auth_header_format"} <= fields.keys() and _allows_string(
                document, fields["host_url"]
            ):
                return True
    return False


def _is_known_legacy_release(version: Any) -> bool:
    # Do not guess for dev, unstamped, prerelease or arbitrary version strings.
    if not isinstance(version, str) or not re.fullmatch(r"v?0\.\d+\.\d+", version):
        return False
    _, minor, _ = map(int, version.removeprefix("v").split("."))
    return minor in (11, 12)


def prepare_provider_write(
    client: ModelsClient,
    name: str,
    workspace: str,
    *,
    auth_header_format: str | None = None,
    default_extra_headers: dict[str, str] | None = None,
) -> ProviderWritePlan:
    """Select a write contract and read any PUT snapshot before secret mutation.

    Version alone cannot identify development builds or backports. Prefer the
    server's actual provider request schemas and PATCH operation. HTTP/auth and
    malformed-schema errors propagate, rather than silently selecting legacy PUT.
    """
    try:
        document = _get_document(client, "/openapi.json")
    except NotFoundError:
        document = None
    if document is None:
        version = _get_document(client, "/cluster-info").get("platform_version")
        if not _is_known_legacy_release(version):
            raise ValueError(
                "Cannot determine provider write support: server OpenAPI is unavailable. "
                "Expose /openapi.json or restart/upgrade the server before configuring a provider."
            )
        api = ProviderConnectionAPI.LEGACY_PUT
        put_fields = _LEGACY_PUT_FIELDS
        create_fields = dict.fromkeys(_LEGACY_PUT_FIELDS | {"name"}, {})
        update_fields = create_fields
    else:
        try:
            create_fields = _request_properties(document, _PROVIDER_PATH, "post")
            patch_path = _PROVIDER_PATH + "/by-id/{provider_id}"
            patch_available = "patch" in document["paths"].get(patch_path, {})
            update_path = patch_path if patch_available else _PROVIDER_PATH + "/{name}"
            update_fields = _request_properties(document, update_path, "patch" if patch_available else "put")
            if _supports_nested_http(document, create_fields) and _supports_nested_http(document, update_fields):
                api = ProviderConnectionAPI.NESTED_PATCH if patch_available else ProviderConnectionAPI.NESTED_PUT
            elif (
                not patch_available
                and {"host_url", "api_key_secret_name"} <= create_fields.keys() & update_fields.keys()
                and _allows_string(document, create_fields["host_url"])
                and _allows_string(document, update_fields["host_url"])
            ):
                api = ProviderConnectionAPI.LEGACY_PUT
            else:
                raise ValueError("Unsupported provider write schema")
            put_fields = frozenset(update_fields) if not patch_available else frozenset()
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "Cannot determine provider write support from server OpenAPI; "
                "no provider or secret was changed. Check the server deployment."
            ) from exc
    try:
        existing = client.get_provider(name=name, workspace=workspace).data()
    except NotFoundError:
        existing = None
    if (
        api == ProviderConnectionAPI.NESTED_PATCH
        and existing is not None
        and (not existing.id or existing.db_version is None)
    ):
        raise ValueError("The provider response is missing its ID or revision; no secret was changed.")
    fields = update_fields if existing is not None else create_fields
    if default_extra_headers and "default_extra_headers" not in fields:
        raise ValueError("Server does not support the selected provider headers; no secret was changed.")
    if api == ProviderConnectionAPI.LEGACY_PUT and auth_header_format and "auth_header_format" not in fields:
        raise ValueError("Server does not support the selected authentication format; no secret was changed.")
    return ProviderWritePlan(api=api, existing=existing, put_fields=put_fields)
