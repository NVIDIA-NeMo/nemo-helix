<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Inference Gateway Service

The Inference Gateway is the platform's inference proxy. It accepts provider-, model-, OpenAI-compatible-, and VirtualModel-scoped requests, resolves the target backend through Models service state, applies configured inference middleware, and forwards requests to the backend while preserving streaming and response behavior where possible.

User guides: [Configure Model Providers](../../../docs/run-inference/providers.mdx) and
[Amazon Bedrock](../../../docs/run-inference/amazon-bedrock.mdx).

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

Older clients send `host_url`, `api_key_secret_name`, and `auth_header_format` as top-level fields instead. That still works, and `backend_type` defaults to `generic_http`. The service always stores the connection in `backend_config`, and reads return it in both places. A record saved in the older form is converted the next time it is updated. POST accepts only one of the two forms.

### Update a provider

Both methods use `/apis/models/v2/workspaces/{workspace}/providers/{name}`.

| | PUT | PATCH |
| --- | --- | --- |
| Provider does not exist | Creates it | Returns 404 |
| Setting left out | Goes back to its default. `calls_back_as_caller` and `status` keep their value | Keeps its value |
| `null` | Same as leaving it out | Clears a setting that can be empty. Returns 422 for one that cannot, such as `host_url` |
| Older top-level connection fields | Can be sent along with `backend_config` if all three settings match, otherwise 422 | Can be sent, but not for a setting that is also in `backend_config` |
| `status` and `status_message` | Can be sent | Cannot be sent |

PATCH merges `backend_config`, and `model_discovery` inside it, with the stored settings. It replaces other lists and objects as a whole. To change `backend_type`, send a complete `backend_config` for the new type; nothing is carried over from the old connection.

With both methods:

- The caller needs access to the secret the provider will use after the update, even if a PATCH does not mention it. Otherwise someone who cannot read the secret could point `host_url` at their own web server and capture it from the auth header.
- Changing the connection resets the status to `CREATED`, so the provider is checked again.
- If someone else updates the provider at the same moment, the request returns 409.

The deployment controller uses PATCH when a deployment's URL changes. `nemo inference providers update` uses PUT, and there is no CLI command for PATCH.

`nemo setup` checks what the server supports before it changes a secret or a provider. It reads `/openapi.json` and uses PATCH if the server has it. Otherwise it uses PUT and sends the provider's existing settings back. If the server does not publish `/openapi.json`, setup reads the version from `/cluster-info` and continues only for the 0.11 and 0.12 releases, which need the older top-level fields. In every other case it stops without changing anything.

PATCH updates an existing provider only (404 if absent). Omitted fields preserve storage;
explicit null clears nullable fields. `backend_config` and Runtime's nested discovery flags
merge within the same backend; supplied maps/lists and the rewrite-rule object replace the
whole field. A backend switch requires a valid new nested config and never inherits the old
backend's connection fields. Flat HTTP fields are accepted, but duplicating a field flat and
nested is rejected. Required fields such as `host_url` cannot be null.

The service validates and authorizes the effective connection before mutation, including a
retained secret when the endpoint changes. Any PATCH retaining an HTTP secret rechecks access.
Existing entity optimistic locking rejects concurrent writes with 409. Setup and deployment
endpoint updates use PATCH to preserve unrelated settings. Setup explicitly selects its HTTP
backend and authentication, clearing absent selected credentials. The public CLI `providers
update` still uses PUT; use the typed `ModelsClient.patch_provider` or HTTP API for PATCH.

The CLI accepts `--backend-type generic_http --backend-config '{"host_url":"https://api.example.com/v1"}'` on provider create/update, as well as nested configuration through `--input-data` or `--input-file`.

Keep endpoint details in the router modules and generated OpenAPI output, not duplicated here.

## When model discovery fails

The Models controller regularly asks each provider for its model list. If that fails, it keeps
the last known models. What happens next depends on the failure:

| Failure | Result |
| --- | --- |
| The provider rejects our credentials (401 or 403) | ERROR right away |
| A generic HTTP provider has no usable `/v1/models` | Stays READY, but can only be called through the provider route |
| Anything else, and the provider was READY | Stays READY for nine failures in a row. The tenth moves it to ERROR |
| Anything else, and the provider is new | ERROR after 30 seconds. LOST if it still fails 15 minutes after it was created |

Providers in ERROR are retried every 60 seconds. One success makes them READY again and updates
the model list. LOST providers are not retried. A provider that was READY before does not become
LOST because of failed discovery.

The controller counts failures in memory, so restarting it starts the count again.

## Amazon Bedrock Runtime

Register a Runtime backend without static credentials or a host URL:

