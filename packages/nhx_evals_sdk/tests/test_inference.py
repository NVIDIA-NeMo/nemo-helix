# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import logging
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import openai
import pytest
import respx
from nhx_evals_sdk.inference import (
    AddInferenceParameter,
    ClientInferenceError,
    InjectSystemMessage,
    LogHook,
    StreamingNotSupportedError,
    TransformReasoningOutput,
    deep_merge,
    make_inference_request,
    merge_default_headers,
    new_hooks,
    new_inference_client,
    process_output,
    redact_request_for_logging,
    requests_log_var,
)
from nhx_evals_sdk.values.models import Model
from nhx_evals_sdk.values.params import RunConfigOnlineModel
from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from pytest_mock import MockerFixture


class TestInferenceHelpers:
    def test_merge_default_headers_combines_model_and_request_headers(self):
        model = Model(
            url="https://judge.example.test/v1/chat/completions",
            name="judge-model",
            default_headers={"X-Trace-Id": "model", "X-Model": "judge"},
        )

        assert merge_default_headers(model, {"X-Trace-Id": "request", "X-Request": "abc"}) == {
            "X-Trace-Id": "request",
            "X-Model": "judge",
            "X-Request": "abc",
        }

    def test_merge_default_headers_returns_none_when_both_sources_are_empty(self):
        model = Model(
            url="https://judge.example.test/v1/chat/completions",
            name="judge-model",
        )

        assert merge_default_headers(model, None) is None

    def test_redact_request_for_logging_filters_only_auth_headers(self):
        assert redact_request_for_logging(
            {
                "model": "judge-model",
                "messages": [{"role": "user", "content": "hi"}],
                "extra_headers": {
                    "Authorization": "Bearer secret-token",
                    "X-Trace-Id": "trace-123",
                },
            }
        ) == {
            "model": "judge-model",
            "messages": [{"role": "user", "content": "hi"}],
            "extra_headers": {"X-Trace-Id": "trace-123"},
        }

    def test_redact_request_for_logging_drops_the_url_query(self):
        request = {"model": "judge-model", "extra_query": {"sig": "secret-token"}}

        assert redact_request_for_logging(request) == {"model": "judge-model"}
        # The outbound request keeps it.
        assert request["extra_query"] == {"sig": "secret-token"}

    def test_redact_request_for_logging_omits_extra_headers_when_all_are_filtered(self):
        assert redact_request_for_logging(
            {
                "model": "judge-model",
                "messages": [{"role": "user", "content": "hi"}],
                "extra_headers": {
                    "Authorization": "Bearer secret-token",
                    "x-auth-token": "secret-token",
                },
            }
        ) == {
            "model": "judge-model",
            "messages": [{"role": "user", "content": "hi"}],
        }


def mock_chat_completion() -> ChatCompletion:
    return ChatCompletion(
        id="test-id",
        object="chat.completion",
        created=1234567890,
        model="test/model",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(role="assistant", content="test response"),
                finish_reason="stop",
            )
        ],
    )


def _chat_stubbed_client_class(mock_chat: MagicMock) -> type[AsyncOpenAI]:
    """An ``AsyncOpenAI`` whose instances answer ``chat`` with ``mock_chat``."""

    class _ChatStubbedAsyncOpenAI(AsyncOpenAI):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.__dict__["chat"] = mock_chat

    return _ChatStubbedAsyncOpenAI


def _stub_chat(mocker: MockerFixture) -> MagicMock:
    """Make the clients ``make_inference_request`` builds answer ``chat`` with the returned mock."""
    mock_chat = MagicMock()
    mocker.patch("nhx_evals_sdk.inference.AsyncOpenAI", _chat_stubbed_client_class(mock_chat))
    return mock_chat


@contextmanager
def _patched_chat() -> Generator[MagicMock]:
    """Context-manager form of :func:`_stub_chat`."""
    mock_chat = MagicMock()
    with patch("nhx_evals_sdk.inference.AsyncOpenAI", _chat_stubbed_client_class(mock_chat)):
        yield mock_chat


