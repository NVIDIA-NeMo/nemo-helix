# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Observe logical inference requests at the client-facing ASGI boundary."""

import asyncio
import json
import re
from collections.abc import Iterator
from time import monotonic
from typing import Any, Self

from pydantic import ConfigDict, TypeAdapter, ValidationError
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import metrics

_PROXY_PATH = re.compile(r"/v2/workspaces/[^/]+/(?:(?P<openai>openai)|provider/[^/]+|model/.+)/-/(?P<operation>.+)")
_PROXY_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_PROTOCOLS = {
    "chat/completions": "openai_chat",
    "completions": "openai_completions",
    "responses": "openai_responses",
    "messages": "anthropic_messages",
}
_OPENAI_CHOICE_PROTOCOLS = {"openai_chat", "openai_completions"}
_CR = ord("\r")
_LF = ord("\n")
# Bound how much response data telemetry holds or parses. An oversized frame is
# skipped, and later frames can still supply output or termination evidence.
_MAX_OBSERVED_BODY_BYTES = 256 * 1024
_MAX_RAW_SSE_OBSERVATION_BYTES = 256 * 1024
_MIN_FRAGMENT_FAST_PATH_BYTES = 1024
_MAX_TRACKED_CHOICES = 128
_JSON_DECODER = TypeAdapter(Any, config=ConfigDict(cache_strings="keys"))
RAW_PROVIDER_PASSTHROUGH = "nhx.inference_gateway.raw_provider_passthrough"
TYPED_SSE_OBSERVATION = "nhx.inference_gateway.observe_parsed_sse"


class ParsedSSEBody(bytes):
    """A complete outbound frame with the Gateway-owned payload it encodes."""

    payload: dict[str, Any] | None

    def __new__(cls, frame: str, payload: dict[str, Any]) -> Self:
        # Starlette's BaseHTTPMiddleware rewraps ASGI messages but preserves their body object.
        body = super().__new__(cls, frame, "utf-8")
        body.payload = payload
        return body


def _json_object(data: bytes | bytearray) -> dict[str, Any] | None:
    if data == b"[DONE]":
        return None
    try:
        payload = _JSON_DECODER.validate_json(data)
    except ValidationError:
        # Preserve inputs accepted by the standard-library decoder, such as UTF-16 JSON.
        try:
            payload = json.loads(data)
        except (ValueError, RecursionError):
            return None
    return payload if isinstance(payload, dict) else None


def _sse_boundaries(data: bytes | bytearray, offset: int) -> Iterator[tuple[int, int]]:
    """Find adjacent SSE line endings in the unscanned suffix."""
    cr = data.find(b"\r", offset)
    if cr < 0:
        while (start := data.find(b"\n\n", offset)) >= 0:
            offset = start + 2
            yield start, offset
        return

    size = len(data)
    # Every blank-line delimiter contains an LF/LF, LF/CR, or CR/CR pair.
    # A single pair reaching the end can finish a whole frame in one step.
    terminal = data.find(b"\n\r", offset)
    if (
        terminal >= 0
        and size - terminal == 2 + data.endswith(b"\n")
        and data.find(b"\n\n", offset) < 0
        and data.find(b"\r\r", offset) < 0
    ):
        start = terminal - (terminal > offset and data[terminal - 1] == _CR)
        yield start, size
        return

    # CRLF streams can use one delimiter search. A final CR may be split from its LF.
    lf_count = data.count(b"\n", offset)
    if not lf_count:
        while (start := data.find(b"\r\r", offset)) >= 0:
            offset = start + 2
            yield start, offset
        return
    paired = data.count(b"\r\n", offset)
    if lf_count == paired and data.count(b"\r", offset) == paired + data.endswith(b"\r"):
        while (start := data.find(b"\r\n\r", offset)) >= 0:
            end = start + 3
            offset = end + (end < size and data[end] == _LF)
            yield start, offset
        return

    # Keep both search positions so a mixed stream never searches the same suffix again.
    lf = data.find(b"\n", offset)
    while (start := cr if cr < lf else lf) < size:
        offset = start + 1
        if offset == lf < size:
            offset += 1
        next_byte = data[offset] if offset < size else 0
        if next_byte in b"\r\n":
            offset += 1
            if next_byte == _CR and offset < size and data[offset] == _LF:
                offset += 1
            yield start, offset
        if cr < offset:
            cr = data.find(b"\r", offset)
            if cr < 0:
                cr = size
        if lf < offset:
            lf = data.find(b"\n", offset)
            if lf < 0:
                lf = size


