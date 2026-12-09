# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for custom request headers handling."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.messages import HumanMessage
from nhx.guardrails.app.handlers.checks import CheckRequestHandler
from nhx.guardrails.app.handlers.completion import CompletionRequestHandler
from nhx.guardrails.app.llms.chat.nim import ChatNIM
from nhx.guardrails.app.llms.completion.nim import NIM
from nhx.guardrails.app.utils.context_utils import (
    get_request_default_headers_from_context,
    set_request_default_headers_into_context,
)
from nhx.guardrails.app.utils.platform_request_headers import (
    get_platform_auth_headers_from_context,
    set_platform_auth_headers_into_context,
)
from nhx.guardrails.entities.values.chat import GuardrailChatCompletionRequest
from nhx.guardrails.entities.values.check import GuardrailCheckRequest
from nhx.guardrails.entities.values.common import GuardrailsDataInput


@pytest.fixture(autouse=True)
def clear_request_header_context():
    set_platform_auth_headers_into_context({})
    set_request_default_headers_into_context({})
    yield
    set_platform_auth_headers_into_context({})
    set_request_default_headers_into_context({})


def create_mock_config():
    """Create a mock Rails config for testing."""
    mock_config = MagicMock()
    mock_config.colang_version = "1.0"
    mock_config.passthrough = False
    mock_config.rails.dialog.single_call.enabled = False
    mock_config.flows = []
    mock_config.rails.input.flows = []
    mock_config.rails.output.flows = []
    mock_config.rails.retrieval.flows = []
    return mock_config


@pytest.fixture
def mock_openai_clients():
    """Fixture to mock OpenAI sync and async clients."""
    with (
        patch("nhx.guardrails.app.llms.chat.nim._openai_client") as mock_openai_class,
        patch("nhx.guardrails.app.llms.chat.nim._async_openai_client") as mock_async_openai_class,
    ):
        # Sync client
        mock_openai_client = MagicMock()
        mock_openai_class.return_value = mock_openai_client
        mock_chat_completions = MagicMock()
        mock_openai_client.chat.completions.create = mock_chat_completions
        mock_openai_client.chat.completions.with_raw_response.create = mock_chat_completions

        # Async client
        mock_async_openai_client = MagicMock()
        mock_async_openai_class.return_value = mock_async_openai_client
        mock_async_chat_completions = AsyncMock()
        mock_async_openai_client.chat.completions.create = mock_async_chat_completions
        mock_async_openai_client.chat.completions.with_raw_response.create = mock_async_chat_completions

        yield {
            "sync_completions": mock_chat_completions,
            "async_completions": mock_async_chat_completions,
        }


@pytest.fixture
def mock_chat_dependencies():
    """Fixture to mock common dependencies for ChatNIM tests."""
    with (
        patch(
            "nhx.guardrails.app.utils.context_utils.get_request_default_headers_from_context",
            return_value=None,
        ) as mock_get_headers,
        patch(
            "nhx.guardrails.app.services.configs.registry.ConfigRegistry.get",
            return_value=create_mock_config(),
        ),
        patch(
            "nhx.guardrails.app.handlers.utils.get_model_config_object",
            return_value=MagicMock(model="test-model", engine="nim"),
        ),
        patch(
            "nhx.guardrails.app.llms.utils.get_x_model_auth_token_from_context",
            return_value="test-auth-token",
        ),
        patch(
            "nhx.guardrails.app.llms.utils.get_main_model_from_context",
            return_value=None,
        ),
    ):
        yield mock_get_headers


@pytest.fixture
def mock_llm_dependencies():
    """Fixture to mock dependencies for NIM LLM tests."""
    with (
        patch(
            "nhx.guardrails.app.utils.context_utils.get_request_default_headers_from_context",
            return_value=None,
        ) as mock_get_headers,
        patch(
            "nhx.guardrails.app.llms.utils.get_main_model_from_context",
            return_value=None,
        ),
        patch(
            "nhx.guardrails.app.llms.utils.get_x_model_auth_token_from_context",
            return_value="test-auth-token",
        ),
    ):
        yield mock_get_headers


