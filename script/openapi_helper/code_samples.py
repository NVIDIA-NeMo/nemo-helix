# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Generate ``x-codeSamples`` for operations whose Fern-generated samples cannot run as written.

Fern generates its request snippets from the operation alone. Three shapes come out wrong:

- A bodyless success response (204/205): every tab parses or prints the empty body, so a
  successful call raises (``response.json()`` on Python, ``await response.json()`` in JavaScript).
- A required form body: the snippet sends an empty form (``payload = ""``).
- Raw-request bodies not described by FastAPI, such as OTLP logs uploads.
- Explicit authenticate examples that demonstrate runtime token variables rather than
  embedding bearer placeholders. Their auth requirement comes from native OpenAPI metadata.

For these operations this module writes explicit Python and JavaScript samples and
SDK overrides for Fern's default Python, JavaScript, and cURL tabs. Binary downloads
use bytes rather than a JSON decoder; raw uploads have representative nonempty content.
Empty 201 responses are handled explicitly. Existing route-authored ``x-codeSamples``
are preserved and mirrored into SDK overrides too. The output depends only on the
spec, so regeneration is idempotent.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

BASE_URL = "http://localhost:8080"
LANGUAGES = ("Python", "JavaScript")
_BODYLESS_STATUSES = {"204", "205"}
_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")

_CURRENT_TIMESTAMP = "__NHX_CURRENT_TIMESTAMP__"

# ExportTraceServiceRequest -> ResourceSpans -> ScopeSpans -> Span, with nonzero
# 16/8-byte IDs. Omitted optional timestamps use the server's ingest time.
_OTLP_TRACES_BASE64 = "CiYSJBIiChAwMTIzNDU2Nzg5YWJjZGVmEggwMTIzNDU2NyoEZGVtbw=="

_OTLP_LOGS_BODY: dict[str, Any] = {
    "resourceLogs": [
        {
            "resource": {
                "attributes": [
                    {"key": "job", "value": {"stringValue": "my-job"}},
                    {"key": "job_attempt", "value": {"stringValue": "1"}},
                    {"key": "job_step", "value": {"stringValue": "train"}},
                    {"key": "job_task", "value": {"stringValue": "0"}},
                ]
            },
            "scopeLogs": [
                {
                    "logRecords": [
                        {
                            "timeUnixNano": "1767225600000000000",
                            "severityText": "INFO",
                            "body": {"stringValue": "Training started"},
                        }
                    ]
                }
            ],
        }
    ]
}


@dataclass(frozen=True)
class SampleRequest:
    """Everything a sample needs: one request and whether its success response has a body."""

    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: str | None = None
    reads_body: bool = True
    binary_response: bool = False
    requires_bearer_token: bool = False
    body_is_base64: bool = False
    body_uses_current_timestamp: bool = False
    comment: str = ""

    def __post_init__(self) -> None:
        if self.requires_bearer_token and any(key.lower() == "authorization" for key in self.headers):
            raise ValueError("Use bearer-token semantics instead of a literal Authorization header")


# Requests that need custom sample content or guidance.
_EXPLICIT: dict[tuple[str, str], dict[str, Any]] = {
    ("get", "/apis/auth/authenticate"): {},
    ("post", "/apis/auth/authenticate"): {},
    ("delete", "/apis/models/v2/workspaces/{workspace}/providers/by-id/{provider_id}"): {
        "comment": "Replace 1 with the db_version returned when you read the provider.",
    },
    ("post", "/apis/intake/v2/workspaces/{workspace}/ingest/atif"): {
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "agent": {"name": "my-agent", "version": "1.0"},
                # Omitting the optional timestamp uses ingest time, not a stale literal.
                "steps": [{"step_id": 1, "source": "user", "message": "Hello!"}],
            }
        ),
        "reads_body": False,
    },
    ("post", "/apis/intake/v2/workspaces/{workspace}/ingest/spans"): {
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(
            {
                "source": "my-agent",
                "spans": [
                    {
                        "trace_id": "my-trace",
                        "span_id": "my-span",
                        "name": "Agent request",
                        "started_at": _CURRENT_TIMESTAMP,
                        "input": "Hello!",
                        "output": "Hello from Helix!",
                    }
                ],
            }
        ),
        "body_uses_current_timestamp": True,
        "reads_body": False,
    },
    ("post", "/apis/intake/v2/workspaces/{workspace}/ingest/otlp/v1/traces"): {
        "headers": {"Content-Type": "application/x-protobuf"},
        "body": _OTLP_TRACES_BASE64,
        "body_is_base64": True,
    },
    ("patch", "/apis/intake/v2/workspaces/{workspace}/evaluations/{name}"): {
        "headers": {"Content-Type": "application/json"},
        # Change a mutable field without replacing membership or immutable fields.
        "body": json.dumps({"description": "Reviewed evaluation results"}),
    },
    ("post", "/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs"): {
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(_OTLP_LOGS_BODY, separators=(",", ":")),
    },
}


