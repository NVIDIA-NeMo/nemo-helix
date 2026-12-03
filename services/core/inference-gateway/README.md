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

Existing clients can continue using top-level `host_url`, `api_key_secret_name`, and `auth_header_format`. Omitted `backend_type` means `generic_http`. Creates accept either legacy or nested configuration, not both populated. Every create/update stores nested configuration; reads expose both forms for compatibility, including for old records that have not yet been updated.

PUT remains a replacement: supply a valid endpoint in at least one form, and preserve other settings you intend to keep. An omitted or null optional secret/header setting is not inherited from storage. When both complete connection configurations are supplied, identical copies are accepted. If they differ and exactly one matches the stored configuration, the changed copy is used. If neither matches, the update is rejected as ambiguous; submit one form instead. Updates of old records migrate storage automatically; reads do not modify storage.

The CLI accepts `--backend-type generic_http --backend-config '{"host_url":"https://api.example.com/v1"}'` on provider create/update, as well as nested configuration through `--input-data` or `--input-file`.

Keep endpoint details in the router modules and generated OpenAPI output, not duplicated here.
