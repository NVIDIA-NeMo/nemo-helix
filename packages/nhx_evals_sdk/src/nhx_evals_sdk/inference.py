# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Dict, Literal, Optional, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlparse, urlunparse

import openai
from openai import AsyncOpenAI
from openai.types import Completion
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, PrivateAttr

from nhx_evals_sdk.constants import PLACEHOLDER_INFERENCE_API_KEY
from nhx_evals_sdk.enums import ModelFormat
from nhx_evals_sdk.logging_utils import escape_log_value
from nhx_evals_sdk.resilience.api import run_with_resilience
from nhx_evals_sdk.resilience.classifier import endpoint_identity
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.values import Model, ReasoningParams
from nhx_evals_sdk.values.models import filter_auth_headers
from nhx_evals_sdk.values.params import InferenceParams
from nhx_evals_sdk.values.protocol import REASON_DETAIL, MetricDiagnostic

# We use a context variable to store the requests log for the current request.
requests_log_var = ContextVar("requests_log")

#: Carries why a logged call failed. A failed call's entry has no response.
REQUEST_ERROR_KEY = "error"


def failed_request_log(request: object, error: BaseException) -> dict[str, Any]:
    """The request-log entry for a call that failed: what was asked, and why it got no response."""
    return {"request": request, "response": None, REQUEST_ERROR_KEY: f"{type(error).__name__}: {error}"}


# We use a context variable for the name of the logger to use
logger_var = ContextVar("logger_name")


def get_logger() -> logging.Logger:
    return logging.getLogger(logger_var.get(__name__))


def merge_default_headers(model: Model, default_headers: dict | None) -> dict[str, str] | None:
    """Merge model-level and per-call default headers for one inference request."""
    if model.default_headers is None and default_headers is None:
        return None

    return {
        **(model.default_headers or {}),
        **(default_headers or {}),
    }


