# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the tool-capability gate on setup's automatic model selection.

Setup picks the largest model that answers a short chat probe. A model whose chat
template never presents tools answers that probe and then fails every deployed
agent task, so selection also has to see a tool call before it offers a default.
"""

from __future__ import annotations

from typing import Any, cast

import httpx
from nemo_helix_ext.cli.commands.setup import (
    ModelPair,
    SetupClients,
    _probe_tool_calling,
    _response_called_a_tool,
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


class _Gateway:
    """Gateway that answers by request kind, so a chat probe and a tool probe differ."""

    def __init__(self, *, chat: object = None, tool: object = None) -> None:
        self.chat = chat if chat is not None else _Response({"choices": [{"message": {"content": "OK"}}]})
        self.tool = (
            tool
            if tool is not None
            else _Response({"choices": [{"message": {"tool_calls": [{"function": {"name": "lookup_secret_code"}}]}}]})
        )
        self.bodies: list[dict] = []

    def with_options(self, **_kwargs: object) -> _Gateway:
        return self

    def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
        payload = body.root
        self.bodies.append(dict(payload))
        if "tools" in payload:
            if isinstance(self.tool, Exception):
                raise self.tool
            return self.tool
        if isinstance(self.chat, Exception):
            raise self.chat
        return self.chat


def _clients(gateway: _Gateway) -> SetupClients:
    return SetupClients(
        models=cast(Any, None),
        secrets=cast(Any, None),
        gateway=cast(InferenceGatewayClient, gateway),
    )


class TestResponseToolCallReading:
    def test_reports_a_tool_call(self):
        payload = {"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]}
        assert _response_called_a_tool(_Response(payload)) is True

    def test_reports_an_answer_without_a_tool_call(self):
        payload = {"choices": [{"message": {"content": "the code is 1234", "tool_calls": []}}]}
        assert _response_called_a_tool(_Response(payload)) is False

    def test_returns_none_for_an_unreadable_payload(self):
        assert _response_called_a_tool(_Response("not json")) is None
        assert _response_called_a_tool(_Response({"unexpected": True})) is None


class TestProbeToolCalling:
    def test_accepts_a_model_that_calls_the_tool(self):
        gateway = _Gateway()
        assert _probe_tool_calling(cast(InferenceGatewayClient, gateway), "default", "default/model") is True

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

        body = gateway.bodies[-1]
        assert body["tools"][0]["function"]["name"] == "lookup_secret_code"
        assert body["tool_choice"] == "auto"


class TestSelectionSkipsModelsWithoutToolSupport:
    def test_picks_the_largest_model_that_can_call_a_tool(self):
        """The largest chat-capable model loses its default when it cannot call tools."""
        largest = "default/nvidia-llama-3-1-nemotron-ultra-253b-v1"
        smaller = "default/nvidia-nemotron-3-5-lightning-30b-a3b"

        class _PerModelGateway(_Gateway):
            def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
                payload = body.root
                self.bodies.append(dict(payload))
                if "tools" not in payload:
                    return _Response({"choices": [{"message": {"content": "OK"}}]})
                if payload["model"] == largest:
                    return _Response({"choices": [{"message": {"content": "I cannot call tools."}}]})
                return _Response({"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]})

        pair = _select_usable_model_pair(_clients(_PerModelGateway()), "default", [largest, smaller])

        assert pair == ModelPair(default=smaller, fast=smaller)

    def test_keeps_the_verified_default_when_the_fast_probe_fails(self):
        """A transport error on the second pass reuses the default instead of discarding the pair."""
        large = "default/nvidia-model-70b-instruct"
        small = "default/nvidia-model-8b-instruct"

        class _FlakyFastGateway(_Gateway):
            def openai_post(self, *, trailing_uri: str, workspace: str, body: JsonBody) -> object:
                payload = body.root
                self.bodies.append(dict(payload))
                if "tools" not in payload:
                    return _Response({"choices": [{"message": {"content": "OK"}}]})
                if payload["model"] == small:
                    raise NemoTransportError(httpx.ConnectError("refused", request=httpx.Request("POST", PROBE_URL)))
                return _Response({"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]})

        pair = _select_usable_model_pair(_clients(_FlakyFastGateway()), "default", [large, small])

        assert pair == ModelPair(default=large, fast=large)

    def test_saves_nothing_when_no_model_can_call_a_tool(self):
        gateway = _Gateway(tool=_Response({"choices": [{"message": {"content": "no tools here"}}]}))

        assert _select_usable_model_pair(_clients(gateway), "default", ["default/model-70b-instruct"]) is None