def get_mock_args(mock_fn: AsyncMock) -> dict:
    call_args = mock_fn.call_args
    return call_args[1] if call_args[1] else call_args[0][0] if call_args[0] else {}


class TestMakeInferenceRequest:
    @staticmethod
    def _make_model(**kwargs) -> Model:
        return Model(
            url="https://judge.example.test/v1/chat/completions",
            name="judge-model",
            **kwargs,
        )

    @pytest.mark.asyncio
    async def test_uses_model_default_headers_as_request_extra_headers(self, mocker: MockerFixture):
        model = self._make_model(default_headers={"X-Trace-Id": "trace-123"})

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion())

        await make_inference_request(model, {"messages": [{"role": "user", "content": "hi"}]})

        request_body = get_mock_args(mock_chat.completions.create)
        assert request_body["extra_headers"] == {"X-Trace-Id": "trace-123"}

    @pytest.mark.asyncio
    async def test_a_streamed_response_is_closed_and_rejected_with_the_streaming_error(self, mocker: MockerFixture):
        stream = Mock(spec=AsyncStream)
        stream.close = AsyncMock()
        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=stream)

        with pytest.raises(StreamingNotSupportedError, match="streaming is not supported"):
            await make_inference_request(
                self._make_model(), {"messages": [{"role": "user", "content": "hi"}], "stream": True}
            )

        stream.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_redacts_extra_headers_from_persisted_request_log(self, mocker: MockerFixture):
        model = self._make_model(default_headers={"X-Trace-Id": "trace-123"})

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion())

        request_log: list[dict] = []
        requests_log_var.set(request_log)

        await make_inference_request(
            model,
            {"messages": [{"role": "user", "content": "hi"}]},
            default_headers={"Authorization": "Bearer secret-token"},
        )

        request_body = get_mock_args(mock_chat.completions.create)
        assert request_body["extra_headers"] == {
            "X-Trace-Id": "trace-123",
            "Authorization": "Bearer secret-token",
        }
        assert request_log[0]["request"]["extra_headers"] == {"X-Trace-Id": "trace-123"}

    @pytest.mark.asyncio
    async def test_a_failed_call_logs_its_redacted_request_and_error(self, mocker: MockerFixture):
        model = self._make_model(default_headers={"X-Trace-Id": "trace-123"})

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(side_effect=ValueError("boom"))

        request_log: list[dict] = []
        requests_log_var.set(request_log)

        with pytest.raises(RuntimeError):
            await make_inference_request(
                model,
                {"messages": [{"role": "user", "content": "hi"}]},
                max_retries=0,
                default_headers={"Authorization": "Bearer secret-token"},
            )

        (entry,) = request_log
        assert entry["request"]["messages"] == [{"role": "user", "content": "hi"}]
        assert entry["request"]["extra_headers"] == {"X-Trace-Id": "trace-123"}
        assert entry["response"] is None
        assert entry["error"] == "ValueError: boom"

    @pytest.mark.asyncio
    async def test_filters_cookie_headers_from_persisted_request_log(self, mocker: MockerFixture):
        model = self._make_model()

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion())

        request_log: list[dict] = []
        requests_log_var.set(request_log)

        await make_inference_request(
            model,
            {"messages": [{"role": "user", "content": "hi"}]},
            default_headers={"Cookie": "session=abc", "X-Trace-Id": "trace-123"},
        )

        request_body = get_mock_args(mock_chat.completions.create)
        assert request_body["extra_headers"] == {
            "Cookie": "session=abc",
            "X-Trace-Id": "trace-123",
        }
        assert request_log[0]["request"]["extra_headers"] == {"X-Trace-Id": "trace-123"}

    @pytest.mark.asyncio
    async def test_omits_logged_extra_headers_when_all_headers_are_auth_style(self, mocker: MockerFixture):
        model = self._make_model()

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion())

        request_log: list[dict] = []
        requests_log_var.set(request_log)

        await make_inference_request(
            model,
            {"messages": [{"role": "user", "content": "hi"}]},
            default_headers={
                "Authorization": "Bearer secret-token",
                "x-auth-token": "secret-token",
                "Cookie": "session=abc",
                "Set-Cookie": "session=def",
            },
        )

        request_body = get_mock_args(mock_chat.completions.create)
        assert request_body["extra_headers"] == {
            "Authorization": "Bearer secret-token",
            "x-auth-token": "secret-token",
            "Cookie": "session=abc",
            "Set-Cookie": "session=def",
        }
        assert "extra_headers" not in request_log[0]["request"]

    @pytest.mark.asyncio
    async def test_per_call_headers_override_model_default_headers(self, mocker: MockerFixture):
        model = self._make_model(default_headers={"X-Trace-Id": "model", "X-Model": "judge"})

        mock_chat = _stub_chat(mocker)
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion())

        await make_inference_request(
            model,
            {"messages": [{"role": "user", "content": "hi"}]},
            default_headers={"X-Trace-Id": "request", "X-Request": "abc"},
        )

        request_body = get_mock_args(mock_chat.completions.create)
        assert request_body["extra_headers"] == {
            "X-Trace-Id": "request",
            "X-Model": "judge",
            "X-Request": "abc",
        }


