# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the tool-capability gate on setup's automatic model selection.

Setup picks the largest model that answers a short chat probe. A model can answer
that probe, and even call a tool, and still fail every deployed agent task when
its endpoint rejects the tool result. Selection has to see one full tool round
trip before it offers a default.
"""

from __future__ import annotations

from typing import Any, cast

import httpx
from nemo_helix_ext.cli.commands.setup import (
    ModelPair,
    SetupClients,
    _probe_tool_calling,
    _response_message,
    _select_usable_model_pair,
)
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import JsonBody

PROBE_URL = "https://platform.example/apis/inference-gateway/v2/workspaces/default/model/m/-/v1/chat/completions"


class _Response:
    """Gateway response wrapper: the real client exposes the decoded body via data()."""

    def __init__(self, payload: object) -> None:
        self._payload = payload

    def data(self) -> object:
        return self._payload


TOOL_CALL = {"id": "call-1", "type": "function", "function": {"name": "lookup_secret_code", "arguments": "{}"}}


def _tool_call() -> _Response:
    return _Response({"choices": [{"message": {"content": None, "tool_calls": [TOOL_CALL]}}]})


def _answer(content: str | None) -> _Response:
    return _Response({"choices": [{"message": {"content": content}}]})


def _carries_a_tool_result(payload: dict) -> bool:
    return any(message.get("role") == "tool" for message in payload["messages"])


class _Gateway:
    """Gateway that answers by request kind: the chat probe, the tool call, or the tool result."""

    def __init__(self, *, chat: object = None, tool: object = None, result: object = None) -> None:
        self.chat = chat if chat is not None else _answer("OK")
        self.tool = tool if tool is not None else _tool_call()
        self.result = result if result is not None else _answer("The code is HELIX-4417.")
        self.bodies: list[dict] = []

    def with_options(self, **_kwargs: object) -> _Gateway:
        return self

    def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
        payload = body.root
        self.bodies.append(dict(payload))
        if "tools" not in payload:
            outcome = self.chat
        elif _carries_a_tool_result(payload):
            outcome = self.result
        else:
            outcome = self.tool
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _clients(gateway: _Gateway) -> SetupClients:
    return SetupClients(
        models=cast(Any, None),
        secrets=cast(Any, None),
        gateway=cast(InferenceGatewayClient, gateway),
    )


class TestResponseMessageReading:
    def test_returns_the_first_choices_message(self):
        message = {"content": None, "tool_calls": [TOOL_CALL]}
        assert _response_message(_Response({"choices": [{"message": message}]})) == message

    def test_returns_none_for_an_unreadable_payload(self):
        assert _response_message(_Response("not json")) is None
        assert _response_message(_Response({"unexpected": True})) is None
        assert _response_message(_Response({"choices": []})) is None
        assert _response_message(_Response({"choices": [{"message": "text"}]})) is None


class TestProbeToolCalling:
    def test_accepts_a_model_that_calls_the_tool_and_answers_from_its_result(self):
        gateway = _Gateway()
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is True
        assert len(gateway.bodies) == 2

    def test_rejects_a_model_that_answers_without_calling_the_tool(self):
        gateway = _Gateway(tool=_Response({"choices": [{"message": {"content": "The code is ABCD."}}]}))
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_rejects_a_provider_that_refuses_the_tools_field(self):
        request = httpx.Request("POST", PROBE_URL)
        refusal = NemoHTTPError(
            httpx.Response(400, request=request, json={"detail": "Unsupported parameter(s): tools"})
        )
        gateway = _Gateway(tool=refusal)
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_rejects_a_tool_probe_that_times_out(self):
        timeout = httpx.ReadTimeout("timed out", request=httpx.Request("POST", PROBE_URL))
        gateway = _Gateway(tool=NemoTransportError(timeout))
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_rejects_a_model_whose_payload_cannot_be_read(self):
        """Only a positive tool call qualifies a candidate."""
        gateway = _Gateway(tool=_Response("upstream text"))
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_does_not_raise_on_a_transport_error(self):
        """An exception here would discard a pair whose default already passed."""
        gateway = _Gateway(
            tool=NemoTransportError(httpx.ConnectError("refused", request=httpx.Request("POST", PROBE_URL)))
        )
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_asks_with_a_tool_only_question(self):
        gateway = _Gateway()
        _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model")

        body = gateway.bodies[0]
        assert body["tools"][0]["function"]["name"] == "lookup_secret_code"
        assert body["tool_choice"] == "auto"

    def test_leaves_a_reasoning_model_room_to_think_before_it_calls(self):
        gateway = _Gateway()
        _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model")

        assert [body["max_tokens"] for body in gateway.bodies] == [1024, 1024]

    def test_sends_the_models_own_call_back_with_a_text_part_result(self):
        gateway = _Gateway()
        _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model")

        first, second = gateway.bodies
        assert second["messages"][:2] == first["messages"]
        assert second["messages"][2:] == [
            {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
            {"role": "tool", "tool_call_id": "call-1", "content": [{"type": "text", "text": "HELIX-4417"}]},
        ]
        assert second["tools"] == first["tools"]

    def test_rejects_a_provider_that_refuses_the_tool_result(self):
        """The endpoint accepts the tool call, then answers the tool result with a 400."""
        request = httpx.Request("POST", PROBE_URL)
        refusal = NemoHTTPError(
            httpx.Response(
                400,
                request=request,
                json={"detail": "Message content as a list is only supported for user messages."},
            )
        )
        gateway = _Gateway(result=refusal)
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_rejects_a_model_that_does_not_answer_from_the_tool_result(self):
        for reply in (_answer(None), _answer("I could not find the code."), _tool_call(), _Response("upstream text")):
            gateway = _Gateway(result=reply)
            assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False

    def test_does_not_raise_when_the_tool_result_request_fails_in_transit(self):
        gateway = _Gateway(
            result=NemoTransportError(httpx.ConnectError("refused", request=httpx.Request("POST", PROBE_URL)))
        )
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is False


class TestSelectionSkipsModelsWithoutToolSupport:
    def test_picks_the_largest_model_that_completes_a_tool_round_trip(self):
        """The largest model answers chat and calls the tool, and loses its default on the tool result."""
        largest = "default/nvidia-llama-3-1-nemotron-ultra-253b-v1"
        smaller = "default/nvidia-nemotron-3-5-lightning-30b-a3b"

        class _PerModelGateway(_Gateway):
            def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
                payload = body.root
                if payload["model"] == largest and "tools" in payload and _carries_a_tool_result(payload):
                    self.bodies.append(dict(payload))
                    raise NemoHTTPError(httpx.Response(400, request=httpx.Request("POST", PROBE_URL), json={}))
                return super().openai_post(trailing_uri=trailing_uri, workspace=workspace, body=body)

        pair = _select_usable_model_pair(_clients(_PerModelGateway()), "default", [largest, smaller])

        assert pair == ModelPair(default=smaller, fast=smaller)

    def test_skips_a_model_that_answers_without_calling_the_tool(self):
        largest = "default/nvidia-model-70b-instruct"
        smaller = "default/nvidia-model-8b-instruct"

        class _PerModelGateway(_Gateway):
            def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
                payload = body.root
                if payload["model"] == largest and "tools" in payload:
                    self.bodies.append(dict(payload))
                    return _answer("I cannot call tools.")
                return super().openai_post(trailing_uri=trailing_uri, workspace=workspace, body=body)

        pair = _select_usable_model_pair(_clients(_PerModelGateway()), "default", [largest, smaller])

        assert pair == ModelPair(default=smaller, fast=smaller)

    def test_keeps_the_verified_default_when_the_fast_probe_fails(self):
        """A transport error on the second pass reuses the default instead of discarding the pair."""
        large = "default/nvidia-model-70b-instruct"
        small = "default/nvidia-model-8b-instruct"

        class _FlakyFastGateway(_Gateway):
            def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
                payload = body.root
                if payload["model"] == small and "tools" in payload:
                    self.bodies.append(dict(payload))
                    raise NemoTransportError(httpx.ConnectError("refused", request=httpx.Request("POST", PROBE_URL)))
                return super().openai_post(trailing_uri=trailing_uri, workspace=workspace, body=body)

        pair = _select_usable_model_pair(_clients(_FlakyFastGateway()), "default", [large, small])

        assert pair == ModelPair(default=large, fast=large)

    def test_saves_nothing_when_no_model_can_call_a_tool(self):
        gateway = _Gateway(tool=_Response({"choices": [{"message": {"content": "no tools here"}}]}))

        assert _select_usable_model_pair(_clients(gateway), "default", ["default/model-70b-instruct"]) is None