class _SSEFrames:
    def __init__(self) -> None:
        self._pending: bytes | bytearray | None = None
        self._discarding = False
        self._skip_lf = False
        self.skipped_frame = False

    @property
    def at_frame_boundary(self) -> bool:
        return self._pending is None and not self._skip_lf

    def feed(self, body: bytes | memoryview) -> Iterator[tuple[str, dict[str, Any]]]:
        if not body:
            return

        data: bytes | bytearray
        pending = self._pending
        if pending is None:
            data = body if isinstance(body, bytes) else bytes(body)
            start = 0
            if self._skip_lf and data.startswith(b"\n"):
                self._skip_lf = False
                if len(data) == 1:
                    return
                start = 1
            search_from = start
        else:
            # Large continuation chunks often contain only frame data. Check the new
            # bytes before copying them into the pending frame or scanning boundaries.
            body_size = len(body)
            data_only = (
                body_size >= _MIN_FRAGMENT_FAST_PATH_BYTES
                and isinstance(body, bytes)
                and b"\n" not in body
                and b"\r" not in body
            )
            if data_only and (self._discarding or len(pending) + body_size > _MAX_OBSERVED_BODY_BYTES):
                self._discarding = self.skipped_frame = True
                self._pending = body[-2:]
                return

            # Only one newline (at most CRLF) can precede a split boundary.
            start = 0
            search_from = max(0, len(pending) - 2)
            if isinstance(pending, bytes):
                pending = bytearray(pending)
            pending.extend(body)
            if data_only:
                self._pending = pending
                return
            data = pending

        for boundary_start, boundary_end in _sse_boundaries(data, search_from):
            if not self._discarding and boundary_start - start <= _MAX_OBSERVED_BODY_BYTES:
                if (
                    data.startswith(b"data:", start, boundary_start)
                    and data.find(b"\n", start, boundary_start) < 0
                    and data.find(b"\r", start, boundary_start) < 0
                ):
                    value_start = start + 5
                    if data.startswith(b" ", value_start, boundary_start):
                        value_start += 1
                    yield "", _json_object(data[value_start:boundary_start]) or {}
                    start = boundary_end
                    continue
                lines = data[start:boundary_start].splitlines()
                if len(lines) == 1:
                    field, _, value = lines[0].partition(b":")
                    if field == b"data":
                        yield "", _json_object(value.removeprefix(b" ")) or {}
                elif lines:
                    event = b""
                    fields = []
                    for line in lines:
                        if line.startswith(b":"):
                            continue
                        field, _, value = line.partition(b":")
                        if field == b"event":
                            event = value.removeprefix(b" ")
                        elif field == b"data":
                            fields.append(value.removeprefix(b" "))
                    # A named SSE block without a data field is never dispatched.
                    if fields:
                        yield event.decode("ascii", errors="replace"), _json_object(b"\n".join(fields)) or {}
            else:
                self.skipped_frame = True
                self._discarding = False
            start = boundary_end

        remaining = len(data) - start
        # A trailing CR may be the second newline even if its LF arrives later.
        self._skip_lf = remaining == 0 and data.endswith(b"\r")
        if remaining > _MAX_OBSERVED_BODY_BYTES:
            newline_prefix = 2 if data.endswith(b"\r\n") else int(data.endswith((b"\n", b"\r")))
            self._discarding |= remaining - newline_prefix > _MAX_OBSERVED_BODY_BYTES
        if self._discarding:
            self.skipped_frame = True
            start = max(start, len(data) - 2)

        if remaining == 0:
            self._pending = None
        elif isinstance(data, bytearray):
            if start:
                del data[:start]
            self._pending = data
        else:
            self._pending = data[start:]


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_chat_output(delta: dict[str, Any]) -> bool:
    if _has_text(delta.get("content")) or _has_text(delta.get("refusal")):
        return True
    function = delta.get("function_call")
    if isinstance(function, dict) and (_has_text(function.get("name")) or _has_text(function.get("arguments"))):
        return True
    images = delta.get("images")
    if isinstance(images, list) and any(
        isinstance(image, dict) and isinstance(url := image.get("image_url"), dict) and _has_text(url.get("url"))
        for image in images
    ):
        return True
    calls = delta.get("tool_calls")
    return isinstance(calls, list) and any(
        isinstance(call, dict)
        and isinstance(function := call.get("function"), dict)
        and (_has_text(function.get("name")) or _has_text(function.get("arguments")))
        for call in calls
    )


