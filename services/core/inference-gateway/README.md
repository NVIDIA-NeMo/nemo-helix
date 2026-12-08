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

Existing clients can continue using top-level `host_url`, `api_key_secret_name`, and `auth_header_format`. Omitted `backend_type` means `generic_http`. POST creation accepts either legacy or nested configuration, not both populated. Every create/update stores nested configuration; reads expose both forms for compatibility, including for old records that have not yet been updated.

To update a provider, send a `PUT` request to `/apis/models/v2/workspaces/{workspace}/providers/{name}` with the complete configuration you want to save. Include the endpoint and any optional settings you want to retain. Omitting the API-key secret reference removes it; omitting the authentication-header format restores the default. If the named provider does not exist, PUT creates it.

Supply connection settings either inside `backend_config` or through the legacy top-level fields. Prefer sending only one representation.

Provider reads return both representations for compatibility. PUT accepts both only when the complete connection settings agree: endpoint, secret reference, and authentication-header format. Conflicting copies are rejected with 422, regardless of what is currently stored. This rule applies to both creation and updates, so retrying the same request cannot select a different connection. POST creation still requires only one representation. Updates of old records migrate storage automatically; reads do not modify storage.

PATCH updates an existing provider only (404 if absent). Omitted fields preserve storage;
explicit null clears nullable fields. `backend_config` and Runtime's nested discovery flags
merge within the same backend; supplied maps/lists and the rewrite-rule object replace the
whole field. A backend switch requires a valid new nested config and never inherits the old
backend's connection fields. Flat HTTP fields are accepted, but duplicating a field flat and
nested is rejected. Required fields such as `host_url` cannot be null.

The service validates and authorizes the effective connection before mutation, including a
retained secret when the endpoint changes. Any PATCH retaining an HTTP secret rechecks access.
Existing entity optimistic locking rejects concurrent writes with 409. Deployment endpoint
updates use PATCH to preserve unrelated settings. After provider selection and before any secret
write, setup checks `/cluster-info` and the advertised provider API. It uses nested PATCH when
supported, otherwise a compatible PUT carrying existing writable settings. Stable 0.11/0.12 servers
with no OpenAPI endpoint use legacy flat PUT; unknown capability or authentication failures stop
before mutation. Setup explicitly selects its HTTP authentication, clearing absent selected
credentials. The public CLI `providers update` still uses PUT; use the typed
`ModelsClient.patch_provider` or HTTP API for PATCH.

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

## Discovery failure recovery

The Models controller retains the last known model mappings when discovery fails.
For a previously READY provider, nine consecutive transient discovery failures leave
it READY; the tenth moves it to recoverable ERROR with a bounded diagnostic message.
ERROR providers retry discovery every 60 seconds. A successful discovery clears the
failure streak and message, restores READY, and publishes the new catalog (including
an empty catalog). HTTP 401/403 discovery rejections still move providers to ERROR
immediately.

The pre-threshold streak lives in the controller's reconciler and resets on controller
restart, successful or unsupported discovery, provider removal, or a connection update
that resets status to CREATED. The recoverable ERROR marker is persisted, so a demoted
provider continues retrying after restart and cannot become LOST merely because it was
created long ago. Newly CREATED/UNKNOWN providers retain their existing 30-second error
grace period and initial-failure LOST policy.

For generic HTTP providers, a missing or noncompliant `/v1/models` endpoint is not a
transient failure: the provider stays READY with model entity routing disabled. Direct
provider proxy requests do not require READY status or discovered model mappings and
continue to forward the caller's upstream model ID. Discovery is not an inference API
compatibility check.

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

`request_path_rewrite_rules` is an optional **top-level** provider field, shared by
all backends. For example:

```json
{
  "default_prefix": "/v1",
  "model_prefix_overrides": [
    {"model_pattern": "vendor.special-model", "prefix": "/custom/v1"},
    {"model_pattern": "vendor.*", "prefix": "/openai/v1"}
  ]
}
```

Patterns match the final upstream body `model` after Helix model mapping and provider
body overrides, not Helix entity IDs. Matching is case-sensitive shell glob matching
(`*`, `?`, `[seq]`, `[!seq]`), and **first match wins**, without specificity ranking.
An exact model ID is a pattern without wildcards. The chosen override replaces the
default prefix; they never combine. Missing/non-string model values use only the
default. Native resource IDs in paths, ARNs, and model-less Responses retrievals are
not parsed to infer a model. Callers may need a dedicated provider/rule default for
these operations.

Omitted or `null` rules keep generic HTTP URL joining **unchanged** and select curated
AWS defaults. A supplied object replaces the entire built-in set, never merges it.
Within that object, `default_prefix` defaults to `""` and `model_prefix_overrides` to
`[]`; `{}` therefore disables all built-in prefix injection while still using the
boundary composition algorithm. PUT replacement updates must carry rules forward to
keep them; omission/null restores backend defaults. PATCH omission retains rules, while
explicit null restores defaults and a supplied object replaces the entire rule set. The existing Studio edit form
preserves rules but does not expose a new editor.