class TestChatCustomHeaders:
    """Tests for ChatNIM custom headers handling."""

    def test_custom_headers_passed_to_openai_client(self, mock_openai_clients, mock_chat_dependencies):
        """Test that custom headers are passed to the OpenAI client."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
            "x-custom-header3": "value3",
        }
        set_request_default_headers_into_context(custom_headers)
        mock_chat_dependencies.return_value = custom_headers

        chat_nim = ChatNIM(model="test-model")
        chat_nim.include_response_headers = False

        mock_openai_clients["sync_completions"].return_value = {
            "choices": [{"message": {"role": "assistant", "content": "Test response"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

        messages = [HumanMessage(content="Hello, world!")]
        chat_nim._generate(messages=messages)

        mock_openai_clients["sync_completions"].assert_called_once()
        call_kwargs = mock_openai_clients["sync_completions"].call_args.kwargs
        assert "extra_headers" in call_kwargs
        assert call_kwargs["extra_headers"] == custom_headers

    @pytest.mark.asyncio
    async def test_custom_headers_extracted_from_request(self, mock_openai_clients, mock_chat_dependencies):
        """Test that custom headers are extracted from request and set in context."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
            "x-custom-header3": "value3",
            "X-Model-Authorization": "auth_token",
            "Content-Type": "application/json",
        }
        request = MagicMock()
        request.headers = custom_headers

        # Create a valid request body type
        request_body = GuardrailChatCompletionRequest(
            model="test-model",
            messages=[{"role": "user", "content": "Hello"}],
        )

        request_handler = CompletionRequestHandler(
            rails_service=MagicMock(),
            request=request,
            request_body=request_body,
            normal_response_model=MagicMock(),
            streaming_response_model=MagicMock(),
            workspace="test-workspace",
        )

        extracted_headers = request_handler._get_custom_headers()
        expected_custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
            "x-custom-header3": "value3",
        }

        assert extracted_headers == expected_custom_headers

        # Caller headers stay in the shared context. Platform auth is stored separately
        # and attached only when the model URL is the platform endpoint.
        await request_handler.set_custom_headers()
        assert get_request_default_headers_from_context() == expected_custom_headers
        assert get_platform_auth_headers_from_context() == {
            "X-NHX-Principal-Id": "service:guardrails",
            "X-NHX-Actor-Aliases": "service:guardrails",
        }

    @pytest.mark.asyncio
    async def test_custom_headers_in_async_generate(self, mock_openai_clients, mock_chat_dependencies):
        """Test that custom headers are passed in async generate."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
        }
        set_request_default_headers_into_context(custom_headers)
        mock_chat_dependencies.return_value = custom_headers

        chat_nim = ChatNIM(model="test-model")
        chat_nim.include_response_headers = False

        async def mock_create(*args, **kwargs):
            return {
                "choices": [{"message": {"role": "assistant", "content": "test response"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        mock_openai_clients["async_completions"].side_effect = mock_create

        messages = [HumanMessage(content="Hello, world!")]
        await chat_nim._agenerate(messages=messages)

        mock_openai_clients["async_completions"].assert_called_once()
        call_kwargs = mock_openai_clients["async_completions"].call_args.kwargs
        assert "extra_headers" in call_kwargs
        assert call_kwargs["extra_headers"] == custom_headers


class TestLLMCustomHeaders:
    """Tests for NIM LLM custom headers handling."""

    def test_custom_headers_in_sync_call(self, mock_llm_dependencies):
        """Test that custom headers are passed in sync LLM calls."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
        }
        set_request_default_headers_into_context(custom_headers)
        mock_llm_dependencies.return_value = custom_headers

        class _Client(httpx.Client):
            pass

        with (
            patch("nhx.guardrails.app.llms.completion.nim.Client", _Client),
            patch.object(_Client, "post") as mock_post,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.is_success = True
            mock_response.json.return_value = {"choices": [{"text": "Test response"}]}
            mock_response.headers = {}
            mock_post.return_value = mock_response

            llm = NIM(model="test-model")
            llm._call(prompt="Hello, world!")

            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            headers = kwargs["headers"]
            assert "X-Custom-Header1" in headers
            assert headers["X-Custom-Header1"] == "Value1"
            assert "X-Custom-Header2" in headers
            assert headers["X-Custom-Header2"] == "Value2"

    @pytest.mark.asyncio
    async def test_custom_headers_in_async_call(self, mock_llm_dependencies):
        """Test that custom headers are passed in async LLM calls."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "X-Custom-Header2": "Value2",
        }
        set_request_default_headers_into_context(custom_headers)
        mock_llm_dependencies.return_value = custom_headers

        class _AsyncClient(httpx.AsyncClient):
            pass

        with (
            patch("nhx.guardrails.app.llms.completion.nim.AsyncClient", _AsyncClient),
            patch.object(_AsyncClient, "post") as mock_post,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.is_success = True
            mock_response.json.return_value = {"choices": [{"text": "Test response"}]}
            mock_response.headers = {}
            mock_post.return_value = mock_response

            llm = NIM(model="test-model")
            await llm._acall(prompt="Hello, world!")

            mock_post.assert_awaited_once()
            _, kwargs = mock_post.call_args
            headers = kwargs["headers"]
            assert "X-Custom-Header1" in headers
            assert headers["X-Custom-Header1"] == "Value1"
            assert "X-Custom-Header2" in headers
            assert headers["X-Custom-Header2"] == "Value2"


class TestCheckCustomHeaders:
    """Tests for CheckRequestHandler custom headers handling."""

    @pytest.mark.asyncio
    async def test_check_set_custom_headers_injects_service_principal(self):
        """set_custom_headers keeps caller headers separate from platform auth."""
        custom_headers = {
            "X-Custom-Header1": "Value1",
            "Content-Type": "application/json",
        }
        request = MagicMock()
        request.headers = custom_headers

        request_body = GuardrailCheckRequest(
            messages=[{"role": "user", "content": "Hello"}],
            model="test-model",
            guardrails=GuardrailsDataInput(config_ids=["test-config"], config=None),
        )

        handler = CheckRequestHandler(
            rails_service=MagicMock(),
            request=request,
            request_body=request_body,
            response_model=MagicMock(),
            workspace="test-workspace",
        )

        await handler.set_custom_headers()
        context_headers = get_request_default_headers_from_context()

        # All non-auth x-* headers are retained. Platform identity stays out of this bag.
        assert context_headers["X-Custom-Header1"] == "Value1"
        assert "Content-Type" not in context_headers
        assert "X-NHX-Principal-Id" not in context_headers
        assert get_platform_auth_headers_from_context()["X-NHX-Principal-Id"] == "service:guardrails"

    @pytest.mark.asyncio
    async def test_check_set_custom_headers_no_incoming_headers(self):
        """set_custom_headers stores platform auth even when the request has no custom headers."""
        request = MagicMock()
        request.headers = {}

        request_body = GuardrailCheckRequest(
            messages=[{"role": "user", "content": "Hello"}],
            model="test-model",
            guardrails=GuardrailsDataInput(config_ids=["test-config"], config=None),
        )

        handler = CheckRequestHandler(
            rails_service=MagicMock(),
            request=request,
            request_body=request_body,
            response_model=MagicMock(),
            workspace="test-workspace",
        )

        await handler.set_custom_headers()

        assert get_request_default_headers_from_context() == {}
        assert get_platform_auth_headers_from_context()["X-NHX-Principal-Id"] == "service:guardrails"
