# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import copy
import json
import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from enum import Enum
from functools import partial

import httpx
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from openai import AsyncOpenAI
from pydantic import BaseModel, Field, field_validator

from nhx_evals_sdk.inference import (
    InferenceFn,
    PreprocessRequest,
    deep_merge,
    infer_with_token_fallback,
    merge_default_headers,
    requests_log_var,
)
from nhx_evals_sdk.logging_utils import escape_log_value
from nhx_evals_sdk.resilience.classifier import endpoint_identity
from nhx_evals_sdk.session import session_cache, session_lock
from nhx_evals_sdk.values import Model

_logger = logging.getLogger(__name__)

#: Probes must survive a reasoning model's thinking budget; too small and truncated output looks
#: identical to an endpoint that ignored the encoding.
_PROBE_MAX_TOKENS = 4096

#: The marker name must stay unguessable: the probe never shows this schema to the model, so a
#: mode only passes when the server actually injected the grammar.
_DEFAULT_PROBE_SCHEMA: dict = {
    "type": "object",
    "properties": {"__nhx_probe_score": {"type": "integer"}},
    "required": ["__nhx_probe_score"],
    "additionalProperties": False,
}


def _default_probe_schema() -> dict:
    """Return a fresh copy; the constant must never reach a request payload."""
    return copy.deepcopy(_DEFAULT_PROBE_SCHEMA)


class StructuredOutputMode(str, Enum):
    OPENAI_RESPONSE_FORMAT = "openai_response_format"
    ROOT_GUIDED_JSON = "root_guided_json"
    NVEXT_GUIDED_JSON = "nvext_guided_json"
    UNSUPPORTED = "unsupported"


class StructuredOutput(BaseModel):
    name: str | None = None
    json_schema: dict = Field(alias="schema")
    strict: bool = False

    @field_validator("json_schema")
    @classmethod
    def validate_json_schema(cls, value: dict):
        validator = validator_for(value)
        validator.check_schema(value)
        return value


class InferenceStructuredOutput(PreprocessRequest):
    """Format structured output request parameters based on provider mode."""

    def __init__(self, mode: StructuredOutputMode, structured_output: dict, *, resolved: bool = True):
        """Build the hook.

        Args:
            mode: Structured output encoding to emit.
            structured_output: ``{"schema": ..., "strict": ...}`` payload.
            resolved: Whether ``mode`` reflects a real endpoint probe. Callers passing a
                provisional default must set this False so unprobed use is reported.
        """
        if not structured_output:
            raise ValueError("structured_output cannot be empty")
        try:
            output = StructuredOutput(**structured_output)
            self._json_schema = output.json_schema
            self._strict = output.strict
            self.mode = mode
            self._resolved = resolved
            self._warned_unresolved = False
            self.inference_param = self._build_inference_param(mode)
        except SchemaError as e:
            raise ValueError("structured output contains invalid JSON schema") from e

    @property
    def json_schema(self) -> dict:
        return self._json_schema

    @property
    def resolved(self) -> bool:
        """Whether the mode reflects a real endpoint probe rather than a provisional default."""
        return self._resolved

    def set_mode(self, mode: StructuredOutputMode) -> None:
        """Set the encoding, marking it as reflecting a real endpoint probe."""
        self.mode = mode
        self._resolved = True
        self.inference_param = self._build_inference_param(mode)

    def _build_inference_param(self, mode: StructuredOutputMode) -> dict:
        if mode == StructuredOutputMode.OPENAI_RESPONSE_FORMAT:
            return {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "structured_output",
                        "schema": self._json_schema,
                        "strict": self._strict,
                    },
                }
            }
        if mode == StructuredOutputMode.ROOT_GUIDED_JSON:
            return {"extra_body": {"guided_json": self._json_schema}}
        if mode == StructuredOutputMode.NVEXT_GUIDED_JSON:
            return {"extra_body": {"nvext": {"guided_json": self._json_schema}}}
        if mode == StructuredOutputMode.UNSUPPORTED:
            return {}
        raise ValueError(f"Unsupported structured output mode: {mode}")

    def _apply_fallback_instruction(self, request: dict) -> dict:
        schema_str = json.dumps(self._json_schema, separators=(",", ":"))
        instruction = f"Return ONLY valid JSON and ensure it matches this JSON schema exactly: {schema_str}"
        if request.get("messages"):
            msg = request["messages"][0]
            if msg.get("role") == "system":
                request["messages"][0]["content"] = f"{instruction} {msg['content']}"
            else:
                request["messages"].insert(0, {"role": "system", "content": instruction})
        elif request.get("prompt"):
            request["prompt"] = f"{instruction} {request['prompt']}"
        return request

    def preprocess(self, request: dict, id: str | None = None) -> dict:
        _ = id  # Required by preprocess hook interface.
        if not self._resolved and not self._warned_unresolved:
            # Once per hook, not per row.
            self._warned_unresolved = True
            _logger.warning(
                "Structured output encoding was never resolved against the endpoint; sending %s as "
                "a guess. Call detect_structured_output_mode() (or "
                "resolve_target_structured_output_mode()) before generating, or the constraint may "
                "be silently dropped.",
                self.mode.value,
            )
        if self.mode == StructuredOutputMode.UNSUPPORTED:
            return self._apply_fallback_instruction(request)
        # Use merge instead of update to avoid overwriting nested dicts
        return deep_merge(request, self.inference_param)


def pop_unresolved_format(hooks: list[PreprocessRequest]) -> InferenceStructuredOutput | None:
    """Take a row-local copy of the automatic format hook, leaving explicit hooks in order."""
    for index, hook in enumerate(hooks):
        if isinstance(hook, InferenceStructuredOutput) and not hook.resolved:
            hooks.pop(index)
            return copy.copy(hook)
    return None


def default_structured_output_mode(format: str | None = None) -> StructuredOutputMode:
    """Return the provisional mode used before preflight probes the endpoint.

    ``format`` is accepted for compatibility and ignored.
    """
    _ = format
    return StructuredOutputMode.OPENAI_RESPONSE_FORMAT


_FORMAT_ERROR_CODES = {
    "unsupported_parameter",
    "unsupported_value",
    "unknown_parameter",
    "invalid_value",
    "invalid_type",
    "invalid_parameter",
    "invalid_request_error",
}
_FORMAT_FIELD = r"\b(?:response_format|json_schema|guided_json|nvext|extra_body)(?:\.\w+)*\b"
_FORMAT_REJECTION = re.compile(
    rf"(?:unsupported(?: (?:parameter|field|value))?|invalid value|(?:unknown|unrecognized) (?:field|parameter)"
    rf"|unrecognized request argument supplied|unexpected keyword argument|does not support|extra_forbidden"
    rf"|extra inputs are not permitted)(?: for)?[:\s]+(?:the )?{_FORMAT_FIELD}"
    rf"|{_FORMAT_FIELD}\s+(?:parameter |field )?(?:is |are )?(?:unsupported|not supported|not permitted)",
    re.IGNORECASE,
)


def _rejects_format_field(detail: object) -> bool:
    if isinstance(detail, list):
        # FastAPI identifies validation errors by field path. Request echoes can contain unrelated fields.
        return bool(detail) and all(
            isinstance(item, dict)
            and isinstance(item.get("loc"), (list, tuple))
            and any(re.fullmatch(_FORMAT_FIELD, str(part)) for part in item["loc"])
            for item in detail
        )
    if isinstance(detail, dict):
        # OpenAI-compatible endpoints can identify the rejected parameter and error code directly.
        code = detail.get("code")
        if param := detail.get("param"):
            if not re.fullmatch(_FORMAT_FIELD, str(param)):
                return False
            if not isinstance(code, str) or not code or code in _FORMAT_ERROR_CODES:
                return True
        detail = detail.get("message")
    return isinstance(detail, str) and bool(_FORMAT_REJECTION.search(detail.translate(str.maketrans("", "", "'\"`"))))


def _is_format_rejection(error: Exception) -> bool:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        response = getattr(error, "response", None)
        if isinstance(response, httpx.Response):
            if response.status_code not in (400, 422):
                return False
            try:
                body = response.json()
            except ValueError:
                body = response.text
            detail = body.get("error", body.get("detail", body)) if isinstance(body, dict) else body
            return _rejects_format_field(detail or str(error))
        if getattr(error, "status_code", None) not in (None, 400, 422):
            return False
        if not isinstance(error.__cause__, Exception):
            return _rejects_format_field(str(error))
        error = error.__cause__
    return False


def _is_probe_valid_json(content: str, probe_schema: dict) -> bool:
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False
    try:
        validator = validator_for(probe_schema)
        validator.check_schema(probe_schema)
        validator(probe_schema).validate(obj)
        return True
    except Exception:
        return False


class DeferredProbeError(RuntimeError):
    """A run-level preflight failure discovered while rendering a row."""


@contextmanager
def deferred_probe() -> Generator[None]:
    """Keep probe traffic out of row traces and failures out of row recovery."""
    token = requests_log_var.set([])
    try:
        yield
    except Exception as error:
        if session_cache() is None:
            raise  # A direct scorer has no row-error handler.
        raise DeferredProbeError(f"Structured output preflight failed: {error}") from error
    finally:
        requests_log_var.reset(token)


async def detect_structured_output_mode(
    *,
    format: str | None = None,
    model: Model,
    inference_fn: InferenceFn,
    api_key: str | None,
    probe_schema: dict | None = None,
    use_chat: bool = True,
    client: AsyncOpenAI | None = None,
    default_headers: dict[str, str] | None = None,
    use_cache: bool = True,
    direct_cache: dict | None = None,
    request: dict | None = None,
    max_retries: int = 1,
) -> StructuredOutputMode:
    """Detect the structured output mode an endpoint actually honours.

    Chat probes try ``response_format`` first. Both routes try the two ``guided_json`` placements
    before falling back to a prompt instruction.

    Results are cached for the enclosing :func:`begin_evaluation_session`. ``format`` is accepted
    for compatibility and ignored.
    """
    _ = format

    context = {key: request[key] for key in ("model", "extra_headers", "extra_query") if request and key in request}

    async def probe() -> StructuredOutputMode:
        transport = (
            partial(inference_fn, client=client, default_headers=default_headers)
            if client is not None or default_headers
            else inference_fn
        )
        mode = await _probe_structured_output_mode(
            model=model,
            inference_fn=transport,
            api_key=api_key,
            probe_schema=probe_schema,
            max_retries=max_retries,
            use_chat=use_chat,
            context=context,
        )
        _logger.info("Structured output probe for %s selected %s", escape_log_value(model.name), mode.value)
        return mode

    cache = session_cache()
    if cache is None:
        cache = direct_cache
    if cache is None or not use_cache:
        return await probe()

    headers = merge_default_headers(model, default_headers)
    identity = endpoint_identity(
        str(client.base_url) if client else model.url,
        model.name,
        json.dumps([api_key or model.api_key, headers, context], sort_keys=True),
    )
    cache_key = ("structured_output_mode", model.url, identity, client, id(inference_fn), use_chat)
    # Keep callback identities live for this session, including unhashable callable objects.
    cache.setdefault(("inference_fn", id(inference_fn)), inference_fn)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    async with session_lock(cache_key, cache=cache):
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        mode = await probe()
        cache[cache_key] = mode
        return mode


async def _probe_structured_output_mode(
    *,
    model: Model,
    inference_fn: InferenceFn,
    api_key: str | None,
    probe_schema: dict | None,
    max_retries: int,
    use_chat: bool,
    context: dict,
) -> StructuredOutputMode:
    """Probe an endpoint for the structured output encoding it honours, without consulting cache."""
    probe_schema = _default_probe_schema() if probe_schema is None else probe_schema

    # Must not name the schema: every mode would then pass and enforcement would silently vanish.
    probe_message = "Return ONLY a JSON object that matches the provided schema exactly. No prose or code fences."
    base_request: dict = {"max_tokens": _PROBE_MAX_TOKENS, **context}
    if use_chat:
        base_request["messages"] = [{"role": "user", "content": probe_message}]
    else:
        base_request["prompt"] = probe_message
    # Deep-copied so `probe_schema` stays unreachable from the request: Pydantic copies only a
    # dict's top level, and `probe_schema` is what the response is validated against.
    try:
        probe = InferenceStructuredOutput(StructuredOutputMode.UNSUPPORTED, {"schema": copy.deepcopy(probe_schema)})
    except ValueError:
        return StructuredOutputMode.UNSUPPORTED

    candidates = [StructuredOutputMode.ROOT_GUIDED_JSON, StructuredOutputMode.NVEXT_GUIDED_JSON]
    if use_chat:
        candidates.insert(0, StructuredOutputMode.OPENAI_RESPONSE_FORMAT)

    async def send_probe() -> dict:
        return await inference_fn(model, {**base_request, **probe.inference_param}, max_retries, api_key=api_key)

    for mode in candidates:
        probe.set_mode(mode)
        try:
            response = await infer_with_token_fallback(send_probe, base_request)
        except Exception as error:
            if _is_format_rejection(error):
                continue
            raise
        choices = response.get("choices") if isinstance(response, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        choice = choices[0]
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else choice.get("text")
        if isinstance(content, str) and _is_probe_valid_json(content, probe_schema):
            return mode
        if choice.get("finish_reason") == "length":
            _logger.warning(
                "Structured output probe for %s hit the %d-token budget, so support for %s "
                "could not be determined; enforcement may be dropped for this run.",
                escape_log_value(model.name),
                _PROBE_MAX_TOKENS,
                mode.value,
            )
    return StructuredOutputMode.UNSUPPORTED