def test_new_hooks_no_params():
    pre, post = new_hooks(None)
    assert len(pre) == 1, "at least log hook is initialized"
    assert isinstance(pre[0], LogHook), "at least log hook is initialized"
    assert len(post) == 1, "at least log hook is initialized"
    assert isinstance(post[0], LogHook), "log hook"
    assert pre[0] == post[0], "pre and post should have the same instance of log hook"


def test_new_hooks_offline_params():
    params = RunConfigOnlineModel()
    pre, post = new_hooks(params)

    assert len(pre) == 1, "at least log hook is initialized"
    assert isinstance(pre[0], LogHook), "at least log hook is initialized"
    assert len(post) == 1, "at least log hook is initialized"
    assert isinstance(post[0], LogHook), "log hook"
    assert pre[0] == post[0], "pre and post should have the same instance of log hook"


def test_add_inference_param():
    hook = AddInferenceParameter({"new": "value"})
    request = {"hello": "world"}
    request = hook.preprocess(request)
    assert request == {"hello": "world", "new": "value"}


def test_inject_system_message_chat_prefix():
    hook = InjectSystemMessage("'detailed thinking on'")
    request = {
        "messages": [
            {"role": "system", "content": "you are a helpful assistant"},
            {"role": "user", "content": "hello world"},
        ]
    }
    request = hook.preprocess(request)
    assert request["messages"][0] == {
        "role": "system",
        "content": "'detailed thinking on' you are a helpful assistant",
    }, "existing system message was not prefixed"
    assert request["messages"][1] == {"role": "user", "content": "hello world"}, "other messages should not be modified"


def test_inject_system_message_chat_prepend():
    hook = InjectSystemMessage("'detailed thinking on'")
    request = {
        "messages": [
            {"role": "user", "content": "hello world"},
        ]
    }
    request = hook.preprocess(request)
    assert request["messages"][0] == {
        "role": "system",
        "content": "'detailed thinking on'",
    }, "system messages was not prepended to list"
    assert request["messages"][1] == {"role": "user", "content": "hello world"}, "other messages should not be modified"


def test_inject_system_message_completions():
    hook = InjectSystemMessage("'detailed thinking on'")
    request = {"prompt": "hello world"}
    request = hook.preprocess(request)
    assert request["prompt"] == "'detailed thinking on' hello world"


def test_transform_reasoning_output():
    hook = TransformReasoningOutput("</think>")

    # Chat
    response = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "<think>reasoning content</think><think>second step\n</think>\nfinal output\n",
                },
            }
        ]
    }
    response = hook.postprocess(response)
    assert response["choices"][0]["message"] == {
        "role": "assistant",
        "content": "\nfinal output\n",
        "reasoning_content": "<think>reasoning content</think><think>second step\n</think>",
    }, "should only process last token with multiple end tokens are present"

    # Completions
    response = {"choices": [{"text": "<think>reasoning content</think><think>second step\n</think>\nfinal output\n"}]}
    response = hook.postprocess(response)
    assert response["choices"][0]["text"] == "\nfinal output\n"
    assert (
        response["choices"][0].get("reasoning_content")
        == "<think>reasoning content</think><think>second step\n</think>"
    )