Prefixes must be empty or absolute URI paths, not URLs: no authority, query, fragment,
whitespace, dot traversal, encoded separators, or nested percent escapes. Deployment
segments and normal path characters are allowed. First the configured endpoint uses standard
HTTP-library URL preparation (IDNA hostnames, spaces, normal escape canonicalization, without
double encoding). Then the raw incoming suffix is attached, unless middleware intentionally
replaced it. The algorithm compares **encoded** case-sensitive segments; a caller's `%2F` is
never decoded to a path separator:

1. Merge the selected prefix with the incoming suffix using the maximal whole-segment
   suffix/prefix overlap, or concatenate if there is none.
2. Merge the host URL's path with that result using the same algorithm.
3. Normalize boundary slashes, retain the incoming trailing slash, and preserve interior
   deployment/operation segments. Never remove arbitrary interior occurrences.

Examples (paths only):

| Host path | Selected prefix | Incoming suffix | Outgoing path |
| --- | --- | --- | --- |
| `/proxy` | `/openai/v1` | `chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy` | `/openai/v1` | `v1/chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy/openai` | `/openai/v1` | `openai/v1/chat/completions` | `/proxy/openai/v1/chat/completions` |
| `/proxy/v1` | `/openai/v1` | `v1/chat/completions` | `/proxy/v1/openai/v1/chat/completions` |
| `/proxy` | `/openai/v1` | `anthropic/v1/messages` | `/proxy/openai/v1/anthropic/v1/messages` |

The last two are deliberate: `/proxy/v1` could be a deployment path, and the gateway
cannot infer API semantics. Use an unversioned endpoint or explicitly chosen rules if
you don't want both prefixes. Caller-supplied full paths are not an escape hatch from
rules. No API conflict rejection, body translation, compatibility filtering, or fallback
policy is performed. The actual API operation remains the caller's responsibility.

Curated defaults (independently derived from AWS documentation, not copied from an SDK):

| Backend | Default | Ordered model overrides |
| --- | --- | --- |
| Runtime | `""` (preserves native/model-less paths) | `openai.*` → `/openai/v1`; `anthropic.*` → `/anthropic/v1`, including documented geographic/global system-profile prefixes |
| Mantle | `/v1` | `openai.gpt-oss*` → `/v1`; `openai.*`, `google.gemma-4*`, `xai.grok-4*` → `/openai/v1`; `anthropic.*` → `/anthropic/v1` |

Unknown models use the default, not an inferred protocol. These family rules are
convenience defaults, not an exhaustive compatibility matrix or a promise about future
models. Repair them through ordinary provider updates as AWS evolves. In particular,
Runtime callers using other OpenAI-compatible families may need explicit rules/full
paths; model-less Mantle retrievals needing `/openai/v1` need a matching default.

Provenance: [Responses API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-responses-api.html),
[Messages API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-messages-api.html),
[GPT-OSS](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-120b.html),
[GPT-5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-55.html),
[Gemma 4](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-google-gemma-4-31b.html),
[Grok 4.3](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-xai-grok-4-3.html),
[system profile IDs](https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html).
No upstream code/table was imported, so no third-party code license or notice was added.

Discovery remains independent: Runtime catalog SDK calls, Mantle's origin `/v1/models`,
and generic HTTP's existing `GET .../-/v1/models` are not rewritten. AWS and HTTP with rules
preserve encoded incoming path suffixes; rule-free HTTP retains legacy path preparation/joining.
Both rule-free and rule-enabled HTTP append the same raw incoming query after URL preparation,
preserving duplicates, order and escapes. Any configured endpoint query is prepared separately
and precedes the caller query. AWS retains duplicate values but canonicalizes query encoding
before signing. Body/header defaults and required overrides, secret authentication, caller
context, then AWS signing still apply in their existing order, with the final rewritten URL
signed before transport.

Generic HTTP diagnostic URL targets omit userinfo, query and fragment without changing the
wire URL. This does not scrub arbitrary upstream bodies or exception text. Rewrite guarantees
apply to requests traversing the gateway, not static provider-direct helpers or their callers.

The CLI accepts `--request-path-rewrite-rules` JSON on provider create/update; the same
field works in `--input-data`, `--input-file`, and generated Python (`-f code`):

```bash
nemo inference providers create my-provider \
  --backend-config '{"host_url":"https://api.example.com/deployment"}' \
  --request-path-rewrite-rules '{"default_prefix":"/v1","model_prefix_overrides":[{"model_pattern":"vendor.*","prefix":"/openai/v1"}]}'
```
