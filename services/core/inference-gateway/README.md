<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Inference Gateway Service

The Inference Gateway is the platform's inference proxy. It accepts provider-, model-, OpenAI-compatible-, and VirtualModel-scoped requests, resolves the target backend through Models service state, applies configured inference middleware, and forwards requests to the backend while preserving streaming and response behavior where possible.

The service loads middleware plugins through the `nemo.inference_middleware` entry point group at startup. VirtualModels use that path for routing, translation, guardrail, and other request/response middleware behavior, including plugins such as Switchyard and NeMo Guardrails.

## Provider connection configuration

Generic HTTP providers accept nested connection settings:

```json
{
  "name": "my-provider",
  "backend_type": "generic_http",
  "backend_config": {
    "host_url": "https://api.example.com/v1",
    "api_key_secret_name": "provider-key",
    "auth_header_format": "Authorization: Bearer <auth_secret>"
  }
}
```

The secret reference and header format are optional. Create the referenced secret before registering the provider. Request defaults, required body/header overrides, model selection, and caller delegation remain top-level provider fields.

Existing clients can continue using top-level `host_url`, `api_key_secret_name`, and `auth_header_format`. Omitted `backend_type` means `generic_http`. POST creation accepts either legacy or nested configuration, not both populated. Every create/update stores nested configuration; reads expose both forms for compatibility, including for old records that have not yet been updated.

To update a provider, send a `PUT` request to `/apis/models/v2/workspaces/{workspace}/providers/{name}` with the complete configuration you want to save. Include the endpoint and any optional settings you want to retain. Omitting the API-key secret reference removes it; omitting the authentication-header format restores the default. If the named provider does not exist, PUT creates it.

Supply connection settings either inside `backend_config` or through the legacy top-level fields. Prefer sending only one representation.

Provider reads return both representations for compatibility. PUT accepts both only when the complete connection settings agree: endpoint, secret reference, and authentication-header format. Conflicting copies are rejected with 422, regardless of what is currently stored. This rule applies to both creation and updates, so retrying the same request cannot select a different connection. POST creation still requires only one representation. Updates of old records migrate storage automatically; reads do not modify storage.

The CLI accepts `--backend-type generic_http --backend-config '{"host_url":"https://api.example.com/v1"}'` on provider create/update, as well as nested configuration through `--input-data` or `--input-file`.

Keep endpoint details in the router modules and generated OpenAPI output, not duplicated here.