def _resolve(spec: dict, node: Any) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        target: Any = spec
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        node = target
    return node


def _path_value(path: str, param: str) -> str:
    """A readable placeholder for a path parameter, named after the collection it indexes."""
    if param == "workspace":
        return "default"
    if param in {"path", "path:path"}:
        return "example.txt"
    segments = path.split("/")
    index = segments.index("{" + param + "}")
    collection = segments[index - 1] if index > 0 else param
    singular = collection[:-1] if collection.endswith("s") else collection
    return f"my-{singular}"


def _url(path: str) -> str:
    return BASE_URL + re.sub(r"\{([^}]+)\}", lambda m: _path_value(path, m.group(1)), path)


def _required_query(spec: dict, operation: dict) -> str:
    values = {}
    for param_ref in operation.get("parameters", []):
        param = _resolve(spec, param_ref)
        if param.get("in") != "query" or not param.get("required"):
            continue
        name = param["name"]
        schema = _resolve(spec, param.get("schema", {}))
        values[name] = param.get("example", schema.get("example", schema.get("minimum", f"YOUR_{name.upper()}")))
    return urlencode(values)


def _is_bodyless(operation: dict) -> bool:
    success = [str(code) for code in operation.get("responses", {}) if str(code).startswith("2")]
    return bool(success) and all(code in _BODYLESS_STATUSES for code in success)


def _required_form_body(spec: dict, operation: dict) -> str | None:
    """Encode the required fields of a required form body: an enum's first value, else a placeholder."""
    body = _resolve(spec, operation.get("requestBody", {}))
    if not body.get("required"):
        return None
    media = body.get("content", {}).get("application/x-www-form-urlencoded")
    if media is None:
        return None
    schema = _resolve(spec, media.get("schema", {}))
    fields = {}
    for name in schema.get("required", []):
        prop = _resolve(spec, schema.get("properties", {}).get(name, {}))
        fields[name] = prop["enum"][0] if prop.get("enum") else f"YOUR_{name.upper()}"
    return urlencode(fields)


def _requires_bearer_token(spec: dict, operation: dict) -> bool:
    """Require bearer credentials only when every documented auth alternative does."""
    schemes = spec.get("components", {}).get("securitySchemes", {})
    requirements = operation.get("security", [])
    return bool(requirements) and all(
        any(
            schemes.get(name, {}).get("type") == "http" and schemes[name].get("scheme", "").lower() == "bearer"
            for name in requirement
        )
        for requirement in requirements
    )


def sample_request(spec: dict, path: str, method: str, operation: dict) -> SampleRequest | None:
    """The request to document for one operation, or None when Fern's own samples are correct."""
    if operation.get("x-codeSamples"):
        return None
    bearer = _requires_bearer_token(spec, operation)
    url = _url(path)
    if _is_bodyless(operation) and (query := _required_query(spec, operation)):
        url = f"{url}?{query}"
    explicit = _EXPLICIT.get((method, path))
    if explicit is not None:
        return SampleRequest(
            method.upper(),
            url,
            requires_bearer_token=bearer,
            **{"reads_body": not _is_bodyless(operation), **explicit},
        )
    content = _resolve(spec, operation.get("requestBody", {})).get("content", {})
    if "application/octet-stream" in content:
        return SampleRequest(
            method.upper(),
            url,
            headers={"Content-Type": "application/octet-stream"},
            body="Hello, Helix!\n",
            requires_bearer_token=bearer,
        )
    responses = [v for k, v in operation.get("responses", {}).items() if str(k).startswith("2")]
    if responses and all("application/octet-stream" in v.get("content", {}) for v in responses):
        return SampleRequest(method.upper(), url, binary_response=True, requires_bearer_token=bearer)
    form = _required_form_body(spec, operation)
    if form is not None:
        return SampleRequest(
            method.upper(),
            url,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
            reads_body=not _is_bodyless(operation),
            requires_bearer_token=bearer,
        )
    if _is_bodyless(operation):
        return SampleRequest(method.upper(), url, reads_body=False, requires_bearer_token=bearer)
    return None


def _q(value: str) -> str:
    """A double-quoted string literal valid in every target language (ASCII-only escapes)."""
    return json.dumps(value)


def _python(r: SampleRequest) -> str:
    lines = (["import os"] if r.requires_bearer_token else []) + ["import requests", ""]
    if r.comment:
        lines.append(f"# {r.comment}")
    lines.append(f"url = {_q(r.url)}")
    args = ["url"]
    headers = [f"{_q(k)}: {_q(v)}" for k, v in r.headers.items()]
    if r.requires_bearer_token:
        lines += [
            "# Set NHX_ACCESS_TOKEN to a raw access token before running.",
            'token = os.environ["NHX_ACCESS_TOKEN"]',
        ]
        headers.append('"Authorization": f"Bearer {token}"')
    if headers:
        lines.append("headers = {" + ", ".join(headers) + "}")
        args.append("headers=headers")
    if r.body is not None:
        if r.body_is_base64:
            lines += ["import base64", f"payload = base64.b64decode({_q(r.body)})"]
        else:
            lines.append(f"payload = {_q(r.body)}")
            if r.body_uses_current_timestamp:
                lines += [
                    "from datetime import datetime, timezone",
                    f"payload = payload.replace({_q(_CURRENT_TIMESTAMP)}, datetime.now(timezone.utc).isoformat())",
                ]
        args.append("data=payload")
    lines += ["", f"response = requests.request({_q(r.method)}, {', '.join(args)})", "response.raise_for_status()"]
    if r.binary_response:
        lines.append("print(response.content)  # raw file bytes, not JSON")
    else:
        lines.append("print(response.json())" if r.reads_body else "print(response.status_code)  # no response body")
    return "\n".join(lines) + "\n"


