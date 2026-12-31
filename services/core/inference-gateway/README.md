<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Inference Gateway Service

The Inference Gateway is the platform's inference proxy. It accepts provider-, model-, OpenAI-compatible-, and VirtualModel-scoped requests, resolves the target backend through Models service state, applies configured inference middleware, and forwards requests to the backend while preserving streaming and response behavior where possible.

User guide: [Configure Model Providers](../../../docs/run-inference/providers.mdx).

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

Setup keeps a provider's other settings, with one exception: for Anthropic it replaces `default_extra_headers` with the `anthropic-version` header and clears `required_extra_headers`.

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

## Amazon Bedrock

The [user guide](../../../docs/run-inference/providers.mdx#amazon-bedrock) covers setup. This section
covers how the gateway handles the two backend types.

| | `aws_bedrock_runtime` | `aws_bedrock_mantle` |
| --- | --- | --- |
| Settings | `region`, `endpoint_url`, `model_discovery` | `region`, `endpoint_url` |
| Default endpoint | The AWS SDK's regional endpoint | `https://bedrock-mantle.{region}.api.aws`, in the commercial and GovCloud partitions only |
| Signing service | `bedrock` | `bedrock-mantle` |
| Model list | `ListFoundationModels` and `ListInferenceProfiles`, from the regional AWS endpoint | `GET /v1/models` at the root of the endpoint |

### Credentials and signing

- One AWS SDK session in the gateway process finds and refreshes the credentials. The calls that can
  block run in a worker thread.
- A region that comes from the SDK configuration is not saved on the provider.
- Endpoint settings from the AWS environment or config files are ignored, so only `endpoint_url` can
  change where a request goes.
- Signing is the last step. It covers the final URL, headers, and body, after overrides and path
  prefixes.
- The query string is encoded again for signing. Repeated keys are kept.
- Signed requests do not follow redirects.

### Model list

For Runtime, the gateway builds an OpenAI-style list from the AWS calls. `model_discovery` decides which
calls it makes. Model IDs are passed on as AWS returns them.

The list is all or nothing. If one call or page fails, or one entry is malformed, the gateway returns
an error and the controller keeps the models it knew. Turning on inference profiles without permission
to list them therefore stops all updates.

### Errors

For a non-2xx response, the caller gets the status and, if they are recognized, the AWS error code and
request ID. The AWS error body and SDK exception messages are never passed on, because they can contain
account details or signed headers. An error that AWS sends inside a 200 event stream passes through
unchanged.

### Limits

- Native event streams, such as `converse-stream`, work on the provider route only. Model and
  virtual-model routes read the response as JSON or OpenAI SSE and return 502.
- Middleware cannot get a direct URL and headers for these providers, because a signature is valid for
  one request only. This is why Switchyard's judge and closed-book evaluation do not support them.
  Middleware that needs only the served model name can use `get_served_model`.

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
supports. Model discovery ignores the rules.

Escapes in the request path, such as `%2F`, are sent as they are. The query string of a generic HTTP
request is also sent as it is, after any query in `host_url`.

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