def test_transform_reasoning_output_no_end_token():
    hook = TransformReasoningOutput("</think>")

    # Chat
    response = {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "reasoning content without tags"}}]
    }
    response = hook.postprocess(response)
    assert response["choices"][0]["message"] == {
        "role": "assistant",
        "content": "reasoning content without tags",
    }, "no change if end token is not present"

    # Completions
    response = {"choices": [{"text": "reasoning content without tags"}]}
    response = hook.postprocess(response)
    assert response["choices"][0]["text"] == "reasoning content without tags"
    assert response["choices"][0].get("reasoning_content") is None


def test_transform_reasoning_output_only_end_token():
    hook = TransformReasoningOutput("</think>")

    # Chat
    response = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "</think>"}}]}
    response = hook.postprocess(response)
    assert response["choices"][0]["message"] == {"role": "assistant", "content": "", "reasoning_content": "</think>"}

    # Completions
    response = {"choices": [{"text": "</think>"}]}
    response = hook.postprocess(response)
    assert response["choices"][0]["text"] == ""
    assert response["choices"][0]["reasoning_content"] == "</think>"


class TestProcessOutputNoneContent:
    """Test that process_output preserves non-text responses for downstream consumers."""

    def test_chat_content_none_is_returned(self):
        response = {"choices": [{"index": 0, "message": {"role": "assistant", "content": None}}]}
        assert process_output(response, hooks=[]) is None

    def test_completion_text_none_is_returned(self):
        response = {"choices": [{"text": None}]}
        assert process_output(response, hooks=[]) is None

    def test_chat_content_empty_string_returns_empty(self):
        """content="" is a valid (albeit empty) response, should be returned."""
        response = {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""}}]}
        result = process_output(response, hooks=[])
        assert result == ""

    def test_completion_text_empty_string_returns_empty(self):
        """text="" is a valid (albeit empty) response, should be returned."""
        response = {"choices": [{"text": ""}]}
        result = process_output(response, hooks=[])
        assert result == ""


def test_process_output_raises_when_text_fields_are_missing():
    response = {"choices": [{"index": 0, "message": {"role": "assistant"}}]}
    with pytest.raises(ValueError, match="Invalid response format: No text found in the response"):
        process_output(response, hooks=[])


class TestMergeRequestParams:
    def test_add_inference_param_deep_merges_extra_body(self):
        hook = AddInferenceParameter(
            {
                "extra_body": {
                    "nvext": {
                        "max_thinking_tokens": 256,
                    }
                }
            }
        )
        request = {
            "extra_body": {
                "nvext": {
                    "guided_json": {"type": "object"},
                }
            }
        }

        request = hook.preprocess(request)

        assert request["extra_body"]["nvext"] == {
            "guided_json": {"type": "object"},
            "max_thinking_tokens": 256,
        }

    def test_merge_request_params_does_not_mutate_input(self):
        request = {"extra_body": {"nvext": {"max_thinking_tokens": 256}}}
        params = {"extra_body": {"nvext": {"guided_json": {"type": "object"}}}}

        merged = deep_merge(request, params)

        assert merged["extra_body"]["nvext"] == {
            "max_thinking_tokens": 256,
            "guided_json": {"type": "object"},
        }
        assert request == {"extra_body": {"nvext": {"max_thinking_tokens": 256}}}

    @pytest.mark.parametrize(
        ("base_request", "params", "expected"),
        [
            (
                {"extra_body": {"nvext": {"max_thinking_tokens": 256}}},
                {"extra_body": {"nvext": {"guided_json": {"type": "object"}}}},
                {"extra_body": {"nvext": {"max_thinking_tokens": 256, "guided_json": {"type": "object"}}}},
            ),
            (
                {"model": "test-model"},
                {"temperature": 0.2},
                {"model": "test-model", "temperature": 0.2},
            ),
            (
                {"temperature": 0.1, "top_p": 0.8},
                {"temperature": 0.2},
                {"temperature": 0.2, "top_p": 0.8},
            ),
            (
                {"extra_body": {"nvext": {"max_thinking_tokens": 256}}},
                {"extra_body": "disabled"},
                {"extra_body": "disabled"},
            ),
            (
                {"extra_body": "disabled"},
                {"extra_body": {"nvext": {"max_thinking_tokens": 256}}},
                {"extra_body": {"nvext": {"max_thinking_tokens": 256}}},
            ),
        ],
    )
    def test_merge_request_params(self, base_request, params, expected):
        merged = deep_merge(base_request, params)
        assert merged == expected