```json
{
  "name": "bedrock",
  "backend_type": "aws_bedrock_runtime",
  "backend_config": {
    "region": "us-west-2",
    "model_discovery": {"direct_models": true, "geographic_profiles": false, "global_profiles": false}
  }
}
```

`region` is optional and falls back to the gateway process's AWS SDK configuration;
resolved regions are not persisted. Credentials must be available to the gateway process,
not merely the client shell. The gateway uses the SDK credential chain,
including IRSA and local environment/profile credentials, and refreshes temporary
credentials off the event loop. Provider create/update validates configuration only;
discovery reports asynchronous credential, IAM, region and connectivity errors.
AWS providers do not accept HTTP connection secret/auth-format fields or `calls_back_as_caller=true`.
Discovery switches require JSON booleans; omitted switches retain the defaults shown above.

An optional HTTPS `endpoint_url` overrides **inference only**, including private/custom
domains with normal TLS verification. Discovery always uses the regional Bedrock
control-plane endpoint. Ambient SDK endpoint URL overrides are ignored; only the provider's
explicit HTTPS override can change the inference destination. Requests are signed with
SigV4 (`bedrock`) after body/header overrides, preserving encoded operation paths and using
the actual outgoing URL and bytes. Signed requests never follow redirects. AWS errors expose
only safe status, recognized error-code and request-ID diagnostics, never raw upstream error
bodies or SDK/transport exception messages.

Supply the upstream operation, such as `provider/bedrock/-/v1/chat/completions`.
The model-specific prefixes described below apply to provider, model, and virtual-model
routes before signing. Native operations without a body model, such as
`provider/bedrock/-/model/{encoded-model-id}/converse`, retain their path by default.
No API translation is performed. A direct provider request does not require discovery, READY status, or a registered
model, and passes the supplied upstream model ID through unchanged.

Discovery synthesizes `GET provider/bedrock/-/v1/models` from `ListFoundationModels`
and (when enabled) paginated `ListInferenceProfiles(typeEquals=SYSTEM_DEFINED)`.
Geographic and global profiles are opt-in and share one fetch; application profiles
are excluded. IDs are returned verbatim, without filtering for API compatibility.
Callers must select a model supporting their requested operation. Discovery returns a
normal OpenAI-style model list only when every enabled category and page succeeds;
disabled categories are not queried. Any failure returns an error and preserves the
entire stored catalog, even after endpoint/region changes. Category and `enabled_models`
removals take effect on the next successful refresh, including an empty success.
Enabling profiles without list permission therefore blocks otherwise successful direct
discovery: disable profiles or fix IAM permissions. Safe category diagnostics accompany
errors; authoritative auth failures use the existing recoverable ERROR status, while
transient failures follow existing controller handling. There is no partial-success state.

The static middleware direct-target helper currently rejects AWS providers: it cannot
safely issue reusable signed headers or supply per-call platform authentication. Use an
authenticated gateway request instead. This also means Switchyard's provider-direct
judge transport does not currently support AWS providers. HTTP-only metadata plugins
are skipped for AWS; no direct AWS endpoint is fabricated in model artifact metadata.

## Amazon Bedrock Mantle

Use `backend_type: "aws_bedrock_mantle"` with optional `backend_config.region` and
`backend_config.endpoint_url`. Mantle shares Runtime's gateway-owned SDK credential
chain, refresh lifecycle, HTTPS validation, safe error diagnostics, and redirect
protection, but signs with service `bedrock-mantle`. Runtime's `model_discovery`
category switches are not accepted for Mantle.

Without an explicit endpoint, the origin is `https://bedrock-mantle.{region}.api.aws`
for the SDK's commercial and GovCloud partitions. Other partitions require an explicit
HTTPS `endpoint_url`; no default hostname is assumed. A custom endpoint still needs a
configured or SDK-resolved region for signing. Ambient endpoint URL overrides are
ignored. Actual service/model availability in a region is determined by AWS, not a
hardcoded gateway region matrix.

Supply the upstream operation, such as `provider/mantle/-/v1/responses` or
`provider/mantle/-/v1/chat/completions`. Model-specific prefixes below also work with
the typed client's OpenAI provider URL helper, which uses `/v1`. Choose an operation
the model supports; prefix selection does not translate Chat Completions to Responses
or Messages.

Discovery sends one signed `GET /v1/models` to the Mantle origin, ignoring any inference
path prefix in `endpoint_url`. AWS documents the unpaginated OpenAI Models list; no
pagination/cursor operations are assumed. `/openai/v1/models` is **not** a discovery
alias. Every returned model ID must be a nonempty string, or the entire refresh fails.
The existing `enabled_models` allowlist applies after successful discovery. Catalog
membership does not imply support for every API or inference prefix. Failed discovery
(including a missing `/v1/models` route) preserves the stored catalog instead of
publishing a partial or compliant-empty success. HTTP 401/403 remain authoritative
auth failures. The native Switchyard direct-target judge limitation also applies.

Endpoint and catalog contracts:
- [AWS inference endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints.html)
- [Regional endpoint availability](https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints-region-availability.html)
- [Model discovery](https://docs.aws.amazon.com/bedrock/latest/userguide/models-get-info.html)

Validation uses synthetic SDK credentials and mocked transport; live AWS/IRSA behavior
has not been tested with an AWS account.


## Request path rewrite rules

Some upstreams serve different models under different path prefixes. Bedrock Mantle, for
example, serves most models under `/v1` and some under `/openai/v1`.
`request_path_rewrite_rules` tells the gateway which prefix to add for which model. It is
a top-level provider field and works with every backend.

```json
{
  "default_prefix": "/v1",
  "model_prefix_overrides": [
    {"model_pattern": "vendor.special-model", "prefix": "/custom/v1"},
    {"model_pattern": "vendor.*", "prefix": "/openai/v1"}
  ]
}
```

### How a prefix is chosen

- The gateway compares each `model_pattern` with the `model` in the body it sends
  upstream. That is the upstream model ID, not the Helix model name.
- Patterns are case-sensitive globs, not regexes: `*`, `?`, `[seq]` and `[!seq]`. An exact
  model ID also works.
- The first match wins. Its prefix replaces `default_prefix`.
- If nothing matches, or the body has no `model`, the gateway uses `default_prefix`. It
  does not look for a model in the path.

### What each value does

| Value | Generic HTTP | AWS |
| --- | --- | --- |
| Omitted or `null` | No prefix | The built-in prefixes below |
| `{}` | No prefix | No prefix |
| Your own rules | Your rules | Your rules only, not merged with the built-in ones |

PUT replaces the whole provider, so include the rules to keep them. PATCH keeps them when the
field is left out, clears them on `null`, and otherwise replaces the whole object. Studio's
edit form keeps existing rules but cannot change them.

A prefix is empty or a path that starts with `/`. It cannot contain a host, a query, a
fragment, `//`, `.` or `..` segments, spaces, or an encoded slash, backslash, percent sign
or space.

### How the path is built

The gateway sends the endpoint path, then the prefix, then the request path. Whole
segments that repeat where two parts meet are sent once.

| Endpoint path | Prefix | Request path | Sent path |
| --- | --- | --- | --- |
| `/proxy` | `/openai/v1` | `chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy` | `/openai/v1` | `v1/chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy/openai` | `/openai/v1` | `openai/v1/chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy/v1` | `/openai/v1` | `v1/chat/completions` | `/proxy/v1/openai/v1/chat/completions` |
| `/proxy` | `/openai/v1` | `anthropic/v1/messages` | `/proxy/openai/v1/anthropic/v1/messages` |

The last two keep both prefixes, because the gateway cannot tell a version prefix from a
deployment path. To avoid this, leave the version out of the endpoint URL or set your own
rules. Sending a full path does not turn the rules off.

The rules change only the path. The operation and the body must still be ones the model
supports. Model discovery ignores the rules. For how paths and queries are encoded, see
[How paths combine](../../../docs/run-inference/providers.mdx#how-paths-combine).

### Built-in AWS prefixes

The gateway has its own list of prefixes for Bedrock models. It uses this list when a provider
does not set `request_path_rewrite_rules`.

| Backend | Default | Overrides, in order |
| --- | --- | --- |
| Runtime | None | `openai.*` → `/openai/v1`; `anthropic.*` → `/anthropic/v1`. Both also match IDs with a region prefix such as `us.` or `global.` |
| Mantle | `/v1` | `openai.gpt-oss*` → `/v1`; `openai.*`, `google.gemma-4*`, `xai.grok-4*` → `/openai/v1`; `anthropic.*` → `/anthropic/v1` |

Other models use the default. AWS may add models that need a different prefix; set your
own rules for those. The table follows the AWS pages for the
[Responses API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-responses-api.html),
[Messages API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-messages-api.html),
[GPT-OSS](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-120b.html),
[GPT-5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-55.html),
[Gemma 4](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-google-gemma-4-31b.html),
[Grok 4.3](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-xai-grok-4-3.html) and
[region prefixes](https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html).

### Setting rules from the CLI

```bash
nemo inference providers create my-provider \
  --backend-config '{"host_url":"https://api.example.com/deployment"}' \
  --request-path-rewrite-rules '{"default_prefix":"/v1","model_prefix_overrides":[{"model_pattern":"vendor.*","prefix":"/openai/v1"}]}'
```