class _ResponseObservation:
    def __init__(self, protocol: str) -> None:
        self.protocol = protocol
        self.status: int | None = None
        self.streaming = False
        self.completed = False
        self.disconnected = False
        self.first_output: float | None = None
        self._nonempty = False
        self._is_json = False
        self._frames: _SSEFrames | None = None
        self._sse_bytes_remaining: int | None = None
        self._json: bytearray | None = None
        self._terminal_event = False
        self._seen_choices: set[int] = set()
        self._finished_choices: set[int] = set()
        self._unobserved_choice = False
        self._payload_outcome: str | None = None

    def start(self, message: Message, *, raw_provider_passthrough: bool) -> None:
        self.status = message["status"]
        headers = Headers(raw=message.get("headers", []))
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        self.streaming = media_type == "text/event-stream"
        self._is_json = media_type == "application/json"
        encoding = headers.get("content-encoding", "identity").strip().lower()
        if 200 <= message["status"] < 300 and encoding in ("", "identity"):
            if self.streaming:
                self._frames = _SSEFrames()
                if raw_provider_passthrough or self.protocol == "other":
                    self._sse_bytes_remaining = _MAX_RAW_SSE_OBSERVATION_BYTES
            elif self._is_json:
                self._json = bytearray()

    def _observe_choices(self, payload: dict[str, Any]) -> bool:
        useful = False
        observe_output = self.first_output is None
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return useful
        for position, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            if reason == "content_filter":
                self._payload_outcome = self._payload_outcome or "policy_blocked"
            index = choice.get("index", position)
            if type(index) is int and 0 <= index < _MAX_TRACKED_CHOICES:
                self._seen_choices.add(index)
                if _has_text(reason):
                    self._finished_choices.add(index)
            else:
                self._unobserved_choice = True
            if observe_output and not useful:
                delta = choice.get("delta")
                useful = (
                    _has_text(choice.get("text"))
                    if self.protocol == "openai_completions"
                    else isinstance(delta, dict) and _has_chat_output(delta)
                )
        return useful

    def _observe_payload(self, event: str, payload: dict[str, Any]) -> bool:
        kind = payload.get("type") or event
        error = payload.get("error")
        response_status = payload.get("status") if self.protocol == "openai_responses" and not self.streaming else None
        if isinstance(error, dict) and error.get("type") == "guardrails_violation":
            self._payload_outcome = self._payload_outcome or "policy_blocked"
            return False
        error_events = ("error", "response.failed")
        if (
            kind in error_events
            or event in error_events
            or response_status == "failed"
            or isinstance(error, dict)
            or _has_text(error)
        ):
            self._payload_outcome = "stream_error" if self.streaming else "server_error"
            return False
        if kind == "response.incomplete" or response_status == "incomplete":
            self._payload_outcome = self._payload_outcome or "incomplete"
            return False
        if self.protocol in _OPENAI_CHOICE_PROTOCOLS:
            return self._observe_choices(payload)
        if self.protocol == "openai_responses":
            self._terminal_event |= kind == "response.completed"
            if kind in (
                "response.output_text.delta",
                "response.refusal.delta",
                "response.function_call_arguments.delta",
            ):
                return _has_text(payload.get("delta"))
            if kind == "response.output_item.added":
                item = payload.get("item")
                return isinstance(item, dict) and item.get("type") == "function_call" and _has_text(item.get("name"))
        if self.protocol == "anthropic_messages":
            self._terminal_event |= kind == "message_stop"
            if kind == "content_block_delta":
                delta = payload.get("delta")
                return isinstance(delta, dict) and (
                    (delta.get("type") == "text_delta" and _has_text(delta.get("text")))
                    or (delta.get("type") == "input_json_delta" and _has_text(delta.get("partial_json")))
                )
            if kind == "content_block_start":
                block = payload.get("content_block")
                return isinstance(block, dict) and (
                    (block.get("type") == "text" and _has_text(block.get("text")))
                    or (block.get("type") == "tool_use" and _has_text(block.get("name")))
                )
        return False

    def body(self, message: Message, elapsed: float) -> None:
        # A streaming relay can send a final body after the original stream is cancelled.
        # ASGI 2.3 servers can silently drop that write.
        if self.disconnected:
            return
        self.completed = not message.get("more_body", False)
        if self.status is None or not 200 <= self.status < 300:
            return
        body: bytes = message.get("body", b"")
        frames = self._frames
        if frames is not None:
            if (remaining := self._sse_bytes_remaining) is not None:
                body_size = len(body)
                if body_size > remaining:
                    # Observe only the budgeted prefix of the already-forwarded body.
                    body = body[:remaining]
                    self._frames = None
                else:
                    self._sse_bytes_remaining = remaining - body_size
            parsed = None
            if type(body) is ParsedSSEBody:
                parsed, body.payload = body.payload, None
            if parsed is not None and len(body) <= _MAX_OBSERVED_BODY_BYTES + 2 and frames.at_frame_boundary:
                # Any named event was derived from the same payload's type field.
                events = (("", parsed),)
            else:
                events = frames.feed(body)
            for event, payload in events:
                useful = self._observe_payload(event, payload)
                if useful and self.first_output is None and self._payload_outcome is None and not frames.skipped_frame:
                    self.first_output = elapsed
        elif not self.streaming:
            self._nonempty |= bool(body)
            if self._json is not None:
                if len(self._json) + len(body) <= _MAX_OBSERVED_BODY_BYTES:
                    self._json.extend(body)
                else:
                    self._json = None
            if self.completed and self._nonempty:
                if self._is_json:
                    payload = _json_object(self._json) if self._json is not None else None
                    if payload is None:
                        self._payload_outcome = "unobserved"
                        return
                    self._observe_payload("", payload)
                if self._payload_outcome is None:
                    self.first_output = elapsed

    def outcome(self) -> str:
        if not self.completed:
            if self.disconnected:
                return "cancelled"
            return "stream_error" if self.streaming else "server_error"
        if self.status is None or self.status >= 500 or self.status == 424:
            return "server_error"
        if self.status == 429:
            return "rate_limited"
        if self.status >= 400:
            return "client_error"
        if self.status >= 300:
            return "redirect"
        if self._payload_outcome is not None:
            return self._payload_outcome
        if self.streaming:
            if (
                self._frames is None
                or self._frames.skipped_frame
                or self.protocol == "other"
                or self._unobserved_choice
            ):
                return "unobserved"
            # The gateway synthesizes [DONE] after clean iterator EOF. Require
            # completion evidence from the actual output protocol for known APIs.
            if self.protocol in _OPENAI_CHOICE_PROTOCOLS:
                if not self._seen_choices or not self._seen_choices <= self._finished_choices:
                    return "incomplete"
            elif self.protocol in ("openai_responses", "anthropic_messages") and not self._terminal_event:
                return "incomplete"
        return "success"