_COMPLETION_JSON = {
    "id": "test-id",
    "object": "chat.completion",
    "created": 1234567890,
    "model": "test/model",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}
_CHAT_REQUEST = {"messages": [{"role": "user", "content": "test"}]}
# A repeated name, an empty value and an encoded space: a signature can cover all of them.
_AWKWARD_QUERY = "tag=first&tag=second&flag=&label=two%20words"


def _supplied_client(kind: str) -> AsyncOpenAI | None:
    """Return the client a caller passes in, or None for the client the SDK builds."""
    if kind == "sdk-built":
        return None
    client = AsyncOpenAI(base_url="https://judge.example.test/v1", api_key="x", max_retries=0)
    return client.with_options(timeout=30) if kind == "with-options-copy" else client


@respx.mock
@pytest.mark.parametrize("kind", ["sdk-built", "caller-supplied", "with-options-copy"])
async def test_the_url_query_reaches_the_transport_once_and_as_written_for_every_client(kind: str) -> None:
    route = respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_COMPLETION_JSON)
    )
    model = Model(url=f"https://judge.example.test/v1?{_AWKWARD_QUERY}", name="test/model")

    await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0, client=_supplied_client(kind))

    assert route.call_count == 1
    assert route.calls.last.request.url.query.decode() == _AWKWARD_QUERY
    assert route.calls.last.request.url.path == "/v1/chat/completions"


@respx.mock
async def test_a_callers_client_is_not_changed_by_sending_the_url_query() -> None:
    route = respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_COMPLETION_JSON)
    )
    client = AsyncOpenAI(base_url="https://judge.example.test/v1", api_key="x", max_retries=0)
    model = Model(url=f"https://judge.example.test/v1?{_AWKWARD_QUERY}", name="test/model")

    await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0, client=client)
    # The same client, used directly afterwards, sends no query of its own.
    await client.chat.completions.create(model="test/model", messages=[{"role": "user", "content": "test"}])

    assert [call.request.url.query.decode() for call in route.calls] == [_AWKWARD_QUERY, ""]


@respx.mock
async def test_a_literal_unicode_query_value_is_percent_encoded_and_sent() -> None:
    route = respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_COMPLETION_JSON)
    )
    model = Model(url="https://judge.example.test/v1?label=caf\u00e9&done=100%25", name="test/model")

    await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0)

    # The literal character is encoded; the escape that was already there is not encoded again.
    assert route.calls.last.request.url.query.decode() == "label=caf%C3%A9&done=100%25"


@respx.mock
async def test_a_request_adds_its_own_parameters_after_the_url_query() -> None:
    route = respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_COMPLETION_JSON)
    )
    model = Model(url=f"https://judge.example.test/v1?{_AWKWARD_QUERY}", name="test/model")

    await make_inference_request(model, {**_CHAT_REQUEST, "extra_query": {"trace": "on"}}, max_retries=0)

    assert route.calls.last.request.url.query.decode() == f"{_AWKWARD_QUERY}&trace=on"


@respx.mock
async def test_a_redirect_to_another_host_is_not_sent_the_url_query() -> None:
    respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(307, headers={"Location": "https://other.example.test/v1/chat/completions"})
    )
    redirected = respx.post("https://other.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_COMPLETION_JSON)
    )
    model = Model(url="https://judge.example.test/v1?sig=secret-token", name="test/model")

    await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0)

    # The redirect names its own URL, and that is what is requested.
    assert redirected.call_count == 1
    assert redirected.calls.last.request.url.query == b""
    assert "secret-token" not in str(redirected.calls.last.request.url)