def redact_request_for_logging(request_body: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the request payload that is safe to persist in request logs."""
    redacted_request = dict(request_body)
    if "extra_headers" in redacted_request:
        filtered_headers = filter_auth_headers(redacted_request["extra_headers"])
        if filtered_headers:
            redacted_request["extra_headers"] = filtered_headers
        else:
            redacted_request.pop("extra_headers")
    return redacted_request


class StreamingNotSupportedError(ValueError):
    """The inference server returned a stream, which ``make_inference_request`` can't log or return."""


class TokenBudgetExhaustedError(Exception):
    """The model spent its completion budget without returning a final answer."""

    reason = "token_budget_exhausted"

    def diagnostic(self) -> MetricDiagnostic:
        """Keep the guidance with a NaN result when the judge itself tolerates failures."""
        return MetricDiagnostic(message=str(self), details={REASON_DETAIL: self.reason})


class ClientInferenceError(RuntimeError):
    def __init__(self, e: openai.APIStatusError, context: str | None = None):
        self.status_code: int = e.status_code
        error_detail = getattr(e.response, "text", str(e))
        #: The provider's own error text, without the endpoint and model name that the message adds.
        self.detail: str = error_detail or ""
        # Build the base message
        message = f"Unable to complete inference because a {e.status_code} error occurred."
        # Add context if provided
        if context:
            message = f"{message} {context}"
        # Add details only if there's actual content
        if error_detail and error_detail.strip():
            message = f"{message} Details: {error_detail}"
        super().__init__(message)


@runtime_checkable
class InferenceFn(Protocol):
    """Callable protocol for inference function dependency injection."""

    def __call__(
        self,
        model: Model,
        request: dict,
        max_retries: int | None,
        *,
        client: AsyncOpenAI | None = None,
        api_key: str | None = None,
        default_headers: dict | None = None,
        timeout: float | None = None,
    ) -> Awaitable[dict]: ...


class InferenceHookParams(Protocol):
    """Fields that new_hooks() actually reads from its params argument."""

    @property
    def system_prompt(self) -> str | None: ...

    @property
    def inference(self) -> InferenceParams | None: ...

    @property
    def structured_output(self) -> dict | None: ...

    @property
    def reasoning(self) -> ReasoningParams | None: ...


class InferenceMetricBase(BaseModel):
    """Reusable inference transport state for V2 metrics."""

    _inference_fn: InferenceFn | None = PrivateAttr(default=None)

    @property
    def inference_fn(self) -> InferenceFn:
        """Return the effective inference function for this metric."""
        return self._inference_fn or make_inference_request

    def set_inference_fn(self, inference_fn: InferenceFn) -> None:
        """Inject the inference function to use for this metric."""
        self._inference_fn = inference_fn


class PreprocessRequest(ABC):
    """Interface for preprocessing inference request."""

    @abstractmethod
    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        pass


class PostprocessResponse(ABC):
    """Interface for postprocessing inference response."""

    @abstractmethod
    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        pass


def reasoning_content_fallback(response: Any) -> str | None:
    """Return the first nonblank `reasoning_content` across all choices."""
    choices = response.get("choices") if isinstance(response, dict) else None
    if not isinstance(choices, list):
        return None
    for choice in choices:
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            continue
        reasoning = message.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            return reasoning
    return None


def _has_reasoning(message: dict) -> bool:
    return any(
        isinstance(value, str) and value.strip()
        for value in (message.get("reasoning"), message.get("reasoning_content"))
    )


def _has_non_text_output(message: dict) -> bool:
    return any(message.get(key) for key in ("tool_calls", "function_call", "refusal", "audio"))


def _has_reasoning_usage(response: dict) -> bool:
    usage = response.get("usage")
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
    count = details.get("reasoning_tokens") if isinstance(details, dict) else None
    return type(count) is int and count > 0


def _split_inline_reasoning(content: str, end_token: str, *, include_unclosed: bool) -> tuple[str, str]:
    """Return the reasoning prefix and remaining answer, including any complete delimiters in the prefix."""
    prefix, marker, answer = content.rpartition(end_token)
    # A missing delimiter by itself says nothing about whether thinking started.
    # Only a leading, matching opening tag identifies an unfinished block.
    if include_unclosed and end_token.startswith("</") and end_token.endswith(">"):
        opening_tag = "<" + end_token[2:]
        if answer.lstrip().startswith(opening_tag):
            return content, ""
    return prefix + marker, answer


class RejectReasoningOnly(PostprocessResponse):
    """Check the chat choice used for scoring after all response transformations."""

    def __init__(self, role: Literal["target", "judge"], *, allow_reasoning_fallback: bool = False):
        self.role = role
        # Set only by callers that score `reasoning_content` when final text is missing.
        self.allow_reasoning_fallback = allow_reasoning_fallback

    def postprocess(self, response: dict, id: str | None = None) -> dict:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return response
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return response
        content = message.get("content", choices[0].get("text"))
        if content is not None and (not isinstance(content, str) or content.strip()):
            return response
        if _has_non_text_output(message):
            return response
        # The provider withheld the answer. A larger token budget would not help.
        if choices[0].get("finish_reason") == "content_filter":
            return response
        # Match the caller's fallback, which accepts reasoning text from any choice.
        if self.allow_reasoning_fallback and reasoning_content_fallback(response) is not None:
            return response
        if _has_reasoning(message) or _has_reasoning_usage(response):
            problem = (
                "returned reasoning output but no final text content. "
                "Reasoning may have exhausted the completion token budget."
            )
        elif choices[0].get("finish_reason") == "length":
            problem = "reached the token budget limit without returning final text content."
        else:
            return response

        if self.role == "target":
            model = "The target model"
            setting = "target generation `config.inference.max_tokens` (`params.inference.max_tokens` in jobs)"
        else:
            model = "The LLM judge"
            setting = "the judge metric's `inference.max_tokens`"
        raise TokenBudgetExhaustedError(
            f"{model} {problem} "
            f"Increase {setting} or the corresponding `max_completion_tokens` limit, whichever your model uses. "
            "For NIM endpoints, set `inference.extra_body.nvext.max_thinking_tokens` below the completion limit "
            "to reserve tokens for the final answer."
        )


class LogHook(PreprocessRequest, PostprocessResponse):
    """Log the inference request and a copy of the response with reasoning redacted."""

    def __init__(self, logger: logging.Logger | None = None, *, end_token: str | None = None):
        self.logger = logger or logging.getLogger(__name__)
        self.end_token = end_token

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        if id:
            self.logger.debug("Request %s: %s", id, request)
        else:
            self.logger.debug("Request: %s", request)
        return request

    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        if not self.logger.isEnabledFor(logging.DEBUG):
            return response
        # Logging runs before the inline reasoning transform. Never mutate the
        # response consumed by later hooks or stored in the row request log.
        body = deepcopy(response)
        for choice in body.get("choices") or ():
            if not isinstance(choice, dict):
                continue
            redacted = False
            for part, key in ((choice, "text"), (choice.get("message"), "content")):
                if not isinstance(part, dict):
                    continue
                content = part.get(key)
                if isinstance(content, str):
                    # Also protect standard think tags when inline parsing is disabled.
                    reasoning, answer = _split_inline_reasoning(
                        content, self.end_token or "</think>", include_unclosed=True
                    )
                    if reasoning:
                        part[key] = "[REDACTED]" + answer
                        redacted = True
                for field in ("reasoning", "reasoning_content"):
                    if part.get(field) is not None:
                        part[field] = "[REDACTED]"
                        redacted = True
            # Token probabilities repeat the generated tokens, reasoning included.
            if redacted and choice.get("logprobs") is not None:
                choice["logprobs"] = "[REDACTED]"
        self.logger.debug("Response (id=%r): %s", id, body)
        return response


class AddInferenceParameter(PreprocessRequest):
    def __init__(self, params: Dict[str, Any]):
        if not params:
            raise ValueError("params cannot be empty")
        self.params = params

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        return deep_merge(request, self.params)


class InjectSystemMessage(PreprocessRequest):
    def __init__(self, system_message: str, logger: logging.Logger | None = None):
        if not system_message:
            raise ValueError("system_message cannot be empty")
        self.system_message = system_message
        self.logger = logger or logging.getLogger(__name__)

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        """
        Prepend system message into the payload for existing message or insert as a new system message.
        """
        if request.get("messages"):
            msg = request["messages"][0]
            if msg.get("role") == "system":
                # Prefix the first message with the custom message
                request["messages"][0]["content"] = f"{self.system_message} {msg['content']}"
            else:
                # Add new system message
                request["messages"].insert(0, {"role": "system", "content": self.system_message})
        elif request.get("prompt"):
            request["prompt"] = f"{self.system_message} {request['prompt']}"
        else:
            prefix = "Request:"
            if id:
                prefix = f"Request {id}:"
            self.logger.warning(
                f"{prefix} Custom system message was not added to request due to unexpected format: missing prompt or messages"
            )
        return request


class TransformReasoningOutput(PostprocessResponse):
    """
    TransformReasoningOutput postprocess hook is primarily targeted for handling reasoning with
    Nemotron models which include reasoning context within the model output. Reasoning context is
    denoted with token <think>context</think> and is removed from the output and moved to a new
    response field `reasoning_content`.
    """

    def __init__(self, end_reasoning_token: Optional[str] = None):
        self.end_reasoning_token = end_reasoning_token

    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        """
        Move reasoning tokens from output to a new field
        """
        if not self.end_reasoning_token:
            return response
        for choice in response.get("choices", []):
            msg = choice.get("message")
            if msg and msg.get("role", "assistant") == "assistant":
                content = msg.get("content")
                if not isinstance(content, str):
                    # Content can be None with function calling
                    continue

                reasoning, answer = _split_inline_reasoning(
                    content,
                    self.end_reasoning_token,
                    include_unclosed=choice.get("finish_reason") == "length"
                    and not _has_reasoning(msg)
                    and not _has_non_text_output(msg),
                )
                if reasoning:
                    msg["reasoning_content"] = reasoning
                    msg["content"] = answer
            elif choice.get("text"):
                split_content = choice["text"].rsplit(self.end_reasoning_token, 1)
                if len(split_content) == 2:
                    choice["reasoning_content"] = split_content[0] + self.end_reasoning_token
                    choice["text"] = split_content[1]
        return response


def new_hooks(
    params: InferenceHookParams | None,
    model_format: ModelFormat | None = None,
    logger: logging.Logger | None = None,
) -> tuple[list[PreprocessRequest], list[PostprocessResponse]]:
    """Build the standard online generation hooks used by SDK and service flows.

    ``model_format`` is deprecated and ignored. The structured output mode set here is only a
    starting point; preflight detection replaces it with whatever the endpoint actually honours.
    """
    from nhx_evals_sdk.structured_output import InferenceStructuredOutput, default_structured_output_mode

    _ = model_format  # Deprecated: retained so existing callers keep working.

    end_token = params.reasoning.end_token if params and params.reasoning else None
    log_hook = LogHook(logger, end_token=end_token)
    preprocess_hooks: list[PreprocessRequest] = []
    postprocess_hooks: list[PostprocessResponse] = [log_hook]

    # System prompt injection - must be first to prepend system message
    if params and params.system_prompt:
        preprocess_hooks.append(InjectSystemMessage(params.system_prompt, logger))

    if params and params.inference:
        preprocess_hooks.append(AddInferenceParameter(params.inference.model_dump(mode="json", exclude_none=True)))

    if params and params.structured_output:
        preprocess_hooks.append(
            InferenceStructuredOutput(
                default_structured_output_mode(),
                params.structured_output,
                # Provisional: the endpoint has not been probed yet. Marking it unresolved makes a
                # generation path that never probes warn instead of silently emitting this guess.
                resolved=False,
            )
        )

    preprocess_hooks.append(log_hook)

    if end_token:
        postprocess_hooks.append(TransformReasoningOutput(end_token))

    return preprocess_hooks, postprocess_hooks


@asynccontextmanager
async def closing_inference_client(close: Callable[[], Awaitable[None]] | None) -> AsyncGenerator[None, None]:
    """Close the target client without masking a pipeline failure or cancellation."""
    completed = False
    try:
        yield
        completed = True
    finally:
        if close is not None:
            try:
                await close()
            except Exception as exc:
                if completed:
                    raise
                get_logger().warning("Inference client cleanup also failed (%s)", type(exc).__name__)


def new_inference_client(model: Model, api_key: str | None = None) -> AsyncOpenAI:
    """
    Initialize a new client for inference
    """

    # Make sure the base_url does not end in /completions or /chat/completions
    base_url = model.url
    parsed_url = urlparse(model.url)
    for suffix in ["/chat/completions", "/completions"]:
        if parsed_url.path.endswith(suffix):
            base_url = urlunparse(parsed_url._replace(path=parsed_url.path[: -1 * len(suffix)], query=""))
            parsed_url = urlparse(base_url)

    return AsyncOpenAI(
        base_url=base_url,
        # Sometimes, a fake key is still required for the OpenAI client to work.
        api_key=api_key or model.api_key or PLACEHOLDER_INFERENCE_API_KEY,
        # Defer retry to resilience
        max_retries=0,
    )


async def make_inference_request(
    model: Model,
    request: dict,
    max_retries: int | None = 3,
    *,
    client: AsyncOpenAI | None = None,
    api_key: str | None = None,
    default_headers: dict | None = None,
    timeout: float | None = None,
) -> dict:
    """
    Helper to run inference on a model with a given prompt.

    Requests use the OpenAI-compatible wire format. ``Model.format`` is deprecated and has no
    effect here; structured output support is probed from the endpoint.

    Args:
        model: The Model to run inference on.
        request: The request to run. Can be a completion or a chat request.
        max_retries: Maximum number of retries for the request.
        client: AsyncOpenAI client to use for inference requests.
        api_key: Optional explicit API key. If provided, overrides the placeholder.
                 If not provided, uses placeholder (caller must resolve api_key_secret).
        timeout: Optional request timeout in seconds. If None, client default behavior is used.

    Returns:
        The result of the inference.
    """
    log = get_logger()

    model_id = model.name
    extra_headers = merge_default_headers(model, default_headers)

    parsed_url = urlparse(model.url)
    extra_query = dict(parse_qsl(parsed_url.query))
    if client:
        inference_client = client
    else:
        inference_client = new_inference_client(model, api_key=api_key)
    base_url = str(inference_client.base_url)

    # To distinguish between completions and chat completions, we look at the request body.
    # TODO: add typing for the request.
    max_attempts = max(1, (max_retries if max_retries is not None else 0) + 1)

    request_body = {"model": model_id, **request}
    if timeout:
        request_body["timeout"] = timeout

    endpoint_key = endpoint_identity(base_url, model_id=model_id, auth_identity=inference_client.api_key)
    try:
        log.info(
            "Making request to %s: %s",
            escape_log_value(base_url),
            escape_log_value(str({"model": model_id, **request})),
        )

        requests_log = requests_log_var.get([])
        if extra_query:
            request_body["extra_query"] = extra_query
        if extra_headers:
            request_body["extra_headers"] = extra_headers

        fn = inference_client.chat.completions.create if "messages" in request else inference_client.completions.create
        # ty cannot bind `fn`'s ParamSpec because `fn` is selected at runtime
        # (chat vs text completions), so the spread body cannot be validated here.
        try:
            completion = await run_with_resilience(
                endpoint_key,
                fn,  # ty: ignore[invalid-argument-type]
                max_attempts=max_attempts,
                **request_body,  # ty: ignore[invalid-argument-type]
            )
            if not isinstance(completion, (ChatCompletion, Completion)):
                # A request with ``stream`` set gets a stream back, which this function can't log or return.
                await completion.close()
                raise StreamingNotSupportedError(
                    f"streaming is not supported here; the server returned a {type(completion).__name__}"
                )
        except Exception as error:
            requests_log.append(failed_request_log(redact_request_for_logging(request_body), error))
            raise
        logged_request_body = redact_request_for_logging(request_body)
        requests_log.append({"request": logged_request_body, "response": completion.model_dump()})
        return completion.model_dump()

    except openai.APIConnectionError as e:
        log.warning(
            "Error connecting to inference server at %s, cause: %s",
            escape_log_value(base_url),
            escape_log_value(str(e.__cause__)),
        )
        raise RuntimeError(f"Error connecting to inference server at {base_url}") from e
    except openai.RateLimitError as e:
        log.warning("Rate limit exceeded when issuing inference requests for %s", escape_log_value(model_id))
        raise RuntimeError(f"Rate limit exceeded when issuing inference requests for {model_id}") from e
    except openai.BadRequestError as e:
        if "guided_json is unsupported" in str(e):
            raise ClientInferenceError(e, "Verify whether the model version supports structured outputs.")
        raise ClientInferenceError(e, f"base_url: {base_url}, model_id: {model_id}")
    except openai.APIStatusError as e:
        exception = ClientInferenceError(e, f"base_url: {base_url}, model_id: {model_id}")
        log.warning("%s", escape_log_value(str(exception)))
        raise exception
    except (ResilienceCancelledError, StreamingNotSupportedError):
        # Preserve cancellation semantics for callers coordinating task/group shutdown, and the
        # streaming error, which says what to change in the request.
        raise
    except Exception as e:
        # TODO: it maybe is sharing too much information to expose this error if it
        # ends up propagating back to the user
        # RRA: Better to err on sharing too much information than too little.
        log.exception("Unexpected error making completion request to %s", escape_log_value(model_id))
        raise RuntimeError(f"Unexpected error making completion request to {model_id}") from e
    finally:
        if not client:
            # Close instantiated client scoped to function
            await inference_client.close()


def preprocess_request(request: dict, hooks: list[PreprocessRequest], id: Optional[str] = None) -> Dict:
    """
    Applies preprocessing hooks to request. Hooks are applied in order.
    """
    for hook in hooks:
        request = hook.preprocess(request, id=id)
    return request


def process_output(response: dict, hooks: list[PostprocessResponse], id: Optional[str] = None) -> str:
    """
    Applies postprocessing hooks to response before extracting the text from the full LM response.

    Args:
        response (dict): The full LLM response.
        id (str): Optional identifier of the response
        hooks (List[PostprocessResponse]): Optional hooks to apply for postprocessing of the response. Hooks are applied in order.
    Returns:
        str: The text extracted from the response based on endpoint type.
    """
    for hook in hooks:
        response = hook.postprocess(response, id=id)

    if not ("choices" in response and len(response["choices"]) > 0):
        raise ValueError("Invalid response format: No choices found in the response.")

    if ("message" in response["choices"][0]) and ("content" in response["choices"][0]["message"]):
        # Return text from chat-completion response
        return response["choices"][0]["message"]["content"]
    elif "text" in response["choices"][0]:
        # Return text from completion response
        return response["choices"][0]["text"]
    else:
        # If neither field is present, raise an error
        raise ValueError(f"Invalid response format: No text found in the response {response}.")


def deep_merge(request: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """Merge provider request params into an existing request.

    Nested dictionaries are merged recursively so provider-specific payloads such as
    ``extra_body.nvext`` can combine user-specified options with evaluator-added fields.

    Example:
    request = {"extra_body": {"nvext": {"max_thinking_tokens": 256}}}
    params = {"extra_body": {"nvext": {"guided_json": {...}}}}

    A plain ``request.update(params)`` would replace the entire ``extra_body`` payload and drop
    ``max_thinking_tokens``. This helper preserves both keys under ``extra_body.nvext``.

    Non-dict values are overwritten by the newer params.
    """
    merged = request.copy()

    for key, value in params.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged
