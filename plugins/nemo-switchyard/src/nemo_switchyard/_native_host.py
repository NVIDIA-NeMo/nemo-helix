# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host loop for native Switchyard ``Algorithm.run_stream`` (CallModel / Done)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from httpx import AsyncClient
from nemo_helix_plugin.inference_middleware import (
    InferenceMiddlewareError,
    InferenceRequest,
    NemoInferenceMiddleware,
    PluginStateNamespace,
)
from nemo_helix_plugin.inference_routing import (
    JUDGE_SCORE_STATE_KEY,
    JUDGE_THRESHOLD_STATE_KEY,
    ROUTER_SESSION_STATE_KEY,
    SELECTED_MODEL_STATE_KEY,
)
from nemo_switchyard._native_availability import load_libsy, native_rust_bindings_available
from nemo_switchyard._openai_protocol import (
    apply_llm_request_to_openai_body,
    llm_request_to_openai_chat,
    openai_chat_to_agg,
    openai_chat_to_llm_request,
)

JUDGE_HTTP_TIMEOUT_SECONDS = 30.0
NATIVE_STREAM_TIMEOUT_SECONDS = 60.0
_SESSION_HEADER = "x-switchyard-session-id"
_REQUEST_ID_HEADER = "x-request-id"


class JudgeTransport(Protocol):
    async def complete(
        self,
        model_entity_id: str,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]: ...


@dataclass
class NativeBinding:
    """Per-VM Algorithm and model map passed to ``run_stream``."""

    algorithm: Any
    models: dict[str, list[str]]
    config_type: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def native_request_dict(body: Mapping[str, Any]) -> dict[str, Any]:
    """Copy an OpenAI Chat body into a libsy ``LlmRequest`` dict."""
    return openai_chat_to_llm_request(dict(body))


def require_openai_chat_path(path: str) -> None:
    if path.lstrip("/") != "v1/chat/completions":
        raise InferenceMiddlewareError(
            "Native Switchyard routing supports only v1/chat/completions; protocol translation is not available.",
            status_code=400,
        )


def routing_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Headers libsy may read (session affinity). Never forwards caller credentials."""
    allowed = {_SESSION_HEADER, _REQUEST_ID_HEADER}
    return {key: value for key, value in headers.items() if key.lower() in allowed}


def wrap_llm_response(payload: Mapping[str, Any]) -> Any:
    agg = openai_chat_to_agg(dict(payload))
    if native_rust_bindings_available():
        return load_libsy().LlmResponse.Agg(agg)
    return agg


def apply_outcome_to_request(
    request: InferenceRequest,
    outcome: Any,
    original_llm_request: dict[str, Any] | None = None,
) -> None:
    selected = list(getattr(outcome, "selected_model_ids", ()) or ())
    if not selected:
        raise InferenceMiddlewareError(
            "Switchyard Done outcome had no selected_model_ids",
            status_code=500,
        )
    rewritten = getattr(outcome, "request", None)
    if isinstance(rewritten, dict) and rewritten != original_llm_request:
        request.body = apply_llm_request_to_openai_body(request.body, rewritten, original_llm_request)
    request.body["model"] = selected[0]
    request.typed_body = request.body


class IgwJudgeTransport:
    """Provider-direct judge HTTP with provider auth, never caller credentials."""

    def __init__(
        self,
        middleware: NemoInferenceMiddleware,
        *,
        timeout: float = JUDGE_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._middleware = middleware
        self._timeout = timeout

    async def complete(
        self,
        model_entity_id: str,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        del headers
        try:
            target = self._middleware.get_inference_url_and_model(model_entity_id)
        except ValueError as exc:
            raise InferenceMiddlewareError(
                f"Switchyard judge provider has an invalid configuration: {exc}",
                status_code=422,
            ) from exc
        if target.missing_secret_name:
            raise InferenceMiddlewareError(
                f"Switchyard judge provider secret {target.missing_secret_name!r} is not cached; "
                "IGW must refresh ModelCache before native judge calls.",
                status_code=502,
            )
        url = f"{target.model_provider_gateway_url.rstrip('/')}/chat/completions"
        payload = {
            **target.default_extra_body,
            **body,
            "model": target.served_model_name,
            **target.required_extra_body,
        }
        try:
            async with AsyncClient(timeout=httpx.Timeout(self._timeout)) as client:
                response = await client.post(url, json=payload, headers=target.outbound_headers)
        except httpx.TimeoutException as exc:
            raise InferenceMiddlewareError(
                f"Switchyard judge timed out after {self._timeout}s",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            raise InferenceMiddlewareError(f"Switchyard judge request failed: {exc}", status_code=502) from exc
        if response.status_code >= 400:
            detail = " ".join((response.text or "").split())[:500]
            suffix = f": {detail}" if detail else ""
            raise InferenceMiddlewareError(
                f"Switchyard judge returned HTTP {response.status_code}{suffix}",
                status_code=502,
            )
        data = response.json()
        if not isinstance(data, dict):
            raise InferenceMiddlewareError("Switchyard judge returned a non-object JSON body", status_code=502)
        return data


async def _serve_call(
    call: Any,
    transport: JudgeTransport,
    headers: dict[str, str],
    lock: asyncio.Lock | None,
) -> None:
    models = list(getattr(call, "models", ()) or ())
    if not models:
        error = InferenceMiddlewareError("Switchyard CallModel listed no models", status_code=500)
        await _finish_call(call.fail, error, lock)
        return
    chat_body = llm_request_to_openai_chat(dict(call.request))
    # CallModel responses are consumed as one JSON object below. Never inherit
    # streaming from the user request, even when the final routed call streams.
    chat_body["stream"] = False
    last_error: Exception | None = None
    for model_id in models:
        try:
            payload = await transport.complete(model_id, chat_body, headers)
            await _finish_call(call.respond, wrap_llm_response(payload), lock)
            return
        except InferenceMiddlewareError as exc:
            last_error = exc
            continue
        except Exception as exc:
            last_error = InferenceMiddlewareError(str(exc), status_code=502)
            continue
    assert last_error is not None
    await _finish_call(call.fail, last_error, lock)


async def _finish_call(callback: Any, value: Any, lock: asyncio.Lock | None) -> None:
    if lock is None:
        callback(value)
        return
    async with lock:
        callback(value)


def _immediate_not_wired() -> None:
    raise InferenceMiddlewareError(
        "Switchyard Done.response is set; capability and stage_router do not fill it. "
        "Failing closed rather than returning ImmediateResponse.",
        status_code=500,
    )


async def run_native_stream(
    *,
    algorithm: Any,
    request: InferenceRequest,
    models: Mapping[str, Sequence[str]],
    headers: dict[str, str],
    transport: JudgeTransport,
    timeout: float = NATIVE_STREAM_TIMEOUT_SECONDS,
    lock: asyncio.Lock | None = None,
    state: PluginStateNamespace | None = None,
) -> InferenceRequest:
    """Drive Switchyard routing steps until Done; not OpenAI SSE.

    ``Algorithm.run_stream`` yields ``CallModel`` / ``Done`` routing steps. The
    client's OpenAI Chat ``stream`` flag is preserved on the final routed body so
    IGW still proxies both streaming and non-streaming modalities. Internal judge
    ``CallModel`` hops force ``stream=false``. Does not call the user model when
    ``Done`` carries an immediate response (that path is not wired).
    """
    require_openai_chat_path(request.path)
    try:
        return await asyncio.wait_for(
            _run_native_stream(
                algorithm=algorithm,
                request=request,
                models=models,
                headers=headers,
                transport=transport,
                lock=lock,
                state=state,
            ),
            timeout=timeout,
        )
    except TimeoutError as exc:
        raise InferenceMiddlewareError(
            f"Switchyard run_stream timed out after {timeout}s",
            status_code=504,
        ) from exc


async def _next_stream_step(stream: AsyncIterator[Any], lock: asyncio.Lock | None) -> Any:
    if lock is None:
        return await anext(stream)
    async with lock:
        return await anext(stream)


async def _run_native_stream(
    *,
    algorithm: Any,
    request: InferenceRequest,
    models: Mapping[str, Sequence[str]],
    headers: dict[str, str],
    transport: JudgeTransport,
    lock: asyncio.Lock | None,
    state: PluginStateNamespace | None,
) -> InferenceRequest:
    request_dict = native_request_dict(request.body)
    original_llm_request = deepcopy(request_dict)
    categories = {key: list(value) for key, value in models.items()}
    libsy_headers = routing_headers(headers)
    outcome: Any = None
    if lock is None:
        stream = aiter(algorithm.run_stream(request_dict, categories, headers=libsy_headers or None))
    else:
        async with lock:
            stream = aiter(algorithm.run_stream(request_dict, categories, headers=libsy_headers or None))
    while True:
        try:
            step = await _next_stream_step(stream, lock)
        except StopAsyncIteration:
            break
        call = getattr(step, "call", None)
        if call is not None:
            await _serve_call(call, transport, libsy_headers, lock)
            continue
        done = getattr(step, "outcome", None)
        if done is not None:
            outcome = done
            continue
        raise InferenceMiddlewareError(
            f"Unknown Switchyard step {type(step).__name__}",
            status_code=500,
        )
    if outcome is None:
        raise InferenceMiddlewareError("Switchyard run_stream ended without Done", status_code=500)
    if getattr(outcome, "response", None) is not None:
        _immediate_not_wired()
    apply_outcome_to_request(request, outcome, original_llm_request)
    # The trial recorder can read the choice without adding private fields to the provider request.
    if state is not None:
        state.set(SELECTED_MODEL_STATE_KEY, request.body["model"])
        state.delete(ROUTER_SESSION_STATE_KEY)
        for key, value in libsy_headers.items():
            if key.lower() == _SESSION_HEADER:
                state.set(ROUTER_SESSION_STATE_KEY, value)
                break
        state.delete(JUDGE_SCORE_STATE_KEY)
        state.delete(JUDGE_THRESHOLD_STATE_KEY)
        evidence = getattr(getattr(outcome, "metadata", None), "evidence", None)
        if isinstance(evidence, Mapping) and evidence.get("source") == "llm-classifier":
            # libsy exposes a probability and threshold. Keep free-form evidence out of telemetry.
            for key, state_key in (("score", JUDGE_SCORE_STATE_KEY), ("threshold", JUDGE_THRESHOLD_STATE_KEY)):
                value = evidence.get(key)
                if type(value) in (float, int) and 0 <= value <= 1:
                    state.set(state_key, value)
    return request