async def test_a_signed_url_query_is_not_saved_in_the_request_log():
    model = Model(url="https://judge.example.test/v1/chat/completions?sig=secret-token", name="test/model")
    completion = ChatCompletion(
        id="test-id",
        object="chat.completion",
        created=1234567890,
        model="test/model",
        choices=[Choice(index=0, message=ChatCompletionMessage(role="assistant", content="ok"), finish_reason="stop")],
    )
    row_log: list[dict] = []
    token = requests_log_var.set(row_log)
    try:
        with _patched_chat() as mock_chat:
            mock_chat.completions.create = AsyncMock(return_value=completion)
            await make_inference_request(model, {"messages": [{"role": "user", "content": "test"}]})
            sent = get_mock_args(mock_chat.completions.create)
    finally:
        requests_log_var.reset(token)

    # The query is put on the request itself, not passed as parameters.
    assert "extra_query" not in sent
    assert len(row_log) == 1
    assert "secret-token" not in json.dumps(row_log)


@respx.mock
async def test_a_rejected_request_stays_a_client_inference_error_with_its_status() -> None:
    # The provider's error names the API version it was sent, which is part of the URL's query.
    respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "max_tokens is not supported with api-version=2024-12-01-preview"}}
        )
    )
    model = Model(url="https://judge.example.test/v1?api-version=2024-12-01-preview", name="test/model")

    with pytest.raises(ClientInferenceError) as raised:
        await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0)

    # A judge retries a 400 about `max_tokens` with another parameter, so the type, the status
    # and the text it looks for all survive.
    assert raised.value.status_code == 400
    assert "max_tokens is not supported" in str(raised.value)
    assert "2024-12-01-preview" not in "".join(traceback.format_exception(raised.value))


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_a_signature_echoed_by_itself_stays_out_of_the_sdk_warning(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    # Not a URL, so only knowing what was sent can recognise it.
    respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(status, json={"error": {"message": "signature secret-token-value is not valid"}})
    )
    model = Model(url="https://judge.example.test/v1?sig=secret-token-value", name="test/model")

    with caplog.at_level(logging.DEBUG), pytest.raises(ClientInferenceError) as raised:
        await make_inference_request(model, dict(_CHAT_REQUEST), max_retries=0)

    assert raised.value.status_code == status
    assert "is not valid" in caplog.text
    for record in caplog.records:
        assert "secret-token-value" not in logging.Formatter().format(record)
    assert "secret-token-value" not in "".join(traceback.format_exception(raised.value))


async def test_a_signed_url_query_stays_out_of_a_failed_requests_error_and_log(caplog: pytest.LogCaptureFixture):
    # No completions suffix, so the client's base URL keeps the query string.
    model = Model(url="https://judge.example.test/v1?sig=secret-token", name="test/model")
    request = httpx.Request("POST", "https://judge.example.test/v1/chat/completions")
    # A rejected request is not retried, and its error names the base URL.
    status_error = openai.BadRequestError("boom", response=httpx.Response(400, request=request), body=None)
    row_log: list[dict] = []
    token = requests_log_var.set(row_log)
    try:
        with _patched_chat() as mock_chat, caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as raised:
            mock_chat.completions.create = AsyncMock(side_effect=status_error)
            await make_inference_request(model, {"messages": [{"role": "user", "content": "test"}]})
    finally:
        requests_log_var.reset(token)

    assert "judge.example.test" in str(raised.value)
    assert "secret-token" not in str(raised.value)
    assert "secret-token" not in caplog.text
    assert "secret-token" not in json.dumps(row_log)