class InferenceRequestMetricsMiddleware:
    """Record a single outcome per proxy request after the response is sent."""

    def __init__(self, app: ASGIApp, *, prefix: str = "") -> None:
        self._app = app
        self._prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _PROXY_METHODS:
            await self._app(scope, receive, send)
            return
        path = scope["path"]
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path) :]
        match = _PROXY_PATH.fullmatch(path[len(self._prefix) :]) if path.startswith(self._prefix) else None
        if match is None:
            await self._app(scope, receive, send)
            return

        operation = match["operation"].strip("/")
        if (
            scope["method"] == "GET"
            and match["openai"]
            and (operation == "v1/models" or operation.startswith("v1/models/"))
        ):
            await self._app(scope, receive, send)
            return
        operation = operation.removeprefix("v1/").rsplit("/v1/", 1)[-1]
        if operation.startswith("responses/") and operation.count("/") == 1:
            operation = "responses"
        observation = _ResponseObservation(_PROTOCOLS.get(operation, "other"))
        # Caller-context credential rewriting shallow-copies the scope.
        state = scope.setdefault("state", {})
        started = monotonic()

        async def receive_observed() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                observation.disconnected = True
            return message

        async def send_observed(message: Message) -> None:
            try:
                await send(message)
            except OSError:
                observation.disconnected = True
                raise
            if message["type"] == "http.response.start":
                observation.start(message, raw_provider_passthrough=state.get(RAW_PROVIDER_PASSTHROUGH) is True)
            elif message["type"] == "http.response.body":
                observation.body(message, monotonic() - started)

        scope[TYPED_SSE_OBSERVATION] = True
        try:
            await self._app(scope, receive_observed, send_observed)
        except (asyncio.CancelledError, ClientDisconnect):
            observation.disconnected = True
            raise
        except Exception:
            # The relay can send a final ASGI body before re-raising a stream failure.
            status = observation.status
            if observation.streaming and status is not None and 200 <= status < 300:
                observation.completed = False
            raise
        finally:
            scope.pop(TYPED_SSE_OBSERVATION, None)
            state.pop(RAW_PROVIDER_PASSTHROUGH, None)
            labels = {
                "protocol": observation.protocol,
                "streaming": observation.streaming,
                "outcome": observation.outcome(),
            }
            metrics.requests_counter.add(1, attributes=labels)
            if observation.first_output is not None:
                metrics.time_to_first_useful_output.record(observation.first_output, attributes=labels)