def _javascript(r: SampleRequest) -> str:
    lines = [f"// {r.comment}"] if r.comment else []
    headers = [f"{_q(k)}: {_q(v)}" for k, v in r.headers.items()]
    if r.requires_bearer_token:
        lines += [
            "// Supply `token` from your application's authentication flow before running.",
            "// Do not embed a real token in frontend source or build-time environment variables.",
        ]
        headers.append('"Authorization": `Bearer ${token}`')
    if r.body_uses_current_timestamp:
        lines.append(f"const payload = {_q(r.body)}.replace({_q(_CURRENT_TIMESTAMP)}, new Date().toISOString());")
    lines += [f"const response = await fetch({_q(r.url)}, {{", f"  method: {_q(r.method)},"]
    if headers:
        lines.append("  headers: {" + ", ".join(headers) + "},")
    if r.body is not None:
        body = (
            f"Uint8Array.from(atob({_q(r.body)}), c => c.charCodeAt(0))"
            if r.body_is_base64
            else "payload"
            if r.body_uses_current_timestamp
            else _q(r.body)
        )
        lines.append(f"  body: {body},")
    lines += ["});", "if (!response.ok) throw new Error(`HTTP ${response.status}`);"]
    lines.append(
        "console.log(await response.arrayBuffer());"
        if r.binary_response
        else "console.log(await response.json());"
        if r.reads_body
        else "console.log(response.status); // no response body"
    )
    return "\n".join(lines) + "\n"


_RENDERERS = {"Python": _python, "JavaScript": _javascript}


def _curl(r: SampleRequest) -> str:
    args = ["curl --fail-with-body", "--request " + shlex.quote(r.method), shlex.quote(r.url)]
    args += ["--header " + shlex.quote(f"{k}: {v}") for k, v in r.headers.items()]
    guidance = f"# {r.comment}\n" if r.comment else ""
    if r.requires_bearer_token:
        guidance += ': "${NHX_ACCESS_TOKEN:?Set NHX_ACCESS_TOKEN to a raw access token}"\n'
        args.append('--header "Authorization: Bearer ${NHX_ACCESS_TOKEN}"')
    if r.body is not None:
        if r.body_is_base64:
            guidance += f"printf %s {shlex.quote(r.body)} | base64 -d | "
            args.append("--data-binary @-")
        elif r.body_uses_current_timestamp:
            guidance += "timestamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)\n"
            args.append("--data-binary " + shlex.quote(r.body).replace(_CURRENT_TIMESTAMP, "'\"${timestamp}\"'"))
        else:
            args.append("--data-binary " + shlex.quote(r.body))
    if r.binary_response:
        args.append("--output example.txt")
    return guidance + " \\\n  ".join(args) + "\n"


def render_samples(request: SampleRequest) -> list[dict[str, str]]:
    return [{"lang": lang, "source": _RENDERERS[lang](request)} for lang in LANGUAGES]


def add_code_samples(spec: dict) -> dict:
    """Attach generated ``x-codeSamples`` to every operation Fern would otherwise get wrong."""
    for path, item in spec.get("paths", {}).items():
        for method in _METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            request = sample_request(spec, path, method, operation)
            if request is not None:
                operation["x-codeSamples"] = render_samples(request)
            # settings.http-snippets enables Fern's generated tabs, which take precedence
            # over Redocly x-codeSamples. Override the SDK tabs for *all* custom samples,
            # including route-authored ones and HEAD, not just bearer-auth operations.
            overrides = {
                sample["lang"].lower(): sample["source"]
                for sample in operation.get("x-codeSamples", [])
                if sample["lang"] in LANGUAGES
            }
            if request is not None:
                overrides = {"curl": _curl(request), **overrides}
            if overrides:
                examples = operation.setdefault("x-fern-examples", [])
                if not examples:
                    examples.append({})
                # Preserve request/response examples and unrelated SDKs. Every example
                # must carry the override, otherwise selecting one revives the fallback.
                for example in examples:
                    samples = example.setdefault("code-samples", [])
                    samples[:] = [sample for sample in samples if sample.get("sdk") not in overrides]
                    samples.extend({"sdk": sdk, "code": code} for sdk, code in overrides.items())
    return spec