@pytest.mark.asyncio
async def test_make_inference_request_without_query_params():
    """
    Test that when URL has no query parameters, extra_query is not added to the request body.
    """
    # Create a model with URL without query parameters
    model = Model(
        url="https://prod.api.nvidia.com/llm/v1/chat/completions",
        name="test/model",
    )

    # Mock response
    mock_chat_completion = ChatCompletion(
        id="test-id",
        object="chat.completion",
        created=1234567890,
        model="test/model",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(role="assistant", content="test response"),
                finish_reason="stop",
            )
        ],
    )

    with _patched_chat() as mock_chat:
        mock_chat.completions.create = AsyncMock(return_value=mock_chat_completion)

        # Make the inference request
        request = {"messages": [{"role": "user", "content": "test"}]}
        await make_inference_request(model, request)

        # Verify the create method was called once
        assert mock_chat.completions.create.call_count == 1

        request_body = get_mock_args(mock_chat.completions.create)

        # Verify that extra_query was NOT added since there are no query parameters
        assert "extra_query" not in request_body, "extra_query should not be present when URL has no query parameters"

        # Verify the base fields are present
        assert request_body["model"] == "test/model"
        assert "messages" in request_body


@pytest.mark.asyncio
async def test_make_inference_request_bad_request_error_includes_context():
    """
    Test that BadRequestError (non-guided_json) includes base_url and model_id in the error message.
    """
    # Create a model
    model = Model(
        url="https://api.example.com/v1/chat/completions",
        name="test/model",
    )

    # Mock a BadRequestError with a proper response object
    mock_response = Mock()
    mock_response.status_code = 400
    mock_response.text = "Invalid request format"
    bad_request_error = openai.BadRequestError(
        message="Bad request",
        response=mock_response,
        body=None,
    )

    with _patched_chat() as mock_chat:
        mock_chat.completions.create = AsyncMock(side_effect=bad_request_error)

        # Make the inference request and expect ClientInferenceError
        request = {"messages": [{"role": "user", "content": "test"}]}

        with pytest.raises(ClientInferenceError) as exc_info:
            await make_inference_request(model, request)

        # Verify the error message includes base_url and model_id
        error_message = str(exc_info.value)
        assert "base_url: https://api.example.com/v1" in error_message, "Error message should include base_url"
        assert "model_id: test/model" in error_message, "Error message should include model_id"
        assert "400" in error_message, "Error message should include status code"
        # Verify status_code is exposed as an attribute for callers that need to discriminate
        # (e.g. evaluator prechecks distinguishing 404 -> "no active inference deployment").
        assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_make_inference_request_api_status_error_includes_context():
    """
    Test that APIStatusError (like 404) includes base_url and model_id in the error message.
    """
    # Create a model with different URL to avoid any caching issues
    model = Model(
        url="https://api.notfound.com/v1/chat/completions",
        name="test/model-404",
    )

    # Mock a 404 error with a proper response object
    mock_response = Mock()
    mock_response.status_code = 404
    mock_response.text = "Model not found"
    api_status_error = openai.NotFoundError(
        message="Not found",
        response=mock_response,
        body=None,
    )

    with _patched_chat() as mock_chat:
        mock_chat.completions.create = AsyncMock(side_effect=api_status_error)

        # Make the inference request and expect ClientInferenceError
        request = {"messages": [{"role": "user", "content": "test"}]}

        with pytest.raises(ClientInferenceError) as exc_info:
            await make_inference_request(model, request)

        # Verify the error message includes base_url and model_id (the main fix)
        error_message = str(exc_info.value)
        assert "base_url: https://api.notfound.com/v1" in error_message, "Error message should include base_url"
        assert "model_id: test/model-404" in error_message, "Error message should include model_id"
        # The status code should be present in the error message
        assert "error occurred" in error_message, "Error message should indicate an error occurred"
        # 404 status_code attribute lets evaluator prechecks render
        # "no active inference deployment" instead of the raw inference error.
        assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_make_inference_request_error_with_empty_details():
    """
    Test that when error details are empty, 'Details:' is not included in the error message.
    """
    # Create a model
    model = Model(
        url="https://api.empty.com/v1/chat/completions",
        name="test/model-empty",
    )

    # Mock a 404 error with empty response text
    mock_response = Mock()
    mock_response.status_code = 404
    mock_response.text = ""  # Empty details
    api_status_error = openai.NotFoundError(
        message="Not found",
        response=mock_response,
        body=None,
    )

    with _patched_chat() as mock_chat:
        mock_chat.completions.create = AsyncMock(side_effect=api_status_error)

        # Make the inference request and expect ClientInferenceError
        request = {"messages": [{"role": "user", "content": "test"}]}

        with pytest.raises(ClientInferenceError) as exc_info:
            await make_inference_request(model, request)

        # Verify the error message does NOT end with "Details: " when details are empty
        error_message = str(exc_info.value)
        assert "base_url: https://api.empty.com/v1" in error_message, "Error message should include base_url"
        assert "model_id: test/model-empty" in error_message, "Error message should include model_id"
        assert not error_message.endswith("Details: "), (
            "Error message should not end with 'Details: ' when details are empty"
        )
        assert not error_message.endswith("Details:"), (
            "Error message should not end with 'Details:' when details are empty"
        )


@pytest.mark.parametrize(
    ("url", "base_url"),
    [
        ("https://judge.example.test/v1?api-version=1", "https://judge.example.test/v1/"),
        ("https://judge.example.test/v1/chat/completions?api-version=1", "https://judge.example.test/v1/"),
        ("https://judge.example.test/v1/completions?api-version=1", "https://judge.example.test/v1/"),
        ("https://judge.example.test/v1", "https://judge.example.test/v1/"),
    ],
)
def test_the_client_base_url_carries_no_query_string(url: str, base_url: str) -> None:
    client = new_inference_client(Model(url=url, name="test/model"))

    assert str(client.base_url) == base_url


@respx.mock
async def test_a_url_query_without_a_route_suffix_still_reaches_the_chat_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    route = respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "test-id",
                "object": "chat.completion",
                "created": 1234567890,
                "model": "test/model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            },
        )
    )
    model = Model(url="https://judge.example.test/v1?api-version=1&sig=secret-token", name="test/model")

    # Another test may have raised these loggers' own levels, so they are set here too.
    with (
        caplog.at_level(logging.DEBUG),
        caplog.at_level(logging.DEBUG, logger="httpx"),
        caplog.at_level(logging.DEBUG, logger="openai._base_client"),
    ):
        await make_inference_request(model, {"messages": [{"role": "user", "content": "test"}]}, max_retries=0)

    # Sent to the chat route with the URL's query, not to the base path.
    assert route.call_count == 1
    assert dict(route.calls.last.request.url.params) == {"api-version": "1", "sig": "secret-token"}
    # HTTPX logs the request URL at INFO and the OpenAI client logs options and URLs at DEBUG.
    assert "HTTP Request: POST https://judge.example.test/v1/chat/completions?<redacted>" in caplog.text
    assert "Request options" in caplog.text
    assert "secret-token" not in caplog.text


@respx.mock
@pytest.mark.parametrize("status", [401, 500])
async def test_a_failed_request_keeps_the_url_query_out_of_the_error_the_log_and_the_row(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    # An apostrophe is valid in a query, and the provider echoes the URL it was called with.
    query = "name=o'brien&sig=secret-token"
    echoed = f"https://judge.example.test/v1/chat/completions?{query}"
    respx.post("https://judge.example.test/v1/chat/completions").mock(
        return_value=httpx.Response(status, json={"error": {"message": f"bad signature for {echoed}"}})
    )
    model = Model(url=f"https://judge.example.test/v1?{query}", name="test/model")
    row_log: list[dict] = []
    token = requests_log_var.set(row_log)
    try:
        # Another test may have raised these loggers' own levels, so they are set here too.
        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpx"),
            caplog.at_level(logging.DEBUG, logger="openai._base_client"),
            pytest.raises(RuntimeError) as raised,
        ):
            await make_inference_request(model, {"messages": [{"role": "user", "content": "test"}]}, max_retries=0)
    finally:
        requests_log_var.reset(token)

    # Every place the failure is written down: the raised error and its chain, each fully
    # formatted log record with its traceback, and the row's request log.
    written = [
        "".join(traceback.format_exception(raised.value)),
        *(logging.Formatter().format(record) for record in caplog.records),
        json.dumps(row_log),
    ]
    for text in written:
        assert "secret-token" not in text
        assert "o'brien" not in text
    assert str(status) in str(raised.value)
    assert len(row_log) == 1
    assert row_log[0]["response"] is None
